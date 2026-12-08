"""Command-line entry point: ``emw``.

    emw --init-db                          create or upgrade the schema
    emw sources list                       list the source readers
    emw sources sync [NAME ...]            load sources into source_listing
    emw sources merge                      merge loaded listings into wikis
    emw sources capture --out DIR [NAME ...]  save raw source pages (fixtures)

``check`` and ``report`` are added in later phases.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import __version__, db
from .config import ConfigError, Settings, load_settings
from .http import FetchError, PoliteClient
from .merge import merge
from .sources import SOURCES
from .sync import capture, sync_source

log = logging.getLogger("everymediawiki")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="emw",
        description="EveryMediaWiki collector: registry and checker for MediaWiki wikis.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", metavar="PATH", help="TOML config file (default: $EMW_CONFIG)")
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="create or upgrade the database schema (then run the command, if any)",
    )
    parser.add_argument("-v", "--verbose", action="count", default=0, help="more logging")

    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    sources = commands.add_parser("sources", help="wiki directories that feed the registry")
    sources_cmd = sources.add_subparsers(dest="sources_command", metavar="ACTION", required=True)

    sources_cmd.add_parser("list", help="list the source readers")

    names = dict(nargs="*", metavar="NAME", help=f"sources to use (default: all): {', '.join(SOURCES)}")

    sync = sources_cmd.add_parser("sync", help="load sources into the database")
    sync.add_argument("names", **names)
    sync.add_argument("--from-dir", type=Path, metavar="DIR", help="load pages saved by 'sources capture' instead of fetching")
    sync.add_argument("--max-pages", type=int, metavar="N", help="stop after N pages per source (the run is marked partial)")
    sync.add_argument("--restart", action="store_true", help="start from the beginning instead of resuming a failed run")
    sync.add_argument("--no-merge", action="store_true", help="only load listings; don't merge them into wikis")

    sources_cmd.add_parser("merge", help="merge loaded listings into wikis (run by 'sync' too)")

    cap = sources_cmd.add_parser("capture", help="save raw source pages as JSON files")
    cap.add_argument("names", **names)
    cap.add_argument("--out", type=Path, required=True, metavar="DIR", help="directory to write <source>/page-NNNN.json into")
    cap.add_argument("--max-pages", type=int, default=3, metavar="N", help="pages per source (default 3; 0 for all)")
    return parser


def _selected(parser: argparse.ArgumentParser, names: list[str]) -> list:
    unknown = [n for n in names if n not in SOURCES]
    if unknown:
        parser.error(f"unknown source(s): {', '.join(unknown)}; choose from {', '.join(SOURCES)}")
    return [SOURCES[n] for n in (names or SOURCES)]


def _client(settings: Settings) -> PoliteClient:
    return PoliteClient(
        settings.user_agent,
        min_interval=settings.source_request_interval,
        timeout=settings.http_timeout,
    )


def _engine(settings: Settings):
    return db.make_engine(settings.require_database_url())


def cmd_init_db(settings: Settings) -> int:
    engine = _engine(settings)
    before = db.current_revision(engine)
    db.upgrade(engine)
    after = db.current_revision(engine)
    if before == after:
        log.info("Schema already at revision %s", after)
    else:
        log.info("Schema upgraded from %s to %s", before or "empty", after)
    return 0


def cmd_sources_list() -> int:
    width = max(map(len, SOURCES))
    for name, source in SOURCES.items():
        print(f"{name:<{width}}  {source.description}\n{'':<{width}}  {source.endpoint}")
    return 0


def cmd_sources_capture(parser, args, settings: Settings) -> int:
    failed = 0
    with _client(settings) as client:
        for source in _selected(parser, args.names):
            try:
                n = capture(source, client, args.out, args.max_pages or None)
                print(f"{source.name}: saved {n} page(s) to {args.out / source.name}")
            except FetchError as exc:
                failed += 1
                print(f"{source.name}: FAILED: {exc}", file=sys.stderr)
    return 1 if failed else 0


def _schema_ready(engine) -> bool:
    if db.current_revision(engine) != db.head_revision():
        log.error("Database schema is not up to date; run 'emw --init-db' first")
        return False
    return True


def _print_merge(result) -> None:
    print(
        f"merge: {result.listings} listing(s), {result.unlocated} without a location; "
        f"{result.wikis_created} new wiki(s), {result.listings_linked} listing(s) linked, "
        f"{result.listings_relinked} moved; {result.domains_added} new domain(s); "
        f"{result.excluded} newly excluded, {result.unexcluded} no longer excluded; "
        f"{result.conflicts_new} new conflict(s)"
    )
    for c in result.conflicts[:20]:
        print(f"  conflict: {c['domain_key']}{c['path']} is claimed by wikis {c['wiki_ids']} ({', '.join(c['sources'])})")
    if len(result.conflicts) > 20:
        print(f"  ... and {len(result.conflicts) - 20} more (see the merge_conflict table)")


def cmd_sources_merge(settings: Settings) -> int:
    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    _print_merge(merge(engine, settings))
    return 0


def cmd_sources_sync(parser, args, settings: Settings) -> int:
    selected = _selected(parser, args.names)
    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    failed = 0
    client = None if args.from_dir else _client(settings)
    try:
        for source in selected:
            result = sync_source(
                engine, source, client=client, from_dir=args.from_dir,
                max_pages=args.max_pages, restart=args.restart,
            )
            line = (f"{source.name}: {result.status}, {result.pages} page(s), "
                    f"{result.listings} listing(s), {result.unlocated} without a usable domain")
            if result.resumed:
                line += " (resumed)"
            if result.error:
                failed += 1
                line += f"\n  error: {result.error}"
            print(line, file=sys.stderr if result.error else sys.stdout)
    finally:
        if client is not None:
            client.close()
    if not args.no_merge:
        _print_merge(merge(engine, settings))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    level = logging.DEBUG if args.verbose else getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.verbose:
        logging.getLogger("alembic").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)

    if not args.init_db and args.command is None:
        parser.print_help()
        return 0

    try:
        if args.init_db:
            code = cmd_init_db(settings)
            if code or args.command is None:
                return code
        if args.command == "sources":
            if args.sources_command == "list":
                return cmd_sources_list()
            if args.sources_command == "capture":
                return cmd_sources_capture(parser, args, settings)
            if args.sources_command == "sync":
                return cmd_sources_sync(parser, args, settings)
            if args.sources_command == "merge":
                return cmd_sources_merge(settings)
    except (ConfigError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    parser.error("unknown command")  # unreachable: argparse validates choices


if __name__ == "__main__":
    sys.exit(main())

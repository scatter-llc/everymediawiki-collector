"""Command-line entry point: ``emw``.

    emw --init-db                          create or upgrade the schema
    emw sources list                       list the source readers
    emw sources sync [NAME ...]            load sources into source_listing
    emw sources merge                      merge loaded listings into wikis
    emw sources capture --out DIR [NAME ...]  save raw source pages (fixtures)

    emw check [--limit N] [--all | --wiki ID ...]  check due wikis

    emw conflicts list                     open merge conflicts and their wikis
    emw conflicts apply                    resolve what the rules settle (same wiki, farm hub)
    emw conflicts keep-separate ID ...     close conflicts between different wikis

    emw report [--since 7d] [--json]       registry and run summary

    emw librarybase import-components FILE  load extension/skin items (JSON list)
    emw librarybase match [--dry-run]      link existing wiki items to wikis
    emw librarybase stated-in [--create]   find (or create) the "stated in" property
    emw librarybase export [--dry-run] [--limit N] [--wiki ID ...] [--no-create]
    emw maintain [--dry-run]               partitions ahead; prune old check_log months

    emw news ...                           World News (see everymediawiki.news.cli)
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

    check = commands.add_parser("check", help="check due wikis through their own API")
    check.add_argument("--due", action="store_true", help="check wikis whose next check is due (the default)")
    check.add_argument("--all", action="store_true", help="ignore the schedule: check every wiki not excluded")
    check.add_argument("--wiki", type=int, nargs="+", metavar="ID", help="check these wikis only (even if excluded)")
    check.add_argument("--limit", type=int, metavar="N", help="check at most N wikis")
    check.add_argument("--concurrency", type=int, metavar="N", help="requests in flight at once (default from config)")

    conflicts = commands.add_parser("conflicts", help="locations claimed by more than one wiki")
    conflicts_cmd = conflicts.add_subparsers(dest="conflicts_command", metavar="ACTION", required=True)
    conflicts_cmd.add_parser("list", help="open conflicts and their wikis")
    conflicts_cmd.add_parser("apply", help="merge wikis that are one wiki; mark wikis redirecting to a farm hub defunct")
    keep = conflicts_cmd.add_parser("keep-separate", help="close conflicts between wikis that are different")
    keep.add_argument("ids", type=int, nargs="+", metavar="ID", help="conflict ids (from 'emw conflicts list')")

    report = commands.add_parser("report", help="summarize the registry, syncs and recent checks")
    report.add_argument("--since", default="7d", metavar="WHEN",
                        help="start of the 'recent' sections: 7d, 12h, 2w or an ISO date (default 7d)")
    report.add_argument("--json", action="store_true", help="print JSON instead of text")
    report.add_argument("--limit", type=int, default=20, metavar="N", help="rows per list (default 20)")

    maintain = commands.add_parser("maintain", help="create upcoming partitions; drop old check_log months")
    maintain.add_argument("--dry-run", action="store_true", help="only say what would be dropped")
    maintain.add_argument("--retention-months", type=int, metavar="N",
                          help="keep this many months of check_log (default from config)")

    lb = commands.add_parser("librarybase", help="write the registry to Librarybase")
    lb_cmd = lb.add_subparsers(dest="lb_command", metavar="ACTION", required=True)
    imp = lb_cmd.add_parser("import-components", help="load extension and skin items")
    imp.add_argument("file", type=Path, metavar="FILE",
                     help="JSON list of {qid, kind, page, names}")
    lbm = lb_cmd.add_parser("match", help="link existing wiki items (P19 = wiki) to the collector's wikis")
    lbm.add_argument("--dry-run", action="store_true", help="only say what would be linked")
    lbs = lb_cmd.add_parser("stated-in", help='find the "stated in" property by its label')
    lbs.add_argument("--create", action="store_true", help="create it if there is none (a write)")
    lbe = lb_cmd.add_parser("export", help="write wikis' statements to their items; create items for online wikis")
    lbe.add_argument("--dry-run", action="store_true", help="read only: say what would be written")
    lbe.add_argument("--limit", type=int, metavar="N", help="stop after N items created or edited")
    lbe.add_argument("--wiki", type=int, nargs="+", metavar="ID", help="these wikis only")
    lbe.add_argument("--no-create", action="store_true", help="only update items that exist")
    lbe.add_argument("--force", action="store_true", help="read every item, even if nothing changed since the last export")
    lbe.add_argument("--diff-file", type=Path, metavar="FILE",
                     help="write each edit (and the statements it changes, as they were) to FILE as JSON lines")

    from .news.cli import add_parser as add_news_parser

    add_news_parser(commands)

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


SOURCE_RETRIES = 8


def _client(settings: Settings, source: str) -> PoliteClient:
    """A client paced for ``source``: each source gets its own, so a slow one doesn't slow the rest.

    Backoff starts at the source's own interval and doubles to the 300 s cap, with
    SOURCE_RETRIES retries: at 10 s a source can refuse for about twenty minutes
    before a sync gives up, and a resumed sync starts again from the page it lost."""
    interval = settings.source_interval(source)
    return PoliteClient(
        settings.user_agent,
        min_interval=interval,
        timeout=settings.http_timeout,
        backoff_base=max(2.0, interval),
        max_retries=SOURCE_RETRIES,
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
    for source in _selected(parser, args.names):
        with _client(settings, source.name) as client:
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
        f"{result.renamed} renamed; "
        f"{result.conflicts_new} new conflict(s)"
    )
    for c in result.conflicts[:20]:
        print(f"  conflict: {c['domain_key']}{c['path']} is claimed by wikis {c['wiki_ids']} ({', '.join(c['sources'])})")
    if len(result.conflicts) > 20:
        print(f"  ... and {len(result.conflicts) - 20} more (see the merge_conflict table)")


def cmd_check(args, settings: Settings) -> int:
    import asyncio
    from dataclasses import replace

    from .checker import run_checks

    if args.due and args.all:
        log.error("--due and --all contradict each other")
        return 2
    if args.concurrency:
        settings = replace(settings, check_concurrency=args.concurrency)
    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    summary = asyncio.run(run_checks(
        engine, settings, limit=args.limit, ignore_schedule=args.all, wiki_ids=args.wiki,
    ))
    parts = [f"{n} {o}" for o, n in sorted(summary.outcomes.items())]
    print(f"check: {summary.checked} wiki(s): {', '.join(parts) or 'none due'}; "
          f"{summary.newly_online} newly online, {len(summary.newly_defunct)} newly defunct")
    if summary.errors:
        print("  errors: " + ", ".join(f"{k} {v}" for k, v in summary.errors.most_common()))
    if summary.newly_defunct:
        shown = summary.newly_defunct[:20]
        print(f"  newly defunct: {', '.join(map(str, shown))}" + (" ..." if len(summary.newly_defunct) > 20 else ""))
    if summary.lost_lease:
        print(f"  {summary.lost_lease} result(s) not recorded: lease lost (another worker took over)")
    if summary.outcomes.get("skipped"):
        print("  skipped checks failed on our side (e.g. a proxy refused); those wikis are unchanged")
    return 0


def cmd_conflicts(args, settings: Settings) -> int:
    from . import conflicts

    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    if args.conflicts_command == "list":
        rows = conflicts.open_conflicts(engine)
        for c in rows:
            print(f"{c['id']}  {c['location']}  ({', '.join(c['sources'])})")
            for w in c["wikis"]:
                print(f"    wiki {w['id']} {w['status']}: {', '.join(w['domains'] or [])}  api {w['api_url'] or '-'}")
        print(f"{len(rows)} open conflict(s)")
        return 0
    if args.conflicts_command == "apply":
        r = conflicts.apply(engine, settings)
        print(f"conflicts: {r.resolved} resolved, {r.still_open} still open; {len(r.merged)} wiki(s) merged, "
              f"{len(r.hub_defunct)} defunct (redirect to a farm hub)")
        for drop, keep in r.merged:
            print(f"  merged wiki {drop} into {keep}")
        for wid, domain in r.hub_detached:
            print(f"  removed {domain} from wiki {wid} (learned from its own redirect)")
        return 0
    n = conflicts.keep_separate(engine, args.ids)
    print(f"conflicts: {n} closed as different wikis" + (
        f"; {len(args.ids) - n} were not open" if n < len(args.ids) else ""))
    return 0


def cmd_report(args, settings: Settings) -> int:
    import json

    from .report import build_report, format_report, parse_since

    since = parse_since(args.since)
    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    report = build_report(engine, since, limit=args.limit)
    if args.json:
        print(json.dumps(report, default=lambda o: o.isoformat() if hasattr(o, "isoformat") else str(o),
                         indent=2))
    else:
        print(format_report(report))
    return 0


def cmd_maintain(args, settings: Settings) -> int:
    from .maintain import maintain

    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    months = args.retention_months or settings.check_log_retention_months
    r = maintain(engine, months, dry_run=args.dry_run)
    verb = "would drop" if args.dry_run else "dropped"
    print(f"maintain: {r.partitions_created} partition(s) created; {verb} {len(r.dropped)} check_log "
          f"month(s) older than {months} months" + (f" ({', '.join(r.dropped)})" if r.dropped else "")
          + (f"; {r.default_rows_deleted} old row(s) {'to delete' if args.dry_run else 'deleted'} "
             "from check_log_default" if r.default_rows_deleted else ""))
    for table, n in r.default_rows.items():
        if n:
            print(f"  note: {n} row(s) in {table}_default, outside the monthly partitions")
    return 0


def cmd_librarybase(args, settings: Settings) -> int:
    from .librarybase import components
    from .librarybase.client import LibrarybaseClient
    from .librarybase.export import export, match

    engine = _engine(settings)
    if not _schema_ready(engine):
        return 2
    if args.lb_command == "import-components":
        n = components.import_map(engine, components.read_entries(args.file))
        print(f"librarybase: {n} component key(s) added")
        return 0
    with LibrarybaseClient(settings.user_agent, settings.librarybase_api,
                           edit_interval=settings.librarybase_edit_interval) as client:
        if args.lb_command == "match":
            r = match(engine, client, dry_run=args.dry_run)
            verb = "would link" if args.dry_run else "linked"
            print(f"match: {r.items} wiki item(s), {r.already} already linked; {verb} {len(r.matched)} "
                  f"({', '.join(f'{n} by {p}' for p, n in r.by.most_common()) or 'none'}); "
                  f"{len(r.unmatched)} unmatched, {len(r.ambiguous)} ambiguous, {len(r.taken)} duplicate")
            for qid, wikis in r.ambiguous[:20]:
                print(f"  ambiguous: {qid} points at wikis {wikis}")
            for qid, wid in r.taken[:20]:
                print(f"  duplicate: {qid} points at wiki {wid}, which another item describes")
            if r.unmatched:
                print(f"  unmatched: {', '.join(r.unmatched[:30])}" + (" ..." if len(r.unmatched) > 30 else ""))
            return 0
        if args.lb_command == "stated-in":
            from .librarybase.export import resolve_stated_in
            from .librarybase import ids
            if args.create:
                client.login(*settings.librarybase_login())
            pid = resolve_stated_in(client, create=args.create)
            print(f"stated in: {pid}" if pid else f"no property labelled {ids.STATED_IN_LABEL!r} (use --create)")
            return 0 if pid else 1
        if not args.dry_run:
            client.login(*settings.librarybase_login())
        out = args.diff_file.open("w") if args.diff_file else None
        try:
            r = export(engine, client, wiki_ids=args.wiki, limit=args.limit, create=not args.no_create,
                       dry_run=args.dry_run, force=args.force, report=_diff_writer(out) if out else None)
        finally:
            if out:
                out.close()
    verb = "would create" if args.dry_run else "created"
    print(f"export: {r.wikis} wiki(s) read; {verb} {len(r.created)}, "
          f"{'would update' if args.dry_run else 'updated'} {r.updated}, {r.unchanged} unchanged, "
          f"{r.skipped_same} skipped (no change since last export); {len(r.errors)} error(s)")
    if r.changes:
        print("  changes: " + ", ".join(f"{k} {n}" for k, n in sorted(r.changes.items())))
    for wid, qids in r.duplicates[:20]:
        print(f"  wiki {wid} has several items {qids}: merge them on Librarybase")
    if r.match:
        print(f"  match: {'would link' if args.dry_run else 'linked'} {len(r.match.matched)} existing item(s) first; "
              f"{len(r.match.ambiguous)} ambiguous")
    for wid in r.blocked[:20]:
        print(f"  wiki {wid} not created: an existing item points at it and at other wikis")
    for wid, err in r.errors[:20]:
        print(f"  wiki {wid}: {err}", file=sys.stderr)
    return 1 if r.errors else 0


def _diff_writer(out):
    import json

    def write(wiki_id, qid, entity, edit):
        before = {c["id"]: c for cs in ((entity or {}).get("claims") or {}).values() for c in cs}
        out.write(json.dumps({
            "wiki": wiki_id, "qid": qid, "counts": edit.counts, "labels": edit.labels,
            "descriptions": edit.descriptions,
            "claims": [{"before": before.get(c.get("id")), "after": c} for c in edit.claims],
        }, ensure_ascii=False) + "\n")
    return write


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
    for source in selected:
        client = None if args.from_dir else _client(settings, source.name)
        try:
            result = sync_source(
                engine, source, client=client, from_dir=args.from_dir,
                max_pages=args.max_pages, restart=args.restart,
            )
        finally:
            if client is not None:
                client.close()
        line = (f"{source.name}: {result.status}, {result.pages} page(s), "
                f"{result.listings} listing(s), {result.unlocated} without a usable domain")
        if result.resumed:
            line += " (resumed)"
        if result.error:
            failed += 1
            line += f"\n  error: {result.error}"
        print(line, file=sys.stderr if result.error else sys.stdout)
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
        if args.command == "check":
            return cmd_check(args, settings)
        if args.command == "conflicts":
            return cmd_conflicts(args, settings)
        if args.command == "report":
            return cmd_report(args, settings)
        if args.command == "maintain":
            return cmd_maintain(args, settings)
        if args.command == "librarybase":
            return cmd_librarybase(args, settings)
        if args.command == "news":
            from .news.cli import run as run_news

            return run_news(parser, args, settings, _engine, _client, _schema_ready)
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

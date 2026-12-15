"""``emw news``: the World News commands.

    emw news sources                        list the source readers
    emw news sync [NAME ...]                load sources into news_listing (and news_site)
    emw news capture --out DIR [NAME ...]   save raw source pages (fixtures)
    emw news check [--source NAME ...] [--limit N] [--all | --site ID ...]
    emw news promote [--dry-run]            mark sites that qualify for an item
    emw news match [--redo] [--limit N]     match promoted sites to Wikidata; map place codes
    emw news report [--json]                per-source report
    emw news export [--dry-run] [--limit N] [--kind KIND ...] [--site ID ...] [--samples FILE]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from ..config import Settings
from ..http import FetchError

log = logging.getLogger("everymediawiki.news")


def add_parser(commands) -> None:
    from .sources import news_sources

    names = sorted(news_sources())
    news = commands.add_parser("news", help="World News: news websites and their publications")
    cmd = news.add_subparsers(dest="news_command", metavar="ACTION", required=True)
    cmd.add_parser("sources", help="list the source readers")
    sel = dict(nargs="*", metavar="NAME", help=f"sources (default: all): {', '.join(names)}")

    sync = cmd.add_parser("sync", help="load sources into the staging tables")
    sync.add_argument("names", **sel)
    sync.add_argument("--from-dir", type=Path, metavar="DIR", help="load pages saved by 'news capture'")
    sync.add_argument("--max-pages", type=int, metavar="N", help="stop after N pages per source")
    sync.add_argument("--restart", action="store_true", help="start from the beginning instead of resuming")

    cap = cmd.add_parser("capture", help="save raw source pages as JSON files")
    cap.add_argument("names", **sel)
    cap.add_argument("--out", type=Path, required=True, metavar="DIR")
    cap.add_argument("--max-pages", type=int, default=3, metavar="N", help="pages per source (0 for all)")

    check = cmd.add_parser("check", help="check due news sites (GET of the home page)")
    check.add_argument("--source", nargs="+", metavar="NAME", help="only sites listed by these sources")
    check.add_argument("--all", action="store_true", help="ignore the schedule")
    check.add_argument("--site", type=int, nargs="+", metavar="ID", help="these sites only")
    check.add_argument("--limit", type=int, metavar="N", help="check at most N sites")
    check.add_argument("--concurrency", type=int, metavar="N", help="requests in flight at once")

    prom = cmd.add_parser("promote", help="mark online sites that qualify for an item")
    prom.add_argument("--dry-run", action="store_true")

    match = cmd.add_parser("match", help="match promoted sites to Wikidata; map source place codes")
    match.add_argument("--redo", action="store_true", help="decide again for sites already matched")
    match.add_argument("--limit", type=int, metavar="N", help="at most N sites")
    match.add_argument("--no-places", action="store_true", help="skip place codes")

    exp = cmd.add_parser("export", help="write promoted sites and what they point at to Librarybase")
    exp.add_argument("--dry-run", action="store_true", help="read only: say what would be written")
    exp.add_argument("--limit", type=int, metavar="N", help="stop after N items created or edited")
    exp.add_argument("--kind", nargs="+", metavar="KIND",
                     help="only these kinds: source, class, place, organization, publication, website")
    exp.add_argument("--site", type=int, nargs="+", metavar="ID", help="only these sites (and what they point at)")
    exp.add_argument("--force", action="store_true", help="read every item, even if nothing changed")
    exp.add_argument("--samples", type=Path, metavar="FILE", help="with --dry-run: write sample edits here (JSON)")

    rep = cmd.add_parser("report", help="per-source report")
    rep.add_argument("--json", action="store_true")


def run(parser: argparse.ArgumentParser, args, settings: Settings, engine_for, client_for, schema_ready) -> int:
    from .sources import news_sources

    sources = news_sources(settings.news_wikidata_classes)
    action = args.news_command
    if action == "sources":
        for name, s in sources.items():
            print(f"{name:<14}  {s.description}\n{'':<14}  {s.endpoint}")
        return 0

    def selected(names: list[str]) -> list:
        unknown = [n for n in names if n not in sources]
        if unknown:
            parser.error(f"unknown news source(s): {', '.join(unknown)}; choose from {', '.join(sources)}")
        return [sources[n] for n in (names or sources)]

    if action == "capture":
        from ..sync import capture

        failed = 0
        for source in selected(args.names):
            with client_for(settings, source.name) as client:
                try:
                    n = capture(source, client, args.out, args.max_pages or None)
                    print(f"{source.name}: saved {n} page(s) to {args.out / source.name}")
                except FetchError as exc:
                    failed += 1
                    print(f"{source.name}: FAILED: {exc}", file=sys.stderr)
        return 1 if failed else 0

    engine = engine_for(settings)
    if not schema_ready(engine):
        return 2

    if action == "sync":
        from ..sync import sync_source
        from .store import upsert_news_listings

        failed = 0
        for source in selected(args.names):
            client = None if args.from_dir else client_for(settings, source.name)
            try:
                result = sync_source(engine, source, client=client, from_dir=args.from_dir,
                                     max_pages=args.max_pages, restart=args.restart,
                                     upsert=upsert_news_listings)
            finally:
                if client is not None:
                    client.close()
            line = (f"{source.name}: {result.status}, {result.pages} page(s), {result.listings} listing(s), "
                    f"{result.unlocated} without a usable domain")
            if result.error:
                failed += 1
                line += f"\n  error: {result.error}"
            print(line, file=sys.stderr if result.error else sys.stdout)
        return 1 if failed else 0

    if action == "check":
        import asyncio
        from dataclasses import replace

        from .checker import run_checks

        unknown = [n for n in args.source or [] if n not in sources]
        if unknown:
            parser.error(f"unknown news source(s): {', '.join(unknown)}")
        if args.concurrency:
            settings = replace(settings, check_concurrency=args.concurrency)
        summary = asyncio.run(run_checks(engine, settings, limit=args.limit, ignore_schedule=args.all,
                                         site_ids=args.site, sources=args.source))
        parts = [f"{n} {o}" for o, n in sorted(summary.outcomes.items())]
        print(f"news check: {summary.checked} site(s): {', '.join(parts) or 'none due'}")
        if summary.errors:
            print("  errors: " + ", ".join(f"{k} {v}" for k, v in summary.errors.most_common()))
        if summary.lost_lease:
            print(f"  {summary.lost_lease} result(s) not recorded: lease lost")
        return 0

    if action == "promote":
        from .promote import promote

        r = promote(engine, dry_run=args.dry_run)
        verb = "would promote" if args.dry_run else "promoted"
        reasons = ", ".join(f"{k} {v}" for k, v in sorted(r.by_reason.items()))
        print(f"news promote: {verb} {r.promoted} site(s) ({reasons or 'none'}); "
              f"{r.held_online} online site(s) held without a qualifying source"
              + (f"; {r.demoted} no longer listed by any source, promotion withdrawn" if r.demoted else ""))
        return 0

    if action == "match":
        from .match import match, resolve_places

        with client_for(settings, "news-wikidata") as client:
            r = match(engine, client, redo=args.redo, limit=args.limit)
            print(f"news match: {r.sites} site(s), {r.entities} Wikidata item(s) read"
                  + (f"; {r.failed} site(s) left for the next run (lookup failed)" if r.failed else ""))
            for role, counts in sorted(r.decisions.items()):
                print(f"  {role}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
            if not args.no_places:
                done, left = resolve_places(engine, client)
                print(f"  place codes: {done} mapped to Wikidata, {left} without a unique match")
        return 0

    if action == "export":
        from ..librarybase.client import LibrarybaseClient
        from .lbexport import export

        with LibrarybaseClient(settings.user_agent, settings.librarybase_api,
                               edit_interval=settings.librarybase_edit_interval) as lb, \
                client_for(settings, "news-wikidata") as reader:
            if not args.dry_run:
                lb.login(*settings.librarybase_login())
            r = export(engine, lb, reader, dry_run=args.dry_run, limit=args.limit, kinds=args.kind,
                       site_ids=args.site, force=args.force)
        would = "would " if args.dry_run else ""
        print(f"news export: {sum(r.entities.values())} entities "
              f"({', '.join(f'{k} {n}' for k, n in sorted(r.entities.items()))})")
        if r.properties_created:
            print(f"  properties {would}created: {', '.join(r.properties_created)}")
        print(f"  existing items matched: {sum(r.matched.values())} "
              f"({', '.join(f'{k} {n}' for k, n in sorted(r.matched.items())) or 'none'})")
        print(f"  {would}create {sum(r.created.values())} "
              f"({', '.join(f'{k} {n}' for k, n in sorted(r.created.items())) or 'none'}); "
              f"{would}update {sum(r.updated.values())} "
              f"({', '.join(f'{k} {n}' for k, n in sorted(r.updated.items())) or 'none'}); "
              f"{r.unchanged} unchanged, {r.skipped_same} skipped (no change since last export); "
              f"{len(r.errors)} error(s)")
        if r.changes:
            print("  statements: " + ", ".join(f"{k} {n}" for k, n in sorted(r.changes.items())))
        for key, items in r.duplicates[:20]:
            print(f"  left alone, several items: {key}: {', '.join(items)}")
        if len(r.duplicates) > 20:
            print(f"  ... and {len(r.duplicates) - 20} more")
        for key, err in r.errors[:20]:
            print(f"  {key}: {err}", file=sys.stderr)
        if args.samples and r.samples:
            args.samples.write_text(json.dumps(r.samples, indent=1, ensure_ascii=False, default=str), "utf-8")
            print(f"  {len(r.samples)} sample edit(s) written to {args.samples}")
        return 1 if r.errors else 0

    if action == "report":
        from .report import build, render

        data = build(engine)
        print(json.dumps(data, indent=1, default=str) if args.json else render(data))
        return 0

    parser.error("unknown news command")
    return 2

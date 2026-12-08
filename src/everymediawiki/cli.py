"""Command-line entry point: ``emw``.

Phase 1 provides ``--init-db`` only. ``sources sync``, ``check`` and ``report``
are added in later phases.
"""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__, db
from .config import ConfigError, load_settings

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
        help="create or upgrade the database schema, then exit",
    )
    parser.add_argument("-v", "--verbose", action="count", default=0, help="more logging")
    return parser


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

    if not args.init_db:
        parser.print_help()
        return 0

    try:
        engine = db.make_engine(settings.require_database_url())
    except (ConfigError, ValueError) as exc:
        log.error("%s", exc)
        return 2

    before = db.current_revision(engine)
    db.upgrade(engine)
    after = db.current_revision(engine)
    if before == after:
        log.info("Schema already at revision %s", after)
    else:
        log.info("Schema upgraded from %s to %s", before or "empty", after)
    return 0


if __name__ == "__main__":
    sys.exit(main())

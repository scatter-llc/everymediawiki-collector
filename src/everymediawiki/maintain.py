"""Housekeeping: partitions ahead, and pruning of old ``check_log`` months.

``check_log`` is an operational log, so months older than
``check_log_retention_months`` are dropped whole (a cheap ``DROP TABLE``).
``statistics`` is collected data and is never pruned.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import Engine, text

from . import db

log = logging.getLogger(__name__)

PRUNABLE = "check_log"


@dataclass
class MaintainResult:
    partitions_created: int = 0
    dropped: list[str] = field(default_factory=list)
    default_rows_deleted: int = 0
    default_rows: dict[str, int] = field(default_factory=dict)


def months_back(today: date, months: int) -> date:
    """The first day of the month ``months`` before ``today``'s month.

    >>> months_back(date(2026, 12, 8), 13)
    datetime.date(2025, 11, 1)
    >>> months_back(date(2026, 3, 31), 0)
    datetime.date(2026, 3, 1)
    """
    index = today.year * 12 + today.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


def monthly_partitions(conn, parent: str) -> dict[str, date]:
    """Partitions of ``parent`` named ``<parent>_YYYY_MM`` (the ones we create), by start month."""
    names = conn.execute(text("""
        SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = CAST(:parent AS regclass)
    """), {"parent": parent}).scalars()
    found = {}
    for name in names:
        m = re.fullmatch(re.escape(parent) + r"_(\d{4})_(\d{2})", name)
        if m and 1 <= int(m[2]) <= 12:
            found[name] = date(int(m[1]), int(m[2]), 1)
    return found


def maintain(engine: Engine, retention_months: int, *, today: date | None = None,
             dry_run: bool = False) -> MaintainResult:
    """Create upcoming partitions and drop ``check_log`` months past retention.

    A month is dropped only when it ended before the cutoff: with 13 months'
    retention on 8 December 2026, November 2025 is kept and October 2025 goes.
    """
    if retention_months < 1:
        raise ValueError("check_log retention must be at least 1 month")
    result = MaintainResult()
    if not dry_run:
        result.partitions_created = db.ensure_partitions(engine)
    cutoff = months_back(today or datetime.now(UTC).date(), retention_months)
    with engine.begin() as conn:
        quote = conn.dialect.identifier_preparer.quote
        for name, start in sorted(monthly_partitions(conn, PRUNABLE).items(), key=lambda kv: kv[1]):
            if start < cutoff:
                result.dropped.append(name)
                if not dry_run:
                    conn.execute(text(f"DROP TABLE {quote(name)}"))
                    log.info("Dropped partition %s", name)
        # Rows outside every monthly partition land in the default partition.
        old = conn.execute(text(
            f"SELECT count(*) FROM {quote(PRUNABLE + '_default')} WHERE checked_at < :cutoff"),
            {"cutoff": cutoff}).scalar_one()
        if old and not dry_run:
            conn.execute(text(f"DELETE FROM {quote(PRUNABLE + '_default')} WHERE checked_at < :cutoff"),
                         {"cutoff": cutoff})
        result.default_rows_deleted = old
        for parent in db.PARTITIONED_TABLES:
            result.default_rows[parent] = conn.execute(
                text(f"SELECT count(*) FROM {quote(parent + '_default')}")).scalar_one()
    return result

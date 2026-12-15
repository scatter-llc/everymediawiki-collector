"""Load source listings into ``source_listing``, and capture raw source pages.

A sync reads a source page by page. After each page, its listings and the
cursor for the next page are committed together, so a sync that fails or is
interrupted resumes where it stopped. Only one sync per source runs at a time
(a Postgres advisory lock), so a run still marked ``running`` when the lock is
free belonged to a process that died, and is resumed too.

Captures: ``emw sources capture`` saves raw pages to a directory, and
``emw sources sync --from-dir`` loads them through the same parsers. That is
how fixtures are recorded, and how sources unreachable from one machine can be
fetched on another.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import chunked
from .domains import InvalidDomain, locate
from .http import PoliteClient
from .schema import source_listing, source_sync
from .sources import Listing, Page, Source

log = logging.getLogger(__name__)

UPDATED_COLUMNS = (
    "domain", "domain_key", "path", "api_url", "site_url", "extra_urls", "site_name", "source_status", "raw",
)


@dataclass
class SyncResult:
    source: str
    run_id: int
    status: str
    pages: int
    listings: int
    unlocated: int
    resumed: bool
    error: str | None = None


def listing_row(listing: Listing) -> dict[str, Any]:
    """The ``source_listing`` values for one listing, with its location resolved."""
    domain = domain_key = path = None
    url = listing.location_url
    if url:
        try:
            loc = locate(url)
            domain, domain_key, path = loc.domain.literal, loc.domain.key, loc.path
        except InvalidDomain as exc:
            log.debug("%s %s: %s", listing.source, listing.source_id, exc)
    return {
        "source": listing.source,
        "source_id": listing.source_id,
        "domain": domain,
        "domain_key": domain_key,
        "path": path,
        "api_url": listing.api_url,
        "site_url": listing.site_url,
        "extra_urls": list(listing.extra_urls),
        "site_name": listing.site_name,
        "source_status": list(listing.status),
        "raw": listing.raw,
    }


def upsert_listings(conn: Connection, listings: Iterable[Listing]) -> tuple[int, int]:
    """Insert or refresh listings. Returns (listings written, listings without a domain)."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for listing in listings:
        row = listing_row(listing)
        rows[(row["source"], row["source_id"])] = row  # last one wins within a page
    if not rows:
        return 0, 0
    values = list(rows.values())
    for batch in chunked(values, columns=len(values[0])):
        stmt = pg_insert(source_listing).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=["source", "source_id"],
            set_={**{c: stmt.excluded[c] for c in UPDATED_COLUMNS}, "last_seen": func.now()},
        )
        conn.execute(stmt)
    return len(rows), sum(1 for r in rows.values() if r["domain_key"] is None)


# --- captures ---------------------------------------------------------------


def capture(source: Source, client: PoliteClient, out_dir: Path, max_pages: int | None = 3) -> int:
    """Save up to ``max_pages`` raw pages of ``source`` as JSON files under ``out_dir/<source>/``."""
    target = out_dir / source.name
    target.mkdir(parents=True, exist_ok=True)
    count = 0
    cursor = None
    for page in source.fetch(client):
        count += 1
        record = {
            "source": source.name,
            "fetched_at": datetime.now(UTC).isoformat(),
            "cursor": cursor,
            "next_cursor": page.next_cursor,
            "body": page.body,
        }
        path = target / f"page-{count:04d}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("Saved %s", path)
        cursor = page.next_cursor
        if max_pages is not None and count >= max_pages:
            break
    return count


def read_capture(directory: Path, source: Source) -> Iterator[Page]:
    """Yield the pages saved by :func:`capture`, in order."""
    files = sorted((directory / source.name).glob("page-*.json"))
    if not files:
        raise FileNotFoundError(f"No captured pages for {source.name} in {directory / source.name}")
    for path in files:
        record = json.loads(path.read_text(encoding="utf-8"))
        yield Page(body=record["body"], next_cursor=record.get("next_cursor"))


# --- sync -------------------------------------------------------------------


def _lock_key(source: str) -> str:
    return f"everymediawiki:sync:{source}"


def _start_run(conn: Connection, source: Source, origin: str, restart: bool) -> tuple[int, Any, bool]:
    """Return (run id, cursor to start from, resumed?)."""
    if origin == "live" and not restart:
        last = conn.execute(
            select(source_sync.c.id, source_sync.c.status, source_sync.c.cursor)
            .where(source_sync.c.source == source.name, source_sync.c.origin == "live")
            .order_by(source_sync.c.started_at.desc(), source_sync.c.id.desc())
            .limit(1)
        ).first()
        if last is not None and last.status in ("running", "failed"):
            conn.execute(
                update(source_sync)
                .where(source_sync.c.id == last.id)
                .values(status="running", error=None, updated_at=func.now())
            )
            return last.id, last.cursor, True
    run_id = conn.execute(
        source_sync.insert().values(source=source.name, origin=origin).returning(source_sync.c.id)
    ).scalar_one()
    return run_id, None, False


def sync_source(
    engine: Engine,
    source: Source,
    *,
    client: PoliteClient | None = None,
    from_dir: Path | None = None,
    max_pages: int | None = None,
    restart: bool = False,
    upsert: Callable[[Connection, Iterable[Any]], tuple[int, int]] = upsert_listings,
) -> SyncResult:
    """Read one source into ``source_listing``. Errors are recorded and returned, not raised.

    ``KeyboardInterrupt`` is recorded as a failure (so the run resumes next
    time) and then re-raised. ``upsert`` writes one page of parsed records and
    returns (records written, records without a domain); World News passes its own.
    """
    if (client is None) == (from_dir is None):
        raise ValueError("Pass exactly one of client or from_dir")
    origin = "live" if from_dir is None else str(from_dir)

    with engine.connect() as lock_conn:
        if not lock_conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": _lock_key(source.name)}).scalar_one():
            raise RuntimeError(f"Another sync of {source.name} is running")
        lock_conn.commit()  # session-level lock survives; don't sit idle in a transaction
        try:
            with engine.begin() as conn:
                run_id, cursor, resumed = _start_run(conn, source, origin, restart)
            if resumed:
                log.info("%s: resuming run %d from %s", source.name, run_id, cursor or "the start")

            pages_iter = read_capture(from_dir, source) if from_dir else source.fetch(client, cursor)
            result = SyncResult(source.name, run_id, "running", 0, 0, 0, resumed)
            if resumed:
                with engine.connect() as conn:
                    prior = conn.execute(select(source_sync).where(source_sync.c.id == run_id)).one()
                result.pages, result.listings, result.unlocated = prior.pages, prior.listings, prior.unlocated

            status, error = "done", None
            last_cursor: Any = cursor
            pages_this_run = 0
            try:
                for page in pages_iter:
                    with engine.begin() as conn:
                        written, unlocated = upsert(conn, source.parse(page.body))
                        result.pages += 1
                        result.listings += written
                        result.unlocated += unlocated
                        last_cursor = page.next_cursor
                        conn.execute(
                            update(source_sync).where(source_sync.c.id == run_id).values(
                                cursor=last_cursor, pages=result.pages, listings=result.listings,
                                unlocated=result.unlocated, updated_at=func.now(),
                            )
                        )
                    pages_this_run += 1
                    if result.pages % 50 == 0:
                        log.info("%s: %d pages, %d listings", source.name, result.pages, result.listings)
                    if max_pages is not None and pages_this_run >= max_pages:
                        break
                if last_cursor is not None:
                    status = "partial"
            except KeyboardInterrupt:
                _finish(engine, run_id, "failed", "interrupted")
                raise
            except Exception as exc:  # noqa: BLE001 - recorded on the run, reported by the CLI
                log.exception("%s: sync failed", source.name)
                status, error = "failed", f"{type(exc).__name__}: {exc}"

            _finish(engine, run_id, status, error)
            result.status, result.error = status, error
            return result
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": _lock_key(source.name)})
            lock_conn.commit()


def _finish(engine: Engine, run_id: int, status: str, error: str | None) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(source_sync).where(source_sync.c.id == run_id).values(
                status=status, error=error, updated_at=func.now(),
                finished_at=func.now() if status in ("done", "partial") else None,
            )
        )

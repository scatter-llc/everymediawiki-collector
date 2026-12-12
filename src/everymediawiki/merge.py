"""Merge source listings into wikis.

Identity
    A wiki is identified by its *locations*: (domain key, path prefix) pairs,
    stored in ``wiki_domain``. Each location belongs to at most one wiki.

Primary location
    Each listing's primary location comes from its API URL, or from its site URL
    when it has none (``source_listing.domain_key``/``path``). Listings are
    grouped by primary location; a group joins the wiki that owns that location,
    or a new wiki is created for it.

Secondary URLs
    A listing's site URL (when its location came from the API URL) and its
    ``extra_urls`` only ever add locations to the wiki the listing joined. They
    never merge two wikis: if a secondary location already belongs to another
    wiki, a ``merge_conflict`` is recorded and the location is not attached
    (once: a conflict resolved with ``emw conflicts`` is not raised again for the
    same wikis).
    Secondary URLs whose path prefix is neither empty nor the listing's own are
    skipped, because a site URL with root short URLs (``x.org/Main_Page``)
    would otherwise look like a separate wiki.

Exclusion
    Wikis from excluded sources or on excluded domains get status ``excluded``
    and are never checked. The merge sets and clears only its own exclusions
    (``status_reason`` starting with ``excluded``).

The merge is idempotent: running it again with the same listings changes
nothing except ``last_seen`` on domains.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import Settings
from .db import chunked
from .domains import InvalidDomain, Location, locate
from .schema import merge_conflict, source_listing, wiki, wiki_domain

log = logging.getLogger(__name__)

LOCK_KEY = "everymediawiki:merge"

# When sources disagree on a wiki's name, prefer the one most likely to be current.
SOURCE_PRIORITY = ("wikimedia", "miraheze", "wikibase-cloud", "wikibase-world", "wikiapiary")

Key = tuple[str, str]

# Sources whose name for a wiki always wins, over other sources and the wiki's own sitename.
NAMING_SOURCES = ("wikimedia",)


@dataclass
class MergeResult:
    listings: int = 0
    unlocated: int = 0
    wikis_created: int = 0
    listings_linked: int = 0
    listings_relinked: int = 0
    domains_added: int = 0
    secondary_skipped: int = 0
    conflicts_new: int = 0
    excluded: int = 0
    unexcluded: int = 0
    renamed: int = 0
    conflicts: list[dict[str, Any]] = field(default_factory=list)


def _priority(source: str) -> int:
    try:
        return SOURCE_PRIORITY.index(source)
    except ValueError:
        return len(SOURCE_PRIORITY)


def exclusion_reasons(settings: Settings, sources: Iterable[str], domain_key: str) -> list[str]:
    """Every configured exclusion that applies, most specific (domain) first."""
    reasons = []
    for suffix in settings.exclude_domains:
        suffix = suffix.lower().strip(".")
        if domain_key == suffix or domain_key.endswith("." + suffix):
            reasons.append(f"excluded domain: {suffix}")
    reasons.extend(f"excluded source: {s}" for s in sorted(set(sources)) if s in settings.exclude_sources)
    return reasons


def exclusion_reason(settings: Settings, sources: Iterable[str], domain_key: str) -> str | None:
    reasons = exclusion_reasons(settings, sources, domain_key)
    return reasons[0] if reasons else None


def _secondary_locations(row: Any) -> list[tuple[str, Location]]:
    urls = list(row.extra_urls or [])
    if row.api_url and row.site_url:
        urls.insert(0, row.site_url)
    out = []
    for url in urls:
        try:
            out.append((url, locate(url)))
        except InvalidDomain:
            continue
    return out


def lock_locations(conn: Connection, wait: bool = True) -> bool:
    """Take the transaction lock that guards which wiki holds which location.

    The merge and the checker (when a wiki reports a new location of its own)
    both take it, so no location is ever handed to two wikis.
    """
    if wait:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": LOCK_KEY})
        return True
    return conn.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": LOCK_KEY}).scalar_one()


def merge(engine: Engine, settings: Settings, *, wait: bool = True) -> MergeResult:
    """Merge all located listings into wikis. One merge runs at a time; a second one waits
    (or, with ``wait=False``, raises ``RuntimeError``)."""
    with engine.begin() as conn:
        if not lock_locations(conn, wait):
            raise RuntimeError("Another merge is running")
        return _merge(conn, settings)


def attach_location(conn: Connection, wiki_id: int, loc: Location, learned_from: str) -> str:
    """Add a location to a wiki, unless another wiki holds it.

    Returns ``"present"``, ``"added"`` or ``"conflict"`` (recorded in ``merge_conflict``).
    Call inside a transaction; takes the location lock only when the location is new to the wiki.
    """
    key = loc.key
    own = conn.execute(
        select(wiki_domain.c.domain).where(
            wiki_domain.c.wiki_id == wiki_id, wiki_domain.c.domain_key == key[0], wiki_domain.c.path == key[1]
        )
    ).scalars().all()
    if not own:
        lock_locations(conn)
        holders = set(conn.execute(
            select(wiki_domain.c.wiki_id).where(wiki_domain.c.domain_key == key[0], wiki_domain.c.path == key[1])
        ).scalars())
        if holders - {wiki_id}:
            ids = sorted(holders | {wiki_id})
            # Open or resolved: a resolved conflict was decided and stays decided.
            already = conn.execute(
                select(merge_conflict.c.id).where(
                    merge_conflict.c.domain_key == key[0], merge_conflict.c.path == key[1],
                    merge_conflict.c.wiki_ids == ids,
                )
            ).first()
            if already is None:
                conn.execute(insert(merge_conflict).values(
                    domain_key=key[0], path=key[1], wiki_ids=ids, sources=[learned_from],
                    detail={"wiki_id": wiki_id, "domain": loc.domain.literal, "learned_from": learned_from},
                ))
            return "conflict"
    stmt = pg_insert(wiki_domain).values(
        wiki_id=wiki_id, domain=loc.domain.literal, domain_key=key[0], path=key[1], learned_from=learned_from,
    )
    conn.execute(stmt.on_conflict_do_update(
        index_elements=["wiki_id", "domain", "path"], set_={"last_seen": func.now()},
    ))
    return "present" if loc.domain.literal in own else "added"


def _merge(conn: Connection, settings: Settings) -> MergeResult:
    result = MergeResult()

    owners: dict[Key, set[int]] = defaultdict(set)
    for wid, key, path in conn.execute(select(wiki_domain.c.wiki_id, wiki_domain.c.domain_key, wiki_domain.c.path)):
        owners[(key, path)].add(wid)

    rows = conn.execute(
        select(
            source_listing.c.id, source_listing.c.source, source_listing.c.source_id,
            source_listing.c.domain, source_listing.c.domain_key, source_listing.c.path,
            source_listing.c.api_url, source_listing.c.site_url, source_listing.c.extra_urls,
            source_listing.c.site_name, source_listing.c.wiki_id,
        )
    ).all()
    result.listings = len(rows)
    located = [r for r in rows if r.domain_key is not None]
    result.unlocated = result.listings - len(located)
    # Deterministic order: the same listings always merge the same way.
    located.sort(key=lambda r: (_priority(r.source), r.source, r.source_id))

    groups: dict[Key, list[Any]] = defaultdict(list)
    for r in located:
        groups[(r.domain_key, r.path)].append(r)

    # 1. Primary locations: find or create the wiki of each group.
    new_keys = [k for k in groups if not owners.get(k)]
    if new_keys:
        now = datetime.now(UTC)
        params = []
        for key in new_keys:
            listings = groups[key]
            reason = exclusion_reason(settings, (r.source for r in listings), key[0])
            name = next((r.site_name for r in listings if r.site_name), None)
            params.append({
                "site_name": name,
                "status": "excluded" if reason else "candidate",
                "status_reason": reason,
                "next_check_at": None if reason else now,
            })
        ids = conn.execute(
            insert(wiki).returning(wiki.c.id, sort_by_parameter_order=True), params
        ).scalars().all()
        for key, wid in zip(new_keys, ids, strict=True):
            owners[key] = {wid}
        result.wikis_created = len(ids)
        result.excluded += sum(1 for p in params if p["status"] == "excluded")

    domain_rows: dict[tuple[int, str, str], dict[str, Any]] = {}
    links: dict[int, int | None] = {}
    conflicts: dict[tuple[Key, frozenset[int]], dict[str, Any]] = {}

    def note_conflict(key: Key, wiki_ids: set[int], row: Any, url: str | None) -> None:
        entry = conflicts.setdefault((key, frozenset(wiki_ids)), {"sources": set(), "listings": []})
        entry["sources"].add(row.source)
        entry["listings"].append({"source": row.source, "source_id": row.source_id, "url": url})

    def add_domain(wid: int, literal: str, key: Key, source: str) -> None:
        domain_rows.setdefault((wid, literal, key[1]), {
            "wiki_id": wid, "domain": literal, "domain_key": key[0], "path": key[1], "learned_from": source,
        })

    for key, listings in groups.items():
        holders = owners[key]
        if len(holders) > 1:  # only possible through manual edits; never guess
            for r in listings:
                note_conflict(key, holders, r, None)
                if r.wiki_id not in holders:
                    links[r.id] = None
            continue
        (wid,) = holders
        for r in listings:
            add_domain(wid, r.domain, key, r.source)
            if r.wiki_id != wid:
                links[r.id] = wid

    # 2. Secondary locations: attach to the listing's wiki unless another wiki holds them.
    for r in located:
        holders = owners[(r.domain_key, r.path)]
        if len(holders) != 1:
            continue
        (wid,) = holders
        for url, loc in _secondary_locations(r):
            if loc.path not in ("", r.path):
                result.secondary_skipped += 1
                continue
            current = owners.get(loc.key)
            if not current:
                owners[loc.key] = {wid}
            elif current != {wid}:
                note_conflict(loc.key, current | {wid}, r, url)
                continue
            add_domain(wid, loc.domain.literal, loc.key, r.source)

    # 3. Write domains, links and conflicts.
    if domain_rows:
        existing = {
            (w, d, p)
            for w, d, p in conn.execute(select(wiki_domain.c.wiki_id, wiki_domain.c.domain, wiki_domain.c.path))
        }
        result.domains_added = sum(1 for k in domain_rows if k not in existing)
        values = list(domain_rows.values())
        for batch in chunked(values, columns=len(values[0])):
            stmt = pg_insert(wiki_domain).values(batch)
            conn.execute(stmt.on_conflict_do_update(
                index_elements=["wiki_id", "domain", "path"], set_={"last_seen": func.now()},
            ))

    if links:
        previous = {r.id: r.wiki_id for r in rows}
        result.listings_linked = sum(1 for lid, w in links.items() if w is not None and previous[lid] is None)
        result.listings_relinked = sum(1 for lid, w in links.items() if previous[lid] is not None)
        for lid, w in links.items():
            if previous[lid] is not None:
                log.info("Listing %d moves from wiki %s to %s", lid, previous[lid], w)
        conn.execute(
            text("UPDATE source_listing s SET wiki_id = v.wiki_id "
                 "FROM unnest(CAST(:ids AS bigint[]), CAST(:wids AS bigint[])) AS v(id, wiki_id) "
                 "WHERE s.id = v.id"),
            {"ids": list(links), "wids": list(links.values())},
        )

    known: dict[tuple[str, str, frozenset[int]], bool] = {}  # -> resolved
    for c in conn.execute(select(merge_conflict)):
        k = (c.domain_key, c.path, frozenset(c.wiki_ids))
        known[k] = known.get(k, False) or c.resolved_at is not None
    for (key, ids), entry in conflicts.items():
        resolved = known.get((key[0], key[1], ids))
        if resolved:  # decided already (see emw conflicts): not raised again
            continue
        record = {"domain_key": key[0], "path": key[1], "wiki_ids": sorted(ids),
                  "sources": sorted(entry["sources"]), "detail": {"listings": entry["listings"]}}
        result.conflicts.append(record)
        if resolved is not None:  # open already
            continue
        conn.execute(insert(merge_conflict).values(**record))
        result.conflicts_new += 1

    # 4. Exclusions for existing wikis (new ones were set at creation).
    _update_exclusions(conn, settings, result)

    # 5. Names from sources that name wikis better than the wikis do (Wikimedia).
    result.renamed = conn.execute(text("""
        UPDATE wiki w SET site_name = l.site_name
        FROM source_listing l
        WHERE l.wiki_id = w.id AND l.source = ANY(CAST(:sources AS text[]))
          AND l.site_name IS NOT NULL AND w.site_name IS DISTINCT FROM l.site_name
    """), {"sources": list(NAMING_SOURCES)}).rowcount
    return result


def _update_exclusions(conn: Connection, settings: Settings, result: MergeResult) -> None:
    sources_by_wiki: dict[int, set[str]] = defaultdict(set)
    for wid, source in conn.execute(
        select(source_listing.c.wiki_id, source_listing.c.source).where(source_listing.c.wiki_id.is_not(None))
    ):
        sources_by_wiki[wid].add(source)
    # The exclusion check uses the wiki's first location (lowest id) as its main domain.
    main_key = dict(conn.execute(text(
        "SELECT DISTINCT ON (wiki_id) wiki_id, domain_key FROM wiki_domain ORDER BY wiki_id, id"
    )).all())

    to_exclude: list[dict[str, Any]] = []
    to_reword: list[dict[str, Any]] = []
    to_include: list[int] = []
    for w in conn.execute(select(wiki.c.id, wiki.c.status, wiki.c.status_reason)):
        if w.id not in main_key:
            continue
        reasons = exclusion_reasons(settings, sources_by_wiki.get(w.id, ()), main_key[w.id])
        merge_owned = (w.status_reason or "").startswith("excluded")
        if reasons and w.status != "excluded":
            to_exclude.append({"wid": w.id, "reason": reasons[0]})
        elif reasons and merge_owned and w.status_reason not in reasons:
            to_reword.append({"wid": w.id, "reason": reasons[0]})  # still excluded, for another reason
        elif not reasons and w.status == "excluded" and merge_owned:
            to_include.append(w.id)

    if to_exclude or to_reword:
        conn.execute(
            text("UPDATE wiki SET status = 'excluded', status_reason = :reason, next_check_at = NULL WHERE id = :wid"),
            to_exclude + to_reword,
        )
        result.excluded += len(to_exclude)
    if to_include:
        conn.execute(
            update(wiki).where(wiki.c.id.in_(to_include)).values(
                status="candidate", status_reason=None, next_check_at=func.now()
            )
        )
        result.unexcluded = len(to_include)

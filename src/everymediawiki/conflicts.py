"""Resolve merge conflicts: locations that more than one wiki claims.

A conflict is recorded when a wiki is tied to a location another wiki holds
(see :mod:`.merge` and the checker's siteinfo step). Three kinds are resolved:

Same wiki twice
    Every wiki in the conflict answers at the same API URL: one redirects to
    the other, as a renamed Fandom wiki or a Miraheze wiki moved to its own
    domain does. They are merged into the wiki that holds the location
    (:func:`merge_wikis`). The checker does this on its own when a check finds
    it; ``emw conflicts apply`` does it for conflicts already recorded.

A farm's hub
    The location is one of ``farm_hubs`` (``community.fandom.com``), where a
    farm sends its closed wikis. Wikis answering from it are defunct; the
    checker marks them ``redirected``. ``apply`` also takes a hub's location off
    any wiki that picked it up from its own redirect.

Different wikis
    Anything else, for a person to look at. ``emw conflicts keep-separate ID``
    closes one; a closed conflict is never raised again for the same wikis.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, Engine, delete, func, select, text, update

from .config import Settings
from .domains import InvalidDomain, locate
from .merge import lock_locations
from .schema import (
    check_log, lb_item, merge_conflict, source_listing, statistics, wiki, wiki_component, wiki_domain, wiki_fact,
)

log = logging.getLogger(__name__)


def merge_wikis(conn: Connection, keep: int, drop: int, reason: str) -> None:
    """Fold wiki ``drop`` into ``keep``: its locations, listings and Librarybase items move over, the
    rest of it (checks, facts, components, statistics) is deleted with it.

    Open conflicts naming ``drop`` name ``keep`` instead; those left with one wiki
    are resolved. Call inside a transaction.
    """
    if keep == drop:
        raise ValueError("a wiki cannot be merged into itself")
    lock_locations(conn)
    conn.execute(text("""
        UPDATE wiki_domain d SET wiki_id = :keep
        WHERE d.wiki_id = :drop AND NOT EXISTS (
            SELECT 1 FROM wiki_domain k WHERE k.wiki_id = :keep AND k.domain = d.domain AND k.path = d.path)
    """), {"keep": keep, "drop": drop})
    conn.execute(delete(wiki_domain).where(wiki_domain.c.wiki_id == drop))
    conn.execute(update(source_listing).where(source_listing.c.wiki_id == drop).values(wiki_id=keep))
    for table in (check_log, statistics, wiki_fact, wiki_component):
        conn.execute(delete(table).where(table.c.wiki_id == drop))
    # Librarybase items of either wiki now describe ``keep``; export it afresh.
    conn.execute(update(lb_item).where(lb_item.c.wiki_id.in_([keep, drop]))
                 .values(wiki_id=keep, exported_hash=None))
    conn.execute(text("""
        UPDATE merge_conflict SET wiki_ids = ARRAY(
            SELECT DISTINCT unnest(array_replace(wiki_ids, CAST(:drop AS bigint), CAST(:keep AS bigint))) ORDER BY 1)
        WHERE resolved_at IS NULL AND CAST(:drop AS bigint) = ANY(wiki_ids)
    """), {"keep": keep, "drop": drop})
    conn.execute(
        update(merge_conflict)
        .where(merge_conflict.c.resolved_at.is_(None), func.cardinality(merge_conflict.c.wiki_ids) < 2)
        .values(resolved_at=func.now(), resolution=reason)
    )
    conn.execute(delete(wiki).where(wiki.c.id == drop))
    log.info("Merged wiki %d into %d: %s", drop, keep, reason)


def holder(conn: Connection, key: tuple[str, str], exclude: int | None = None) -> int | None:
    """The wiki holding location ``key``, other than ``exclude``."""
    q = select(wiki_domain.c.wiki_id).where(wiki_domain.c.domain_key == key[0], wiki_domain.c.path == key[1])
    if exclude is not None:
        q = q.where(wiki_domain.c.wiki_id != exclude)
    return conn.execute(q.limit(1)).scalar()


def same_wiki_as(conn: Connection, wiki_id: int, api_url: str | None, urls: list[str | None]) -> int | None:
    """Another wiki that answers at ``api_url`` too and holds one of ``urls``' locations:
    ``wiki_id`` is a second door to it."""
    if not api_url:
        return None
    for url in urls:
        if not url:
            continue
        try:
            key = locate(url).key
        except InvalidDomain:
            continue
        other = holder(conn, key, exclude=wiki_id)
        if other is not None and conn.execute(
            select(wiki.c.id).where(wiki.c.id == other, wiki.c.api_url == api_url)
        ).first():
            return other
    return None


def hub_of(api_url: str | None, hubs: tuple[str, ...]) -> str | None:
    """The hub domain ``api_url`` is on, if any."""
    if not api_url or not hubs:
        return None
    try:
        domain = locate(api_url).key[0]
    except InvalidDomain:
        return None
    return domain if domain in hubs else None


@dataclass
class ApplyResult:
    merged: list[tuple[int, int]] = field(default_factory=list)  # (dropped, kept)
    hub_defunct: list[int] = field(default_factory=list)
    hub_detached: list[tuple[int, str]] = field(default_factory=list)
    resolved: int = 0
    still_open: int = 0


def apply(engine: Engine, settings: Settings) -> ApplyResult:
    """Resolve the open conflicts that the rules settle; leave the rest open."""
    result = ApplyResult()
    hubs = tuple(settings.farm_hubs)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        lock_locations(conn)
        # A wiki that redirects to a hub learned the hub's location from its own answer.
        if hubs:
            rows = conn.execute(
                select(wiki_domain.c.id, wiki_domain.c.wiki_id, wiki_domain.c.domain_key)
                .where(wiki_domain.c.domain_key.in_(hubs), wiki_domain.c.learned_from == "siteinfo")
            ).all()
            for r in rows:
                conn.execute(delete(wiki_domain).where(wiki_domain.c.id == r.id))
                result.hub_detached.append((r.wiki_id, r.domain_key))
            # Wikis answering from a hub that isn't one of their own locations are closed.
            for w in conn.execute(select(wiki.c.id, wiki.c.api_url, wiki.c.status)).all():
                hub = hub_of(w.api_url, hubs)
                if hub is None:
                    continue
                own = set(conn.execute(
                    select(wiki_domain.c.domain_key).where(wiki_domain.c.wiki_id == w.id)).scalars())
                if hub in own:
                    continue
                conn.execute(update(wiki).where(wiki.c.id == w.id).values(
                    status="defunct", status_reason=f"redirects to {w.api_url}", api_url=None,
                    consecutive_failures=0, next_check_at=now + _days(settings.defunct_recheck_days),
                ))
                result.hub_defunct.append(w.id)
            n = conn.execute(
                update(merge_conflict)
                .where(merge_conflict.c.resolved_at.is_(None), merge_conflict.c.domain_key.in_(hubs))
                .values(resolved_at=func.now(), resolution="farm hub: the wikis redirecting to it are defunct")
            ).rowcount
            result.resolved += n

        # Same wiki twice: every wiki in the conflict answers at one API URL.
        for c in conn.execute(
            select(merge_conflict).where(merge_conflict.c.resolved_at.is_(None)).order_by(merge_conflict.c.id)
        ).all():
            current = conn.execute(select(merge_conflict.c.wiki_ids, merge_conflict.c.resolved_at)
                                   .where(merge_conflict.c.id == c.id)).first()
            if current.resolved_at is not None:  # settled by an earlier merge
                result.resolved += 1
                continue
            ids = list(current.wiki_ids)
            apis = conn.execute(select(wiki.c.id, wiki.c.api_url).where(wiki.c.id.in_(ids))).all()
            urls = {a.api_url for a in apis}
            if len(apis) != len(ids) or len(urls) != 1 or None in urls:
                continue
            keep = holder(conn, (c.domain_key, c.path))
            if keep is None or keep not in ids:
                continue
            reason = f"same wiki: all answer at {urls.pop()}"
            for drop in ids:
                if drop != keep:
                    merge_wikis(conn, keep, drop, reason)
                    result.merged.append((drop, keep))
            result.resolved += 1  # merge_wikis resolved it: one wiki left
        result.still_open = conn.execute(
            select(func.count()).select_from(merge_conflict).where(merge_conflict.c.resolved_at.is_(None))
        ).scalar_one()
    return result


def keep_separate(engine: Engine, conflict_ids: list[int]) -> int:
    """Close conflicts as different wikis. Returns how many were open."""
    with engine.begin() as conn:
        return conn.execute(
            update(merge_conflict)
            .where(merge_conflict.c.id.in_(conflict_ids), merge_conflict.c.resolved_at.is_(None))
            .values(resolved_at=func.now(), resolution="kept separate")
        ).rowcount


def open_conflicts(engine: Engine) -> list[dict[str, Any]]:
    """Open conflicts with each wiki's status, API URL and domains."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT c.id, c.domain_key || c.path AS location, c.sources,
                   json_agg(json_build_object(
                       'id', w.id, 'status', w.status, 'api_url', w.api_url,
                       'domains', (SELECT array_agg(d.domain_key || d.path ORDER BY d.id)
                                   FROM wiki_domain d WHERE d.wiki_id = w.id))
                       ORDER BY w.id) AS wikis
            FROM merge_conflict c JOIN wiki w ON w.id = ANY(c.wiki_ids)
            WHERE c.resolved_at IS NULL
            GROUP BY c.id ORDER BY c.domain_key, c.path, c.id
        """)).mappings().all()
    return [dict(r) for r in rows]


def _days(n: float) -> timedelta:
    return timedelta(days=n)

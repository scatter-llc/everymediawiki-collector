"""Check wikis through their own API and record what changed.

A run claims due wikis (a lease in ``wiki.lease_*``, so several workers can
run at once), checks them concurrently through :class:`WikiFetcher`, and
records each result in its own transaction:

* ``ok``: the wiki answered ``siteinfo``. Facts, components and statistics are
  written as changes only (see :func:`apply_facts`); the wiki becomes
  ``online`` and is next due after its check interval.
* ``private``: a MediaWiki that refuses anonymous reads (``readapidenied``).
  Status ``private``, reason the API's error code; not a failure.
* ``redirected``: the wiki answered, but from its farm's home wiki: a subdomain
  that now redirects to the parent domain, whose location another wiki holds
  (as ShoutWiki does for closed wikis), or to one of ``farm_hubs`` (Fandom's
  Community Central). Status ``defunct`` at once.
* ``merged``: the wiki answered at the API of another wiki that holds the
  location it reports: it is that wiki's second address (a renamed Fandom
  wiki, a Miraheze wiki moved to its own domain). It is merged into that wiki
  (:func:`.conflicts.merge_wikis`) and its own history deleted.
* ``failed``: counted. After ``defunct_after_failures`` in a row the wiki is
  ``defunct``; before that ``unreachable``, retried after ``retry_delays_days``.
  A 404 or 410 on a ``gone_on_404`` domain (Fandom's answer for a closed wiki)
  is ``defunct`` at once.
  Defunct wikis are still rechecked every ``defunct_recheck_days``.
* ``skipped``: the failure was ours (a local proxy refused), not the wiki's.
  Logged; nothing about the wiki changes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import Connection, Engine, func, insert, select, text, update

from . import db
from .config import Settings
from .conflicts import merge_wikis, same_wiki_as
from .discovery import base_url, edituri_api_url, guessed_api_urls, scheme_of
from .domains import InvalidDomain, locate
from .fetcher import FetchFailure, WikiFetcher
from .merge import SOURCE_PRIORITY, attach_location
from .schema import check_log, component, source_listing, statistics, wiki, wiki_component, wiki_domain, wiki_fact
from .siteinfo import PRIVATE_ERRORS, SIPROP, SMW_INFO, NotMediaWiki, SiteInfo, api_error, parse_siteinfo, parse_smwinfo

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 8
"""Most requests spent on one wiki in one check, discovery included."""

NAMED_BY_SOURCE = frozenset({"wikimedia"})
"""Sources whose names for a wiki are kept instead of the wiki's own sitename."""

REDISCOVER_ON = frozenset({"http", "not_mediawiki", "invalid_json", "api_error"})
"""Failures of a known API URL after which the API is looked for again (the wiki may have moved it)."""


@dataclass
class WikiTask:
    id: int
    status: str
    api_url: str | None
    consecutive_failures: int
    api_hints: list[str] = field(default_factory=list)
    page_urls: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)


@dataclass
class CheckResult:
    wiki_id: int
    outcome: str  # ok | private | failed | skipped; recording may turn ok into redirected or merged
    checked_at: datetime
    duration_ms: int
    api_url: str | None = None
    http_status: int | None = None
    error_class: str | None = None
    detail: str | None = None
    info: SiteInfo | None = None
    smw: dict[str, Any] | None = None


@dataclass
class RunSummary:
    outcomes: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    newly_online: int = 0
    newly_defunct: list[int] = field(default_factory=list)
    lost_lease: int = 0

    @property
    def checked(self) -> int:
        return sum(self.outcomes.values())


# --- claiming ---------------------------------------------------------------

CLAIM_RETRY_SECONDS = 60.0
"""After a short claim, how long a run waits before claiming again (sooner if it runs dry)."""


def claim(
    engine: Engine,
    owner: str,
    limit: int,
    *,
    lease: timedelta,
    run_started: datetime,
    ignore_schedule: bool = False,
    wiki_ids: list[int] | None = None,
    per_farm: int | None = None,
) -> list[WikiTask]:
    """Lease up to ``limit`` wikis that are due and not leased, and load what checking them needs.

    Wikis are taken round-robin by farm: first the most overdue wiki of every
    farm, then the next of every farm, and so on. A farm is a wiki's registered
    domain (the last two labels of its first domain: ``miraheze.org``,
    ``wiki.gg``); a wiki with no domain is a farm of its own. Each host and IP is
    paced at ``host_interval``, so a batch drawn from one big farm would be
    checked about one wiki at a time while every other farm waited for the next
    batch; mixed, the farms are checked side by side.

    ``per_farm`` caps how many wikis of one farm ``owner`` holds at once,
    counting those it already holds. A farm is checked one request at a time, so
    more than it can get through before the lease runs out would only be
    claimed again by the next batch and checked twice.
    """
    conditions = ["(w.lease_expires_at IS NULL OR w.lease_expires_at < now())",
                  "(w.last_checked_at IS NULL OR w.last_checked_at < :run_started)"]
    params: dict[str, Any] = {"owner": owner, "lease": lease, "limit": limit, "run_started": run_started}
    if wiki_ids:
        conditions.append("w.id = ANY(CAST(:ids AS bigint[]))")
        params["ids"] = wiki_ids
    else:
        conditions.append("w.status <> 'excluded'")
        if not ignore_schedule:
            conditions.append("w.next_check_at <= now()")
    farm_of = """
            LEFT JOIN LATERAL (
                SELECT array_to_string((string_to_array(d.domain_key, '.'))[
                           greatest(cardinality(string_to_array(d.domain_key, '.')) - 1, 1):], '.') AS farm
                FROM wiki_domain d WHERE d.wiki_id = w.id ORDER BY d.id LIMIT 1
            ) f ON true"""
    cap = ""
    if per_farm is not None:
        cap = "WHERE due.turn + COALESCE(held.n, 0) <= :per_farm"
        params["per_farm"] = per_farm
    sql = f"""
        WITH due AS (
            SELECT w.id, COALESCE(f.farm, 'wiki:' || w.id) AS farm, row_number() OVER (
                       PARTITION BY COALESCE(f.farm, 'wiki:' || w.id)
                       ORDER BY w.next_check_at NULLS FIRST, w.id) AS turn
            FROM wiki w {farm_of}
            WHERE {' AND '.join(conditions)}
        ), held AS (
            SELECT COALESCE(f.farm, 'wiki:' || w.id) AS farm, count(*) AS n
            FROM wiki w {farm_of}
            WHERE w.lease_owner = :owner AND w.lease_expires_at >= now()
            GROUP BY 1
        ), picked AS (
            SELECT w.id FROM wiki w JOIN due ON due.id = w.id
            LEFT JOIN held ON held.farm = due.farm
            {cap}
            ORDER BY due.turn, w.next_check_at NULLS FIRST, w.id
            LIMIT :limit
            FOR UPDATE OF w SKIP LOCKED
        )
        UPDATE wiki w SET lease_owner = :owner, lease_expires_at = now() + :lease
        FROM picked WHERE w.id = picked.id
        RETURNING w.id, w.status, w.api_url, w.consecutive_failures
    """
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).all()
        tasks = {r.id: WikiTask(r.id, r.status, r.api_url, r.consecutive_failures) for r in rows}
        if not tasks:
            return []
        ids = list(tasks)
        listings = conn.execute(
            select(source_listing.c.wiki_id, source_listing.c.source,
                   source_listing.c.api_url, source_listing.c.site_url)
            .where(source_listing.c.wiki_id.in_(ids))
        ).all()
        domains = conn.execute(
            select(wiki_domain.c.wiki_id, wiki_domain.c.domain, wiki_domain.c.path)
            .where(wiki_domain.c.wiki_id.in_(ids)).order_by(wiki_domain.c.id)
        ).all()

    rank = {s: i for i, s in enumerate(SOURCE_PRIORITY)}
    for l in sorted(listings, key=lambda l: rank.get(l.source, len(rank))):
        t = tasks[l.wiki_id]
        t.sources.add(l.source)
        if l.api_url and l.api_url not in t.api_hints:
            t.api_hints.append(l.api_url)
        if l.site_url and l.site_url not in t.page_urls:
            t.page_urls.append(l.site_url)
    for d in domains:
        t = tasks[d.wiki_id]
        scheme = scheme_of(t.api_hints[0] if t.api_hints else (t.page_urls[0] if t.page_urls else None))
        b = base_url(d.domain, d.path, scheme)
        if b not in t.bases:
            t.bases.append(b)
    return list(tasks.values())


# --- checking ---------------------------------------------------------------


def _strip_query(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


async def check_wiki(fetcher: WikiFetcher, task: WikiTask) -> CheckResult:
    started = time.monotonic()
    checked_at = datetime.now(UTC)
    tried: list[str] = []
    last: FetchFailure | None = None
    # The most telling failure: that of the first API URL tried (the known or
    # source-given one), not of the last discovery guess.
    first_api: tuple[str, FetchFailure] | None = None

    def done(outcome: str, **kw: Any) -> CheckResult:
        return CheckResult(task.id, outcome, checked_at, int((time.monotonic() - started) * 1000), **kw)

    async def try_api(url: str) -> CheckResult | None:
        nonlocal last
        if url in tried or len(tried) >= MAX_ATTEMPTS:
            return None
        tried.append(url)
        try:
            resp = await fetcher.get(url, {"action": "query", "meta": "siteinfo", "siprop": SIPROP,
                                           "format": "json", "formatversion": "2"})
            body = resp.json()
            code = api_error(body)
            if code in PRIVATE_ERRORS:
                return done("private", api_url=_strip_query(resp.url), http_status=resp.status, detail=code)
            if code:
                raise FetchFailure("api_error", code, resp.status)
            try:
                info = parse_siteinfo(body)
            except NotMediaWiki as exc:
                raise FetchFailure("not_mediawiki", str(exc), resp.status) from exc
            api_url = _strip_query(resp.url)
            smw = None
            if info.has_smw:
                try:
                    smw_resp = await fetcher.get(api_url, {"action": "smwinfo", "info": SMW_INFO,
                                                           "format": "json", "formatversion": "2"})
                    smw = parse_smwinfo(smw_resp.json())
                except FetchFailure as exc:
                    log.debug("smwinfo failed for %s: %s", api_url, exc)
            return done("ok", api_url=api_url, http_status=resp.status, info=info, smw=smw)
        except FetchFailure as exc:
            nonlocal first_api
            last = exc
            if first_api is None:
                first_api = (url, exc)
            return None

    async def page_api(page: str) -> str | None:
        nonlocal last
        if page.rstrip("/") in (t.rstrip("/") for t in tried) or len(tried) >= MAX_ATTEMPTS:
            return None
        tried.append(page)
        try:
            resp = await fetcher.get(page)
        except FetchFailure as exc:
            last = exc
            return None
        return edituri_api_url(resp.text(), resp.url)

    candidates = ([task.api_url] if task.api_url else []) + task.api_hints
    for url in candidates:
        result = await try_api(url)
        if result:
            return result
        if last and last.kind == "proxy":
            break
    moved = last is not None and last.kind in REDISCOVER_ON
    if (task.api_url is None or moved) and not (last and last.kind == "proxy"):
        # Never reached, or the host answers but not at the known API URL: discover.
        # Home pages first (their EditURI link), then common install paths.
        for page in (task.page_urls + [b + "/" for b in task.bases])[:3]:
            api = await page_api(page)
            if api and (result := await try_api(api)):
                return result
            if last and last.kind in ("proxy", "dns"):
                break
        if not (last and last.kind in ("proxy", "dns")):
            for b in task.bases[:2]:
                for api in guessed_api_urls(b):
                    if result := await try_api(api):
                        return result

    if last and last.kind == "proxy":
        return done("skipped", error_class="proxy", detail=last.detail[:500], api_url=tried[-1] if tried else None)
    if last is None:
        return done("failed", error_class="no_candidates", detail="no API URL or address to try")
    url, failure = first_api if first_api else (tried[-1] if tried else None, last)
    return done("failed", api_url=url, http_status=failure.status,
                error_class=failure.kind, detail=failure.detail[:500] or None)


# --- recording --------------------------------------------------------------


def apply_facts(conn: Connection, wiki_id: int, facts: dict[str, Any], now: datetime) -> int:
    """Record facts as intervals. Returns how many changed (opened or closed)."""
    current = {r.key: r for r in conn.execute(
        select(wiki_fact.c.id, wiki_fact.c.key, wiki_fact.c.value)
        .where(wiki_fact.c.wiki_id == wiki_id, wiki_fact.c.valid_to.is_(None))
    )}
    confirm, close, opened = [], [], []
    for key, value in facts.items():
        row = current.pop(key, None)
        if row is not None and row.value == value:
            confirm.append(row.id)
            continue
        if row is not None:
            close.append(row.id)
        opened.append({"wiki_id": wiki_id, "key": key, "value": value, "valid_from": now, "last_confirmed": now})
    close.extend(r.id for r in current.values())
    return _write_intervals(conn, wiki_fact, confirm, close, opened, now)


def apply_components(conn: Connection, wiki_id: int, component_ids: Iterable[int], now: datetime) -> int:
    current = {r.component_id: r.id for r in conn.execute(
        select(wiki_component.c.id, wiki_component.c.component_id)
        .where(wiki_component.c.wiki_id == wiki_id, wiki_component.c.valid_to.is_(None))
    )}
    confirm, opened = [], []
    for cid in set(component_ids):
        if cid in current:
            confirm.append(current.pop(cid))
        else:
            opened.append({"wiki_id": wiki_id, "component_id": cid, "valid_from": now, "last_confirmed": now})
    return _write_intervals(conn, wiki_component, confirm, list(current.values()), opened, now)


def _write_intervals(conn, table, confirm, close, opened, now) -> int:
    if confirm:
        conn.execute(update(table).where(table.c.id.in_(confirm)).values(last_confirmed=now))
    if close:
        conn.execute(update(table).where(table.c.id.in_(close)).values(valid_to=now))
    if opened:
        conn.execute(insert(table), opened)
    return len(close) + len(opened)


COMPONENT_UPSERT = text("""
    WITH new AS (
        INSERT INTO component (kind, name, version, url) VALUES (:kind, :name, :version, :url)
        ON CONFLICT (kind, name, coalesce(version, ''), coalesce(url, '')) DO NOTHING
        RETURNING id
    )
    SELECT id FROM new
    UNION ALL
    SELECT id FROM component
    WHERE kind = :kind AND name = :name
      AND coalesce(version, '') = coalesce(:version, '') AND coalesce(url, '') = coalesce(:url, '')
    LIMIT 1
""")


class ComponentIds:
    """Component ids by (kind, name, version, url), cached for the run.

    New components are committed in their own short transaction, so a cached id
    never refers to a row from a transaction that later rolled back.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._ids: dict[tuple, int] = {}

    def get(self, key: tuple[str, str, str | None, str | None]) -> int:
        if key not in self._ids:
            kind, name, version, url = key
            params = {"kind": kind, "name": name, "version": version, "url": url}
            for _ in range(3):
                with self._engine.begin() as conn:
                    found = conn.execute(COMPONENT_UPSERT, params).scalar()
                if found is not None:
                    break
                # Another worker inserted it while we waited; its row is invisible to
                # this statement's snapshot, but the next statement will see it.
            else:
                raise RuntimeError(f"Could not create or find component {key}")
            self._ids[key] = found
        return self._ids[key]


def _days(n: float) -> timedelta:
    return timedelta(days=n)


def _jitter(delta: timedelta) -> timedelta:
    return delta * random.uniform(0.9, 1.1)


@dataclass
class Recorded:
    written: bool
    outcome: str = ""
    newly_online: bool = False
    newly_defunct: bool = False


def record_result(
    engine: Engine, task: WikiTask, result: CheckResult, settings: Settings, owner: str,
    components: ComponentIds,
) -> Recorded:
    """Write one result in its own transaction. Runs in a worker thread."""
    now = result.checked_at
    # Resolve component ids first: ComponentIds commits on its own connection, and
    # asking for one while holding ours lets enough threads exhaust the pool and wait
    # on each other forever. A component created here for a lost lease is harmless.
    component_ids = [components.get(c.key) for c in result.info.components] if result.outcome == "ok" else []
    with engine.begin() as conn:
        outcome, detail = result.outcome, result.detail
        if outcome == "ok" and (home := farm_home(conn, task.id, result.api_url, settings.farm_hubs)):
            outcome, detail = "redirected", f"redirects to {home}"
        elif outcome == "ok" and (twin := same_wiki_as(
                conn, task.id, result.api_url, [result.info.location_url, result.api_url])):
            # A second address of a wiki we already have: fold this one into it.
            if not conn.execute(update(wiki).where(wiki.c.id == task.id, wiki.c.lease_owner == owner)
                                .values(lease_owner=None)).rowcount:
                conn.rollback()
                log.warning("Lost the lease on wiki %d; result not recorded", task.id)
                return Recorded(False)
            merge_wikis(conn, twin, task.id, f"same wiki: both answer at {result.api_url}")
            return Recorded(True, "merged")
        conn.execute(insert(check_log).values(
            wiki_id=task.id, checked_at=now, outcome=outcome, http_status=result.http_status,
            error_class=result.error_class, duration_ms=result.duration_ms, api_url=result.api_url,
            detail=detail,
        ))
        values: dict[str, Any] = {"lease_owner": None, "lease_expires_at": None, "last_checked_at": now}

        if outcome == "redirected":
            # Not this wiki's API: forget it, so a recheck looks for the wiki itself again.
            values.update(status="defunct", status_reason=detail, api_url=None, consecutive_failures=0,
                          next_check_at=now + _jitter(_days(settings.defunct_recheck_days)))
        elif outcome == "ok":
            info = result.info
            assert info is not None
            stable = bool(task.sources & set(settings.stable_sources))
            interval = _days(settings.stable_interval_days if stable else settings.check_interval_days)
            values.update(
                status="online", status_reason=None, api_url=result.api_url, consecutive_failures=0,
                last_success_at=now, check_interval=interval, next_check_at=now + _jitter(interval),
            )
            # Wikimedia's names ("English Wikipedia") beat sitename ("Wikipedia"); see sources.wikimedia.
            if info.facts.get("sitename") and not (task.sources & NAMED_BY_SOURCE):
                values["site_name"] = info.facts["sitename"]
        elif outcome == "private":
            values.update(status="private", status_reason=detail, consecutive_failures=0,
                          api_url=result.api_url, next_check_at=now + _jitter(_days(settings.private_recheck_days)))
        elif outcome == "failed":
            failures = task.consecutive_failures + 1
            reason = f"{result.error_class}: {result.detail}" if result.detail else result.error_class
            values.update(consecutive_failures=failures, status_reason=(reason or "")[:500])
            if task.status == "defunct" or failures >= settings.defunct_after_failures or gone(result, settings):
                values.update(status="defunct", next_check_at=now + _jitter(_days(settings.defunct_recheck_days)))
            else:
                delays = settings.retry_delays_days or (1.0,)
                values.update(status="unreachable",
                              next_check_at=now + _jitter(_days(delays[min(failures, len(delays)) - 1])))

        # Only the lease holder writes; a worker that lost its lease leaves the wiki alone.
        updated = conn.execute(
            update(wiki).where(wiki.c.id == task.id, wiki.c.lease_owner == owner).values(**values)
        ).rowcount
        if not updated:
            conn.rollback()
            log.warning("Lost the lease on wiki %d; result not recorded", task.id)
            return Recorded(False)
        if outcome == "ok":
            _record_siteinfo(conn, task.id, result, component_ids, now)
    return Recorded(
        True,
        outcome,
        newly_online=outcome == "ok" and task.status != "online",
        newly_defunct=values.get("status") == "defunct" and task.status != "defunct",
    )


def gone(result: CheckResult, settings: Settings) -> bool:
    """A 404 or 410 from a host in ``gone_on_404``, where that means the wiki was closed."""
    if result.error_class != "http" or result.http_status not in (404, 410) or not result.api_url:
        return False
    try:
        host = locate(result.api_url).key[0]
    except InvalidDomain:
        return False
    return any(host == d or host.endswith("." + d) for d in settings.gone_on_404)


def farm_home(conn: Connection, wiki_id: int, api_url: str | None, hubs: tuple[str, ...] = ()) -> str | None:
    """``api_url`` if it is not the wiki's own but its farm's home: one of ``hubs``
    (``community.fandom.com``, where Fandom sends closed wikis), or a parent domain
    of the wiki's own domains (``x.shoutwiki.com`` answering from
    ``www.shoutwiki.com``) whose location another wiki holds. A wiki that moved to
    its bare domain, which no other wiki holds, is not caught."""
    if not api_url:
        return None
    try:
        key = locate(api_url).key
    except InvalidDomain:
        return None
    own = set(conn.execute(select(wiki_domain.c.domain_key).where(wiki_domain.c.wiki_id == wiki_id)).scalars())
    if key[0] in own:
        return None
    if key[0] in hubs:
        return api_url
    if not any(k.endswith("." + key[0]) for k in own):
        return None
    held = conn.execute(select(wiki_domain.c.wiki_id).where(
        wiki_domain.c.domain_key == key[0], wiki_domain.c.path == key[1], wiki_domain.c.wiki_id != wiki_id,
    ).limit(1)).first()
    return api_url if held else None


def _record_siteinfo(conn: Connection, wiki_id: int, result: CheckResult, component_ids: list[int], now: datetime) -> None:
    info = result.info
    assert info is not None
    facts = dict(info.facts)
    if result.smw is not None:
        facts["smw_info"] = result.smw
    apply_facts(conn, wiki_id, facts, now)
    apply_components(conn, wiki_id, component_ids, now)

    if info.statistics:
        last = conn.execute(
            select(statistics).where(statistics.c.wiki_id == wiki_id)
            .order_by(statistics.c.observed_at.desc()).limit(1)
        ).first()
        changed = last is None or any(getattr(last, k) != v for k, v in info.statistics.items())
        if changed:
            conn.execute(insert(statistics).values(wiki_id=wiki_id, observed_at=now, **info.statistics))

    for url in (info.location_url, result.api_url):
        if not url:
            continue
        try:
            outcome = attach_location(conn, wiki_id, locate(url), "siteinfo")
        except InvalidDomain:
            continue
        if outcome == "conflict":
            log.warning("Wiki %d reports %s, which another wiki holds (recorded as a conflict)", wiki_id, url)


# --- the run ----------------------------------------------------------------


def worker_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


async def run_checks(
    engine: Engine,
    settings: Settings,
    *,
    limit: int | None = None,
    ignore_schedule: bool = False,
    wiki_ids: list[int] | None = None,
    fetcher: WikiFetcher | None = None,
    owner: str | None = None,
) -> RunSummary:
    """Check due wikis until none are left (or ``limit`` have been claimed)."""
    owner = owner or worker_name()
    summary = RunSummary()
    components = ComponentIds(engine)
    run_started = datetime.now(UTC)
    lease = timedelta(minutes=settings.lease_minutes)
    await asyncio.to_thread(db.ensure_partitions, engine)

    own_fetcher = fetcher is None
    if fetcher is None:
        fetcher = WikiFetcher(
            settings.user_agent, interval=settings.host_interval, concurrency=settings.check_concurrency,
            timeout=settings.check_timeout, max_bytes=settings.max_response_bytes,
            dns_precheck=settings.dns_precheck,
        )

    async def one(task: WikiTask) -> None:
        result = await check_wiki(fetcher, task)
        rec = await asyncio.to_thread(record_result, engine, task, result, settings, owner, components)
        if not rec.written:
            summary.lost_lease += 1
            return
        summary.outcomes[rec.outcome] += 1
        if result.error_class:
            summary.errors[result.error_class] += 1
        summary.newly_online += rec.newly_online
        if rec.newly_defunct:
            summary.newly_defunct.append(task.id)

    # A short claim means nothing more is due, or that the farms still due are at
    # per_farm: those free up as their checks finish, so claim again a little later.
    per_farm = settings.farm_claim_limit()
    pending: set[asyncio.Task] = set()
    claimed, exhausted, retry_at = 0, False, 0.0
    try:
        while True:
            room = settings.check_pending - len(pending)
            if (not exhausted and room >= settings.check_pending // 2
                    and (not pending or time.monotonic() >= retry_at)):
                want = room if limit is None else min(room, limit - claimed)
                batch = []
                if want > 0:
                    batch = await asyncio.to_thread(
                        claim, engine, owner, want, lease=lease, run_started=run_started,
                        ignore_schedule=ignore_schedule, wiki_ids=wiki_ids, per_farm=per_farm,
                    )
                claimed += len(batch)
                if limit is not None and claimed >= limit:
                    exhausted = True
                elif len(batch) < want:
                    # Without a cap, or with nothing held back, short means done.
                    exhausted = per_farm is None or not pending and not batch
                    retry_at = time.monotonic() + CLAIM_RETRY_SECONDS
                pending.update(asyncio.create_task(one(t)) for t in batch)
                if batch:
                    log.info("Claimed %d wiki(s); %d in progress", len(batch), len(pending))
            if not pending:
                if exhausted:
                    break
                continue
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED,
                timeout=None if exhausted else max(0.0, retry_at - time.monotonic()) or None,
            )
            for t in done:
                if t.exception():
                    log.error("Check failed unexpectedly: %r", t.exception())
    finally:
        for t in pending:
            t.cancel()
        if own_fetcher:
            await fetcher.aclose()
    return summary

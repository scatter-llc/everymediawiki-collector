"""Check news websites with a GET of their home page, and record what was seen.

Outcomes, per site:

* ``answered``: the home page answered (2xx, or 3xx to a page that did). The
  final URL, ``<html lang>``, ``og:site_name``, ``<title>``, RSS/Atom feed links
  and the sitemaps named in ``robots.txt`` are recorded as observations.
* ``blocked``: the site answered but refused us: 401, 403, 406, 429 or 451, or a
  bot wall or challenge page (Cloudflare, Akamai, Incapsula, DataDome, ...),
  whatever its status. **Counts as answering**: the site is online.
* ``failed``: no usable answer: DNS, connection, TLS or timeout errors, a 5xx
  that is not a challenge, or 404/410 for the home page. After
  ``defunct_after_failures`` in a row the site is ``defunct``.
* ``skipped``: our fault (a local proxy refused); nothing about the site changes.

The checker judges nothing about content: it records only what the site said.
Requests go through :class:`~everymediawiki.fetcher.WikiFetcher`, so each host
and IP address gets one request at a time, ``host_interval`` seconds apart.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from sqlalchemy import Connection, Engine, insert, select, text, update

from ..checker import worker_name
from ..config import Settings
from ..domains import InvalidDomain, normalize
from ..fetcher import FetchFailure, Response, WikiFetcher
from ..schema import news_check_log, news_observation, news_site

log = logging.getLogger(__name__)

BLOCKED_STATUSES = frozenset({401, 403, 406, 429, 451})
GONE_STATUSES = frozenset({404, 410})

# Signs of a bot wall or challenge page, in a response body (lowercased) or headers.
CHALLENGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("cloudflare", "cf-browser-verification"),
    ("cloudflare", "challenge-platform"),
    ("cloudflare", "<title>just a moment...</title>"),
    ("cloudflare", "attention required! | cloudflare"),
    ("incapsula", "_incapsula_resource"),
    ("akamai", "access denied</h1>"),
    ("perimeterx", "px-captcha"),
    ("datadome", "captcha-delivery.com"),
    ("distil", "pardon our interruption"),
    ("sucuri", "sucuri website firewall"),
    ("siteground", "sgcaptcha"),
)


def challenge_of(response: Response) -> str | None:
    """The bot wall that answered, if the response looks like one.

    >>> import httpx
    >>> challenge_of(Response("https://x.example/", 403, b"", httpx.Headers({"cf-mitigated": "challenge"})))
    'cloudflare'
    >>> challenge_of(Response("https://x.example/", 200, b"<html><title>News</title></html>"))
    """
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return "cloudflare"
    body = response.content[:20000].decode("utf-8", errors="replace").lower()
    for name, marker in CHALLENGE_MARKERS:
        if marker in body:
            return name
    return None


# --- HTML -------------------------------------------------------------------

FEED_TYPES = frozenset({"application/rss+xml", "application/atom+xml", "application/feed+json",
                        "application/rdf+xml", "text/xml", "application/xml"})


class _HeadParser(HTMLParser):
    """Reads what the checker records from a page, stopping at ``<body>`` content it doesn't need."""

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.lang: str | None = None
        self.site_name: str | None = None
        self.title: str | None = None
        self.feeds: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and self.lang is None and a.get("lang", "").strip():
            self.lang = a["lang"].strip()[:35]
        elif tag == "base" and a.get("href"):
            self.base = urljoin(self.base, a["href"].strip())
        elif tag == "meta" and a.get("property", "").lower() == "og:site_name" and self.site_name is None:
            self.site_name = _clean(a.get("content", "")) or None
        elif tag == "link" and "alternate" in a.get("rel", "").lower().split():
            if a.get("type", "").lower().split(";")[0].strip() in FEED_TYPES and a.get("href", "").strip():
                url = urljoin(self.base, a["href"].strip())
                if url.startswith(("http://", "https://")) and url not in self.feeds:
                    self.feeds.append(url)
        elif tag == "title" and self.title is None:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = _clean("".join(self._title_parts))[:300] or None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)


def _clean(value: str) -> str:
    return " ".join(value.split())


def parse_home(url: str, body: bytes) -> dict[str, Any]:
    """Observations from a home page.

    >>> page = b'<html lang="en-GB"><head><title> The  Paper </title>'
    >>> page += b'<meta property="og:site_name" content="The Paper">'
    >>> page += b'<link rel="alternate" type="application/rss+xml" href="/feed/"></head></html>'
    >>> parse_home("https://paper.example/", page)
    {'html_lang': 'en-GB', 'site_name': 'The Paper', 'title': 'The Paper', 'feeds': ['https://paper.example/feed/']}
    """
    parser = _HeadParser(url)
    try:
        parser.feed(body[:2_000_000].decode("utf-8", errors="replace"))
        parser.close()
    except Exception as exc:  # noqa: BLE001 - malformed markup: keep what was read
        log.debug("HTML parse error on %s: %s", url, exc)
    facts: dict[str, Any] = {}
    if parser.lang:
        facts["html_lang"] = parser.lang
    if parser.site_name:
        facts["site_name"] = parser.site_name
    if parser.title:
        facts["title"] = parser.title
    if parser.feeds:
        facts["feeds"] = parser.feeds[:20]
    return facts


_SITEMAP = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.IGNORECASE | re.MULTILINE)


def parse_robots(body: bytes) -> dict[str, Any]:
    """Sitemaps named in robots.txt. Those whose URL says "news" are listed again as news sitemaps.

    >>> parse_robots(b"User-agent: *\\nSitemap: https://x.example/sitemap.xml\\nsitemap: https://x.example/news-sitemap.xml")
    {'sitemaps': ['https://x.example/news-sitemap.xml', 'https://x.example/sitemap.xml'], 'news_sitemaps': ['https://x.example/news-sitemap.xml']}
    """
    text_ = body[:500_000].decode("utf-8", errors="replace")
    urls = sorted({m.group(1) for m in _SITEMAP.finditer(text_) if m.group(1).startswith(("http://", "https://"))})
    out: dict[str, Any] = {}
    if urls:
        out["sitemaps"] = urls[:50]
        news = [u for u in urls if "news" in u.lower()]
        if news:
            out["news_sitemaps"] = news[:20]
    return out


# --- checking ---------------------------------------------------------------


@dataclass
class SiteTask:
    id: int
    domain: str
    domain_key: str
    status: str
    consecutive_failures: int


@dataclass
class SiteResult:
    outcome: str
    checked_at: datetime
    url: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    error_class: str | None = None
    detail: str | None = None
    duration_ms: int | None = None
    facts: dict[str, Any] = field(default_factory=dict)
    """Observations; recorded (and missing ones closed) only for an ``answered`` check."""


def home_urls(task: SiteTask) -> list[str]:
    """Where to look for a site, in order: https, then http; the www. form too when the key has none.

    >>> home_urls(SiteTask(1, "paper.example", "paper.example", "candidate", 0))
    ['https://paper.example/', 'http://paper.example/', 'https://www.paper.example/']
    >>> home_urls(SiteTask(1, "www.paper.example", "paper.example", "candidate", 0))
    ['https://www.paper.example/', 'http://www.paper.example/', 'https://paper.example/']
    """
    urls = [f"https://{task.domain}/", f"http://{task.domain}/"]
    other = task.domain_key if task.domain != task.domain_key else f"www.{task.domain_key}"
    urls.append(f"https://{other}/")
    return urls


async def check_site(fetcher: WikiFetcher, task: SiteTask) -> SiteResult:
    started = time.monotonic()
    now = datetime.now(UTC)
    first_failure: FetchFailure | None = None
    tried = None
    for url in home_urls(task):
        tried = url
        try:
            response = await fetcher.fetch(url)
        except FetchFailure as exc:
            if exc.kind == "proxy":
                return SiteResult("skipped", now, url, error_class="proxy", detail=exc.detail[:500])
            if exc.kind == "too_large" and exc.status is not None and exc.status < 400:
                return _done(SiteResult("answered", now, url, url, exc.status, detail="page too large to read"),
                             started)
            first_failure = first_failure or exc
            continue
        result = classify(url, response, now)
        if result.outcome == "failed":
            first_failure = first_failure or FetchFailure("http", f"HTTP {response.status}", response.status)
            continue
        if result.outcome == "answered":
            result.facts.update(await _robots(fetcher, result.final_url or url))
        return _done(result, started)
    assert first_failure is not None
    return _done(SiteResult("failed", now, tried, http_status=first_failure.status, error_class=first_failure.kind,
                            detail=first_failure.detail[:500] or None), started)


def classify(url: str, response: Response, now: datetime) -> SiteResult:
    """What one home-page response means; see the module docstring."""
    result = SiteResult("answered", now, url, response.url, response.status)
    if wall := challenge_of(response):
        result.outcome, result.detail = "blocked", f"bot wall: {wall}"
    elif response.status in BLOCKED_STATUSES:
        result.outcome, result.detail = "blocked", f"HTTP {response.status}"
    elif response.status >= 400:
        result.outcome, result.error_class = "failed", "http"
    else:
        result.facts = parse_home(response.url, response.content)
        try:
            result.facts["final_host"] = normalize(response.url).key
        except InvalidDomain:
            pass
    return result


async def _robots(fetcher: WikiFetcher, home: str) -> dict[str, Any]:
    parts = urlsplit(home)
    try:
        response = await fetcher.fetch(f"{parts.scheme}://{parts.netloc}/robots.txt")
    except FetchFailure:
        return {}
    if response.status != 200 or challenge_of(response):
        return {}
    return parse_robots(response.content)


def _done(result: SiteResult, started: float) -> SiteResult:
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result


# --- scheduling and recording ---------------------------------------------


def claim(engine: Engine, owner: str, limit: int, *, lease: timedelta, run_started: datetime,
          ignore_schedule: bool = False, site_ids: list[int] | None = None,
          sources: list[str] | None = None) -> list[SiteTask]:
    """Lease up to ``limit`` sites that are due, most overdue first.

    ``sources`` limits the run to sites listed by those sources (a small core:
    ``--source news-wikidata``).
    """
    conditions = ["(s.lease_expires_at IS NULL OR s.lease_expires_at < now())",
                  "(s.last_checked_at IS NULL OR s.last_checked_at < :run_started)"]
    params: dict[str, Any] = {"owner": owner, "lease": lease, "limit": limit, "run_started": run_started}
    if site_ids:
        conditions.append("s.id = ANY(CAST(:ids AS bigint[]))")
        params["ids"] = site_ids
    elif not ignore_schedule:
        conditions.append("s.next_check_at <= now()")
    if sources:
        conditions.append("EXISTS (SELECT 1 FROM news_listing l WHERE l.site_id = s.id"
                          " AND l.source = ANY(CAST(:sources AS text[])))")
        params["sources"] = sources
    sql = f"""
        WITH picked AS (
            SELECT s.id FROM news_site s
            WHERE {' AND '.join(conditions)}
            ORDER BY s.next_check_at NULLS FIRST, s.id
            LIMIT :limit
            FOR UPDATE OF s SKIP LOCKED
        )
        UPDATE news_site s SET lease_owner = :owner, lease_expires_at = now() + :lease
        FROM picked WHERE s.id = picked.id
        RETURNING s.id, s.domain, s.domain_key, s.status, s.consecutive_failures
    """
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).all()
    tasks = [SiteTask(r.id, r.domain, r.domain_key, r.status, r.consecutive_failures) for r in rows]
    random.shuffle(tasks)  # spread neighbouring domains (often one host) through the batch
    return tasks


def _jitter(days: float) -> timedelta:
    return timedelta(days=days) * random.uniform(0.9, 1.1)


def record(engine: Engine, task: SiteTask, result: SiteResult, settings: Settings, owner: str) -> bool:
    """Write one result. False if the lease was lost (nothing written)."""
    now = result.checked_at
    with engine.begin() as conn:
        values: dict[str, Any] = {"lease_owner": None, "lease_expires_at": None}
        if result.outcome == "skipped":
            values["next_check_at"] = now + timedelta(hours=1)
        else:
            values["last_checked_at"] = now
            conn.execute(insert(news_check_log).values(
                site_id=task.id, checked_at=now, outcome=result.outcome, http_status=result.http_status,
                url=result.url, final_url=result.final_url, error_class=result.error_class,
                duration_ms=result.duration_ms, detail=result.detail,
            ))
        if result.outcome in ("answered", "blocked"):
            values.update(consecutive_failures=0, last_success_at=now,
                          next_check_at=now + _jitter(settings.news_check_interval_days))
            if task.status != "online":
                values.update(status="online", status_changed_at=now)
        elif result.outcome == "failed":
            failures = task.consecutive_failures + 1
            values["consecutive_failures"] = failures
            if task.status == "defunct" or failures >= settings.defunct_after_failures:
                new_status = "defunct"
                values["next_check_at"] = now + _jitter(settings.defunct_recheck_days)
            else:
                new_status = "unreachable"
                delays = settings.retry_delays_days or (1.0,)
                values["next_check_at"] = now + _jitter(delays[min(failures, len(delays)) - 1])
            if new_status != task.status:
                values.update(status=new_status, status_changed_at=now)
        updated = conn.execute(
            update(news_site).where(news_site.c.id == task.id, news_site.c.lease_owner == owner).values(**values)
        ).rowcount
        if not updated:
            conn.rollback()
            log.warning("Lost the lease on news site %d; result not recorded", task.id)
            return False
        if result.outcome == "answered":
            apply_observations(conn, task.id, result.facts, now)
    return True


def apply_observations(conn: Connection, site_id: int, facts: dict[str, Any], now: datetime) -> int:
    """Record observations as intervals; a key not seen this time is closed. Returns changes made."""
    current = {r.key: r for r in conn.execute(
        select(news_observation.c.id, news_observation.c.key, news_observation.c.value)
        .where(news_observation.c.site_id == site_id, news_observation.c.valid_to.is_(None))
    )}
    confirm, close, opened = [], [], []
    for key, value in facts.items():
        row = current.pop(key, None)
        if row is not None and row.value == value:
            confirm.append(row.id)
            continue
        if row is not None:
            close.append(row.id)
        opened.append({"site_id": site_id, "key": key, "value": value, "valid_from": now, "last_confirmed": now})
    close.extend(r.id for r in current.values())
    if confirm:
        conn.execute(update(news_observation).where(news_observation.c.id.in_(confirm)).values(last_confirmed=now))
    if close:
        conn.execute(update(news_observation).where(news_observation.c.id.in_(close)).values(valid_to=now))
    if opened:
        conn.execute(insert(news_observation), opened)
    return len(close) + len(opened)


@dataclass
class CheckSummary:
    outcomes: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    lost_lease: int = 0

    @property
    def checked(self) -> int:
        return sum(self.outcomes.values())


async def run_checks(engine: Engine, settings: Settings, *, limit: int | None = None,
                     ignore_schedule: bool = False, site_ids: list[int] | None = None,
                     sources: list[str] | None = None, fetcher: WikiFetcher | None = None,
                     owner: str | None = None) -> CheckSummary:
    """Check due sites in batches until none are left (or ``limit`` have been checked)."""
    owner = owner or worker_name()
    summary = CheckSummary()
    run_started = datetime.now(UTC)
    lease = timedelta(minutes=settings.lease_minutes)
    own = fetcher is None
    if fetcher is None:
        fetcher = WikiFetcher(settings.user_agent, interval=settings.host_interval,
                              concurrency=settings.check_concurrency, timeout=settings.check_timeout,
                              max_bytes=settings.max_response_bytes, dns_precheck=settings.dns_precheck)

    async def one(task: SiteTask) -> None:
        result = await check_site(fetcher, task)
        if not await asyncio.to_thread(record, engine, task, result, settings, owner):
            summary.lost_lease += 1
            return
        summary.outcomes[result.outcome] += 1
        if result.error_class:
            summary.errors[result.error_class] += 1

    claimed = 0
    try:
        while limit is None or claimed < limit:
            want = settings.check_pending if limit is None else min(settings.check_pending, limit - claimed)
            batch = await asyncio.to_thread(claim, engine, owner, want, lease=lease, run_started=run_started,
                                            ignore_schedule=ignore_schedule, site_ids=site_ids, sources=sources)
            if not batch:
                break
            claimed += len(batch)
            log.info("Checking %d news site(s)", len(batch))
            for outcome in await asyncio.gather(*(one(t) for t in batch), return_exceptions=True):
                if isinstance(outcome, BaseException):
                    log.error("Check failed unexpectedly: %r", outcome)
    finally:
        if own:
            await fetcher.aclose()
    return summary

"""Which staged websites qualify for a Librarybase item.

A site is promoted when it answered its last check (``online``: a 403 or a bot
wall counts) and one of these holds:

* a **seed** source lists it (Wikidata);
* an **evidence-of-publishing** source lists it (CC-NEWS, Wikinews, Wikipedia
  citations through WCD);
* a **site-confirmed** source lists it (GDELT) and the site itself says it
  publishes news: a news sitemap in its ``robots.txt``, or schema.org data
  calling its publisher a ``NewsMediaOrganization``;
* at least **two independent** sources list it.

GDELT alone is not enough (decided 2026-12-15): its list dates from May 2018,
and in a sample of its sites about half of those that still answer are not news
outlets (banks, companies, government departments, blogs, parked or hijacked
domains).

Two sources are independent unless one is based on the other, directly or
through others, or both are based on a common source (:data:`BASED_ON`).
A feed or sitemap is not required.

Promotion is one-way: a promoted site that later fails its checks keeps its
item, whose availability statement then ends. The exception is a site no
source lists any more (a listing re-read through a newer platform filter) that
has no Librarybase item yet: it is demoted, since it never qualified. Sites that don't qualify stay in
staging, and are promoted on a later run if new evidence arrives.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import Engine, text

SEED_SOURCES: frozenset[str] = frozenset({"news-wikidata"})
EVIDENCE_SOURCES: frozenset[str] = frozenset({"news-ccnews", "news-wikinews", "news-wcd"})
SITE_CONFIRMED_SOURCES: frozenset[str] = frozenset({"news-gdelt"})
"""Sources that promote a site only when the site itself says it publishes news (:data:`NEWS_SIGNAL_SQL`)."""
NEWS_SIGNAL_SQL = """
    EXISTS (SELECT 1 FROM news_observation o WHERE o.site_id = s.id AND o.valid_to IS NULL
            AND (o.key = 'news_sitemaps' OR (o.key = 'schema_types' AND o.value ? 'NewsMediaOrganization')))
"""
"""Whether a site's latest answered check found a news sitemap or a schema.org NewsMediaOrganization."""
BASED_ON: Mapping[str, frozenset[str]] = {
    # Common Crawl's news crawler was seeded from DMOZ.
    "news-ccnews": frozenset({"news-dmoz"}),
}
"""Documented lineage between sources: source -> the sources it was compiled from."""


def ancestry(source: str, based_on: Mapping[str, Iterable[str]] = BASED_ON) -> set[str]:
    """``source`` and everything it is based on, transitively.

    >>> sorted(ancestry("news-ccnews"))
    ['news-ccnews', 'news-dmoz']
    """
    seen, todo = set(), [source]
    while todo:
        s = todo.pop()
        if s not in seen:
            seen.add(s)
            todo.extend(based_on.get(s, ()))
    return seen


def independent(a: str, b: str, based_on: Mapping[str, Iterable[str]] = BASED_ON) -> bool:
    """Whether two sources share no lineage.

    >>> independent("news-wikidata", "news-gdelt"), independent("news-ccnews", "news-dmoz")
    (True, False)
    """
    return a != b and not (ancestry(a, based_on) & ancestry(b, based_on))


def reason(sources: Iterable[str], news_signal: bool = False) -> str | None:
    """Why a site listed by ``sources`` qualifies, or None if it doesn't (yet). ``news_signal``:
    the site itself says it publishes news.

    >>> reason(["news-wikidata"]), reason(["news-gdelt"]), reason(["news-gdelt"], news_signal=True)
    ('seed:news-wikidata', None, 'site:news-gdelt')
    >>> reason(["news-dmoz"]), reason(["news-gdelt", "news-dmoz"])
    (None, 'independent:news-dmoz+news-gdelt')
    >>> reason(["news-dmoz", "news-other"])
    'independent:news-dmoz+news-other'
    >>> reason(["news-dmoz", "news-ccnews"])
    'evidence:news-ccnews'
    """
    given = sorted(set(sources))
    for s in given:
        if s in SEED_SOURCES:
            return f"seed:{s}"
    for s in given:
        if s in EVIDENCE_SOURCES:
            return f"evidence:{s}"
    for s in given:
        if s in SITE_CONFIRMED_SOURCES and news_signal:
            return f"site:{s}"
    for i, a in enumerate(given):
        for b in given[i + 1:]:
            if independent(a, b):
                return f"independent:{a}+{b}"
    return None


@dataclass
class PromoteResult:
    promoted: int = 0
    demoted: int = 0
    """Promoted sites no source lists any more, without an item: promotion withdrawn."""
    by_reason: dict[str, int] = field(default_factory=dict)
    held_online: int = 0
    """Sites that answered but have no qualifying sources yet."""


def promote(engine: Engine, *, dry_run: bool = False) -> PromoteResult:
    """Promote every online, not yet promoted site that qualifies."""
    result = PromoteResult()
    now = datetime.now(UTC)
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT s.id, array_agg(DISTINCT l.source) AS sources, """ + NEWS_SIGNAL_SQL + """ AS news_signal
            FROM news_site s JOIN news_listing l ON l.site_id = s.id
            WHERE s.status = 'online' AND s.promoted_at IS NULL
            GROUP BY s.id
        """)).all()
        chosen: list[dict] = []
        for r in rows:
            why = reason(r.sources, r.news_signal)
            if why is None:
                result.held_online += 1
                continue
            chosen.append({"id": r.id, "why": why})
            kind = why.split(":", 1)[0]
            result.by_reason[kind] = result.by_reason.get(kind, 0) + 1
        result.promoted = len(chosen)
        orphan = """
            FROM news_site s
            WHERE s.promoted_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM news_listing l WHERE l.site_id = s.id)
              AND NOT EXISTS (SELECT 1 FROM news_lb_entity e WHERE e.key = 'site:' || s.domain_key)
        """
        if dry_run:
            result.demoted = conn.execute(text("SELECT count(*) " + orphan)).scalar_one()
        else:
            result.demoted = conn.execute(text(
                "UPDATE news_site SET promoted_at = NULL, promotion_reason = NULL WHERE id IN (SELECT s.id "
                + orphan + ")")).rowcount
        if chosen and not dry_run:
            conn.execute(
                text("UPDATE news_site SET promoted_at = :now, promotion_reason = :why WHERE id = :id"),
                [{**c, "now": now} for c in chosen],
            )
    return result

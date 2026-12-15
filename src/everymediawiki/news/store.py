"""Stage news listings and the websites they name.

A listing's website is its URL's domain key. Each new key becomes a
``news_site`` (status ``candidate``, due for a check at once); the listing
points at it. Nothing is ever deleted: a listing a source drops keeps its
``last_seen`` date.

URLs on social and hosting platforms (``facebook.com/somepaper``) name a page
on someone else's site, not a website of the outlet's own, so they are staged
without a domain and never become a site.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from sqlalchemy import Connection, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db import chunked
from ..domains import InvalidDomain, normalize
from ..schema import news_listing, news_site
from .sources import NewsListing

log = logging.getLogger(__name__)

PLATFORM_HOSTS: frozenset[str] = frozenset({
    "facebook.com", "fb.com", "twitter.com", "x.com", "instagram.com", "youtube.com", "youtu.be",
    "tiktok.com", "t.me", "telegram.me", "vk.com", "ok.ru", "linkedin.com", "linktr.ee",
    "sites.google.com", "google.com", "plus.google.com", "medium.com", "substack.com",
    "soundcloud.com", "flickr.com", "pinterest.com", "threads.net", "wikipedia.org", "archive.org",
    "web.archive.org", "weibo.com", "line.me", "whatsapp.com", "apple.com", "spotify.com",
    # Newspaper archives and databases, given as the official website of many papers they hold.
    "newsbank.com", "proquest.com", "proquest.umi.com", "ebscohost.com", "serialssolutions.com",
    "lexis-nexis.com", "gallica.bnf.fr", "gallicaintramuros.bnf.fr", "retronews.fr",
    "hemerotecadigital.bne.es", "digi.kansalliskirjasto.fi", "e-newspaperarchives.ch", "loc.gov",
    "nla.gov.au", "ufdc.ufl.edu",
    "newspapers.com", "newspaperarchive.com", "britishnewspaperarchive.co.uk", "delpher.nl",
})
"""Platforms and archives whose URLs are pages on the platform, not an outlet's own website. A subdomain counts too (m.facebook.com),
except where the platform gives each user a subdomain of their own (x.substack.com,
x.medium.com): those are the outlet's own website."""

OWN_SUBDOMAIN_PLATFORMS: frozenset[str] = frozenset({"substack.com", "medium.com"})


def platform_of(key: str) -> str | None:
    """The platform ``key`` is on, if it is one of :data:`PLATFORM_HOSTS`.

    >>> platform_of("m.facebook.com"), platform_of("paper.substack.com"), platform_of("nytimes.com")
    ('facebook.com', None, None)
    >>> platform_of("substack.com")
    'substack.com'
    """
    for host in PLATFORM_HOSTS:
        if key == host:
            return host
        if key.endswith("." + host) and host not in OWN_SUBDOMAIN_PLATFORMS:
            return host
    return None


def listing_row(listing: NewsListing) -> dict[str, Any]:
    domain = domain_key = None
    raw = dict(listing.raw)
    if listing.url:
        try:
            d = normalize(listing.url)
            if platform := platform_of(d.key):
                raw["platform"] = platform
            else:
                domain, domain_key = d.literal, d.key
        except InvalidDomain as exc:
            raw["invalid_url"] = str(exc)
    return {
        "source": listing.source,
        "source_id": listing.source_id,
        "url": listing.url,
        "domain": domain,
        "domain_key": domain_key,
        "name": listing.name,
        "labels": listing.labels,
        "record_url": listing.record_url,
        "raw": raw or None,
    }


UPDATED = ("url", "domain", "domain_key", "name", "labels", "record_url", "raw")


def upsert_news_listings(conn: Connection, listings: Iterable[NewsListing]) -> tuple[int, int]:
    """Write listings, create sites for new domains, and link the two.

    Returns (listings written, listings without a domain).
    """
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for listing in listings:
        row = listing_row(listing)
        rows[(row["source"], row["source_id"])] = row
    if not rows:
        return 0, 0
    values = list(rows.values())

    sites = {r["domain_key"]: r["domain"] for r in values if r["domain_key"]}
    # A new site keeps the literal domain (www. or not) of the first listing that named it.
    site_rows = [{"domain": d, "domain_key": k} for k, d in sites.items()]
    for batch in chunked(site_rows, columns=2):
        conn.execute(pg_insert(news_site).values(batch).on_conflict_do_nothing(index_elements=["domain_key"]))

    for batch in chunked(values, columns=len(values[0])):
        stmt = pg_insert(news_listing).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=["source", "source_id"],
            set_={**{c: stmt.excluded[c] for c in UPDATED}, "last_seen": func.now()},
        )
        conn.execute(stmt)

    conn.execute(
        text("""
            UPDATE news_listing l SET site_id = s.id
            FROM news_site s
            WHERE l.domain_key = s.domain_key AND l.site_id IS DISTINCT FROM s.id
              AND l.domain_key = ANY(CAST(:keys AS text[]))
        """),
        {"keys": list(sites)},
    )
    conn.execute(
        text("""
            UPDATE news_listing SET site_id = NULL
            WHERE domain_key IS NULL AND site_id IS NOT NULL
              AND source = ANY(CAST(:sources AS text[])) AND source_id = ANY(CAST(:ids AS text[]))
        """),
        {"sources": sorted({s for s, _ in rows}), "ids": [i for _, i in rows]},
    )
    return len(rows), sum(1 for r in values if r["domain_key"] is None)

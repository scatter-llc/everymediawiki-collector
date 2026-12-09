"""Weird Gloop: the wikis the host runs, from two lists of its own.

1. The interwiki map of Meta Weird Gloop (``meta.weirdgloop.org/api.php``,
   ``meta=siteinfo&siprop=interwikimap``). It has a prefix per wiki and per
   language edition (``frmcw`` for fr.minecraft.wiki), plus a few prefixes for
   other sites (``mw`` for mediawiki.org), which are skipped.
2. The links on the weirdgloop.org homepage, which catch a wiki the map lacks
   (on 2026-12-09, only Meta Weird Gloop itself).

Both are small, so :meth:`WeirdGloop.fetch` makes one page of them,
``{"interwikimap": [...], "links": [...]}``, and a wiki on both lists keeps
its interwiki prefixes.

On 2026-12-09 the two lists gave 40 wikis, counting each language edition.

Each URL is cut back to its wiki's base: ``https://fr.minecraft.wiki/w/$1``
becomes ``https://fr.minecraft.wiki/``, ``https://wiki.subnautica.com/sn/$1``
stays ``https://wiki.subnautica.com/sn/``. That base is the listing's id, so
two prefixes for one wiki (``mcw`` and ``enmcw``) are one listing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

from .base import Cursor, Listing, Page, Source
from ..http import PoliteClient

META_API = "https://meta.weirdgloop.org/api.php"
HOMEPAGE = "https://weirdgloop.org/"

NOT_WIKIS = ("mediawiki.org", "wikipedia.org", "wikimedia.org", "wikidata.org")
"""Hosts (and their subdomains) in the map that other hosts run."""
OWN_PAGES = frozenset({"weirdgloop.org", "www.weirdgloop.org"})
"""The company site itself, linked from its own homepage."""

_LINK = re.compile(r'href="(https?://[^"#?]+)"')


def wiki_base(url: str) -> str | None:
    """The base URL of the wiki an interwiki or homepage URL points into.

    >>> wiki_base("https://fr.minecraft.wiki/w/$1")
    'https://fr.minecraft.wiki/'
    >>> wiki_base("https://wiki.subnautica.com/sn/$1")
    'https://wiki.subnautica.com/sn/'
    >>> wiki_base("https://wiki.leagueoflegends.com/en-us/")
    'https://wiki.leagueoflegends.com/en-us/'
    >>> wiki_base("https://meta.weirdgloop.org/w/Licensing")
    'https://meta.weirdgloop.org/'
    >>> wiki_base("not a url") is None
    True
    """
    parts = urlsplit(url.replace("$1", ""))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    path = parts.path
    if "/w/" in path or path.endswith("/w"):
        path = path[: path.find("/w")]  # /w/ is the article path, not part of the wiki's location
    elif not path.endswith("/"):
        path = path[: path.rfind("/")]  # drop a page name: /en-us/Some_Page -> /en-us
    path = "/" + path.strip("/") + "/" if path.strip("/") else "/"
    return f"https://{parts.hostname.lower()}{path}"


def _is_wiki_host(host: str) -> bool:
    return host not in OWN_PAGES and not any(host == d or host.endswith("." + d) for d in NOT_WIKIS)


class WeirdGloop(Source):
    name = "weirdgloop"
    description = "Weird Gloop wikis (Meta Weird Gloop interwiki map and weirdgloop.org)"
    endpoint = META_API

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        siteinfo = client.get_json(META_API, params={
            "action": "query", "meta": "siteinfo", "siprop": "interwikimap",
            "format": "json", "formatversion": "2",
        })
        homepage = client.get_text(HOMEPAGE)
        yield Page(body={
            "interwikimap": (siteinfo.get("query") or {}).get("interwikimap") or [],
            "links": sorted(set(_LINK.findall(homepage))),
        }, next_cursor=None)

    def parse(self, body: Any) -> Iterator[Listing]:
        entries = [(e.get("prefix"), e.get("url", "")) for e in body.get("interwikimap") or []]
        entries += [(None, url) for url in body.get("links") or []]
        seen: dict[str, list[str]] = {}
        for prefix, url in entries:
            base = wiki_base(url)
            if base is None or not _is_wiki_host(urlsplit(base).hostname or ""):
                continue
            prefixes = seen.setdefault(base, [])
            if prefix:
                prefixes.append(prefix)
        for base, prefixes in seen.items():
            yield Listing(
                source=self.name,
                source_id=base.removeprefix("https://"),
                site_url=base,
                raw={"interwiki_prefixes": sorted(prefixes)} if prefixes else {"from": "homepage"},
            )

"""wiki.gg: the wiki directory on www.wiki.gg.

wiki.gg's MediaWiki API has no farm-wide list (no sitematrix or wikidiscover),
so this reads the public directory at https://www.wiki.gg/wikis, a Wix page
(checked 2026-12-08). It is paged with a query parameter named after the Wix
component, ``comp-<id>_page=N``, about 20 wikis a page in alphabetical order.
Each wiki is an ``<a data-testid="linkElement" href="https://<key>.wiki.gg">``
inside a ``<div title="<name>">``.

The component id is read from page 1's link to page 2 rather than hard-coded,
since Wix may change it. A page is the last when it has no link to the next.

Pages are about 660 KB of HTML, so :meth:`WikiGG.fetch` reduces each to
``{"page": n, "param": ..., "wikis": [{"url", "name"}]}`` and that is the body
captures and :meth:`WikiGG.parse` see.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source
from ..http import FetchError, PoliteClient

DIRECTORY = "https://www.wiki.gg/wikis"
NOT_WIKIS = frozenset({"www", "support"})  # the company site and the help wiki's own link in the page chrome
MAX_PAGES = 1000

_WIKI = re.compile(
    r'<div[^>]*\btitle="(?P<name>[^"]*)"[^>]*>\s*'
    r'<a[^>]*\bhref="(?P<url>https://(?P<key>[a-z0-9-]+)\.wiki\.gg)/?"',
)
_PAGE_PARAM = re.compile(r'href="https://www\.wiki\.gg/wikis\?(comp-[A-Za-z0-9]+_page)=(\d+)"')


def page_param(page_html: str) -> str | None:
    """The name of the directory's paging parameter, from its links.

    >>> page_param('<a href="https://www.wiki.gg/wikis?comp-m12w333e2_page=2">2</a>')
    'comp-m12w333e2_page'
    """
    m = _PAGE_PARAM.search(page_html)
    return m.group(1) if m else None


def reduce_page(page_html: str, page: int, param: str | None) -> dict[str, Any]:
    """The wikis on one directory page, and whether a next page is linked.

    >>> body = reduce_page('<div id="x" title="A &amp; B Wiki"><a data-testid="linkElement" '
    ...                    'href="https://ab.wiki.gg" target="_self">', 1, None)
    >>> body["wikis"], body["has_next"]
    ([{'url': 'https://ab.wiki.gg', 'name': 'A & B Wiki'}], False)
    """
    wikis: dict[str, dict[str, str]] = {}
    for m in _WIKI.finditer(page_html):
        if m.group("key") in NOT_WIKIS:
            continue
        wikis.setdefault(m.group("url"), {"url": m.group("url"), "name": html.unescape(m.group("name")).strip()})
    linked = {int(n) for p, n in _PAGE_PARAM.findall(page_html) if p == param} if param else set()
    return {"page": page, "param": param, "wikis": list(wikis.values()), "has_next": page + 1 in linked}


class WikiGG(Source):
    name = "wikigg"
    description = "wiki.gg wiki farm (www.wiki.gg/wikis directory pages)"
    endpoint = DIRECTORY

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        page = int((cursor or {}).get("page", 1))
        param = (cursor or {}).get("param")
        while True:
            if page == 1:
                text = client.get_text(DIRECTORY)
                param = page_param(text)
            else:
                if not param:
                    raise FetchError(f"No paging parameter known for page {page} of {DIRECTORY}", url=DIRECTORY)
                text = client.get_text(DIRECTORY, params={param: str(page)})
            body = reduce_page(text, page, param)
            if not body["wikis"]:
                raise FetchError(f"No wikis found on page {page} of {DIRECTORY}: has the page layout changed?",
                                 url=DIRECTORY)
            more = body["has_next"] and page < MAX_PAGES
            yield Page(body=body, next_cursor={"page": page + 1, "param": param} if more else None)
            if not more:
                return
            page += 1

    def parse(self, body: Any) -> Iterator[Listing]:
        for wiki in body.get("wikis") or []:
            url = wiki.get("url")
            if not url:
                continue
            yield Listing(
                source=self.name,
                source_id=url.removeprefix("https://").removesuffix(".wiki.gg"),
                site_name=wiki.get("name") or None,
                site_url=url,
                raw=dict(wiki),
            )

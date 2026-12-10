"""Wikidata: items whose software (P408) is MediaWiki (Q83), via SPARQL.

Each item's official websites (P856) are its URLs; an item with none is kept,
unlocated. An item with a dissolution date (P576) is flagged ``dissolved``.

Usually an item's websites are addresses of one wiki (``absurdopedia.net`` and
``absurdopedia.wiki``). But an item for a farm or a multilingual project lists
one site per wiki, on sibling subdomains (``fi.shoutwiki.com``,
``fr.shoutwiki.com``, ``www.shoutwiki.com``). So when any two of an item's hosts
are siblings or one is a subdomain of the other, each host becomes its own
listing: the first keeps the item's id, the others get ``<id>#<host>``. Hosts
under a public suffix of two labels (``a.co.uk``, ``b.co.uk``) are split too,
which at worst lists one wiki twice; merging two wikis would lose one.
The query groups multi-valued properties; the parser also merges rows per
item, so an ungrouped result parses the same way.

About 340 items had a website on 2026-12-08. Many are independent wikis that
no farm lists, but some are portals (Wikipedia's own item points at
wikipedia.org), which the checker will find are not wikis themselves.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source
from ..domains import InvalidDomain, normalize
from ..http import PoliteClient

ENTITY = "http://www.wikidata.org/entity/"

QUERY = """\
SELECT ?item
  (SAMPLE(?label) AS ?name)
  (GROUP_CONCAT(DISTINCT STR(?url); separator=" ") AS ?urls)
  (SAMPLE(?dissolved) AS ?end)
WHERE {
  ?item wdt:P408 wd:Q83 .
  OPTIONAL { ?item wdt:P856 ?url }
  OPTIONAL { ?item wdt:P576 ?dissolved }
  OPTIONAL { ?item rdfs:label ?label FILTER(LANG(?label) = "en") }
}
GROUP BY ?item
ORDER BY ?item
"""


class Wikidata(Source):
    name = "wikidata"
    description = "Wikidata items running MediaWiki (P408 = Q83), official websites (SPARQL)"
    endpoint = "https://query.wikidata.org/sparql"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        body = client.get_json(
            self.endpoint,
            params={"query": QUERY, "format": "json"},
            headers={"Accept": "application/sparql-results+json"},
        )
        yield Page(body=body, next_cursor=None)

    def parse(self, body: Any) -> Iterator[Listing]:
        items: dict[str, dict[str, Any]] = {}
        for row in (body.get("results") or {}).get("bindings", []):
            if "item" not in row:
                continue
            qid = row["item"]["value"].removeprefix(ENTITY)
            item = items.setdefault(qid, {"name": None, "urls": set(), "end": None})
            for var, cell in row.items():
                value = cell.get("value", "")
                if var in ("name", "label") and value:
                    item["name"] = item["name"] or value
                elif var in ("urls", "url"):
                    item["urls"].update(v for v in value.split() if v)
                elif var in ("end", "dissolved") and value:
                    item["end"] = item["end"] or value

        for qid, item in items.items():
            urls = sorted(item["urls"])
            sites = split_sites(urls)
            for i, (host, site) in enumerate(sites):
                yield Listing(
                    source=self.name,
                    source_id=qid if i == 0 else f"{qid}#{host}",
                    site_name=item["name"],
                    site_url=site[0] if site else None,
                    extra_urls=tuple(site[1:]),
                    status=("dissolved",) if item["end"] else (),
                    raw={"urls": urls, "dissolved": item["end"], **({"site": host} if len(sites) > 1 else {})},
                )


def _related(a: str, b: str) -> bool:
    """Whether two hosts are one a subdomain of the other, or siblings under a parent of 2+ labels."""
    if a.endswith("." + b) or b.endswith("." + a):
        return True
    pa, pb = a.partition(".")[2], b.partition(".")[2]
    return pa == pb and "." in pa


def split_sites(urls: list[str]) -> list[tuple[str | None, list[str]]]:
    """Group one item's URLs into wikis: ``[(host key, urls)]``, in order of first URL.

    All in one group unless two hosts are related (see the module docstring); then
    one group per host, URLs whose host cannot be read joining the first.

    >>> [h for h, _ in split_sites(["https://fi.x.org/", "https://www.x.org/"])]
    ['fi.x.org', 'x.org']
    >>> split_sites(["https://a.net", "https://a.wiki"])
    [('a.net', ['https://a.net', 'https://a.wiki'])]
    """
    keyed: list[tuple[str | None, str]] = []
    for url in urls:
        try:
            keyed.append((normalize(url).key, url))
        except InvalidDomain:
            keyed.append((None, url))
    hosts = list(dict.fromkeys(k for k, _ in keyed if k))
    if not any(_related(a, b) for i, a in enumerate(hosts) for b in hosts[i + 1:]):
        return [(hosts[0] if hosts else None, urls)] if urls else [(None, [])]
    groups: dict[str, list[str]] = {h: [] for h in hosts}
    for key, url in keyed:
        groups[key or hosts[0]].append(url)
    return list(groups.items())

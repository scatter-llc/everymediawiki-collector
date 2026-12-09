"""Wikidata: items whose software (P408) is MediaWiki (Q83), via SPARQL.

Each item's official websites (P856) are its URLs; an item with none is kept,
unlocated. An item with a dissolution date (P576) is flagged ``dissolved``.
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
            yield Listing(
                source=self.name,
                source_id=qid,
                site_name=item["name"],
                site_url=urls[0] if urls else None,
                extra_urls=tuple(urls[1:]),
                status=("dissolved",) if item["end"] else (),
                raw={"urls": urls, "dissolved": item["end"]},
            )

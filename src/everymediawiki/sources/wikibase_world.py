"""Wikibase World: Wikibase sites, via SPARQL.

Only items that are instances of Wikibase site (``P3 = Q10``) are read, because
people and software items carry URLs (P1) too. Multi-valued properties are
grouped in the query; the parser also merges rows per item, so an ungrouped
result (one row per value combination) parses the same way.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source
from ..http import PoliteClient

ENTITY = "https://wikibase.world/entity/"

AVAILABILITY = {
    "Q54": "online",
    "Q57": "offline-permanently",
    "Q1345": "read-only",
    "Q72": "offline-indefinitely",
}
HOSTS = {"Q8": "wikibase.cloud", "Q118": "miraheze"}

QUERY = """\
PREFIX wdt: <https://wikibase.world/prop/direct/>
PREFIX wd: <https://wikibase.world/entity/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?item
  (SAMPLE(?label) AS ?name)
  (GROUP_CONCAT(DISTINCT STR(?url); separator=" ") AS ?urls)
  (GROUP_CONCAT(DISTINCT STR(?host); separator=" ") AS ?hosts)
  (GROUP_CONCAT(DISTINCT STR(?availability); separator=" ") AS ?availabilities)
  (GROUP_CONCAT(DISTINCT STR(?match); separator=" ") AS ?matches)
WHERE {
  ?item wdt:P3 wd:Q10 .
  OPTIONAL { ?item wdt:P1 ?url }
  OPTIONAL { ?item wdt:P2 ?host }
  OPTIONAL { ?item wdt:P13 ?availability }
  OPTIONAL { ?item wdt:P4 ?match }
  OPTIONAL { ?item rdfs:label ?label FILTER(LANG(?label) = "en") }
}
GROUP BY ?item
ORDER BY ?item
"""

# Binding name -> merged field, for grouped and ungrouped results alike.
MULTI = {"urls": "urls", "url": "urls", "hosts": "hosts", "host": "hosts",
         "availabilities": "availability", "availability": "availability",
         "matches": "matches", "match": "matches"}


def _qid(value: str) -> str:
    return value.removeprefix(ENTITY)


class WikibaseWorld(Source):
    name = "wikibase-world"
    description = "Wikibase World registry of Wikibase sites (SPARQL)"
    endpoint = "https://wikibase.world/query/sparql"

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
            qid = _qid(row["item"]["value"])
            item = items.setdefault(qid, {"name": None, "urls": set(), "hosts": set(),
                                          "availability": set(), "matches": set()})
            for var, cell in row.items():
                value = cell.get("value", "")
                if var in ("name", "label") and value:
                    item["name"] = item["name"] or value
                elif var in MULTI:
                    item[MULTI[var]].update(v for v in value.split() if v)

        for qid, item in items.items():
            urls = sorted(item["urls"])
            availability = sorted(AVAILABILITY.get(_qid(a), f"availability:{_qid(a)}")
                                  for a in item["availability"])
            yield Listing(
                source=self.name,
                source_id=qid,
                site_name=item["name"],
                site_url=urls[0] if urls else None,
                extra_urls=tuple(urls[1:]),
                status=tuple(availability),
                raw={
                    "urls": urls,
                    "hosts": sorted(HOSTS.get(_qid(h), _qid(h)) for h in item["hosts"]),
                    "exact_match": sorted(item["matches"]),
                },
            )

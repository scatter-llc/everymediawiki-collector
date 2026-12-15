"""World News source readers.

They follow the same fetch/parse split as the wiki sources (see
:mod:`everymediawiki.sources.base`), so captures, resumable runs and the
``source_sync`` log work the same way, but they yield :class:`NewsListing`
records: a website as one source lists it, with the source's own labels kept
as given and the URL of the record it came from.

Only sources whose data may be reused are read (Wikidata: CC0; GDELT:
"unlimited and unrestricted use"). Source names start with ``news-`` so their
runs are told apart from the wiki sources in ``source_sync``.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..domains import InvalidDomain, normalize
from ..http import PoliteClient
from ..sources.base import Cursor, Page, Source

ENTITY = "http://www.wikidata.org/entity/"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"

# Wikidata classes read by default: the small core of news outlets (direct
# instance of, no subclasses). About 6,000 items had an official website on
# 2026-12-14. Radio and TV stations, magazines and periodicals can be added
# with the news_wikidata_classes setting.
CORE_CLASSES: tuple[str, ...] = (
    "Q192283",   # news agency
    "Q17232649", # news website
    "Q1153191",  # online newspaper
    "Q1110794",  # daily newspaper
    "Q1193236",  # news media
)


@dataclass(frozen=True)
class NewsListing:
    """One website as one source lists it."""

    source: str
    source_id: str
    url: str | None
    name: str | None = None
    labels: dict[str, Any] = field(default_factory=dict)
    """The source's own category, place and identifier labels, unmapped."""
    record_url: str | None = None
    """The record or file the listing was read from: where the data came from."""
    raw: dict[str, Any] = field(default_factory=dict)


# --- Wikidata ---------------------------------------------------------------

WIKIDATA_QUERY = """\
SELECT ?item ?itemLabel
  (GROUP_CONCAT(DISTINCT STR(?url); separator=" ") AS ?urls)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?class), "/entity/"); separator=" ") AS ?classes)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?country), "/entity/"); separator=" ") AS ?countries)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?place), "/entity/"); separator=" ") AS ?places)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?language), "/entity/"); separator=" ") AS ?languages)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?publisher), "/entity/"); separator=" ") AS ?publishers)
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?owner), "/entity/"); separator=" ") AS ?owners)
  (GROUP_CONCAT(DISTINCT ?issnl; separator=" ") AS ?issnls)
  (SAMPLE(?dissolved) AS ?end)
WHERE {
  ?item wdt:P31 wd:%(cls)s ; wdt:P856 ?url .
  OPTIONAL { ?item wdt:P31 ?class }
  OPTIONAL { ?item wdt:P17 ?country }
  OPTIONAL { ?item wdt:P291 ?place }
  OPTIONAL { ?item wdt:P407 ?language }
  OPTIONAL { ?item wdt:P123 ?publisher }
  OPTIONAL { ?item wdt:P127 ?owner }
  OPTIONAL { ?item wdt:P7363 ?issnl }
  OPTIONAL { ?item wdt:P576 ?dissolved }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul,es,fr,de,pt,it,nl,ru,ar,zh,ja" }
}
GROUP BY ?item ?itemLabel
ORDER BY ?item
"""

_LIST_VARS = {
    "classes": "classes", "countries": "countries", "places": "places_of_publication",
    "languages": "languages", "publishers": "publishers", "owners": "owners", "issnls": "issn_l",
}


class WikidataNews(Source):
    """Wikidata items that are instances of a news class and have an official website.

    One page per class, so a run resumes at the next class. An item with
    websites on several hosts becomes one listing per host: subdomains and
    other domains are separate websites. Its labels hold every value read,
    unmapped: all its classes (P31), country (P17), place of publication
    (P291), language (P407), publisher (P123), owner (P127), ISSN-L (P7363)
    and dissolution date (P576).
    """

    name = "news-wikidata"
    description = "Wikidata items in news classes with an official website (SPARQL; CC0)"
    endpoint = WIKIDATA_SPARQL

    def __init__(self, classes: Sequence[str] = CORE_CLASSES):
        self.classes = tuple(classes)

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        start = int((cursor or {}).get("class_index", 0))
        for i in range(start, len(self.classes)):
            body = client.get_json(
                self.endpoint,
                params={"query": WIKIDATA_QUERY % {"cls": self.classes[i]}, "format": "json"},
                headers={"Accept": "application/sparql-results+json"},
            )
            nxt = {"class_index": i + 1} if i + 1 < len(self.classes) else None
            yield Page(body=body, next_cursor=nxt)

    def parse(self, body: Any) -> Iterator[NewsListing]:
        for row in (body.get("results") or {}).get("bindings", []):
            if "item" not in row:
                continue
            qid = row["item"]["value"].removeprefix(ENTITY)
            name = (row.get("itemLabel") or {}).get("value")
            if name == qid:  # the label service's fallback when there is no label
                name = None
            labels: dict[str, Any] = {}
            for var, key in _LIST_VARS.items():
                values = sorted(v for v in (row.get(var) or {}).get("value", "").split() if v)
                if values:
                    labels[key] = values
            if end := (row.get("end") or {}).get("value"):
                labels["dissolved"] = end
            urls = sorted(v for v in (row.get("urls") or {}).get("value", "").split() if v)
            by_host: dict[str, list[str]] = {}
            unreadable: list[str] = []
            for url in urls:
                try:
                    by_host.setdefault(normalize(url).key, []).append(url)
                except InvalidDomain:
                    unreadable.append(url)
            record = f"https://www.wikidata.org/wiki/{qid}"
            hosts = sorted(by_host)
            if not hosts:
                yield NewsListing(self.name, qid, unreadable[0] if unreadable else None, name, labels, record,
                                  {"qid": qid, "urls": urls})
            for i, host in enumerate(hosts):
                yield NewsListing(
                    source=self.name,
                    source_id=qid if i == 0 else f"{qid}#{host}",
                    url=by_host[host][0],
                    name=name,
                    labels=labels,
                    record_url=record,
                    raw={"qid": qid, "urls": urls},
                )


# --- GDELT ------------------------------------------------------------------

GDELT_DOMAINS_BY_COUNTRY = (
    "https://data.gdeltproject.org/blog/2018-news-outlets-by-country-may2018-update/"
    "MASTER-GDELTDOMAINSBYCOUNTRY-MAY2018.TXT"
)


class GdeltDomains(Source):
    """GDELT's list of news outlet domains it monitors, with the country each is in.

    One tab-separated file (May 2018): domain, FIPS 10-4 country code, country
    name. A domain listed under several countries keeps them all. GDELT's data
    is free for "unlimited and unrestricted use"; listing here is evidence that
    GDELT monitored the domain as news.
    """

    name = "news-gdelt"
    description = "GDELT news outlet domains by country (May 2018 master list)"
    endpoint = GDELT_DOMAINS_BY_COUNTRY

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        yield Page(body=client.get_text(self.endpoint), next_cursor=None)

    def parse(self, body: Any) -> Iterator[NewsListing]:
        countries: dict[str, dict[str, str]] = {}
        for line in str(body).splitlines():
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) < 2 or not parts[0] or " " in parts[0]:
                continue
            domain = parts[0].lower()
            code = parts[1].upper() if len(parts) > 1 else ""
            label = parts[2] if len(parts) > 2 else ""
            entry = countries.setdefault(domain, {})
            if code:
                entry[code] = label
        for domain, codes in countries.items():
            labels: dict[str, Any] = {}
            if codes:
                labels["country_fips"] = sorted(codes)
                labels["country"] = [codes[c] for c in sorted(codes)]
            yield NewsListing(self.name, domain, domain, None, labels, self.endpoint)


def news_sources(wikidata_classes: Sequence[str] = CORE_CLASSES) -> dict[str, Source]:
    return {s.name: s for s in (WikidataNews(wikidata_classes), GdeltDomains())}

"""Match promoted websites to Wikidata, and source place codes to Wikidata places.

Rules (Project:Analytics/World_News, "Identity and matching"):

* **Website role.** Of the Wikidata items whose official website (P856) is on
  the site's domain, exactly one has classes that describe a website (website,
  news website, ...) and none that describe a publication or organization.
* **Publication role.** Of those items, exactly one is a newspaper,
  broadcaster, news agency, organization or similar (:data:`PUBLICATION_CLASSES`).
  Most Wikidata items for outlets mix the publication and its website; they
  match here, and the website gets an item of its own.

Several qualifying items: ``ambiguous``, all kept as candidates for review;
none: ``none``. Names never count as a match. Every Wikidata value read is
kept in ``news_wd_entity`` with the dates it was seen, so a decision can be
re-run and audited.

Candidates are found two ways: a SPARQL lookup of the domain's home-page URLs
(http/https, with and without www., with and without a trailing slash), and the
news-wikidata listings on the same domain key, which also catch official
websites with a path.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..domains import InvalidDomain, normalize
from ..http import FetchError, PoliteClient
from ..schema import news_place, news_wd_entity, news_wd_match
from .sources import ENTITY, WIKIDATA_SPARQL

log = logging.getLogger(__name__)

WEBSITE_CLASSES: frozenset[str] = frozenset({
    "Q35127",     # website
    "Q17232649",  # news website
    "Q39835986",  # sports website
    "Q72398691",  # video game news website
    "Q186165",    # web portal
    "Q30849",     # blog
    "Q22137024",  # official website
})

PUBLICATION_CLASSES: frozenset[str] = frozenset({
    "Q11032", "Q1110794", "Q1153191", "Q2305295", "Q1868552", "Q2138556", "Q11313190", "Q442927",
    "Q1416653", "Q106651430",                   # newspapers: generic, daily, online, weekly, local, ...
    "Q41298", "Q847906", "Q1684600", "Q685935", "Q1002697",  # magazines and periodicals
    "Q192283", "Q1193236", "Q11033", "Q340169",  # news agency, news media, mass media, communications media
    "Q15265344", "Q1126006", "Q14350", "Q1616075", "Q2001305",  # broadcasters, stations, channels
    "Q1331793", "Q2085381", "Q95155801",         # media company, publishing house, fact-checking organisation
    "Q43229", "Q4830453", "Q163740", "Q783794", "Q6881511",  # organization, business, nonprofit, company, enterprise
})

BATCH = 10
"""Domains per SPARQL lookup (8 URL forms each). The query goes in a GET URL, and the
query service refused (503) lookups of 40 domains."""


def url_forms(key: str) -> list[str]:
    """The home-page URLs an official website statement may use for ``key``.

    >>> len(url_forms("paper.example")), url_forms("paper.example")[0]
    (8, 'http://paper.example')
    """
    return [f"{scheme}://{host}{slash}" for host in (key, f"www.{key}")
            for scheme in ("http", "https") for slash in ("", "/")]


LOOKUP = """\
SELECT ?item ?itemLabel ?url
  (GROUP_CONCAT(DISTINCT STRAFTER(STR(?class), "/entity/"); separator=" ") AS ?classes)
  (SAMPLE(?dissolved) AS ?end)
WHERE {
  VALUES ?url { %s }
  ?item wdt:P856 ?url .
  OPTIONAL { ?item wdt:P31 ?class }
  OPTIONAL { ?item wdt:P576 ?dissolved }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul,es,fr,de,pt,it,nl,ru,ar,zh,ja" }
}
GROUP BY ?item ?itemLabel ?url
"""


@dataclass
class Candidate:
    qid: str
    label: str | None = None
    classes: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)
    dissolved: str | None = None

    def data(self) -> dict[str, Any]:
        return {"label": self.label, "classes": sorted(self.classes), "official_websites": sorted(self.urls),
                **({"dissolved": self.dissolved} if self.dissolved else {})}


def parse_lookup(body: Any) -> Iterator[tuple[str, Candidate]]:
    """(domain key, candidate) for each row of a :data:`LOOKUP` result."""
    for row in (body.get("results") or {}).get("bindings", []):
        qid = row["item"]["value"].removeprefix(ENTITY)
        url = row["url"]["value"]
        try:
            key = normalize(url).key
        except InvalidDomain:
            continue
        label = (row.get("itemLabel") or {}).get("value")
        yield key, Candidate(
            qid, None if label == qid else label,
            {c for c in (row.get("classes") or {}).get("value", "").split() if c}, {url},
            (row.get("end") or {}).get("value"),
        )


def decide(role: str, candidates: Iterable[Candidate]) -> tuple[str, str | None, list[str]]:
    """(decision, qid, qualifying candidates) for one role.

    >>> site = Candidate("Q1", classes={"Q17232649"})
    >>> paper = Candidate("Q2", classes={"Q11032", "Q17232649"})
    >>> decide("website", [site, paper])
    ('matched', 'Q1', ['Q1'])
    >>> decide("publication", [site, paper])
    ('matched', 'Q2', ['Q2'])
    >>> decide("publication", [paper, Candidate("Q3", classes={"Q43229"})])
    ('ambiguous', None, ['Q2', 'Q3'])
    >>> decide("website", [paper])
    ('none', None, [])
    """
    if role == "website":
        ok = [c for c in candidates if c.classes & WEBSITE_CLASSES and not c.classes & PUBLICATION_CLASSES]
    else:
        ok = [c for c in candidates if c.classes & PUBLICATION_CLASSES]
    qids = sorted({c.qid for c in ok})
    if len(qids) == 1:
        return "matched", qids[0], qids
    return ("ambiguous" if qids else "none"), None, qids


@dataclass
class MatchResult:
    sites: int = 0
    failed: int = 0
    """Sites whose lookup failed; left undecided for the next run."""
    entities: int = 0
    decisions: dict[str, dict[str, int]] = field(default_factory=lambda: defaultdict(dict))


def _hash(data: dict) -> str:
    return hashlib.sha1(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def match(engine: Engine, client: PoliteClient, *, redo: bool = False, limit: int | None = None) -> MatchResult:
    """Match promoted sites (those without a decision, or all with ``redo``) to Wikidata."""
    result = MatchResult()
    with engine.connect() as conn:
        sql = """
            SELECT s.id, s.domain_key FROM news_site s
            WHERE s.promoted_at IS NOT NULL
        """
        if not redo:
            sql += " AND NOT EXISTS (SELECT 1 FROM news_wd_match m WHERE m.site_id = s.id)"
        sql += " ORDER BY s.id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        sites = conn.execute(text(sql)).all()
    for start in range(0, len(sites), BATCH):
        batch = sites[start:start + BATCH]
        try:
            found = _lookup(client, [s.domain_key for s in batch])
        except FetchError as exc:
            # Left undecided: the next run tries these sites again.
            log.warning("Wikidata lookup failed for %d site(s): %s", len(batch), exc)
            result.failed += len(batch)
            continue
        _from_listings(engine, [s.id for s in batch], found)
        _store(engine, batch, found, result)
        result.sites += len(batch)
        if start and start % (BATCH * 100) == 0:
            log.info("Matched %d of %d sites", start, len(sites))
    return result


def _lookup(client: PoliteClient, keys: list[str]) -> dict[str, dict[str, Candidate]]:
    values = " ".join(f"<{u}>" for k in keys for u in url_forms(k))
    body = client.get_json(WIKIDATA_SPARQL, params={"query": LOOKUP % values, "format": "json"},
                           headers={"Accept": "application/sparql-results+json"})
    found: dict[str, dict[str, Candidate]] = defaultdict(dict)
    for key, cand in parse_lookup(body):
        have = found[key].get(cand.qid)
        if have:
            have.classes |= cand.classes
            have.urls |= cand.urls
        else:
            found[key][cand.qid] = cand
    return found


def _from_listings(engine: Engine, site_ids: list[int], found: dict[str, dict[str, Candidate]]) -> None:
    """Add news-wikidata listings on the same domain: official websites with a path aren't found by URL."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT l.domain_key, l.raw->>'qid' AS qid, l.name, l.labels
            FROM news_listing l
            WHERE l.source = 'news-wikidata' AND l.site_id = ANY(CAST(:ids AS bigint[]))
        """), {"ids": site_ids}).all()
    for r in rows:
        if not r.qid:
            continue
        cand = found[r.domain_key].setdefault(r.qid, Candidate(r.qid, r.name))
        cand.classes |= set((r.labels or {}).get("classes", []))
        if not cand.dissolved and (r.labels or {}).get("dissolved"):
            cand.dissolved = r.labels["dissolved"]


def _store(engine: Engine, sites: list, found: dict[str, dict[str, Candidate]], result: MatchResult) -> None:
    now = datetime.now(UTC)
    entities = {c.qid: c for cands in found.values() for c in cands.values()}
    with engine.begin() as conn:
        for cand in entities.values():
            data = cand.data()
            stmt = pg_insert(news_wd_entity).values(qid=cand.qid, data_hash=_hash(data), data=data,
                                                     first_retrieved=now, last_retrieved=now)
            conn.execute(stmt.on_conflict_do_update(index_elements=["qid", "data_hash"],
                                                    set_={"last_retrieved": now}))
        result.entities += len(entities)
        for site in sites:
            cands = list(found.get(site.domain_key, {}).values())
            for role in ("website", "publication"):
                decision, qid, qids = decide(role, cands)
                if decision == "none":
                    qids = sorted(c.qid for c in cands)  # every item on the domain, for review
                stmt = pg_insert(news_wd_match).values(site_id=site.id, role=role, qid=qid, decision=decision,
                                                       candidates=qids, rule=f"p856-unique-{role}",
                                                       decided_at=now)
                conn.execute(stmt.on_conflict_do_update(
                    index_elements=["site_id", "role"],
                    set_={"qid": qid, "decision": decision, "candidates": qids, "rule": stmt.excluded.rule,
                          "decided_at": now},
                ))
                counts = result.decisions[role]
                counts[decision] = counts.get(decision, 0) + 1


# --- places -----------------------------------------------------------------

FIPS_QUERY = """\
SELECT ?item ?code ?itemLabel (SAMPLE(?iso) AS ?iso2) WHERE {
  VALUES ?code { %s }
  ?item wdt:P901 ?code .
  OPTIONAL { ?item wdt:P297 ?iso }
  FILTER NOT EXISTS { ?item wdt:P576 [] }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
}
GROUP BY ?item ?code ?itemLabel
"""


def pick_place(rows: list[dict[str, str | None]]) -> dict[str, str | None] | None:
    """The one place for a code: the only item, or the only one with an ISO 3166 code.

    >>> pick_place([{"qid": "Q1", "iso": None}, {"qid": "Q2", "iso": "SN"}])["qid"]
    'Q2'
    >>> pick_place([{"qid": "Q1", "iso": "AA"}, {"qid": "Q2", "iso": "BB"}]) is None
    True
    """
    if len(rows) == 1:
        return rows[0]
    with_iso = [r for r in rows if r.get("iso")]
    return with_iso[0] if len(with_iso) == 1 else None


def resolve_places(engine: Engine, client: PoliteClient) -> tuple[int, int]:
    """Map GDELT's FIPS 10-4 country codes to Wikidata (P901). Returns (codes resolved, codes left)."""
    with engine.connect() as conn:
        codes = conn.execute(text("""
            SELECT DISTINCT jsonb_array_elements_text(labels->'country_fips') AS code
            FROM news_listing WHERE labels ? 'country_fips'
        """)).scalars().all()
    if not codes:
        return 0, 0
    body = client.get_json(WIKIDATA_SPARQL,
                           params={"query": FIPS_QUERY % " ".join(json.dumps(c) for c in sorted(codes)),
                                   "format": "json"},
                           headers={"Accept": "application/sparql-results+json"})
    by_code: dict[str, list[dict[str, str | None]]] = defaultdict(list)
    for row in (body.get("results") or {}).get("bindings", []):
        by_code[row["code"]["value"]].append({
            "qid": row["item"]["value"].removeprefix(ENTITY),
            "label": (row.get("itemLabel") or {}).get("value"),
            "iso": (row.get("iso2") or {}).get("value"),
        })
    now = datetime.now(UTC)
    resolved = 0
    with engine.begin() as conn:
        for code in codes:
            place = pick_place(by_code.get(code, []))
            resolved += place is not None
            stmt = pg_insert(news_place).values(scheme="fips", code=code, qid=place and place["qid"],
                                                label=place and place["label"], retrieved_at=now)
            conn.execute(stmt.on_conflict_do_update(
                index_elements=["scheme", "code"],
                set_={"qid": stmt.excluded.qid, "label": stmt.excluded.label, "retrieved_at": now},
            ))
    return resolved, len(codes) - resolved

"""What World News wants on Librarybase, entity by entity.

Entities are named by *keys*, resolved to Librarybase ids only at export time:

* ``site:<domain key>``: a website item (P19 container), one per promoted site.
* ``wd:<QID>``: a stub item for a Wikidata entity, linked to it by P1. Publications
  (P19 container), publishers and owners (P19 person or organization), classes,
  places, and sources such as GDELT.
* ``lb:<QID>``: an existing Librarybase item used as is (Q2 Wikidata).
* ``prop:<name>``: a property World News created (see :data:`PROPERTIES`).

Every statement is attributed to where it came from: **stated in** the source
(Wikidata, GDELT), the **reference URL** of the exact record, and the date it
was **retrieved**; the source's own wording, where it was mapped, goes in
**label in source**. What the checker saw is referenced by the URL it fetched
and when. No statement cites a dataset item.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Connection, text

from ..librarybase import ids
from ..librarybase.wb import DataValue, Statement, day, item, string, text as mono_text, value_key

# --- properties ---------------------------------------------------------------

PROPERTIES: dict[str, tuple[str, str, str]] = {
    # name: (datatype, English label, English description)
    "stated_in": ("wikibase-item", "stated in", "source a statement was taken from; use in references"),
    "classified_as": ("wikibase-item", "classified as",
                      "class or category a named source assigns to this item; reference that source"),
    "label_in_source": ("string", "label in source",
                        "the source's own wording for a value that was mapped; use in references"),
    "published_by": ("wikibase-item", "published by",
                     "publication or organization responsible for this website or publication"),
    "place_served": ("wikibase-item", "place served", "place a source says this outlet serves or is published in"),
    "redirects_to": ("string", "redirects to", "host this website's home page redirected to when it was checked"),
    "feed_url": ("url", "feed URL", "RSS or Atom feed linked from this website's home page"),
    "news_sitemap_url": ("url", "news sitemap URL", "news sitemap named in this website's robots.txt"),
    # Added 2026-12-15: what the sites themselves say, nothing from a Wikibase.
    "sitemap_url": ("url", "sitemap URL", "sitemap named in this website's robots.txt"),
    "home_page_title": ("string", "home page title", "text of the <title> element of this website's home page"),
    "generator": ("string", "generator", "software this website's home page names in a generator meta tag"),
    "bot_wall": ("string", "bot wall", "bot-protection service that answered for this website when it was checked"),
    "disallows_crawler": ("string", "disallows crawler",
                          "AI crawler, by user-agent token, that this website's robots.txt keeps out of the whole site"),
    "schema_org_type": ("string", "schema.org type",
                        "schema.org type this website's structured data gives its publisher"),
    "same_as_url": ("url", "same as URL",
                    "page this website's structured data says represents the same publisher (schema.org sameAs)"),
    "logo_url": ("url", "logo URL", "logo this website's structured data gives for its publisher"),
    "policy_url": ("url", "publishing policy URL",
                   "policy page this website's structured data names; label in source gives the schema.org property"),
}
"""The properties World News creates on Librarybase (the first eight approved 2026-12-14). Existing
ones are used as they are: P1, P19, P35, P41, P45, P49, P61, P64, P65, P72, P74."""

KNOWN_PROPERTIES: dict[str, str] = {
    "stated_in": "P79",  # created 2026-12-14 for the EveryMediaWiki references; shared
}
"""Properties that exist already, by id: search lags behind new properties, so a lookup by label
right after one was made would miss it and create a duplicate. Each is checked by id first."""

STATED_IN, CLASSIFIED_AS, LABEL_IN_SOURCE = "prop:stated_in", "prop:classified_as", "prop:label_in_source"
PUBLISHED_BY, PLACE_SERVED, REDIRECTS_TO = "prop:published_by", "prop:place_served", "prop:redirects_to"
FEED_URL, NEWS_SITEMAP_URL, SITEMAP_URL = "prop:feed_url", "prop:news_sitemap_url", "prop:sitemap_url"
HOME_PAGE_TITLE, GENERATOR, BOT_WALL = "prop:home_page_title", "prop:generator", "prop:bot_wall"
DISALLOWS_CRAWLER, SCHEMA_ORG_TYPE = "prop:disallows_crawler", "prop:schema_org_type"
SAME_AS_URL, LOGO_URL, POLICY_URL = "prop:same_as_url", "prop:logo_url", "prop:policy_url"
BOT_WALL_NAMES = {"cloudflare": "Cloudflare", "datadome": "DataDome", "akamai": "Akamai",
                  "incapsula": "Imperva Incapsula", "perimeterx": "PerimeterX", "distil": "Distil Networks",
                  "sucuri": "Sucuri", "siteground": "SiteGround"}
"""How the checker's bot-wall names are written on Librarybase."""
MAX_URL = 500
"""Librarybase's limit on URL values."""
URL_FORBIDDEN = frozenset('[]<>{}|\\^`"\ufffd')
LANGUAGE_CODE, ISSN_L, REFERENCE_URL = "P49", "P61", "P64"

# --- fixed entities -----------------------------------------------------------

LB_WIKIDATA = "lb:Q2"
GDELT = "wd:Q18357239"
WEBSITE_CLASS = "wd:Q35127"
SOURCE_ENTITY = {"news-wikidata": LB_WIKIDATA, "news-gdelt": GDELT}
"""Who each source is: the item a statement taken from it is stated in."""
SOURCE_SITES = {GDELT: ("gdeltproject.org", "https://www.gdeltproject.org/")}

TYPE_CONTAINER = ids.TYPE_WIKI  # Q414: journals, newspapers, websites
TYPE_ORGANIZATION = "Q416"

# --- values that may name other entities ----------------------------------------

V = tuple
"""A value: ("item", key), ("string", s) or ("text", s, language)."""


@dataclass
class Ref:
    stated_in: str | None = None
    url: str | None = None
    retrieved: datetime | None = None
    label: str | None = None

    def keys(self) -> list[str]:
        return [self.stated_in] if self.stated_in else []


@dataclass
class Want:
    prop: str
    value: V
    qualifiers: tuple[tuple[str, V], ...] = ()
    refs: tuple[Ref, ...] = ()

    def keys(self) -> list[str]:
        out = [self.value[1]] if self.value[0] == "item" else []
        out += [v[1] for _, v in self.qualifiers if v[0] == "item"]
        out += [k for r in self.refs for k in r.keys()]
        return out


@dataclass
class EntitySpec:
    key: str
    kind: str
    label: str | None
    description: str
    wants: list[Want] = field(default_factory=list)
    match_values: list[tuple[str, str]] = field(default_factory=list)
    """(property, value key) pairs that identify the entity: P72 domain, P1 link."""

    def deps(self) -> set[str]:
        return {k for w in self.wants for k in w.keys() if k != self.key}

    def add(self, prop: str, value: V, *refs: Ref, qualifiers: tuple = ()) -> None:
        for w in self.wants:  # one statement per value: references merge
            if w.prop == prop and w.value == value and w.qualifiers == qualifiers:
                w.refs = w.refs + tuple(r for r in refs if r not in w.refs)
                return
        self.wants.append(Want(prop, value, qualifiers, tuple(refs)))


# --- resolving keys to Librarybase ids ------------------------------------------

Resolver = Callable[[str], str | None]


class Unresolved(LookupError):
    pass


def render(spec: EntitySpec, resolve: Resolver, languages: Collection[str] | None = None) -> list[Statement]:
    """``spec``'s statements with Librarybase ids. A statement whose value can't be resolved
    is left out; a reference whose source can't be is left out too."""
    out: list[Statement] = []
    for w in spec.wants:
        try:
            prop = _prop(w.prop, resolve)
            value = _value(w.value, resolve, languages)
            quals = tuple((_prop(p, resolve), _value(v, resolve, languages)) for p, v in w.qualifiers)
        except Unresolved:
            continue
        refs = []
        for r in w.refs:
            try:
                refs.append(_ref(r, resolve))
            except Unresolved:
                continue
        out.append(Statement(prop, value, quals, tuple(refs)))
    return out


def _prop(name: str, resolve: Resolver) -> str:
    if not name.startswith("prop:"):
        return name
    pid = resolve(name)
    if pid is None:
        raise Unresolved(name)
    return pid


def _value(v: V, resolve: Resolver, languages: Collection[str] | None) -> DataValue:
    if v[0] == "item":
        qid = resolve(v[1])
        if qid is None:
            raise Unresolved(v[1])
        return item(qid)
    if v[0] == "string":
        return string(v[1])
    if v[0] == "text":
        lang = v[2] if languages is None or v[2] in languages else "und"
        return mono_text(v[1], lang)
    if v[0] == "time":
        return day(v[1])
    raise ValueError(f"unknown value {v!r}")


def _ref(r: Ref, resolve: Resolver) -> tuple:
    snaks = []
    if r.stated_in:
        qid = resolve(r.stated_in)
        if qid is None:
            raise Unresolved(r.stated_in)
        snaks.append((_prop(STATED_IN, resolve), item(qid)))
    if r.url:
        snaks.append((REFERENCE_URL, string(r.url)))
    if r.label:
        snaks.append((_prop(LABEL_IN_SOURCE, resolve), string(r.label)))
    if r.retrieved:
        snaks.append((ids.RETRIEVED, day(r.retrieved)))
    return tuple(snaks)


def digest(spec: EntitySpec, statements: Iterable[Statement]) -> str:
    """What an unchanged entity hashes to: label, description, values and qualifiers (not
    references, whose dates move)."""
    body = [spec.label, spec.description, sorted(json.dumps(s.signature(), default=str) for s in statements)]
    return hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()


def wikidata_url(qid: str) -> str:
    return f"http://www.wikidata.org/entity/{qid}"


def wikidata_ref(qid: str, retrieved: datetime | None, label: str | None = None) -> Ref:
    return Ref(LB_WIKIDATA, f"https://www.wikidata.org/wiki/{qid}", retrieved, label)


# --- loading what the collector knows -------------------------------------------


@dataclass
class Model:
    specs: dict[str, EntitySpec] = field(default_factory=dict)

    def get(self, key: str, kind: str, label: str | None, description: str) -> EntitySpec:
        spec = self.specs.get(key)
        if spec is None:
            spec = self.specs[key] = EntitySpec(key, kind, label, description)
        return spec

    def by_kind(self) -> dict[str, list[EntitySpec]]:
        out: dict[str, list[EntitySpec]] = defaultdict(list)
        for s in self.specs.values():
            out[s.kind].append(s)
        return out


KIND_ORDER = ("source", "class", "place", "organization", "publication", "website")
"""Created in this order, so the items a statement points at exist first."""


def load(conn: Connection, site_ids: Collection[int] | None = None) -> Model:
    """Every entity the promoted sites (or ``site_ids``) need, with their statements."""
    model = Model()
    sites = conn.execute(text("""
        SELECT s.id, s.domain, s.domain_key, s.status, s.status_changed_at, s.last_checked_at
        FROM news_site s
        WHERE s.promoted_at IS NOT NULL AND s.status IN ('online', 'defunct')
          AND EXISTS (SELECT 1 FROM news_listing l WHERE l.site_id = s.id)
          AND (CAST(:ids AS bigint[]) IS NULL OR s.id = ANY(CAST(:ids AS bigint[])))
        ORDER BY s.id
    """), {"ids": list(site_ids) if site_ids else None}).all()
    if not sites:
        return model
    sid = [s.id for s in sites]
    listings = defaultdict(list)
    for r in conn.execute(text("""
        SELECT site_id, source, source_id, name, labels, record_url, raw, last_seen
        FROM news_listing WHERE site_id = ANY(CAST(:ids AS bigint[])) ORDER BY source, source_id
    """), {"ids": sid}):
        listings[r.site_id].append(r)
    observed: dict[int, dict[str, Any]] = defaultdict(dict)
    seen_at: dict[int, dict[str, datetime]] = defaultdict(dict)
    for r in conn.execute(text("""
        SELECT site_id, key, value, last_confirmed FROM news_observation
        WHERE valid_to IS NULL AND site_id = ANY(CAST(:ids AS bigint[]))
    """), {"ids": sid}):
        observed[r.site_id][r.key] = r.value
        seen_at[r.site_id][r.key] = r.last_confirmed
    last_check = {r.site_id: r for r in conn.execute(text("""
        SELECT DISTINCT ON (site_id) site_id, url, final_url, checked_at, outcome, detail FROM news_check_log
        WHERE site_id = ANY(CAST(:ids AS bigint[])) AND outcome IN ('answered', 'blocked', 'failed')
        ORDER BY site_id, checked_at DESC
    """), {"ids": sid})}
    last_answer = {r.site_id: r for r in conn.execute(text("""
        SELECT DISTINCT ON (site_id) site_id, url, final_url, checked_at FROM news_check_log
        WHERE site_id = ANY(CAST(:ids AS bigint[])) AND outcome = 'answered'
        ORDER BY site_id, checked_at DESC
    """), {"ids": sid})}
    matches: dict[int, dict[str, str]] = defaultdict(dict)
    for r in conn.execute(text("""
        SELECT site_id, role, qid FROM news_wd_match
        WHERE decision = 'matched' AND site_id = ANY(CAST(:ids AS bigint[]))
    """), {"ids": sid}):
        matches[r.site_id][r.role] = r.qid
    places = dict(conn.execute(text("SELECT code, qid FROM news_place WHERE scheme = 'fips' AND qid IS NOT NULL")).all())
    entities = _wd_entities(conn)

    for s in sites:
        _website(model, s, listings[s.id], observed[s.id], seen_at[s.id], last_check.get(s.id),
                 last_answer.get(s.id), matches[s.id], places, entities)

    pubs = {m["publication"] for m in matches.values() if "publication" in m}
    wd_listings = defaultdict(list)
    if pubs:
        for r in conn.execute(text("""
            SELECT raw->>'qid' AS qid, name, labels, record_url, last_seen, domain_key, url, raw FROM news_listing
            WHERE source = 'news-wikidata' AND raw->>'qid' = ANY(CAST(:q AS text[]))
        """), {"q": sorted(pubs)}):
            wd_listings[r.qid].append(r)
    for qid in sorted(pubs, key=lambda q: int(q[1:])):
        _publication(model, qid, wd_listings.get(qid, []), entities.get(qid), matches)

    # Stubs every statement points at: classes, places, organizations, sources.
    for spec in list(model.specs.values()):
        for key in spec.deps():
            if key.startswith("wd:") and key not in model.specs:
                _stub(model, key, entities.get(key[3:]))
    return model


def _wd_entities(conn: Connection) -> dict[str, dict]:
    """The latest data read from Wikidata for each item: what matching read, merged with
    labels read for stubs."""
    out: dict[str, dict] = {}
    for r in conn.execute(text("""
        SELECT qid, data, last_retrieved FROM news_wd_entity ORDER BY qid, last_retrieved
    """)):
        merged = out.setdefault(r.qid, {})
        merged.update({k: v for k, v in r.data.items() if v not in (None, [], "")})
        merged["retrieved"] = r.last_retrieved
    return out


MAX_STRING = 400
"""Librarybase's limit on string and monolingual text values (and 500 on URLs)."""
MAX_NAME = 250
"""A site name longer than this is a keyword list, not a name (some reach 2,000 characters)."""
GATE_HOSTS = ("accounts.google.com", "cloudflareaccess.com")
GATE_PREFIXES = ("login.", "sso.", "auth.", "consent.")


def is_gate(host: str) -> bool:
    """A sign-in or consent page a check ends on, which is not where the site moved.

    >>> is_gate("unn.cloudflareaccess.com"), is_gate("consent.yahoo.com"), is_gate("rfi.fr")
    (True, True, False)
    """
    return host.startswith(GATE_PREFIXES) or any(host == g or host.endswith("." + g) for g in GATE_HOSTS)


def _fits(value: str) -> bool:
    return len(value) <= MAX_STRING


def _url_ok(url: str) -> bool:
    """A URL Librarybase will take: http(s), at most :data:`MAX_URL` characters, without whitespace,
    brackets and the like, or the replacement character a misread page leaves.

    >>> [_url_ok(u) for u in ("https://x.example/a", "https://x.example/a b", "ftp://x.example/",
    ...                       "https://x.example/El_Mundo_(Espa\ufffda)", "https://x.example/[1]")]
    [True, False, False, False, False]
    """
    return (len(url) <= MAX_URL and url.startswith(("http://", "https://"))
            and not any(c.isspace() or c in URL_FORBIDDEN for c in url))


def _lang(observed: dict) -> str:
    lang = str(observed.get("html_lang") or "").strip().replace("_", "-").lower()
    return lang.split("-", 1)[0] if lang else "und"


def _website(model: Model, s, listings, observed, seen_at, check, answer, match: dict[str, str],
             places: dict[str, str], entities: dict[str, dict]) -> None:
    wd_name = next((l.name for l in listings if l.source == "news-wikidata" and l.name), None)
    site_name = observed.get("site_name") if len(str(observed.get("site_name") or "")) <= MAX_NAME else None
    name = site_name or wd_name or observed.get("title")
    spec = model.get(f"site:{s.domain_key}", "website", (name or s.domain_key)[:250],
                     f"news website at {s.domain_key}")
    spec.match_values.append((ids.DOMAIN_NAME, s.domain_key))
    spec.add(ids.ITEM_TYPE, ("item", f"lb:{TYPE_CONTAINER}"))

    for l in listings:
        ref = Ref(SOURCE_ENTITY.get(l.source), l.record_url, l.last_seen)
        spec.add(ids.DOMAIN_NAME, ("string", s.domain_key), ref)
        if l.source == "news-gdelt":
            labels = l.labels or {}
            for code, country in zip(labels.get("country_fips", []), labels.get("country", []), strict=False):
                if code in places:
                    spec.add(PLACE_SERVED, ("item", f"wd:{places[code]}"),
                             Ref(GDELT, l.record_url, l.last_seen, f"{code} {country}".strip()))

    home = answer.url if answer else None
    seen_url = home
    if answer is not None and answer.final_url and _fits(answer.final_url) \
            and not is_gate(urlsplit(answer.final_url).hostname or ""):
        seen_url = answer.final_url
    checked = (lambda key: Ref(None, seen_url, seen_at.get(key) or (answer.checked_at if answer else None)))
    if answer is not None:
        spec.add(CLASSIFIED_AS, ("item", WEBSITE_CLASS), Ref(None, home, answer.checked_at))
    if name and site_name:
        spec.add(ids.TITLE, ("text", name, _lang(observed)), checked("site_name"))
    if observed.get("html_lang"):
        spec.add(LANGUAGE_CODE, ("string", str(observed["html_lang"])), checked("html_lang"))
    for url in filter(_fits, observed.get("feeds") or []):
        spec.add(FEED_URL, ("string", url), checked("feeds"))
    for url in filter(_fits, observed.get("news_sitemaps") or []):
        spec.add(NEWS_SITEMAP_URL, ("string", url), checked("news_sitemaps"))
    if (final := observed.get("final_host")) and final != s.domain_key and not is_gate(final):
        spec.add(REDIRECTS_TO, ("string", final), checked("final_host"))
    news_maps = set(observed.get("news_sitemaps") or [])
    for url in observed.get("sitemaps") or []:
        if url not in news_maps and _url_ok(url):
            spec.add(SITEMAP_URL, ("string", url), checked("sitemaps"))
    if (title := str(observed.get("title") or "")) and _fits(title):
        spec.add(HOME_PAGE_TITLE, ("string", title), checked("title"))
    for gen in observed.get("generators") or []:
        spec.add(GENERATOR, ("string", gen), checked("generators"))
    for crawler in observed.get("ai_crawlers_blocked") or []:
        robots = f"{urlsplit(seen_url).scheme}://{urlsplit(seen_url).netloc}/robots.txt" if seen_url else None
        spec.add(DISALLOWS_CRAWLER, ("string", crawler),
                 Ref(None, robots, seen_at.get("ai_crawlers_blocked")))
    for t in observed.get("schema_types") or []:
        spec.add(SCHEMA_ORG_TYPE, ("string", t), checked("schema_types"))
    for url in observed.get("same_as") or []:
        if _url_ok(url):
            spec.add(SAME_AS_URL, ("string", url), checked("same_as"))
    for url in observed.get("logos") or []:
        if _url_ok(url):
            spec.add(LOGO_URL, ("string", url), checked("logos"))
    for key, url in observed.get("policies") or []:
        if _url_ok(url):
            spec.add(POLICY_URL, ("string", url), Ref(None, seen_url, seen_at.get("policies"), key))
    if check is not None and check.outcome == "blocked" and (check.detail or "").startswith("bot wall: "):
        wall = check.detail.removeprefix("bot wall: ")
        spec.add(BOT_WALL, ("string", BOT_WALL_NAMES.get(wall, wall)), Ref(None, check.url, check.checked_at))

    if qid := match.get("website"):
        data = entities.get(qid, {})
        spec.add(ids.EXACT_MATCH, ("string", wikidata_url(qid)), wikidata_ref(qid, data.get("retrieved")))
        for cls in data.get("classes", []):
            spec.add(CLASSIFIED_AS, ("item", f"wd:{cls}"), wikidata_ref(qid, data.get("retrieved"), f"P31 {cls}"))
    if qid := match.get("publication"):
        data = entities.get(qid, {})
        spec.add(PUBLISHED_BY, ("item", f"wd:{qid}"), wikidata_ref(qid, data.get("retrieved"), "P856"))

    if s.status in ("online", "defunct") and check is not None:
        spec.add(ids.AVAILABILITY, ("item", f"lb:{ids.STATUS_ITEMS[s.status]}"),
                 Ref(None, check.url, check.checked_at),
                 qualifiers=((ids.START_TIME, ("time", s.status_changed_at)),))


def _publication(model: Model, qid: str, listings, data: dict | None, matches) -> None:
    data = data or {}
    name = next((l.name for l in listings if l.name), None) or data.get("label")
    domain = next((l.domain_key for l in listings if l.domain_key), None)
    where = f"news publication at {domain}" if domain else f"news publication (Wikidata {qid})"
    spec = model.get(f"wd:{qid}", "publication", name[:250] if name else None, where)
    spec.match_values.append((ids.EXACT_MATCH, value_key(string(wikidata_url(qid)))))
    spec.add(ids.ITEM_TYPE, ("item", f"lb:{TYPE_CONTAINER}"))
    spec.add(ids.EXACT_MATCH, ("string", wikidata_url(qid)))
    retrieved = max((l.last_seen for l in listings), default=data.get("retrieved"))
    ref = lambda label=None: wikidata_ref(qid, retrieved, label)  # noqa: E731
    labels: dict[str, list] = defaultdict(list)
    for l in listings:
        for k, v in (l.labels or {}).items():
            if isinstance(v, list):
                labels[k] += [x for x in v if x not in labels[k]]
    classes = labels.get("classes") or data.get("classes") or []
    for cls in classes:
        spec.add(CLASSIFIED_AS, ("item", f"wd:{cls}"), ref(f"P31 {cls}"))
    urls = sorted({u for l in listings for u in (l.raw or {}).get("urls", [])} | set(data.get("official_websites", [])))
    for url in urls:
        spec.add(ids.OFFICIAL_WEBSITE, ("string", url), ref())
    for key, pid in (("places_of_publication", "P291"), ("countries", "P17")):
        for place in labels.get(key, []):
            spec.add(PLACE_SERVED, ("item", f"wd:{place}"), ref(f"{pid} {place}"))
    for key, pid in (("publishers", "P123"), ("owners", "P127")):
        for org in labels.get(key, []):
            if org != qid:
                spec.add(PUBLISHED_BY, ("item", f"wd:{org}"), ref(f"{pid} {org}"))
    for issn in labels.get("issn_l", []):
        spec.add(ISSN_L, ("string", issn), ref())


def stub_kind(key: str, model: Model) -> str:
    """What a stub is, from the statements that point at it."""
    if key in SOURCE_SITES:
        return "source"
    kinds = set()
    for spec in model.specs.values():
        for w in spec.wants:
            if w.value == ("item", key):
                kinds.add({CLASSIFIED_AS: "class", PLACE_SERVED: "place", PUBLISHED_BY: "organization"}.get(w.prop))
    for kind in ("organization", "class", "place"):
        if kind in kinds:
            return kind
    return "item"


def _stub(model: Model, key: str, data: dict | None) -> None:
    qid = key[3:]
    data = data or {}
    kind = stub_kind(key, model)
    desc = data.get("description") or {"class": "class", "place": "place", "organization": "organization",
                                       "source": "news data source"}.get(kind, "Wikidata entity")
    spec = model.get(key, kind, (data.get("label") or None) and data["label"][:250], desc[:250])
    spec.match_values.append((ids.EXACT_MATCH, value_key(string(wikidata_url(qid)))))
    if kind == "organization":
        spec.add(ids.ITEM_TYPE, ("item", f"lb:{TYPE_ORGANIZATION}"))
    elif kind == "source":
        spec.add(ids.ITEM_TYPE, ("item", f"lb:{TYPE_CONTAINER}"))
        domain, site = SOURCE_SITES[key]
        spec.add(ids.DOMAIN_NAME, ("string", domain))
        spec.add(ids.OFFICIAL_WEBSITE, ("string", site), wikidata_ref(qid, data.get("retrieved")))
        spec.match_values.append((ids.DOMAIN_NAME, domain))
    spec.add(ids.EXACT_MATCH, ("string", wikidata_url(qid)))

"""The Librarybase export: statements built from the tables, the diff rules, and a run
against a fake Librarybase that applies the edits it receives."""

import copy
import itertools
import json
from datetime import UTC, datetime
from urllib.parse import parse_qsl

import httpx
import pytest
from sqlalchemy import select, text, update

from everymediawiki import schema
from everymediawiki.config import Settings
from everymediawiki.conflicts import merge_wikis
from everymediawiki.librarybase import components, desired, ids, owned
from everymediawiki.librarybase.client import EditConflict, LibrarybaseClient, LibrarybaseError
from everymediawiki.librarybase.diff import diff
from everymediawiki.librarybase.export import export, match
from everymediawiki.librarybase.wb import (
    Statement, day, item, reference, snak_group, string, value_key, written_by_exporter,
)
from everymediawiki.merge import merge
from everymediawiki.sources import Listing
from everymediawiki.sync import upsert_listings

T0 = datetime(2026, 12, 1, tzinfo=UTC)
T1 = datetime(2026, 12, 10, tzinfo=UTC)
EXT_MAP = {"page:Extension:ParserFunctions": "Q900", "name:extension:parserfunctions": "Q900",
           "name:skin:vector": "Q901", "page:Extension:Cite": "Q902"}


def record(**kw):
    base = dict(
        id=7, status="online", status_changed_at=T0, last_checked_at=T1, last_success_at=T1,
        api_url="https://x.example/w/api.php", site_name="X Wiki",
        domains=[{"domain": "www.x.example", "domain_key": "x.example", "path": "", "learned_from": "wikiapiary",
                  "last_seen": T0},
                 {"domain": "www.x.example", "domain_key": "x.example", "path": "", "learned_from": "siteinfo",
                  "last_seen": T1}],
        listings=[{"source": "wikiapiary", "source_id": "1", "last_seen": T0,
                   "raw": {"template": {"Internet Archive identifier": "wiki-x_example"}}},
                  {"source": "wikidata", "source_id": "Q42", "last_seen": T0, "raw": {}}],
        facts={"sitename": "X Wiki", "lang": "de", "server": "https://www.x.example", "mw_version": "1.43.1"},
        components=[
            {"kind": "extension", "name": "ParserFunctions", "version": "1.6.0",
             "url": "https://www.mediawiki.org/wiki/Extension:ParserFunctions", "valid_from": T0, "valid_to": None},
            {"kind": "extension", "name": "Cite", "version": None,
             "url": "https://www.mediawiki.org/wiki/Extension:Cite", "valid_from": T0, "valid_to": T1},
            {"kind": "skin", "name": "Vector", "version": None, "url": None, "valid_from": T0, "valid_to": None},
            {"kind": "extension", "name": "MyPrivateThing", "version": "1", "url": None,
             "valid_from": T0, "valid_to": None},
        ],
    )
    base.update(kw)
    return desired.WikiRecord(**base)


def by_prop(want):
    out = {}
    for s in want.statements:
        out.setdefault(s.prop, []).append(s)
    return out


# --- components ---

def test_component_keys_prefer_the_mediawiki_org_page():
    assert components.keys("extension", "Page Forms", "https://www.mediawiki.org/wiki/Extension:Page_Forms") == [
        "page:Extension:Page Forms", "name:extension:pageforms"]
    assert components.resolve({"name:extension:pageforms": "Q1"}, "extension", "PageForms", None) == "Q1"
    assert components.page_title("https://www.mediawiki.org/wiki/Parsoid") is None


@pytest.mark.postgres
def test_import_components_maps_pages_and_names(engine):
    n = components.import_map(engine, [
        {"qid": "Q5", "kind": "extension", "page": "Extension:Page Forms", "names": ["Page Forms", "PageForms"]},
        {"qid": "Q6", "kind": "skin", "page": None, "names": ["FandomDesktop"]},
    ])
    assert n == 3  # the two names fold to one key
    assert components.load_map(engine) == {
        "page:Extension:Page Forms": "Q5", "name:extension:pageforms": "Q5", "name:skin:fandomdesktop": "Q6"}
    assert components.import_map(engine, [{"qid": "Q9", "kind": "skin", "names": ["FandomDesktop"]}]) == 0


# --- desired statements ---

def test_build_cites_each_source():
    want = desired.build(record(), EXT_MAP, languages={"de", "en", "und"})
    s = by_prop(want)
    assert want.label == "X Wiki" and want.description == "MediaWiki wiki at x.example"
    assert [x.key for x in s[ids.DOMAIN_NAME]] == ["x.example"]
    refs = [{p: value_key(v) for p, v in r} for r in s[ids.DOMAIN_NAME][0].references]
    assert refs == [
        {ids.REFERENCE_URL: "x.example/w/api.php?action=query&meta=siteinfo&siprop=general",
         ids.RETRIEVED: value_key(day(T1))},
        {ids.STATED_IN: ids.WIKIAPIARY, ids.REFERENCE_URL: "wikiapiary.com/w/index.php?curid=1",
         ids.RETRIEVED: value_key(day(T0))},
    ]
    p1 = dict(s[ids.EXACT_MATCH][0].references[0])
    assert value_key(p1[ids.STATED_IN]) == ids.WIKIDATA
    assert p1[ids.REFERENCE_URL]["value"] == "http://www.wikidata.org/entity/Q42"
    assert ids.STATED_IN not in dict(s[ids.AVAILABILITY][0].references[0])  # a check: its URL is enough
    assert s[ids.OFFICIAL_WEBSITE][0].value["value"] == "https://www.x.example"
    assert s[ids.TITLE][0].value["value"] == {"text": "X Wiki", "language": "de"}
    assert s[ids.MEDIAWIKI_VERSION][0].value["value"] == "1.43.1"
    assert s[ids.EXACT_MATCH][0].value["value"] == "http://www.wikidata.org/entity/Q42"
    assert s[ids.INTERNET_ARCHIVE_ID][0].value["value"] == "wiki-x_example"
    assert s[ids.AVAILABILITY][0].key == ids.STATUS_ITEMS["online"]
    assert ids.HOST not in s and ids.DATABASE_CODE not in s
    uses = {(u.prop, u.qid): u for u in want.uses}
    assert uses[(ids.USES_EXTENSION, "Q900")].version == "1.6.0"
    assert uses[(ids.USES_EXTENSION, "Q902")].ended == T1
    assert uses[(ids.USES_SKIN, "Q901")].ended is None
    assert len(uses) == 3  # MyPrivateThing has no item
    ext_ref = dict(uses[(ids.USES_EXTENSION, "Q900")].references[0])
    assert ext_ref[ids.REFERENCE_URL]["value"].endswith("siprop=extensions")


def test_build_host_dbname_path_and_unknown_language():
    rec = record(
        domains=[{"domain": "memory-alpha.fandom.com", "domain_key": "memory-alpha.fandom.com", "path": "/de",
                  "learned_from": "siteinfo", "last_seen": T1}],
        listings=[{"source": "miraheze", "source_id": "xwiki", "last_seen": T0, "raw": {}}],
        facts={"sitename": "MA", "lang": "xx-weird", "server": "https://memory-alpha.fandom.com"},
    )
    s = by_prop(desired.build(rec, {}, languages={"de"}))
    assert s[ids.DOMAIN_NAME][0].key == "memory-alpha.fandom.com/de"
    assert s[ids.OFFICIAL_WEBSITE][0].value["value"] == "https://memory-alpha.fandom.com/de"
    assert s[ids.HOST][0].key == ids.MIRAHEZE  # the farm's own listing wins over the domain
    assert s[ids.DATABASE_CODE][0].key == "xwiki"
    host_ref = dict(s[ids.HOST][0].references[0])
    assert value_key(host_ref[ids.STATED_IN]) == ids.META_MIRAHEZE
    assert "wdwikis=xwiki" in host_ref[ids.REFERENCE_URL]["value"]
    assert s[ids.TITLE][0].value["value"]["language"] == "und"


def test_locations_others_name_are_left_out_when_the_wiki_reports_its_own():
    rec = record(domains=[
        {"domain": "en.wikipedia.org", "domain_key": "en.wikipedia.org", "path": "", "learned_from": "wikimedia",
         "last_seen": T0},
        {"domain": "wikipedia.org", "domain_key": "wikipedia.org", "path": "", "learned_from": "wikidata",
         "last_seen": T0},
    ], listings=[{"source": "wikidata", "source_id": "Q52", "last_seen": T0, "raw": {}},
                 {"source": "wikidata", "source_id": "Q60#wikipedia.org", "last_seen": T0, "raw": {}}])
    s = by_prop(desired.build(rec, {}))
    assert [x.key for x in s[ids.DOMAIN_NAME]] == ["en.wikipedia.org"]
    # Q60 lists several websites: it is not an exact match for this one.
    assert [x.value["value"] for x in s[ids.EXACT_MATCH]] == ["http://www.wikidata.org/entity/Q52"]
    linked = {"claims": {ids.EXACT_MATCH: [{"id": "x", "mainsnak": {
        "property": ids.EXACT_MATCH, "datavalue": string("http://www.wikidata.org/entity/Q328")}}]}}
    assert ids.EXACT_MATCH not in [c["mainsnak"]["property"] for c in diff(desired.build(rec, {}), linked).claims]


def test_digest_ignores_retrieved_dates():
    a = desired.build(record(), EXT_MAP)
    b = desired.build(record(last_success_at=datetime(2027, 1, 5, tzinfo=UTC),
                             last_checked_at=datetime(2027, 1, 5, tzinfo=UTC)), EXT_MAP)
    assert a.digest() == b.digest()
    c = desired.build(record(facts={**record().facts, "mw_version": "1.44.0"}), EXT_MAP)
    assert c.digest() != a.digest()


# --- diff ---

def entity_from(edit_data, qid="Q1"):
    """What Librarybase would hold after creating an item from ``edit_data``."""
    e = {"id": qid, "lastrevid": 1, "labels": edit_data.get("labels", {}),
         "descriptions": edit_data.get("descriptions", {}), "claims": {}}
    for n, c in enumerate(edit_data.get("claims", [])):
        c = copy.deepcopy(c)
        c["id"] = f"{qid}$c{n}"
        e["claims"].setdefault(c["mainsnak"]["property"], []).append(c)
    return e


def all_ids(entity):
    return set(owned.claim_props(entity))


def test_new_item_gets_everything_and_a_second_diff_nothing():
    want = desired.build(record(), EXT_MAP)
    edit = diff(want, None)
    assert edit.labels == {"en": "X Wiki"} and edit.descriptions == {"en": "MediaWiki wiki at x.example"}
    assert edit.counts["add P76"] == 1 and edit.counts["add P78"] == 1  # Cite has ended: not added
    e = entity_from(edit.data())
    assert not diff(want, e) and not diff(want, e, all_ids(e))


def test_existing_item_keeps_its_own_values():
    entity = {"id": "Q3", "lastrevid": 5, "labels": {"en": {"language": "en", "value": "English Wikipedia"}},
              "claims": {
                  ids.OFFICIAL_WEBSITE: [{"id": "a", "mainsnak": {"property": ids.OFFICIAL_WEBSITE,
                                                                  "datavalue": string("https://en.wikipedia.org")}}],
                  ids.EXACT_MATCH: [{"id": "b", "mainsnak": {"property": ids.EXACT_MATCH,
                                                             "datavalue": string("https://www.wikidata.org/entity/Q42")}}],
                  ids.MEDIAWIKI_VERSION: [{"id": "c", "mainsnak": {"property": ids.MEDIAWIKI_VERSION,
                                                                   "datavalue": string("1.40")}}],
              }}
    edit = diff(desired.build(record(), EXT_MAP), entity)
    assert "en" not in edit.labels and edit.descriptions  # label kept, missing description added
    props = [c["mainsnak"]["property"] for c in edit.claims]
    assert ids.OFFICIAL_WEBSITE not in props       # once: already has one
    assert ids.EXACT_MATCH not in props            # same value, other scheme
    assert ids.MEDIAWIKI_VERSION not in props      # someone else's value: left alone
    assert ids.DOMAIN_NAME in props and ids.API_ENDPOINT in props


def test_latest_value_replaces_ours_and_status_change_ends_ours():
    first = desired.build(record(), EXT_MAP)
    entity = entity_from(diff(first, None).data())
    later = desired.build(record(status="defunct", status_changed_at=T1,
                                 facts={**record().facts, "mw_version": "1.44.0"},
                                 components=[{**record().components[0], "version": "2.0"},
                                             {**record().components[2], "valid_to": T1}]), EXT_MAP)
    assert all("id" not in c for c in diff(later, entity).claims)  # not ours: nothing changed
    edit = diff(later, entity, all_ids(entity))
    changed = {c["id"]: c for c in edit.claims if "id" in c}
    version = next(c for c in changed.values() if c["mainsnak"]["property"] == ids.MEDIAWIKI_VERSION)
    assert version["mainsnak"]["datavalue"]["value"] == "1.44.0"
    ended = next(c for c in changed.values() if c["mainsnak"]["property"] == ids.AVAILABILITY)
    assert ended["qualifiers"][ids.END_TIME][0]["datavalue"] == day(T1)
    added = [c for c in edit.claims if "id" not in c]
    assert [value_key(c["mainsnak"]["datavalue"]) for c in added] == [ids.STATUS_ITEMS["defunct"]]
    pf = next(c for c in changed.values() if c["mainsnak"]["property"] == ids.USES_EXTENSION)
    assert pf["qualifiers"][ids.SOFTWARE_VERSION][0]["datavalue"]["value"] == "2.0"
    skin = next(c for c in changed.values() if c["mainsnak"]["property"] == ids.USES_SKIN)
    assert ids.END_TIME in skin["qualifiers"]  # Vector no longer listed: its use ended


def test_unreachable_is_not_written():
    entity = entity_from(diff(desired.build(record(), EXT_MAP), None).data())
    edit = diff(desired.build(record(status="unreachable", status_changed_at=T1), EXT_MAP), entity, all_ids(entity))
    assert not edit


def test_others_statements_are_never_changed():
    stmt = Statement(ids.AVAILABILITY, item(ids.STATUS_ITEMS["online"]),
                     references=(reference(ids.EVERYMEDIAWIKI, None, None),))  # cites us, but not recorded as ours
    entity = entity_from({"claims": [stmt.claim()]})
    edit = diff(desired.build(record(status="defunct", status_changed_at=T1), EXT_MAP), entity)
    assert all("id" not in c for c in edit.claims)


def legacy_ref(dataset, when=T0):
    snaks = ((ids.STATED_IN_DATASET, item(dataset)),) + (((ids.RETRIEVED, day(when)),) if when else ())
    grouped, order = snak_group(snaks)
    return {"hash": "h", "snaks": grouped, "snaks-order": order}


def legacy_entity(want):
    """An item as the exporter wrote it before 2026-12-14: every reference stated in a dataset."""
    e = entity_from(diff(want, None).data())
    for cs in e["claims"].values():
        for c in cs:
            if c["mainsnak"]["property"] == ids.DOMAIN_NAME:
                c["references"] = [legacy_ref(ids.EVERYMEDIAWIKI, T1), legacy_ref(ids.DATASETS["wikiapiary"])]
            elif c["mainsnak"]["property"] == ids.EXACT_MATCH:
                c["references"] = [legacy_ref(ids.WIKIDATA)]
            elif "references" in c:
                c["references"] = [legacy_ref(ids.EVERYMEDIAWIKI, T1)]
    return e


def refs_of(claim):
    return [{p: [value_key(x["datavalue"]) for x in v] for p, v in r["snaks"].items()} for r in claim["references"]]


def test_old_references_on_our_statements_are_recited_once():
    want = desired.build(record(), EXT_MAP)
    entity = legacy_entity(want)
    ours = owned.infer(entity)
    p19 = {c["id"] for c in entity["claims"][ids.ITEM_TYPE]}
    assert set(ours) == all_ids(entity) - p19  # P19 has no reference to tell by
    edit = diff(want, entity, set(ours))
    assert all("id" in c for c in edit.claims)  # nothing added, nothing removed
    by_prop = {c["mainsnak"]["property"]: c for c in edit.claims}
    assert refs_of(by_prop[ids.DOMAIN_NAME]) == [
        {ids.REFERENCE_URL: ["x.example/w/api.php?action=query&meta=siteinfo&siprop=general"],
         ids.RETRIEVED: [value_key(day(T1))]},
        {ids.STATED_IN: [ids.WIKIAPIARY], ids.REFERENCE_URL: ["wikiapiary.com/w/index.php?curid=1"],
         ids.RETRIEVED: [value_key(day(T0))]},
    ]
    assert refs_of(by_prop[ids.EXACT_MATCH]) == [
        {ids.STATED_IN: [ids.WIKIDATA], ids.REFERENCE_URL: ["www.wikidata.org/entity/Q42"],
         ids.RETRIEVED: [value_key(day(T0))]}]
    assert refs_of(by_prop[ids.USES_EXTENSION])[0][ids.REFERENCE_URL][0].endswith("siprop=extensions")
    assert edit.counts["cite P72"] == 1
    after = copy.deepcopy(entity)
    for c in edit.claims:
        prop = c["mainsnak"]["property"]
        after["claims"][prop] = [c if x["id"] == c["id"] else x for x in after["claims"][prop]]
    assert not diff(want, after, set(ours))


def test_a_change_to_our_statement_also_recites_it():
    entity = legacy_entity(desired.build(record(), EXT_MAP))
    later = desired.build(record(status="defunct", status_changed_at=T1), EXT_MAP)
    edit = diff(later, entity, set(owned.infer(entity)))
    ended = [c for c in edit.claims if "id" in c and c["mainsnak"]["property"] == ids.AVAILABILITY]
    assert len(ended) == 1 and ids.END_TIME in ended[0]["qualifiers"]
    assert ids.STATED_IN_DATASET not in refs_of(ended[0])[0]


def test_only_the_exporters_old_references_are_inferred_and_recited():
    theirs_q2 = {"id": "t1", "mainsnak": {"property": ids.EXACT_MATCH, "datavalue": string("x")},
                 "references": [legacy_ref(ids.WIKIDATA, None)]}  # Q2 without a retrieved date: not our shape
    theirs_extra = {"id": "t2", "mainsnak": {"property": ids.EXACT_MATCH, "datavalue": string("y")},
                    "references": [{"snaks": {**legacy_ref(ids.EVERYMEDIAWIKI)["snaks"],
                                              "P99": [{"datavalue": string("z")}]}}]}
    mixed = {"id": "m", "mainsnak": {"property": ids.DOMAIN_NAME, "datavalue": string("x.example")},
             "references": [legacy_ref(ids.EVERYMEDIAWIKI), legacy_ref("Q5")]}
    assert not written_by_exporter(theirs_q2) and not written_by_exporter(theirs_extra)
    assert written_by_exporter(mixed)
    entity = {"claims": {ids.EXACT_MATCH: [theirs_q2, theirs_extra], ids.DOMAIN_NAME: [mixed]}}
    assert owned.infer(entity) == {"m": ids.DOMAIN_NAME}
    edit = diff(desired.build(record(), EXT_MAP), entity, {"m"})
    (changed,) = [c for c in edit.claims if "id" in c]
    assert changed["id"] == "m" and changed["references"][1] == legacy_ref("Q5")  # another dataset is kept


# --- a fake Librarybase ---

class FakeLibrarybase:
    def __init__(self):
        self.entities: dict[str, dict] = {}
        self.ids = itertools.count(1000)
        self.edits: list[dict] = []
        self.conflict_next = False
        self.created: list[str] = []
        self.properties: dict[str, dict] = {}
        self.omit_claims = False
        """Answer edits without the entity's statements, as an older Wikibase might."""
        self.timeouts: list[str] = []
        """What the next creates do instead of answering: "saved" (time out after saving) or "lost"."""

    def add(self, qid, data):
        e = entity_from(data, qid)
        self.entities[qid] = e
        return e

    def search(self, query):
        """Like Librarybase's: ``haswbstatement:P`` finds items with the property; a value
        (``P=V``) finds nothing, because values are not indexed."""
        prop, _, value = query.removeprefix("haswbstatement:").partition("=")
        return [] if value else [q for q, e in self.entities.items() if e["claims"].get(prop)]

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.method == "POST":
            params.update(parse_qsl(request.content.decode()))
        action = params.get("action")
        if action == "query" and params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"logintoken": "L", "csrftoken": "C"}}})
        if action == "login":
            return httpx.Response(200, json={"login": {"result": "Success", "lgusername": "Bot"}})
        if action == "query" and params.get("meta") == "wbcontentlanguages":
            return httpx.Response(200, json={"query": {"wbcontentlanguages": {"de": {}, "en": {}, "und": {}}}})
        if action == "query" and params.get("list") == "search":
            return httpx.Response(200, json={"query": {"search": [
                {"title": f"Item:{q}"} for q in self.search(params["srsearch"])]}})
        if action == "query" and params.get("list") == "usercontribs":
            return httpx.Response(200, json={"query": {"usercontribs": [
                {"title": f"Item:{q}"} for q in reversed(self.created)]}})
        if action == "wbsearchentities":
            term = params["search"].casefold()
            return httpx.Response(200, json={"search": [
                {"id": p, "label": e["labels"]["en"]["value"], "datatype": e["datatype"]}
                for p, e in self.properties.items() if e["labels"]["en"]["value"].casefold().startswith(term)]})
        if action == "wbeditentity" and params.get("new") == "property":
            data = json.loads(params["data"])
            pid = f"P{900 + len(self.properties)}"
            self.properties[pid] = data
            self.edits.append({"id": None, "data": data})
            return httpx.Response(200, json={"entity": {"id": pid, "lastrevid": 1}})
        if action == "wbgetentities":
            return httpx.Response(200, json={"entities": {
                q: copy.deepcopy(self.entities.get(q, {"id": q, "missing": ""})) for q in params["ids"].split("|")}})
        if action == "wbeditentity":
            if self.conflict_next:
                self.conflict_next = False
                return httpx.Response(200, json={"error": {"code": "editconflict", "info": "conflict"}})
            data = json.loads(params["data"])
            self.edits.append({"id": params.get("id"), "data": data})
            if "new" in params:
                outcome = self.timeouts.pop(0) if self.timeouts else None
                if outcome == "lost":
                    raise httpx.ReadTimeout("slow", request=request)
                e = self.add(f"Q{next(self.ids)}", data)
                self.created.append(e["id"])
                if outcome == "saved":
                    raise httpx.ReadTimeout("slow", request=request)
            else:
                e = self.entities[params["id"]]
                e["lastrevid"] += 1
                for lang, v in data.get("labels", {}).items():
                    e["labels"][lang] = v
                for lang, v in data.get("descriptions", {}).items():
                    e["descriptions"][lang] = v
                for c in data.get("claims", []):
                    prop = c["mainsnak"]["property"]
                    if "id" in c:
                        e["claims"][prop] = [c if x["id"] == c["id"] else x for x in e["claims"][prop]]
                    else:
                        c = {**c, "id": f"{e['id']}$n{len(self.edits)}-{len(e['claims'].get(prop, []))}"}
                        e["claims"].setdefault(prop, []).append(c)
            answer = {"id": e["id"], "lastrevid": e["lastrevid"]}
            if not self.omit_claims:
                answer["claims"] = copy.deepcopy(e["claims"])
            return httpx.Response(200, json={"entity": answer})
        return httpx.Response(400, json={"error": {"code": "unknown", "info": action}})


@pytest.fixture
def lb(monkeypatch):
    monkeypatch.setattr(ids, "STATED_IN", "P999")
    fake = FakeLibrarybase()
    client = LibrarybaseClient("test", "https://lb.test/w/api.php", transport=httpx.MockTransport(fake.handler),
                               sleep=lambda s: None, edit_interval=1.0)
    client.login("Bot@x", "pw")
    yield fake, client
    client.close()


def add_wiki(engine, listing, status="online"):
    with engine.begin() as conn:
        upsert_listings(conn, [listing])
    merge(engine, Settings())
    with engine.begin() as conn:
        wid = conn.execute(select(schema.source_listing.c.wiki_id).where(
            schema.source_listing.c.source == listing.source,
            schema.source_listing.c.source_id == listing.source_id)).scalar_one()
        conn.execute(update(schema.wiki).where(schema.wiki.c.id == wid).values(
            status=status, api_url=f"{listing.site_url}/w/api.php", last_success_at=T1, last_checked_at=T1))
        conn.execute(text("""INSERT INTO wiki_fact (wiki_id, key, value, valid_from, last_confirmed)
            VALUES (:w, 'mw_version', '"1.43.1"', now(), now()), (:w, 'sitename', '"Ex"', now(), now()),
                   (:w, 'server', to_jsonb(CAST(:s AS text)), now(), now())"""),
                     {"w": wid, "s": listing.site_url})
    return wid


@pytest.mark.postgres
def test_export_creates_then_skips_then_updates(engine, lb):
    fake, client = lb
    wid = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    add_wiki(engine, Listing("wikiapiary", "2", site_url="https://down.example"), status="unreachable")

    r = export(engine, client)
    assert [w for w, _ in r.created] == [wid] and not r.errors  # the unreachable wiki gets no item
    qid = r.created[0][1]
    assert fake.entities[qid]["labels"]["en"]["value"] == "Ex"

    r = export(engine, client)
    assert r.skipped_same == 1 and not r.created and r.updated == 0

    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki_fact SET value = '\"1.44.0\"' WHERE wiki_id = :w AND key = 'mw_version'"),
                     {"w": wid})
    fake.conflict_next = True  # someone edits it meanwhile: read again and retry
    r = export(engine, client)
    assert r.updated == 1 and r.changes == {"update P75": 1}
    versions = fake.entities[qid]["claims"][ids.MEDIAWIKI_VERSION]
    assert [c["mainsnak"]["datavalue"]["value"] for c in versions] == ["1.44.0"]


def recorded(engine, qid):
    with engine.connect() as conn:
        return dict(conn.execute(select(schema.lb_claim.c.guid, schema.lb_claim.c.recorded_by)
                                 .where(schema.lb_claim.c.qid == qid)).all())


@pytest.mark.postgres
def test_export_records_the_claims_it_writes(engine, lb):
    fake, client = lb
    wid = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    fake.omit_claims = True  # then the item is read back for its claim ids
    (_, qid), = export(engine, client).created
    assert recorded(engine, qid) == dict.fromkeys(all_ids(fake.entities[qid]), "written")

    fake.omit_claims = False
    fake.entities[qid]["claims"][ids.MEDIAWIKI_VERSION][0]["id"] = "someone-else"  # as if replaced by another
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki_fact SET value = '\"1.44.0\"' WHERE wiki_id = :w AND key = 'mw_version'"),
                     {"w": wid})
    r = export(engine, client)
    assert r.updated == 0 and r.unchanged == 1  # not ours: left as it is


@pytest.mark.postgres
def test_export_infers_and_recites_an_item_written_before_claims_were_recorded(engine, lb):
    fake, client = lb
    add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    (_, qid), = export(engine, client).created
    with engine.begin() as conn:  # as the exporter left it before 2026-12-14
        conn.execute(text("DELETE FROM lb_claim"))
        conn.execute(text("UPDATE lb_item SET claims_recorded_at = NULL, exported_hash = 'old'"))
    e = fake.entities[qid]
    for cs in e["claims"].values():
        for c in cs:
            if c.get("references"):
                c["references"] = [legacy_ref(ids.EVERYMEDIAWIKI, T1)]
    foreign = Statement(ids.INTERNET_ARCHIVE_ID, string("theirs"),
                        references=(reference(ids.WIKIAPIARY, None, None),)).claim()
    e["claims"][ids.INTERNET_ARCHIVE_ID] = [{**foreign, "id": "theirs"}]
    before = copy.deepcopy(e)

    dry = export(engine, client, dry_run=True)
    assert dry.updated == 1 and recorded(engine, qid) == {}  # a dry run records nothing
    r = export(engine, client)
    assert r.updated == 1 and not r.errors
    after = fake.entities[qid]
    assert all_ids(after) == all_ids(before)  # nothing added or removed
    assert after["claims"][ids.INTERNET_ARCHIVE_ID] == before["claims"][ids.INTERNET_ARCHIVE_ID]
    for prop, cs in after["claims"].items():
        for c in cs:
            assert all(ids.STATED_IN_DATASET not in ref["snaks"] for ref in c.get("references", [])), prop
    assert set(recorded(engine, qid).values()) == {"inferred"}
    assert "theirs" not in recorded(engine, qid)
    assert export(engine, client, force=True).unchanged == 1  # recited once only


@pytest.mark.postgres
def test_export_refuses_to_write_before_stated_in_exists(engine, lb, monkeypatch):
    fake, client = lb
    add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    monkeypatch.setattr(ids, "STATED_IN", "PNEW")
    fake.properties["P22"] = {"labels": {"en": {"value": "stated in dataset"}}, "datatype": "wikibase-item"}
    with pytest.raises(LibrarybaseError):
        export(engine, client)
    assert not fake.edits
    assert export(engine, client, dry_run=True).created
    assert ids.STATED_IN == "PNEW"  # "stated in dataset" is not it


def test_stated_in_is_found_by_label_before_it_is_created(lb, monkeypatch):
    from everymediawiki.librarybase.export import resolve_stated_in
    fake, client = lb
    monkeypatch.setattr(ids, "STATED_IN", "PNEW")
    fake.properties["P22"] = {"labels": {"en": {"value": "stated in dataset"}}, "datatype": "wikibase-item"}
    assert resolve_stated_in(client) is None and not fake.edits
    pid = resolve_stated_in(client, create=True)
    assert ids.STATED_IN == pid and fake.properties[pid]["datatype"] == "wikibase-item"
    assert fake.properties[pid]["descriptions"]["en"]["value"] == ids.STATED_IN_DESCRIPTION
    monkeypatch.setattr(ids, "STATED_IN", "PNEW")  # another run, or World News, finds the same one
    assert resolve_stated_in(client, create=True) == pid and len(fake.edits) == 1


def test_a_stated_in_of_another_datatype_is_refused(lb, monkeypatch):
    from everymediawiki.librarybase.export import resolve_stated_in
    fake, client = lb
    monkeypatch.setattr(ids, "STATED_IN", "PNEW")
    fake.properties["P5"] = {"labels": {"en": {"value": "Stated in"}}, "datatype": "string"}
    with pytest.raises(LibrarybaseError):
        resolve_stated_in(client, create=True)
    assert not fake.edits


@pytest.mark.postgres
def test_export_links_existing_items_before_creating(engine, lb):
    fake, client = lb
    wid = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    other = add_wiki(engine, Listing("wikiapiary", "2", site_url="https://other.example"))
    third = add_wiki(engine, Listing("wikiapiary", "3", site_url="https://third.example"))
    type_wiki = Statement(ids.ITEM_TYPE, item(ids.TYPE_WIKI)).claim()
    fake.add("Q50", {"claims": [type_wiki, Statement(ids.DOMAIN_NAME, string("ex.example")).claim()]})
    fake.add("Q51", {"claims": [type_wiki, Statement(ids.DOMAIN_NAME, string("other.example")).claim(),
                                Statement(ids.OFFICIAL_WEBSITE, string("https://third.example")).claim()]})
    r = export(engine, client)
    assert r.match.matched == {"Q50": wid}
    assert sorted(r.blocked) == sorted([other, third]) and not r.created  # Q51 is ambiguous
    assert r.updated == 1 and ids.MEDIAWIKI_VERSION in fake.entities["Q50"]["claims"]


@pytest.mark.postgres
def test_dry_run_writes_nothing(engine, lb):
    fake, client = lb
    add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    r = export(engine, client, dry_run=True)
    assert len(r.created) == 1 and fake.edits == []
    with engine.connect() as conn:
        assert conn.execute(select(schema.lb_item)).all() == []


@pytest.mark.postgres
def test_match_links_existing_items(engine, lb):
    fake, client = lb
    by_site = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    by_code = add_wiki(engine, Listing("wikimedia", "enwiki", site_url="https://en.wikipedia.org"))
    type_wiki = Statement(ids.ITEM_TYPE, item(ids.TYPE_WIKI)).claim()
    fake.add("Q10", {"claims": [type_wiki, Statement(ids.HOST, item("Q246925")).claim(),
                                Statement(ids.OFFICIAL_WEBSITE, string("https://www.ex.example/")).claim()]})
    fake.add("Q11", {"claims": [type_wiki, Statement(ids.DATABASE_CODE, string("enwiki")).claim(),
                                Statement(ids.HOST, item(ids.WIKIMEDIA_FOUNDATION)).claim()]})
    host = Statement(ids.HOST, item("Q246925")).claim()
    fake.add("Q12", {"claims": [type_wiki, host,
                                Statement(ids.OFFICIAL_WEBSITE, string("https://nowhere.example")).claim()]})
    # A conference series typed "container" whose website is a page on the wiki: not a wiki.
    fake.add("Q13", {"claims": [type_wiki, Statement(ids.OFFICIAL_WEBSITE,
                                                     string("https://ex.example/wiki/Conference")).claim()]})
    # A wiki item whose website is a page, not the site: not matched by it.
    fake.add("Q14", {"claims": [type_wiki, host, Statement(ids.OFFICIAL_WEBSITE,
                                                           string("https://ex.example/wiki/Main_Page")).claim()]})
    r = match(engine, client)
    assert r.matched == {"Q10": by_site, "Q11": by_code} and r.unmatched == ["Q12", "Q14"]
    assert r.by == {ids.OFFICIAL_WEBSITE: 1, ids.DATABASE_CODE: 1}

    r = export(engine, client, create=False)
    assert r.updated == 2 and not r.created
    assert "en" in fake.entities["Q10"]["descriptions"]
    assert ids.DOMAIN_NAME in fake.entities["Q11"]["claims"]
    assert match(engine, client).already == 2  # Q12 and Q14 stay unlinked


@pytest.mark.postgres
def test_merged_wikis_keep_their_items(engine):
    a = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://a.example"))
    b = add_wiki(engine, Listing("wikiapiary", "2", site_url="https://b.example"))
    with engine.begin() as conn:
        conn.execute(schema.lb_item.insert(), [{"qid": "Q1", "wiki_id": a, "matched_by": "created",
                                                "exported_hash": "h"},
                                               {"qid": "Q2", "wiki_id": b, "matched_by": "created", "exported_hash": None}])
        merge_wikis(conn, a, b, "same wiki")
        rows = conn.execute(select(schema.lb_item.c.qid, schema.lb_item.c.wiki_id,
                                   schema.lb_item.c.exported_hash).order_by("qid")).all()
    assert rows == [("Q1", a, None), ("Q2", a, None)]


@pytest.mark.postgres
def test_uncertain_create_that_saved_is_recorded_not_repeated(engine, lb):
    fake, client = lb
    wid = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    fake.timeouts = ["saved"]
    r = export(engine, client)
    assert not r.errors and len(fake.created) == 1
    assert r.created == [(wid, fake.created[0])]
    r = export(engine, client)
    assert r.skipped_same == 1 and len(fake.created) == 1


@pytest.mark.postgres
def test_uncertain_create_that_did_not_save_is_tried_once_more(engine, lb):
    fake, client = lb
    wid = add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    fake.timeouts = ["lost"]
    r = export(engine, client)
    assert not r.errors and r.created == [(wid, fake.created[0])] and len(fake.created) == 1

    other = add_wiki(engine, Listing("wikiapiary", "2", site_url="https://two.example"))
    fake.timeouts = ["lost", "lost"]
    with pytest.raises(LibrarybaseError) as exc:
        export(engine, client)
    assert exc.value.code == "uncertain" and len(fake.created) == 1
    assert other not in [w for w, _ in r.created]


@pytest.mark.postgres
def test_uncertain_create_stops_when_several_items_fit(engine, lb):
    fake, client = lb
    add_wiki(engine, Listing("wikiapiary", "1", site_url="https://ex.example"))
    fake.timeouts = ["saved"]
    # An earlier item for the same wiki that the database never heard of.
    fake.created.append(fake.add("Q999", {"claims": [
        Statement(ids.OFFICIAL_WEBSITE, string("https://ex.example/")).claim()]})["id"])
    with pytest.raises(LibrarybaseError) as exc:
        export(engine, client)
    assert "several items" in str(exc.value)


def test_a_server_that_is_not_a_url_gives_no_website():
    for server in ("True", "1", "http://", "ftp://x.example"):
        want = desired.build(record(facts={"sitename": "X", "lang": "en", "server": server}), EXT_MAP)
        assert ids.OFFICIAL_WEBSITE not in by_prop(want), server
    want = desired.build(record(facts={"sitename": "X", "lang": "en", "server": "//WWW.X.example"}), EXT_MAP)
    assert by_prop(want)[ids.OFFICIAL_WEBSITE][0].value["value"] == "https://WWW.X.example"


def test_exported_strings_lose_stray_whitespace():
    assert string(" a\tb\n c ")["value"] == "a b c"
    blank = desired.build(record(site_name="      ", facts={"sitename": " \t ", "lang": "en"}), EXT_MAP)
    assert blank.label is None and ids.TITLE not in by_prop(blank)
    spaced = desired.build(record(facts={"sitename": "X\n Wiki ", "lang": "en"}), EXT_MAP)
    assert spaced.label == "X Wiki" and by_prop(spaced)[ids.TITLE][0].value["value"]["text"] == "X Wiki"


def test_client_gives_up_on_uncertain_create():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    client = LibrarybaseClient("t", "https://lb.test/w/api.php", transport=httpx.MockTransport(handler),
                               sleep=lambda s: None)
    client.user = "Bot"
    client._csrf = "C"
    with pytest.raises(LibrarybaseError) as exc:
        client.edit_entity(None, {}, base_revision=None, summary="s")
    assert exc.value.code == "uncertain"
    assert EditConflict.__mro__[1] is LibrarybaseError


def test_entities_halve_a_batch_the_server_runs_out_of_memory_on():
    seen = []

    def handler(request):
        asked = request.url.params["ids"].split("|")
        seen.append(len(asked))
        if len(asked) > 3:
            return httpx.Response(200, text="<br />\n<b>Fatal error</b>:  Allowed memory size of 104857600 bytes")
        return httpx.Response(200, json={"entities": {q: {"id": q, "claims": {}} for q in asked}})

    client = LibrarybaseClient("t", "https://lb.test/w/api.php", transport=httpx.MockTransport(handler),
                               sleep=lambda s: None)
    got = [q for q, e in client.entities([f"Q{i}" for i in range(1, 11)]) if e]
    assert got == [f"Q{i}" for i in range(1, 11)]
    assert seen == [10, 5, 2, 3, 5, 2, 3]  # halved until the server copes

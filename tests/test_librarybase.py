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
from everymediawiki.librarybase import components, desired, ids
from everymediawiki.librarybase.client import EditConflict, LibrarybaseClient, LibrarybaseError
from everymediawiki.librarybase.diff import diff
from everymediawiki.librarybase.export import export, match
from everymediawiki.librarybase.wb import Statement, day, item, reference, string, value_key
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
    cited = {value_key(dict(r)[ids.STATED_IN_DATASET]) for r in s[ids.DOMAIN_NAME][0].references}
    assert cited == {ids.DATASETS["wikiapiary"], ids.EVERYMEDIAWIKI}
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


def test_new_item_gets_everything_and_a_second_diff_nothing():
    want = desired.build(record(), EXT_MAP)
    edit = diff(want, None)
    assert edit.labels == {"en": "X Wiki"} and edit.descriptions == {"en": "MediaWiki wiki at x.example"}
    assert edit.counts["add P76"] == 1 and edit.counts["add P78"] == 1  # Cite has ended: not added
    assert not diff(want, entity_from(edit.data()))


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
    edit = diff(later, entity)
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
    edit = diff(desired.build(record(status="unreachable", status_changed_at=T1), EXT_MAP), entity)
    assert not edit


def test_others_statements_are_never_changed():
    stmt = Statement(ids.AVAILABILITY, item(ids.STATUS_ITEMS["online"]),
                     references=(reference("Q123", None),))  # someone else's dataset
    entity = entity_from({"claims": [stmt.claim()]})
    edit = diff(desired.build(record(status="defunct", status_changed_at=T1), EXT_MAP), entity)
    assert all("id" not in c for c in edit.claims)


# --- a fake Librarybase ---

class FakeLibrarybase:
    def __init__(self):
        self.entities: dict[str, dict] = {}
        self.ids = itertools.count(1000)
        self.edits: list[dict] = []
        self.conflict_next = False
        self.created: list[str] = []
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
            return httpx.Response(200, json={"entity": {"id": e["id"], "lastrevid": e["lastrevid"]}})
        return httpx.Response(400, json={"error": {"code": "unknown", "info": action}})


@pytest.fixture
def lb():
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

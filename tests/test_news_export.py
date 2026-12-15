"""World News export to a fake Librarybase."""

import copy
import itertools
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

import httpx
import pytest
from sqlalchemy import text

from everymediawiki.http import PoliteClient
from everymediawiki.librarybase import ids
from everymediawiki.librarybase.client import LibrarybaseClient
from everymediawiki.librarybase.wb import string, value_key
from everymediawiki.news import lbexport, lbmodel
from everymediawiki.news.lbdiff import diff
from everymediawiki.news.sources import NewsListing
from everymediawiki.news.store import upsert_news_listings

T0 = datetime(2026, 12, 1, tzinfo=UTC)
T1 = datetime(2026, 12, 20, tzinfo=UTC)


class FakeLibrarybase:
    """wbeditentity answers with the saved entity, claim ids included, as Librarybase does."""

    def __init__(self):
        self.entities: dict[str, dict] = {}
        self.ids = itertools.count(1000)
        self.pids = itertools.count(900)
        self.edits: list[dict] = []
        self.created: list[str] = []
        self.unindexed: set[str] = set()
        """Items the query service has missed (as it missed Q405 on Librarybase)."""

    def add(self, eid, data):
        e = {"id": eid, "lastrevid": 1, "labels": copy.deepcopy(data.get("labels", {})),
             "descriptions": copy.deepcopy(data.get("descriptions", {})), "claims": {}}
        if "datatype" in data:
            e["datatype"] = data["datatype"]
        self._claims(e, data)
        self.entities[eid] = e
        return e

    def _claims(self, e, data):
        for c in data.get("claims", []):
            prop = c["mainsnak"]["property"]
            if "id" in c:
                e["claims"][prop] = [copy.deepcopy(c) if x["id"] == c["id"] else x for x in e["claims"][prop]]
            else:
                c = {**copy.deepcopy(c), "id": f"{e['id']}$e{len(self.edits)}-{prop}-{len(e['claims'].get(prop, []))}"}
                e["claims"].setdefault(prop, []).append(c)

    def handler(self, request):
        params = dict(request.url.params)
        if request.method == "POST":
            params.update(parse_qsl(request.content.decode()))
        action = params.get("action")
        if action == "query" and params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"logintoken": "L", "csrftoken": "C"}}})
        if action == "login":
            return httpx.Response(200, json={"login": {"result": "Success", "lgusername": "Bot"}})
        if action == "query" and params.get("meta") == "wbcontentlanguages":
            return httpx.Response(200, json={"query": {"wbcontentlanguages": {"en": {}, "fr": {}, "und": {}}}})
        if action == "wbsearchentities":
            hits = [{"id": e["id"], "label": e["labels"]["en"]["value"], "datatype": e.get("datatype")}
                    for e in self.entities.values() if e["id"].startswith("P")
                    and e["labels"].get("en", {}).get("value") == params["search"]]
            return httpx.Response(200, json={"search": hits})
        if action == "query" and params.get("list") == "search":
            assert params["srsearch"] == "haswbstatement:P1 -haswbstatement:P72"
            hits = [q for q, e in self.entities.items() if e["claims"].get("P1") and not e["claims"].get("P72")]
            return httpx.Response(200, json={"query": {"search": [{"title": f"Item:{q}"} for q in hits]}})
        if action == "wbgetentities":
            return httpx.Response(200, json={"entities": {
                q: copy.deepcopy(self.entities.get(q, {"id": q, "missing": ""})) for q in params["ids"].split("|")}})
        if action == "wbeditentity":
            data = json.loads(params["data"])
            self.edits.append({"id": params.get("id"), "data": data})
            if "new" in params:
                eid = f"P{next(self.pids)}" if params["new"] == "property" else f"Q{next(self.ids)}"
                e = self.add(eid, data)
                self.created.append(eid)
            else:
                e = self.entities[params["id"]]
                e["lastrevid"] += 1
                for part in ("labels", "descriptions"):
                    e[part].update(data.get(part, {}))
                self._claims(e, data)
            return httpx.Response(200, json={"entity": copy.deepcopy(e)})
        return httpx.Response(400, json={"error": {"code": "unknown", "info": str(action)}})

    def sparql(self, query):
        """Librarybase's query service over the fake's items (P1 and P72 only)."""
        rows = []
        for e in self.entities.values():
            if e["id"] in self.unindexed:
                continue
            for prop in ("P1", "P72"):
                if f"/P{prop[1:]}>" in query:
                    for c in e["claims"].get(prop, []):
                        v = c["mainsnak"]["datavalue"]["value"]
                        if prop == "P1" or f'"{v}"' in query:
                            rows.append({"item": {"value": f"https://librarybase.org/entity/{e['id']}"},
                                         "v": {"value": v}})
        return rows


def readers(fake):
    def handler(request):
        if request.url.host == "query.librarybase.org":
            return httpx.Response(200, json={"results": {"bindings": fake.sparql(request.url.params["query"])}})
        if request.url.host == "www.wikidata.org":
            ids_ = request.url.params["ids"].split("|")
            return httpx.Response(200, json={"entities": {
                q: {"labels": {"en": {"value": f"label of {q}"}}, "descriptions": {"en": {"value": f"about {q}"}}}
                for q in ids_}})
        return httpx.Response(404)
    return PoliteClient("test", min_interval=0, transport=httpx.MockTransport(handler))


def seed(engine):
    """A paper (matched publication Q1, also legacy Librarybase item Q405) and a GDELT-only site."""
    with engine.begin() as conn:
        upsert_news_listings(conn, [
            NewsListing("news-wikidata", "Q1", "https://www.paper.example/", "The Paper",
                        {"classes": ["Q1110794"], "countries": ["Q30"], "publishers": ["Q77"], "issn_l": ["1234-5678"]},
                        "https://www.wikidata.org/wiki/Q1", {"qid": "Q1", "urls": ["https://www.paper.example/"]}),
            NewsListing("news-gdelt", "paper.example", "paper.example", None,
                        {"country_fips": ["US"], "country": ["United States"]}, "https://gdelt.example/list"),
            NewsListing("news-gdelt", "wire.example", "wire.example", None, {}, "https://gdelt.example/list"),
        ])
        conn.execute(text("UPDATE news_site SET status = 'online', status_changed_at = :t, last_checked_at = :t, "
                          "promoted_at = :t, promotion_reason = 'seed:news-wikidata'"), {"t": T0})
        conn.execute(text("""
            INSERT INTO news_check_log (site_id, checked_at, outcome, http_status, url, final_url)
            SELECT id, :t, 'answered', 200, 'https://' || domain || '/', 'https://' || domain || '/' FROM news_site
        """), {"t": T0})
        conn.execute(text("""
            INSERT INTO news_observation (site_id, key, value, valid_from, last_confirmed)
            SELECT id, k, CAST(v AS jsonb), :t, :t FROM news_site,
                   (VALUES ('site_name', '"The Paper"'), ('html_lang', '"fr-FR"'),
                           ('feeds', '["https://www.paper.example/rss"]'),
                           ('sitemaps', '["https://www.paper.example/news.xml", "https://www.paper.example/map.xml"]'),
                           ('news_sitemaps', '["https://www.paper.example/news.xml"]'),
                           ('title', '"The Paper | News"'), ('generators', '["WordPress 6.4"]'),
                           ('ai_crawlers_blocked', '["CCBot", "GPTBot"]'),
                           ('schema_types', '["NewsMediaOrganization"]'),
                           ('same_as', '["https://x.com/paper"]'), ('logos', '["https://www.paper.example/l.png"]'),
                           ('policies', '[["ethicsPolicy", "https://www.paper.example/ethics"]]')) AS o(k, v)
            WHERE domain_key = 'paper.example'
        """), {"t": T0})
        conn.execute(text("""
            INSERT INTO news_check_log (site_id, checked_at, outcome, http_status, url, detail)
            SELECT id, :t, 'blocked', 403, 'https://wire.example/', 'bot wall: cloudflare' FROM news_site
            WHERE domain_key = 'wire.example'
        """), {"t": T0 + timedelta(hours=1)})
        conn.execute(text("""
            INSERT INTO news_wd_match (site_id, role, qid, decision, candidates)
            SELECT id, 'publication', 'Q1', 'matched', '{Q1}' FROM news_site WHERE domain_key = 'paper.example'
        """))
        conn.execute(text("INSERT INTO news_place (scheme, code, qid, label, retrieved_at) "
                          "VALUES ('fips', 'US', 'Q30', 'United States', :t)"), {"t": T0})


@pytest.mark.postgres
def test_export_creates_then_changes_only_its_own(engine):
    seed(engine)
    fake = FakeLibrarybase()
    fake.add("Q2", {"labels": {"en": {"language": "en", "value": "Wikidata"}}})
    fake.add("P79", {"labels": {"en": {"language": "en", "value": "stated in"}}, "datatype": "wikibase-item"})
    fake.add("Q405", {"labels": {"en": {"language": "en", "value": "The Paper"}}, "claims": [
        {"type": "statement", "mainsnak": {"snaktype": "value", "property": "P1",
                                           "datavalue": string("http://www.wikidata.org/entity/Q1")}}]})
    fake.unindexed.add("Q405")
    lb = LibrarybaseClient("test", transport=httpx.MockTransport(fake.handler), edit_interval=0, read_interval=0,
                           sleep=lambda s: None)
    lb.login("Bot", "pw")

    dry = lbexport.export(engine, lb, readers(fake), dry_run=True)
    assert len(dry.properties_created) == len(lbmodel.PROPERTIES) - 1   # stated in exists: P79
    assert dry.properties["prop:stated_in"] == "P79"
    assert dry.matched == {"publication": 1}                    # the legacy item, by its Wikidata link
    assert dry.created == {"website": 2, "class": 2, "place": 1, "organization": 1, "source": 1}
    assert dry.updated == {"publication": 1}
    assert fake.created == []                                  # a dry run writes nothing

    r = lbexport.export(engine, lb, readers(fake))
    assert not r.errors and r.created == dry.created and r.updated == dry.updated
    props = {name: r.properties[f"prop:{name}"] for name in lbmodel.PROPERTIES}
    with engine.connect() as conn:
        keys = dict(conn.execute(text("SELECT key, entity_id FROM news_lb_entity")).all())
    paper = fake.entities[keys["site:paper.example"]]
    assert paper["labels"]["en"]["value"] == "The Paper"
    assert paper["descriptions"]["en"]["value"] == "news website at paper.example"
    assert value_key(paper["claims"][ids.ITEM_TYPE][0]["mainsnak"]["datavalue"]) == "Q414"
    assert paper["claims"][ids.TITLE][0]["mainsnak"]["datavalue"]["value"] == {"text": "The Paper", "language": "fr"}
    published = paper["claims"][props["published_by"]][0]
    assert value_key(published["mainsnak"]["datavalue"]) == "Q405"   # the legacy item, not a new stub
    domain = paper["claims"][ids.DOMAIN_NAME][0]
    sources = sorted(value_key(r["snaks"][props["stated_in"]][0]["datavalue"]) for r in domain["references"])
    assert sources == sorted(["Q2", keys["wd:Q18357239"]])           # stated in Wikidata and GDELT
    assert all("P22" not in r["snaks"] for r in domain["references"])
    place = paper["claims"][props["place_served"]][0]
    assert place["references"][0]["snaks"][props["label_in_source"]][0]["datavalue"]["value"] == "US United States"
    said = {name: sorted(c["mainsnak"]["datavalue"]["value"] for c in paper["claims"].get(props[name], []))
            for name in ("sitemap_url", "news_sitemap_url", "home_page_title", "generator", "disallows_crawler",
                         "schema_org_type", "same_as_url", "logo_url", "policy_url")}
    assert said == {"sitemap_url": ["https://www.paper.example/map.xml"],        # the news one isn't repeated
                    "news_sitemap_url": ["https://www.paper.example/news.xml"],
                    "home_page_title": ["The Paper | News"], "generator": ["WordPress 6.4"],
                    "disallows_crawler": ["CCBot", "GPTBot"], "schema_org_type": ["NewsMediaOrganization"],
                    "same_as_url": ["https://x.com/paper"], "logo_url": ["https://www.paper.example/l.png"],
                    "policy_url": ["https://www.paper.example/ethics"]}
    crawler_ref = paper["claims"][props["disallows_crawler"]][0]["references"][0]["snaks"]
    assert crawler_ref[lbmodel.REFERENCE_URL][0]["datavalue"]["value"] == "https://paper.example/robots.txt"
    policy_ref = paper["claims"][props["policy_url"]][0]["references"][0]["snaks"]
    assert policy_ref[props["label_in_source"]][0]["datavalue"]["value"] == "ethicsPolicy"
    wire = fake.entities[keys["site:wire.example"]]
    assert [c["mainsnak"]["datavalue"]["value"] for c in wire["claims"][props["bot_wall"]]] == ["Cloudflare"]
    legacy = fake.entities["Q405"]
    assert len(legacy["claims"]["P1"]) == 1 and ids.ITEM_TYPE in legacy["claims"]
    org = fake.entities[keys["wd:Q77"]]
    assert org["labels"]["en"]["value"] == "label of Q77"
    assert value_key(org["claims"][ids.ITEM_TYPE][0]["mainsnak"]["datavalue"]) == "Q416"

    edits = len(fake.edits)
    again = lbexport.export(engine, lb, readers(fake))
    assert len(fake.edits) == edits and again.skipped_same == sum(again.entities.values())

    # Someone else says the paper is defunct; then our checker sees it go.
    other = {"type": "statement", "mainsnak": {"snaktype": "value", "property": ids.AVAILABILITY,
                                               "datavalue": {"type": "wikibase-entityid", "value": {
                                                   "entity-type": "item", "numeric-id": 263842, "id": "Q263842"}}}}
    fake._claims(paper, {"claims": [other]})
    with engine.begin() as conn:
        conn.execute(text("UPDATE news_site SET status = 'defunct', status_changed_at = :t "
                          "WHERE domain_key = 'paper.example'"), {"t": T1})
    lbexport.export(engine, lb, readers(fake))
    statuses = paper["claims"][ids.AVAILABILITY]
    ours_ended = [c for c in statuses if ids.END_TIME in c.get("qualifiers", {})]
    assert len(ours_ended) == 1 and value_key(ours_ended[0]["mainsnak"]["datavalue"]) == "Q263839"
    assert sum(1 for c in statuses if value_key(c["mainsnak"]["datavalue"]) == "Q263842") == 1  # theirs, no repeat


def test_diff_adds_missing_values_and_leaves_others_latest_alone():
    stmt = lbmodel.render(lbmodel.EntitySpec("site:x.example", "website", "X", "news website at x.example", [
        lbmodel.Want("P49", ("string", "en")),
        lbmodel.Want(ids.DOMAIN_NAME, ("string", "x.example")),
    ]), lambda k: k[3:] if k.startswith("lb:") else None)
    entity = {"id": "Q9", "labels": {"en": {"value": "X"}}, "claims": {
        "P49": [{"id": "theirs", "mainsnak": {"property": "P49", "datavalue": string("de")}}]}}
    edit = diff(stmt, "X", "news website at x.example", entity, lambda c: False, {"P49"})
    assert edit.counts == {"add P72": 1} and edit.descriptions == {"en": "news website at x.example"}

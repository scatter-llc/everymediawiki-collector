"""The checker against PostgreSQL and a mock web of wikis."""

import asyncio
import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, text

from everymediawiki import db, schema
from everymediawiki.checker import claim, run_checks
from everymediawiki.config import Settings
from everymediawiki.fetcher import WikiFetcher
from everymediawiki.merge import merge
from everymediawiki.sources import Listing
from everymediawiki.sync import upsert_listings

pytestmark = pytest.mark.postgres

FIX = Path(__file__).parent / "fixtures" / "siteinfo"
SETTINGS = Settings(dns_precheck=False, host_interval=0.0)
W, F, WC, C, S, LOG, D = (schema.wiki, schema.wiki_fact, schema.wiki_component, schema.component,
                          schema.statistics, schema.check_log, schema.wiki_domain)


def siteinfo(server="//wiki.example", scriptpath="/w", sitename="Example", version="1.43.0",
             extensions=(("Cite", None), ("ParserFunctions", "1.6.1")), pages=10, edits=100, **general):
    return {"batchcomplete": True, "query": {
        "general": {"generator": f"MediaWiki {version}", "server": server, "scriptpath": scriptpath,
                    "articlepath": "/wiki/$1", "sitename": sitename, "lang": "en", "phpversion": "8.3.1",
                    "time": datetime.now(UTC).isoformat(), **general},
        "extensions": [{"type": "parserhook", "name": n, **({"version": v} if v else {})} for n, v in extensions]
                      + [{"type": "skin", "name": "Vector"}],
        "skins": [{"code": "vector", "name": "Vector", "default": True}],
        "libraries": [{"name": "wikimedia/at-ease", "version": "3.0.0"}],
        "namespaces": {"0": {"id": 0, "name": "", "canonical": None, "content": True}},
        "interwikimap": [{"prefix": "wp", "url": "https://en.wikipedia.org/wiki/$1"}],
        "statistics": {"pages": pages, "articles": 5, "edits": edits, "images": 0, "users": 3,
                       "activeusers": 1, "admins": 1, "jobs": 0},
    }}


class Web:
    """URL (without query) -> response factory. Unknown URLs are 404."""

    def __init__(self):
        self.routes = {}
        self.requests = []

    def __call__(self, request):
        u = request.url
        url = f"{u.scheme}://{u.netloc.decode()}{u.path or '/'}"  # what a server sees: GET / for a bare host
        self.requests.append((url, dict(request.url.params)))
        route = self.routes.get(url)
        if route is None:
            return httpx.Response(404, text="not found")
        out = route(request) if callable(route) else route
        if isinstance(out, httpx.Response):
            return out
        if isinstance(out, str):
            return httpx.Response(200, text=out, headers={"content-type": "text/html"})
        return httpx.Response(200, json=out)

    def api(self, url, body):
        def answer(request):
            action = request.url.params.get("action")
            if action == "query":
                return body() if callable(body) else body
            return httpx.Response(200, json={"error": {"code": "badvalue"}})
        self.routes[url] = answer


def check(engine, web, settings=SETTINGS, **kw):
    async def go():
        f = WikiFetcher("TestBot/1", interval=0, dns_precheck=False,
                        transport=httpx.MockTransport(web))
        try:
            return await run_checks(engine, settings, fetcher=f, **kw)
        finally:
            await f.aclose()
    return asyncio.run(go())


def add_wiki(engine, *listings, settings=SETTINGS):
    with engine.begin() as conn:
        upsert_listings(conn, listings)
    merge(engine, settings)
    with engine.connect() as conn:
        return conn.execute(select(schema.source_listing.c.wiki_id).where(
            schema.source_listing.c.source == listings[0].source,
            schema.source_listing.c.source_id == listings[0].source_id)).scalar_one()


def wiki(engine, wid):
    with engine.connect() as conn:
        return conn.execute(select(W).where(W.c.id == wid)).one()


def facts(engine, wid, current=True):
    with engine.connect() as conn:
        q = select(F.c.key, F.c.value).where(F.c.wiki_id == wid)
        if current:
            q = q.where(F.c.valid_to.is_(None))
        return dict(conn.execute(q).all())


def components(engine, wid):
    with engine.connect() as conn:
        return sorted(conn.execute(
            select(C.c.kind, C.c.name, C.c.version).join(WC, WC.c.component_id == C.c.id)
            .where(WC.c.wiki_id == wid, WC.c.valid_to.is_(None))).all())


def count(engine, table, **where):
    with engine.connect() as conn:
        q = select(func.count()).select_from(table)
        for k, v in where.items():
            q = q.where(table.c[k] == v)
        return conn.execute(q).scalar_one()


def make_due(engine, wid):
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET next_check_at = now() - interval '1 minute', "
                          "last_checked_at = last_checked_at - interval '1 day' WHERE id = :id"), {"id": wid})


def changed_since(engine, t):
    with engine.connect() as conn:
        return {r[0] for r in conn.execute(text("SELECT wiki_id FROM wikis_changed_since(:t)"), {"t": t})}


def test_first_check_records_everything(engine):
    web = Web()
    web.api("https://wiki.example/w/api.php", siteinfo())
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://wiki.example/w/api.php"))

    s = check(engine, web)
    assert (s.checked, s.outcomes["ok"], s.newly_online) == (1, 1, 1)
    w = wiki(engine, wid)
    assert (w.status, w.api_url, w.site_name, w.consecutive_failures) == ("online", "https://wiki.example/w/api.php", "Example", 0)
    assert w.lease_owner is None and w.last_success_at is not None
    assert timedelta(days=6) < w.next_check_at - w.last_checked_at < timedelta(days=8)
    f = facts(engine, wid)
    assert (f["mw_version"], f["sitename"], f["php_version"], f["default_skin"]) == ("1.43.0", "Example", "8.3.1", "vector")
    assert f["interwikimap"] == {"wp": "https://en.wikipedia.org/wiki/$1"}
    assert components(engine, wid) == [("extension", "Cite", None), ("extension", "ParserFunctions", "1.6.1"),
                                       ("library", "wikimedia/at-ease", "3.0.0"), ("skin", "Vector", None)]
    assert count(engine, S, wiki_id=wid) == 1
    assert count(engine, LOG, wiki_id=wid, outcome="ok") == 1
    params = web.requests[0][1]
    assert (params["meta"], params["formatversion"]) == ("siteinfo", "2")
    assert "interwikimap" in params["siprop"]


def test_unchanged_recheck_writes_no_changes(engine):
    web = Web()
    web.api("https://wiki.example/w/api.php", siteinfo)  # a fresh body (new 'time') on every request
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://wiki.example/w/api.php"))
    check(engine, web)
    after_first = datetime.now(UTC)
    with engine.connect() as conn:
        confirmed = conn.execute(select(func.max(F.c.last_confirmed)).where(F.c.wiki_id == wid)).scalar_one()
    rows = (count(engine, F), count(engine, WC), count(engine, S), count(engine, C))

    make_due(engine, wid)
    assert check(engine, web).outcomes["ok"] == 1
    assert (count(engine, F), count(engine, WC), count(engine, S), count(engine, C)) == rows
    with engine.connect() as conn:
        assert conn.execute(select(func.min(F.c.last_confirmed)).where(F.c.wiki_id == wid)).scalar_one() > confirmed
    assert changed_since(engine, after_first) == set()
    assert count(engine, LOG, wiki_id=wid) == 2  # the log has every attempt


def test_changes_close_and_open_intervals(engine):
    web = Web()
    state = {"body": siteinfo()}
    web.api("https://wiki.example/w/api.php", lambda: state["body"])
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://wiki.example/w/api.php"))
    check(engine, web)
    after_first = datetime.now(UTC)

    state["body"] = siteinfo(version="1.44.0", extensions=(("ParserFunctions", "1.7.0"), ("Echo", None)), edits=150)
    make_due(engine, wid)
    check(engine, web)
    assert facts(engine, wid)["mw_version"] == "1.44.0"
    assert [v for k, v in facts(engine, wid, current=False).items() if k == "mw_version"]  # history kept
    with engine.connect() as conn:
        versions = conn.execute(select(F.c.value, F.c.valid_to.is_(None)).where(
            F.c.wiki_id == wid, F.c.key == "mw_version").order_by(F.c.valid_from)).all()
    assert [tuple(v) for v in versions] == [("1.43.0", False), ("1.44.0", True)]
    assert components(engine, wid) == [("extension", "Echo", None), ("extension", "ParserFunctions", "1.7.0"),
                                       ("library", "wikimedia/at-ease", "3.0.0"), ("skin", "Vector", None)]
    assert count(engine, WC, wiki_id=wid) == 6  # 4 first + Echo + ParserFunctions 1.7.0; Cite and PF 1.6.1 closed
    assert count(engine, S, wiki_id=wid) == 2
    assert changed_since(engine, after_first) == {wid}


def test_failures_lead_to_defunct_and_recovery_resets(engine):
    web = Web()
    web.routes["https://gone.example/w/api.php"] = httpx.Response(500)
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://gone.example/w/api.php"))
    settings = replace(SETTINGS, retry_delays_days=(1.0, 3.0))

    expected = [("unreachable", 1, 1), ("unreachable", 2, 3), ("defunct", 3, 90)]
    for status, failures, days in expected:
        s = check(engine, web, settings)
        w = wiki(engine, wid)
        assert (w.status, w.consecutive_failures) == (status, failures)
        assert timedelta(days=days * 0.89) < w.next_check_at - w.last_checked_at < timedelta(days=days * 1.11)
        assert w.status_reason == "http: HTTP 500"
        make_due(engine, wid)
    assert s.newly_defunct == [wid]
    assert s.errors["http"] == 1

    web.api("https://gone.example/w/api.php", siteinfo(server="//gone.example"))
    s = check(engine, web, settings)
    w = wiki(engine, wid)
    assert (w.status, w.consecutive_failures, w.status_reason) == ("online", 0, None)
    assert s.newly_online == 1


def test_default_retries_are_weekly(engine):
    web = Web()
    web.routes["https://down.example/w/api.php"] = httpx.Response(502)
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://down.example/w/api.php"))
    for expected in ("unreachable", "unreachable", "defunct"):
        check(engine, web, replace(SETTINGS, retry_delays_days=Settings().retry_delays_days))
        w = wiki(engine, wid)
        assert w.status == expected
        if expected == "unreachable":
            assert timedelta(days=6.2) < w.next_check_at - w.last_checked_at < timedelta(days=7.8)
        make_due(engine, wid)


def test_fandom_404_is_defunct_at_once(engine):
    # Fandom answers 404 for a closed wiki; elsewhere a 404 is one failure of three.
    web = Web()
    closed = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://closed.fandom.com/api.php"))
    lang = add_wiki(engine, Listing("wikiapiary", "2", api_url="https://open.fandom.com/de/api.php"))
    other = add_wiki(engine, Listing("wikiapiary", "3", api_url="https://elsewhere.example/w/api.php"))
    s = check(engine, web)
    assert sorted(s.newly_defunct) == sorted([closed, lang])
    for wid in (closed, lang):
        w = wiki(engine, wid)
        assert (w.status, w.consecutive_failures) == ("defunct", 1)
        assert w.next_check_at - w.last_checked_at > timedelta(days=80)
    assert wiki(engine, other).status == "unreachable"


def test_fandom_server_error_is_not_gone(engine):
    web = Web()
    web.routes["https://down.fandom.com/api.php"] = httpx.Response(500, text="broken")
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://down.fandom.com/api.php"))
    check(engine, web)
    assert wiki(engine, wid).status == "unreachable"


def test_private_wiki_is_private_not_failing(engine):
    web = Web()
    web.routes["https://private.example/w/api.php"] = {"error": {"code": "readapidenied", "info": "login"}}
    wid = add_wiki(engine, Listing("miraheze", "privatewiki", site_url="https://private.example",
                                   api_url="https://private.example/w/api.php"))
    s = check(engine, web)
    w = wiki(engine, wid)
    assert (s.outcomes["private"], w.status, w.status_reason, w.consecutive_failures) == (1, "private", "readapidenied", 0)
    assert w.next_check_at - w.last_checked_at > timedelta(days=25)


def test_discovers_api_through_editURI(engine):
    web = Web()
    web.routes["https://found.example/"] = (
        '<html><head><link rel="EditURI" type="application/rsd+xml" '
        'href="//found.example/mw/api.php?action=rsd"></head></html>')
    web.api("https://found.example/mw/api.php", siteinfo(server="//found.example", scriptpath="/mw"))
    wid = add_wiki(engine, Listing("wikibase-world", "Q1", site_url="https://found.example"))
    check(engine, web)
    assert wiki(engine, wid).api_url == "https://found.example/mw/api.php"


def test_discovers_api_at_common_path(engine):
    web = Web()
    web.api("https://guess.example/api.php", siteinfo(server="https://guess.example", scriptpath=""))
    wid = add_wiki(engine, Listing("wikibase-cloud", "1", site_url="https://guess.example"))
    check(engine, web)
    w = wiki(engine, wid)
    assert (w.status, w.api_url) == ("online", "https://guess.example/api.php")
    tried = [u for u, _ in web.requests]
    assert tried == ["https://guess.example/", "https://guess.example/w/api.php", "https://guess.example/api.php"]


def test_moved_api_is_rediscovered(engine):
    web = Web()
    web.api("https://mv.example/w/api.php", siteinfo(server="//mv.example"))
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://mv.example/w/api.php"))
    check(engine, web)
    del web.routes["https://mv.example/w/api.php"]
    web.routes["https://mv.example/"] = '<link rel="EditURI" href="/new/api.php?action=rsd">'
    web.api("https://mv.example/new/api.php", siteinfo(server="//mv.example", scriptpath="/new"))
    make_due(engine, wid)
    check(engine, web)
    w = wiki(engine, wid)
    assert (w.status, w.api_url) == ("online", "https://mv.example/new/api.php")


def test_proxy_refusal_is_skipped_and_changes_nothing(engine):
    def refuse(request):
        raise httpx.ProxyError("403 Forbidden")

    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://blocked.example/w/api.php"))
    before = wiki(engine, wid)
    s = check(engine, refuse)
    after = wiki(engine, wid)
    assert s.outcomes == {"skipped": 1}
    assert (after.status, after.consecutive_failures, after.next_check_at) == (
        before.status, before.consecutive_failures, before.next_check_at)
    assert after.lease_owner is None
    assert count(engine, LOG, wiki_id=wid, outcome="skipped") == 1


def test_siteinfo_location_adds_domains_but_never_steals(engine):
    web = Web()
    web.api("https://a.example/w/api.php", siteinfo(server="https://www.a.example"))
    web.api("https://b.example/w/api.php", siteinfo(server="https://a.example"))  # claims a's location
    a = add_wiki(engine, Listing("wikiapiary", "a", api_url="https://a.example/w/api.php"))
    b = add_wiki(engine, Listing("wikiapiary", "b", api_url="https://b.example/w/api.php"))
    check(engine, web)
    with engine.connect() as conn:
        domains = {wid: sorted(d for (d,) in conn.execute(select(D.c.domain).where(D.c.wiki_id == wid)))
                   for wid in (a, b)}
        conflicts = conn.execute(select(schema.merge_conflict)).all()
    assert domains == {a: ["a.example", "www.a.example"], b: ["b.example"]}
    assert [(c.domain_key, c.wiki_ids, c.sources) for c in conflicts] == [("a.example", sorted([a, b]), ["siteinfo"])]


def test_farm_subdomain_redirected_to_the_farm_home_is_defunct(engine):
    web = Web()
    hub = siteinfo(server="https://www.farm.example", sitename="Farm Hub")
    web.api("https://www.farm.example/w/api.php", hub)
    web.routes["https://closed.farm.example/w/api.php"] = lambda r: httpx.Response(
        301, headers={"location": f"https://www.farm.example/w/api.php?{r.url.query.decode()}"})
    home = add_wiki(engine, Listing("wikiapiary", "home", api_url="https://www.farm.example/w/api.php"))
    closed = add_wiki(engine, Listing("wikiapiary", "closed", api_url="https://closed.farm.example/w/api.php"))
    s = check(engine, web)
    w = wiki(engine, closed)
    assert (w.status, w.api_url, w.status_reason) == (
        "defunct", None, "redirects to https://www.farm.example/w/api.php")
    assert w.next_check_at - w.last_checked_at > timedelta(days=80)
    assert s.outcomes == {"ok": 1, "redirected": 1} and s.newly_defunct == [closed]
    assert wiki(engine, home).status == "online"
    assert facts(engine, closed) == {} and count(engine, schema.merge_conflict) == 0
    assert count(engine, LOG, wiki_id=closed, outcome="redirected") == 1


def test_wiki_redirected_to_a_farm_hub_is_defunct(engine):
    # Fandom sends a closed wiki to Community Central, which is no parent domain of it.
    web = Web()
    web.api("https://community.fandom.com/api.php", siteinfo(server="https://community.fandom.com"))
    web.routes["https://gone.fandom.com/api.php"] = lambda r: httpx.Response(
        301, headers={"location": f"https://community.fandom.com/api.php?{r.url.query.decode()}"})
    closed = add_wiki(engine, Listing("wikiapiary", "gone", api_url="https://gone.fandom.com/api.php"))
    s = check(engine, web)
    w = wiki(engine, closed)
    assert (w.status, w.status_reason) == ("defunct", "redirects to https://community.fandom.com/api.php")
    assert s.outcomes == {"redirected": 1}
    # the hub's location is not picked up from the redirect
    assert count(engine, D, wiki_id=closed) == 1 and count(engine, schema.merge_conflict) == 0


def test_second_address_of_a_wiki_is_merged_into_it(engine):
    web = Web()
    web.api("https://new.example/w/api.php", siteinfo(server="https://new.example"))
    web.routes["https://old.example/w/api.php"] = lambda r: httpx.Response(
        301, headers={"location": f"https://new.example/w/api.php?{r.url.query.decode()}"})
    new = add_wiki(engine, Listing("wikiapiary", "new", api_url="https://new.example/w/api.php"))
    old = add_wiki(engine, Listing("wikidata", "Q1", site_url="https://old.example"))
    check(engine, web, wiki_ids=[new])
    s = check(engine, web, wiki_ids=[old])
    assert s.outcomes == {"merged": 1}
    assert count(engine, W, id=old) == 0
    with engine.connect() as conn:
        domains = sorted(conn.execute(select(D.c.domain_key).where(D.c.wiki_id == new)).scalars())
        listed = conn.execute(select(schema.source_listing.c.wiki_id)).scalars().all()
    assert domains == ["new.example", "old.example"] and set(listed) == {new}
    assert count(engine, LOG, wiki_id=old) == 0 and count(engine, schema.merge_conflict) == 0
    # a later merge of the sources keeps them together
    assert merge(engine, SETTINGS).wikis_created == 0
    assert count(engine, W) == 1


def test_wiki_moved_to_its_bare_domain_stays_online(engine):
    web = Web()
    web.routes["https://en.moved.example/w/api.php"] = lambda r: httpx.Response(
        301, headers={"location": f"https://moved.example/w/api.php?{r.url.query.decode()}"})
    web.api("https://moved.example/w/api.php", siteinfo(server="https://moved.example"))
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://en.moved.example/w/api.php"))
    check(engine, web)
    w = wiki(engine, wid)
    assert (w.status, w.api_url) == ("online", "https://moved.example/w/api.php")


def test_smw_wiki_gets_smwinfo(engine):
    web = Web()
    body = siteinfo(server="//smw.example", extensions=(("Semantic MediaWiki", "5.1.0"),))

    def answer(request):
        if request.url.params.get("action") == "smwinfo":
            assert "propcount" in request.url.params["info"]
            return {"info": {"propcount": 120, "querycount": 7}}
        return body

    web.routes["https://smw.example/w/api.php"] = answer
    wid = add_wiki(engine, Listing("wikiapiary", "1", api_url="https://smw.example/w/api.php"))
    check(engine, web)
    assert facts(engine, wid)["smw_info"] == {"propcount": 120, "querycount": 7}


def test_wikimedia_wikis_use_the_stable_interval_and_keep_their_names(engine):
    web = Web()
    web.api("https://xx.wikipedia.org/w/api.php", siteinfo(server="//xx.wikipedia.org", sitename="Wikipedia"))
    wid = add_wiki(engine, Listing("wikimedia", "xxwiki", site_name="Xx Wikipedia", site_url="https://xx.wikipedia.org"))
    check(engine, web)
    w = wiki(engine, wid)
    assert w.site_name == "Xx Wikipedia"
    assert facts(engine, wid)["sitename"] == "Wikipedia"
    assert w.check_interval == timedelta(days=30)
    assert w.next_check_at - w.last_checked_at > timedelta(days=26)


def test_real_wikipedia_siteinfo(engine):
    body = json.loads((FIX / "en.wikipedia.org.json").read_text())["body"]
    web = Web()
    web.api("https://en.wikipedia.org/w/api.php", lambda: copy.deepcopy(body))
    wid = add_wiki(engine, Listing("wikimedia", "enwiki", site_url="https://en.wikipedia.org"))
    check(engine, web)
    assert wiki(engine, wid).status == "online"
    assert len(components(engine, wid)) == 281
    make_due(engine, wid)
    rows = count(engine, WC)
    check(engine, web)
    assert count(engine, WC) == rows  # git hashes are not versions: nothing churns


def test_excluded_wikis_are_not_checked_unless_named(engine):
    web = Web()
    web.api("https://x.fandom.com/api.php", siteinfo(server="https://x.fandom.com", scriptpath=""))
    wid = add_wiki(engine, Listing("wikiapiary", "f", api_url="https://x.fandom.com/api.php"),
                   settings=replace(SETTINGS, exclude_domains=("fandom.com",)))
    assert check(engine, web).checked == 0
    assert check(engine, web, wiki_ids=[wid]).outcomes == {"ok": 1}


def test_run_claims_in_batches_until_done(engine):
    web = Web()
    listings = []
    for i in range(25):
        web.api(f"https://w{i}.example/w/api.php", siteinfo(server=f"//w{i}.example"))
        listings.append(Listing("wikiapiary", str(i), api_url=f"https://w{i}.example/w/api.php"))
    add_wiki(engine, *listings)
    s = check(engine, web, replace(SETTINGS, check_pending=4))
    assert s.outcomes == {"ok": 25}
    assert count(engine, W, status="online") == 25
    assert check(engine, web, replace(SETTINGS, check_pending=4)).checked == 0  # nothing due now


def test_recording_needs_one_connection_at_a_time(engine, pg_url):
    # New components used to be created on a second connection while the result's
    # transaction held the first: with more saving threads than pool slots, they all
    # waited on each other. A one-connection pool hangs on the first such save.
    web = Web()
    listings = []
    for i in range(6):
        web.api(f"https://p{i}.example/w/api.php",
                siteinfo(server=f"//p{i}.example", extensions=((f"Only{i}", "1.0"),)))
        listings.append(Listing("wikiapiary", f"p{i}", api_url=f"https://p{i}.example/w/api.php"))
    add_wiki(engine, *listings)
    tiny = db.make_engine(pg_url, pool_size=1, max_overflow=0, pool_timeout=5)
    try:
        assert check(tiny, web).outcomes == {"ok": 6}
    finally:
        tiny.dispose()
    assert count(engine, W, status="online") == 6


def test_limit(engine):
    web = Web()
    for i in range(5):
        web.api(f"https://w{i}.example/w/api.php", siteinfo(server=f"//w{i}.example"))
        add_wiki(engine, Listing("wikiapiary", str(i), api_url=f"https://w{i}.example/w/api.php"))
    assert check(engine, web, limit=2).checked == 2
    assert check(engine, web).checked == 3


def test_claims_take_farms_round_robin(engine):
    # Added farm first, as a sync would: ordered by id alone, a 3-wiki claim would be all farm.
    for i in range(5):
        add_wiki(engine, Listing("miraheze", f"f{i}", site_url=f"https://f{i}.farm.example"))
    add_wiki(engine, Listing("wikiapiary", "solo", site_url="https://wiki.solo.example"))
    add_wiki(engine, Listing("wikiapiary", "other", site_url="https://other.example"))
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET next_check_at = now() - interval '1 day'"))
    now = datetime.now(UTC)
    first = claim(engine, "w", 3, lease=timedelta(minutes=5), run_started=now)
    hosts = sorted(t.page_urls[0] for t in first)
    assert hosts == ["https://f0.farm.example", "https://other.example", "https://wiki.solo.example"]
    rest = claim(engine, "w", 10, lease=timedelta(minutes=5), run_started=now)
    assert sorted(t.page_urls[0] for t in rest) == [f"https://f{i}.farm.example" for i in range(1, 5)]


def test_claims_hold_no_more_of_a_farm_than_per_farm(engine):
    # A farm is checked a request at a time: claiming more of it than fits in the
    # lease only gets the rest claimed again by the next batch and checked twice.
    for i in range(5):
        add_wiki(engine, Listing("miraheze", f"f{i}", site_url=f"https://f{i}.farm.example"))
    add_wiki(engine, Listing("wikiapiary", "other", site_url="https://other.example"))
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET next_check_at = now() - interval '1 day'"))
    now = datetime.now(UTC)
    first = claim(engine, "w", 10, lease=timedelta(minutes=5), run_started=now, per_farm=2)
    assert sorted(t.page_urls[0] for t in first) == [
        "https://f0.farm.example", "https://f1.farm.example", "https://other.example"]
    # what "w" already holds counts; another worker has its own allowance
    assert claim(engine, "w", 10, lease=timedelta(minutes=5), run_started=now, per_farm=2) == []
    other = claim(engine, "x", 10, lease=timedelta(minutes=5), run_started=now, per_farm=2)
    assert len(other) == 2


def test_run_with_a_farm_over_its_cap_still_checks_every_wiki(engine):
    web = Web()
    for i in range(7):
        web.api(f"https://f{i}.farm.example/w/api.php", siteinfo(server=f"//f{i}.farm.example"))
        add_wiki(engine, Listing("wikiapiary", str(i), api_url=f"https://f{i}.farm.example/w/api.php"))
    s = check(engine, web, replace(SETTINGS, farm_pending=2))
    assert s.outcomes == {"ok": 7} and s.lost_lease == 0
    assert count(engine, W, status="online") == 7


def test_claims_do_not_overlap_and_lost_leases_are_not_recorded(engine):
    web = Web()
    web.api("https://wiki.example/w/api.php", siteinfo())
    for i in range(4):
        add_wiki(engine, Listing("wikiapiary", str(i), api_url=f"https://w{i}.example/w/api.php"))
    now = datetime.now(UTC)
    first = claim(engine, "worker-a", 3, lease=timedelta(minutes=5), run_started=now)
    second = claim(engine, "worker-b", 3, lease=timedelta(minutes=5), run_started=now)
    assert len(first) == 3 and len(second) == 1
    assert not {t.id for t in first} & {t.id for t in second}

    # worker-a's lease expires and worker-c takes the wiki; worker-a's late result must not land
    stolen = first[0].id
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET lease_owner = 'worker-c' WHERE id = :id"), {"id": stolen})
    from everymediawiki.checker import CheckResult, ComponentIds, record_result
    rec = record_result(engine, first[0], CheckResult(stolen, "failed", now, 5, error_class="timeout"),
                        SETTINGS, "worker-a", ComponentIds(engine))
    assert not rec.written
    assert wiki(engine, stolen).consecutive_failures == 0

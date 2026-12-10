"""Source parsers on recorded or synthetic pages (see tests/fixtures/README.md), and fetch paging."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from everymediawiki.http import FetchError, PoliteClient
from everymediawiki.sources import SOURCES
from everymediawiki.sync import listing_row, read_capture

FIXTURES = Path(__file__).parent / "fixtures"


def listings(name):
    source = SOURCES[name]
    return {
        l.source_id: l
        for page in read_capture(FIXTURES, source)
        for l in source.parse(page.body)
    }


def located(listing):
    row = listing_row(listing)
    return row["domain"], row["domain_key"], row["path"]


# --- parsers ----------------------------------------------------------------


def test_wikimedia_real_sitematrix():
    got = listings("wikimedia")
    assert len(got) == 16
    en = got["enwiki"]
    assert (en.site_name, en.site_url, en.status) == ("English Wikipedia", "https://en.wikipedia.org", ())
    assert got["aawiki"].site_name == "Afar Wikipedia"
    assert got["dewiktionary"].site_name == "German Wiktionary"
    assert got["enwikinews"].site_name == "English Wikinews"
    assert got["metawiki"].site_name == "Meta-Wiki"  # special wikis keep their own name
    assert got["wikidatawiki"].site_name == "Wikidata"  # not the matrix's generic "Wikipedia"
    assert en.raw["lang"] == "en" and en.raw["localname"] == "English"
    assert located(en) == ("en.wikipedia.org", "en.wikipedia.org", "")
    assert got["aawiki"].status == ("closed",)
    assert got["advisorswiki"].status == ("private",)
    assert got["aewikimedia"].status == ("fishbowl",)
    assert got["commonswiki"].site_name == "Wikimedia Commons" and got["commonswiki"].status == ()


@pytest.mark.parametrize(
    ("language", "code", "sitename", "expected"),
    [("Sicilian", "wiktionary", "Wikizziunariu", "Sicilian Wiktionary"),
     ("French", "wiki", "Wikipédia", "French Wikipedia"),
     ("Simple English", "wiki", "Wikipedia", "Simple English Wikipedia"),
     ("English", "newproject", "Wikifuture", "English Wikifuture"),  # unknown project: its sitename
     (None, "wiki", "Wikipedia", "Wikipedia")],
)
def test_wikimedia_edition_names(language, code, sitename, expected):
    from everymediawiki.sources.wikimedia import edition_name

    assert edition_name(language, code, sitename) == expected


def test_wikiapiary_website_template():
    got = listings("wikiapiary")
    assert set(got) == {"1001", "1002", "1003", "1004", "1005", "1007"}  # 1006 has no template

    ex = got["1001"]
    assert ex.site_name == "Example Wiki"
    assert ex.api_url == "https://www.example.org/w/api.php"
    assert ex.status == ("active", "audited")
    assert ex.raw["template"]["Internet Archive identifier"] == "wiki-example.org"
    assert ex.raw["template"]["Check every"] == "240"
    assert located(ex) == ("www.example.org", "example.org", "")

    es = got["1002"]
    assert located(es) == ("x.fandom.com", "x.fandom.com", "/es")
    assert es.raw["template"]["Farm"] == "Fandom"

    dead = got["1004"]  # lowercase template name, empty API URL, "yes" in lowercase
    assert dead.api_url is None
    assert dead.status == ("defunct", "audited", "error")
    assert located(dead) == ("dead.example.net", "dead.example.net", "")

    assert located(got["1005"]) == ("xn--bcher-kva.example", "xn--bcher-kva.example", "")
    assert got["1003"].api_url == "https://later.example.com/api.php"  # content from the rvcontinue batch
    assert located(got["1007"]) == (None, None, None)  # unusable URL is kept, unlocated


def test_miraheze_wikidiscover():
    got = listings("miraheze")
    assert set(got) == {"metawiki", "customwiki", "secretwiki", "exemptwiki", "gonewiki"}
    assert got["metawiki"].status == ("active", "public")
    assert got["customwiki"].status == ("active", "public", "locked")
    assert located(got["customwiki"]) == ("wiki.custom-domain.example", "wiki.custom-domain.example", "")
    assert got["secretwiki"].status == ("inactive", "private")
    assert got["exemptwiki"].status == ("inactive-exempt", "public")
    assert got["gonewiki"].status == ("deleted", "public")
    assert got["gonewiki"].raw["deletiondate"] == "2025-05-05T00:00:00Z"


def test_miraheze_formatversion_1_flags():
    body = {"query": {"wikidiscover": {"wikis": {"a": {"dbname": "a", "url": "https://a.miraheze.org",
                                                       "public": "", "closed": "", "active": False}}}}}
    (listing,) = SOURCES["miraheze"].parse(body)
    assert listing.status == ("closed", "public")


def test_wikibase_world_grouped():
    got = listings("wikibase-world")
    assert set(got) == {"Q11", "Q12", "Q13"}
    q11 = got["Q11"]
    assert q11.site_name == "Example Wikibase"
    assert q11.site_url == "https://example.wikibase.cloud"
    assert q11.raw["urls"] == ["https://example.wikibase.cloud", "https://www.example-alias.org/wiki/Main_Page"]
    assert q11.raw["hosts"] == ["wikibase.cloud"]
    assert q11.raw["exact_match"] == ["http://www.wikidata.org/entity/Q4115189"]
    assert q11.status == ("online",)
    assert got["Q12"].status == ("read-only",)
    assert got["Q13"].site_url is None
    assert got["Q13"].status == ("availability:Q999", "offline-permanently")


def test_wikibase_world_ungrouped_rows_are_merged():
    E = "https://wikibase.world/entity/"
    rows = [
        {"item": {"value": E + "Q5"}, "url": {"value": "https://b.example"}, "availability": {"value": E + "Q54"}},
        {"item": {"value": E + "Q5"}, "url": {"value": "https://a.example"}, "label": {"value": "Five"}},
    ]
    (listing,) = SOURCES["wikibase-world"].parse({"results": {"bindings": rows}})
    assert listing.site_url == "https://a.example"
    assert listing.raw["urls"] == ["https://a.example", "https://b.example"]
    assert (listing.site_name, listing.status) == ("Five", ("online",))


def test_wikibase_cloud():
    got = listings("wikibase-cloud")
    assert set(got) == {"7", "9", "12"}
    assert got["7"].site_url == "https://alpha.wikibase.cloud"
    assert got["7"].raw["wiki_site_stats"]["pages"] == 120
    assert located(got["9"]) == ("data.example.org", "data.example.org", "")
    assert located(got["12"])[0] == "xn--bcher-kva.wikibase.cloud"


# --- fetch paging -----------------------------------------------------------


def serve_fixtures(name):
    """A mock server returning the fixture pages in order, recording each request's query."""
    bodies = [p.body for p in read_capture(FIXTURES, SOURCES[name])]
    requests = []

    def handler(request):
        requests.append({k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()})
        return httpx.Response(200, json=bodies[len(requests) - 1])

    client = PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(handler))
    return client, requests


def test_wikiapiary_fetch_follows_continue_and_resumes():
    source = SOURCES["wikiapiary"]
    client, requests = serve_fixtures("wikiapiary")
    pages = list(source.fetch(client))
    assert len(pages) == 3 and pages[-1].next_cursor is None
    assert requests[0]["generator"] == "categorymembers" and requests[0]["gcmtitle"] == "Category:Website"
    assert requests[0]["rvslots"] == "main" and requests[0]["formatversion"] == "2"
    assert "gcmcontinue" not in requests[0]
    assert requests[1]["gcmcontinue"] == "page|4b4c|1003"
    assert requests[2]["rvcontinue"] == "1003|9"

    client, requests = serve_fixtures("wikiapiary")
    list(source.fetch(client, pages[0].next_cursor))
    assert requests[0]["gcmcontinue"] == "page|4b4c|1003"


def test_miraheze_fetch_pages_by_offset(monkeypatch):
    # The real API sends no continue block: keep going while pages are full.
    monkeypatch.setattr(SOURCES["miraheze"], "limit", 3)
    client, requests = serve_fixtures("miraheze")
    pages = list(SOURCES["miraheze"].fetch(client))
    assert len(pages) == 2
    assert requests[0]["list"] == "wikidiscover" and requests[0]["wdstate"] == "all"
    assert requests[0]["wdlimit"] == "3"
    assert "wdoffset" not in requests[0] and requests[1]["wdoffset"] == "3"
    assert pages[0].next_cursor == {"wdoffset": 3} and pages[1].next_cursor is None

    client, requests = serve_fixtures("miraheze")
    list(SOURCES["miraheze"].fetch(client, pages[0].next_cursor))
    assert requests[0]["wdoffset"] == "3"


def test_wikibase_cloud_fetch_pages_until_last():
    client, requests = serve_fixtures("wikibase-cloud")
    pages = list(SOURCES["wikibase-cloud"].fetch(client))
    assert [r["page"] for r in requests] == ["1", "2"]
    assert pages[0].next_cursor == {"page": 2} and pages[1].next_cursor is None
    assert requests[0]["per_page"] == "100"


def test_wikibase_world_fetch_sends_query():
    client, requests = serve_fixtures("wikibase-world")
    (page,) = SOURCES["wikibase-world"].fetch(client)
    assert "wdt:P3 wd:Q10" in requests[0]["query"]
    assert page.next_cursor is None


def test_wikimedia_fetch():
    client, requests = serve_fixtures("wikimedia")
    (page,) = SOURCES["wikimedia"].fetch(client)
    assert requests[0]["action"] == "sitematrix" and requests[0]["smlimit"] == "5000"


@pytest.mark.parametrize("name", list(SOURCES))
def test_every_source_has_fixtures(name):
    assert list((FIXTURES / name).glob("page-*.json")), f"no fixtures for {name}"
    for path in (FIXTURES / name).glob("page-*.json"):
        assert json.loads(path.read_text())["source"] == name


# --- wiki.gg and Wikidata ------------------------------------------------------


def test_wikigg_directory_pages():
    got = listings("wikigg")
    assert set(got) == {"weirdalyankovic", "coronationday", "gnorp", "adaca", "aivi", "allwillfall"}
    w = got["weirdalyankovic"]
    assert (w.site_name, w.site_url) == ('"Weird Al" Yankovic Wiki', "https://weirdalyankovic.wiki.gg")
    assert located(w) == ("weirdalyankovic.wiki.gg", "weirdalyankovic.wiki.gg", "")


def wikigg_page(n, keys, last=False):
    cards = "".join(
        f'<div id="c__{k}" class="w" title="{k.title()} Wiki"><a data-testid="linkElement" '
        f'href="https://{k}.wiki.gg" target="_self">' for k in keys)
    chrome = '<a href="https://www.wiki.gg">wiki.gg</a><div title="Support"><a href="https://support.wiki.gg">'
    pager = "" if last else f'<a href="https://www.wiki.gg/wikis?comp-abc123_page={n + 1}">next</a>'
    return f"<html>{chrome}{cards}{pager}</html>"


def test_wikigg_fetch_follows_the_pager_and_resumes():
    pages = {"1": wikigg_page(1, ["a", "b"]), "2": wikigg_page(2, ["c"]), "3": wikigg_page(3, ["d"], last=True)}
    requests = []

    def handler(request):
        n = request.url.params.get("comp-abc123_page", "1")
        requests.append(n)
        return httpx.Response(200, text=pages[n], headers={"content-type": "text/html"})

    client = PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(handler))
    got = list(SOURCES["wikigg"].fetch(client))
    assert requests == ["1", "2", "3"]
    assert [[w["url"] for w in p.body["wikis"]] for p in got] == [
        ["https://a.wiki.gg", "https://b.wiki.gg"], ["https://c.wiki.gg"], ["https://d.wiki.gg"]]
    assert got[0].next_cursor == {"page": 2, "param": "comp-abc123_page"} and got[-1].next_cursor is None

    requests.clear()
    list(SOURCES["wikigg"].fetch(client, got[0].next_cursor))
    assert requests == ["2", "3"]


def test_wikigg_fetch_fails_loudly_when_the_layout_changes():
    client = PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text="<html>redesigned</html>")))
    with pytest.raises(FetchError, match="layout"):
        list(SOURCES["wikigg"].fetch(client))


def test_wikidata_items_running_mediawiki():
    got = listings("wikidata")
    assert set(got) == {"Q52", "Q10000008", "Q101550220", "Q105959356", "Q107339096", "Q114890796"}
    two = got["Q105959356"]
    assert two.site_name == "Kinowiki" and len(two.extra_urls) == 1
    assert got["Q107339096"].status == ("dissolved",) and got["Q52"].status == ()
    assert got["Q114890796"].site_url is None and located(got["Q114890796"]) == (None, None, None)
    assert located(got["Q101550220"])[0] == "gamicus.fandom.com"


def test_wikidata_item_with_sibling_subdomains_is_one_wiki_per_site():
    def binding(urls):
        return {"results": {"bindings": [{
            "item": {"value": "http://www.wikidata.org/entity/Q1"}, "name": {"value": "Farm"},
            "urls": {"value": " ".join(urls)}}]}}

    farm = list(SOURCES["wikidata"].parse(binding([
        "https://fr.farm.example/", "https://www.farm.example/", "https://fi.farm.example/",
        "https://fi.farm.example/wiki/Etusivu"])))
    assert [(x.source_id, x.site_url, x.extra_urls) for x in farm] == [
        ("Q1", "https://fi.farm.example/", ("https://fi.farm.example/wiki/Etusivu",)),
        ("Q1#fr.farm.example", "https://fr.farm.example/", ()),
        ("Q1#farm.example", "https://www.farm.example/", ()),
    ]
    assert farm[0].site_name == "Farm" and farm[1].raw["site"] == "fr.farm.example"

    # Unrelated domains, or subdomain-like hosts under different parents, are one wiki's addresses.
    for urls in (["https://a.net", "https://a.wiki"], ["https://x.a.com", "https://x.b.com"],
                 ["https://a.example/", "https://a.example/de/wiki/Hauptseite"]):
        (one,) = SOURCES["wikidata"].parse(binding(urls))
        assert (one.source_id, one.site_url, one.extra_urls, "site" in one.raw) == ("Q1", urls[0], tuple(urls[1:]), False)


def test_wikidata_fetch_sends_query():
    client, requests = serve_fixtures("wikidata")
    (page,) = SOURCES["wikidata"].fetch(client)
    assert "wdt:P408 wd:Q83" in requests[0]["query"] and "wdt:P856" in requests[0]["query"]
    assert page.next_cursor is None


# --- Weird Gloop ------------------------------------------------------------


def test_weirdgloop_interwiki_map_and_homepage():
    got = listings("weirdgloop")
    assert set(got) == {
        "minecraft.wiki/", "fr.minecraft.wiki/", "runescape.wiki/", "wiki.subnautica.com/sn/",
        "wiki.leagueoflegends.com/en-us/",                                    # from the interwiki map
        "hypixelskyblock.minecraft.wiki/", "meta.weirdgloop.org/", "wiki.warframe.com/",  # homepage only
    }  # mediawiki.org (the "mw" prefix) and weirdgloop.org itself are skipped
    assert got["minecraft.wiki/"].raw == {"interwiki_prefixes": ["enmcw", "mcw"]}  # kept though the homepage links it too
    assert got["meta.weirdgloop.org/"].raw == {"from": "homepage"}
    assert located(got["wiki.subnautica.com/sn/"]) == ("wiki.subnautica.com", "wiki.subnautica.com", "/sn")
    assert located(got["fr.minecraft.wiki/"]) == ("fr.minecraft.wiki", "fr.minecraft.wiki", "")


def test_weirdgloop_fetch_reads_both_lists_into_one_page():
    def handler(request):
        if request.url.host == "meta.weirdgloop.org":
            assert request.url.params["siprop"] == "interwikimap"
            return httpx.Response(200, json={"query": {"interwikimap": [
                {"prefix": "gtaw", "url": "https://gta.wiki/w/$1"}]}})
        return httpx.Response(200, text='<a href="https://gta.wiki/">GTA</a><a href="https://new.example/">New</a>')

    client = PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(handler))
    (page,) = SOURCES["weirdgloop"].fetch(client)
    assert page.next_cursor is None
    assert {l.source_id: l.raw for l in SOURCES["weirdgloop"].parse(page.body)} == {
        "gta.wiki/": {"interwiki_prefixes": ["gtaw"]}, "new.example/": {"from": "homepage"}}


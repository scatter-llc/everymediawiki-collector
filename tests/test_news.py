"""World News: source parsers, the checker's judgements, promotion and matching."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, text

from everymediawiki import schema
from everymediawiki.config import Settings
from everymediawiki.fetcher import Response, WikiFetcher
from everymediawiki.http import PoliteClient
from everymediawiki.news import checker, match, promote, report
from everymediawiki.news.sources import CORE_CLASSES, GdeltDomains, NewsListing, WikidataNews
from everymediawiki.news.store import listing_row, upsert_news_listings

NOW = datetime(2026, 12, 14, tzinfo=UTC)


def binding(**values):
    return {k: {"type": "literal", "value": v} for k, v in values.items()}


def sparql(*rows):
    return {"results": {"bindings": list(rows)}}


# --- sources ------------------------------------------------------------------


def test_settings_default_classes_are_the_core():
    assert Settings().news_wikidata_classes == CORE_CLASSES


def test_wikidata_listing_per_host_with_labels_kept():
    body = sparql(
        {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q100"},
         **binding(itemLabel="The Paper", urls="https://www.paper.example/ https://sport.paper.example/x",
                   classes="Q1110794 Q11032", countries="Q30", issnls="1234-5678", end="2020-01-01T00:00:00Z")},
        {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q200"},
         **binding(itemLabel="Q200", urls="https://www.facebook.com/somepaper")},
    )
    listings = list(WikidataNews().parse(body))
    assert [(l.source_id, l.url) for l in listings] == [
        ("Q100", "https://www.paper.example/"),
        ("Q100#sport.paper.example", "https://sport.paper.example/x"),
        ("Q200", "https://www.facebook.com/somepaper"),
    ]
    first = listings[0]
    assert first.name == "The Paper" and first.record_url == "https://www.wikidata.org/wiki/Q100"
    assert first.labels == {"classes": ["Q11032", "Q1110794"], "countries": ["Q30"], "issn_l": ["1234-5678"],
                            "dissolved": "2020-01-01T00:00:00Z"}
    assert listings[2].name is None  # the label service's fallback is not a name
    row = listing_row(listings[2])
    assert row["domain_key"] is None and row["raw"]["platform"] == "facebook.com"


def test_wikidata_fetch_resumes_at_next_class():
    seen = []

    def handler(request):
        seen.append(request.url.params["query"])
        return httpx.Response(200, json=sparql())

    client = PoliteClient("test", min_interval=0, transport=httpx.MockTransport(handler))
    pages = list(WikidataNews(("Q1", "Q2", "Q3")).fetch(client, {"class_index": 1}))
    assert [p.next_cursor for p in pages] == [{"class_index": 2}, None]
    assert "wd:Q2 " in seen[0] and "wd:Q3 " in seen[1]


def test_gdelt_parse_groups_countries():
    body = "0-100.it\tIT\tItaly\nbbc.co.uk\tUK\tUnited Kingdom\nbbc.co.uk\tUS\tUnited States\n\nbad line\n"
    listings = {l.source_id: l for l in GdeltDomains().parse(body)}
    assert set(listings) == {"0-100.it", "bbc.co.uk"}
    assert listings["bbc.co.uk"].labels == {"country_fips": ["UK", "US"], "country": ["United Kingdom", "United States"]}
    assert listings["bbc.co.uk"].record_url.endswith("MASTER-GDELTDOMAINSBYCOUNTRY-MAY2018.TXT")


# --- checker judgements --------------------------------------------------------


def resp(status, body=b"", headers=None, url="https://paper.example/"):
    return Response(url, status, body, httpx.Headers(headers or {}))


@pytest.mark.parametrize("status, body, headers, outcome", [
    (200, b"<html lang='fr'><title>Le Journal</title></html>", None, "answered"),
    (403, b"Forbidden", None, "blocked"),
    (451, b"", None, "blocked"),
    (429, b"", None, "blocked"),
    (503, b"<title>Just a moment...</title>", {"server": "cloudflare"}, "blocked"),
    (200, b"<html>px-captcha</html>", None, "blocked"),
    (403, b"", {"cf-mitigated": "challenge"}, "blocked"),
    (404, b"", None, "failed"),
    (500, b"oops", None, "failed"),
])
def test_classify(status, body, headers, outcome):
    assert checker.classify("https://paper.example/", resp(status, body, headers), NOW).outcome == outcome


def test_classify_records_page_facts_and_final_host():
    r = checker.classify("https://paper.example/", resp(
        200, b'<html lang="fr"><link rel="alternate" type="application/atom+xml" href="https://paper.example/atom">',
        url="https://www.paper.example/fr/"), NOW)
    assert r.facts == {"html_lang": "fr", "feeds": ["https://paper.example/atom"], "final_host": "paper.example"}


# --- the pipeline against Postgres --------------------------------------------


class Web:
    def __init__(self, routes):
        self.routes = routes

    def __call__(self, request):
        url = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        route = self.routes.get(url)
        if route is None:
            if request.url.host.endswith("dead.example"):
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(404, text="not found")
        return route()


@pytest.mark.postgres
def test_pipeline_end_to_end(engine):
    wd = "news-wikidata"
    listings = [
        NewsListing(wd, "Q1", "https://www.paper.example/", "The Paper", {"classes": ["Q1110794"]},
                    "https://www.wikidata.org/wiki/Q1", {"qid": "Q1"}),
        NewsListing(wd, "Q2", "https://walled.example/", "Walled", {"classes": ["Q17232649"]},
                    "https://www.wikidata.org/wiki/Q2", {"qid": "Q2"}),
        NewsListing(wd, "Q3", "https://dead.example/", "Dead", {}, "https://www.wikidata.org/wiki/Q3", {"qid": "Q3"}),
        NewsListing(wd, "Q4", "https://twitter.com/q4", "Only a tweet", {}, None, {"qid": "Q4"}),
    ]
    gdelt = [NewsListing("news-gdelt", "paper.example", "paper.example", None,
                         {"country_fips": ["UK"], "country": ["United Kingdom"]}, "https://gdelt.example/list"),
             NewsListing("news-gdelt", "gdelt-only.example", "gdelt-only.example", None, {}, "https://gdelt.example/list")]
    with engine.begin() as conn:
        assert upsert_news_listings(conn, listings) == (4, 1)
        assert upsert_news_listings(conn, gdelt) == (2, 0)
        sites = dict(conn.execute(select(schema.news_site.c.domain_key, schema.news_site.c.id)).all())
    assert set(sites) == {"paper.example", "walled.example", "dead.example", "gdelt-only.example"}

    web = Web({
        "https://www.paper.example/": lambda: httpx.Response(
            200, html='<html lang="en"><head><title>The Paper</title>'
                      '<meta property="og:site_name" content="The Paper">'
                      '<link rel="alternate" type="application/rss+xml" href="/rss"></head></html>'),
        "https://www.paper.example/robots.txt": lambda: httpx.Response(
            200, text="Sitemap: https://www.paper.example/news-sitemap.xml\n"),
        "https://walled.example/": lambda: httpx.Response(403, text="Forbidden"),
    })
    settings = Settings(dns_precheck=False, host_interval=0.0, defunct_after_failures=1)

    async def go():
        fetcher = WikiFetcher("test", interval=0, dns_precheck=False, transport=httpx.MockTransport(web))
        try:
            return await checker.run_checks(engine, settings, sources=[wd], fetcher=fetcher)
        finally:
            await fetcher.aclose()

    summary = asyncio.run(go())
    assert dict(summary.outcomes) == {"answered": 1, "blocked": 1, "failed": 1}

    with engine.connect() as conn:
        status = dict(conn.execute(select(schema.news_site.c.domain_key, schema.news_site.c.status)).all())
        facts = dict(conn.execute(select(schema.news_observation.c.key, schema.news_observation.c.value)
                                  .where(schema.news_observation.c.site_id == sites["paper.example"])).all())
    assert status == {"paper.example": "online", "walled.example": "online", "dead.example": "defunct",
                      "gdelt-only.example": "candidate"}
    assert facts == {"html_lang": "en", "site_name": "The Paper", "title": "The Paper",
                     "feeds": ["https://www.paper.example/rss"], "final_host": "paper.example",
                     "sitemaps": ["https://www.paper.example/news-sitemap.xml"],
                     "news_sitemaps": ["https://www.paper.example/news-sitemap.xml"]}

    result = promote.promote(engine)
    assert result.promoted == 2 and result.by_reason == {"seed": 2}

    def wdqs(request):
        query = request.url.params["query"]
        if "wdt:P901" in query:
            return httpx.Response(200, json=sparql(
                {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q145"},
                 **binding(code="UK", itemLabel="United Kingdom", iso2="GB")}))
        assert "<https://www.paper.example/>" in query
        return httpx.Response(200, json=sparql(
            {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1"},
             **binding(itemLabel="The Paper", url="https://www.paper.example/", classes="Q1110794")},
            {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q9"},
             **binding(itemLabel="Paper Group", url="https://paper.example", classes="Q4830453")},
        ))

    client = PoliteClient("test", min_interval=0, transport=httpx.MockTransport(wdqs))
    m = match.match(engine, client)
    assert m.sites == 2
    assert match.resolve_places(engine, client) == (1, 0)
    with engine.connect() as conn:
        decided = {(r.site_id, r.role): (r.decision, r.qid, list(r.candidates))
                   for r in conn.execute(select(schema.news_wd_match))}
        entities = conn.execute(text("SELECT count(DISTINCT qid) FROM news_wd_entity")).scalar_one()
    paper, walled = sites["paper.example"], sites["walled.example"]
    assert decided[(paper, "publication")] == ("ambiguous", None, ["Q1", "Q9"])  # newspaper and its company
    assert decided[(paper, "website")] == ("none", None, ["Q1", "Q9"])
    assert decided[(walled, "website")] == ("matched", "Q2", ["Q2"])  # from the listing: news website only
    assert entities == 3

    data = report.build(engine)
    by_source = {s["source"]: s for s in data["sources"]}
    assert by_source["news-wikidata"]["promoted"] == 2
    assert by_source["news-gdelt"]["corroborated"] == 1
    assert data["bot_walls"] == {"HTTP 403": 1}
    assert data["places"] == {"fips:resolved": 1}
    assert "news-gdelt & news-wikidata: 1" in report.render(data)


@pytest.mark.postgres
def test_match_leaves_sites_undecided_when_a_lookup_fails(engine):
    with engine.begin() as conn:
        upsert_news_listings(conn, [NewsListing("news-wikidata", "Q1", "https://paper.example/", "P", {},
                                                None, {"qid": "Q1"})])
        conn.execute(text("UPDATE news_site SET status = 'online', promoted_at = now()"))
    client = PoliteClient("test", min_interval=0, max_retries=0,
                          transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    r = match.match(engine, client)
    assert (r.sites, r.failed) == (0, 1)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM news_wd_match")).scalar_one() == 0


@pytest.mark.postgres
def test_gdelt_alone_promotes_only_a_site_that_says_it_publishes_news(engine):
    with engine.begin() as conn:
        upsert_news_listings(conn, [
            NewsListing("news-gdelt", d, d, None, {}, "https://gdelt.example/list")
            for d in ("sitemap.example", "newsorg.example", "bank.example")])
        conn.execute(text("UPDATE news_site SET status = 'online'"))
        conn.execute(text("""
            INSERT INTO news_observation (site_id, key, value, valid_from, last_confirmed)
            SELECT id, k, CAST(v AS jsonb), now(), now() FROM news_site,
                   (VALUES ('sitemap.example', 'news_sitemaps', '["https://sitemap.example/news.xml"]'),
                           ('newsorg.example', 'schema_types', '["NewsMediaOrganization"]'),
                           ('bank.example', 'schema_types', '["Organization"]'),
                           ('bank.example', 'sitemaps', '["https://bank.example/sitemap.xml"]')) AS o(d, k, v)
            WHERE domain_key = o.d
        """))
    result = promote.promote(engine)
    assert result.promoted == 2 and result.by_reason == {"site": 2} and result.held_online == 1
    with engine.connect() as conn:
        promoted = set(conn.execute(text("SELECT domain_key FROM news_site WHERE promoted_at IS NOT NULL")).scalars())
    assert promoted == {"sitemap.example", "newsorg.example"}

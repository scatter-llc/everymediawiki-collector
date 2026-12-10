"""emw report and emw maintain."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from everymediawiki import cli
from everymediawiki.checker import run_checks
from everymediawiki.config import Settings
from everymediawiki.fetcher import WikiFetcher
from everymediawiki.maintain import maintain, monthly_partitions
from everymediawiki.merge import merge
from everymediawiki.report import build_report, format_report, parse_since
from everymediawiki.sources import Listing
from everymediawiki.sync import upsert_listings

pytestmark = pytest.mark.postgres

SETTINGS = Settings(dns_precheck=False, host_interval=0.0, defunct_after_failures=1,
                    exclude_domains=("fandom.com", "wikia.com", "wikia.org"))


def siteinfo(version):
    return {"query": {
        "general": {"generator": f"MediaWiki {version}", "server": "//up.example", "scriptpath": "/w",
                    "articlepath": "/wiki/$1", "sitename": "Up", "lang": "en"},
        "statistics": {"pages": 1, "articles": 1, "edits": 1, "images": 0, "users": 1,
                       "activeusers": 1, "admins": 1, "jobs": 0},
    }}


def answer(request):
    if request.url.host == "up.example" and request.url.path == "/w/api.php":
        return httpx.Response(200, json=siteinfo("1.43.1"))
    return httpx.Response(502)


def scenario(engine):
    with engine.begin() as conn:
        upsert_listings(conn, [
            Listing("wikiapiary", "1", site_name="Up", api_url="https://up.example/w/api.php"),
            Listing("miraheze", "upwiki", site_url="https://up.example"),
            Listing("wikiapiary", "2", site_name="Down", api_url="https://down.example/w/api.php"),
            Listing("wikiapiary", "3", site_name="Nowhere"),
            Listing("fandom", "f", site_url="https://x.fandom.com"),
        ])
    merge(engine, SETTINGS)

    async def go():
        f = WikiFetcher("TestBot/1", interval=0, dns_precheck=False, transport=httpx.MockTransport(answer))
        try:
            return await run_checks(engine, SETTINGS, fetcher=f)
        finally:
            await f.aclose()
    asyncio.run(go())


def test_parse_since():
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    assert parse_since("12h", now) == datetime(2026, 12, 8, tzinfo=UTC)
    assert parse_since("2w", now) == now - timedelta(days=14)
    assert parse_since("2026-12-01T06:00:00+01:00", now).hour == 6
    with pytest.raises(ValueError):
        parse_since("last tuesday", now)


def test_report(engine):
    scenario(engine)
    since = datetime.now(UTC) - timedelta(days=1)
    r = build_report(engine, since)
    assert r["wikis"]["by_status"] == {"candidate": 0, "online": 1, "private": 0, "unreachable": 0, "defunct": 1,
                                     "excluded": 1}
    src = {s["source"]: s for s in r["sources"]}
    assert (src["wikiapiary"]["listings"], src["wikiapiary"]["unlocated"], src["wikiapiary"]["wikis"]) == (3, 1, 2)
    assert (src["wikiapiary"]["online"], src["wikiapiary"]["defunct"], src["wikiapiary"]["only_here"]) == (1, 1, 1)
    assert src["miraheze"]["only_here"] == 0
    assert r["overlap"] == [{"a": "miraheze", "b": "wikiapiary", "wikis": 1}]
    assert {x["n_sources"]: x["wikis"] for x in r["listed_by"]} == {1: 2, 2: 1}
    outcomes = {x["outcome"]: x["n"] for x in r["checks"]["by_outcome"]}
    assert outcomes == {"ok": 1, "failed": 1}
    assert r["checks"]["errors"] == [{"error": "http", "n": 1}]
    assert r["checks"]["backlog"]["due"] == 0
    assert [x["site_name"] for x in r["changes"]["newly_defunct"]] == ["Down"]
    assert [x["site_name"] for x in r["changes"]["newly_online"]] == ["Up"]
    assert r["changes"]["wikis_changed"] == 3
    assert r["mw_versions"] == [{"version": "1.43", "wikis": 1}]

    later = build_report(engine, datetime.now(UTC) + timedelta(minutes=1))
    assert later["checks"]["by_outcome"] == [] and later["changes"]["newly_defunct"] == []

    text_out = format_report(r)
    for expected in ("Wikis: 3", "miraheze & wikiapiary: 1 wikis in common", "newly defunct:",
                     "failures: http 1", "MediaWiki versions (online wikis): 1.43 1"):
        assert expected in text_out


def test_report_on_empty_registry(engine):
    r = build_report(engine, datetime.now(UTC) - timedelta(days=7))
    assert r["wikis"]["total"] == 0
    assert "Checks (recent)\n  none" in format_report(r)


def test_report_cli(pg_url, engine, monkeypatch, capsys):
    scenario(engine)
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    monkeypatch.delenv("EMW_CONFIG", raising=False)
    assert cli.main(["report", "--json", "--since", "1d"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["wikis"]["by_status"]["online"] == 1
    assert cli.main(["report"]) == 0
    assert "Last sync per source" in capsys.readouterr().out


def add_partition(engine, month: date):
    with engine.begin() as conn:
        end = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
        conn.execute(text(f"CREATE TABLE check_log_{month:%Y_%m} PARTITION OF check_log "
                          f"FOR VALUES FROM ('{month}') TO ('{end}')"))


def test_maintain_drops_old_check_log_months_only(engine):
    today = datetime.now(UTC).date()
    old, kept = date(today.year - 3, 1, 1), date(today.year - 3, 2, 1)
    add_partition(engine, old)
    add_partition(engine, kept)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO wiki (status) VALUES ('candidate')"))
        conn.execute(text("""INSERT INTO check_log (wiki_id, checked_at, outcome)
            SELECT id, t, 'ok' FROM wiki, unnest(CAST(:ts AS timestamptz[])) t"""),
            {"ts": [f"{today.year - 4}-06-01", f"{old}", f"{kept}", f"{today}"]})
        conn.execute(text("""INSERT INTO statistics (wiki_id, observed_at, pages)
            SELECT id, :t, 1 FROM wiki"""), {"t": f"{today.year - 4}-06-01"})

    months = (today.year * 12 + today.month) - ((today.year - 3) * 12 + 2)  # keeps `kept` exactly
    dry = maintain(engine, months, dry_run=True)
    assert dry.dropped == [f"check_log_{old:%Y_%m}"] and dry.default_rows_deleted == 1
    with engine.connect() as conn:
        assert f"check_log_{old:%Y_%m}" in monthly_partitions(conn, "check_log")

    r = maintain(engine, months)
    assert r.dropped == [f"check_log_{old:%Y_%m}"] and r.default_rows_deleted == 1
    assert r.default_rows == {"statistics": 1, "check_log": 0}
    with engine.connect() as conn:
        parts = monthly_partitions(conn, "check_log")
        assert f"check_log_{old:%Y_%m}" not in parts and f"check_log_{kept:%Y_%m}" in parts
        assert conn.execute(text("SELECT count(*) FROM check_log")).scalar_one() == 2
        assert conn.execute(text("SELECT count(*) FROM statistics")).scalar_one() == 1
    assert maintain(engine, months).dropped == []
    with pytest.raises(ValueError):
        maintain(engine, 0)


def test_maintain_cli(pg_url, engine, monkeypatch, capsys):
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    monkeypatch.delenv("EMW_CONFIG", raising=False)
    assert cli.main(["maintain", "--dry-run"]) == 0
    assert "would drop 0 check_log month(s) older than 13 months" in capsys.readouterr().out

"""Loading sources into PostgreSQL."""

import json
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select, text

from everymediawiki import schema
from everymediawiki.cli import main
from everymediawiki.http import PoliteClient
from everymediawiki.sources import SOURCES
from everymediawiki.sync import capture, read_capture, sync_source

pytestmark = pytest.mark.postgres

FIXTURES = Path(__file__).parent / "fixtures"
L = schema.source_listing
RUNS = schema.source_sync


def counts(engine):
    with engine.connect() as conn:
        return dict(conn.execute(select(L.c.source, func.count()).group_by(L.c.source)).all())


def runs(engine, source):
    with engine.connect() as conn:
        return conn.execute(select(RUNS).where(RUNS.c.source == source).order_by(RUNS.c.id)).all()


def test_sync_all_fixtures(engine):
    results = {name: sync_source(engine, s, from_dir=FIXTURES) for name, s in SOURCES.items()}
    assert {n: r.status for n, r in results.items()} == dict.fromkeys(SOURCES, "done")
    assert counts(engine) == {"wikimedia": 16, "wikiapiary": 6, "miraheze": 5,
                              "wikibase-world": 3, "wikibase-cloud": 3, "wikigg": 6, "wikidata": 6,
                              "weirdgloop": 8}
    assert results["wikiapiary"].unlocated == 1
    assert results["wikibase-world"].unlocated == 1  # Q13 has no URL
    assert results["wikidata"].unlocated == 1  # Q114890796 has no official website

    with engine.connect() as conn:
        es = conn.execute(select(L).where(L.c.source == "wikiapiary", L.c.source_id == "1002")).one()
        assert (es.domain, es.domain_key, es.path) == ("x.fandom.com", "x.fandom.com", "/es")
        assert es.raw["template"]["Farm"] == "Fandom"
        assert es.source_status == ["active"]
        run = runs(engine, "wikiapiary")[0]
        assert (run.status, run.pages, run.listings, run.origin) == ("done", 3, 6, str(FIXTURES))
        assert run.finished_at is not None


def test_resync_keeps_first_seen_and_updates_values(engine, tmp_path):
    source = SOURCES["wikibase-cloud"]
    sync_source(engine, source, from_dir=FIXTURES)
    with engine.connect() as conn:
        before = conn.execute(select(L.c.source_id, L.c.first_seen, L.c.last_seen).where(L.c.source == source.name)).all()

    shutil.copytree(FIXTURES / source.name, tmp_path / source.name)
    page = tmp_path / source.name / "page-0001.json"
    record = json.loads(page.read_text())
    record["body"]["data"][0]["sitename"] = "Alpha (renamed)"
    page.write_text(json.dumps(record))
    sync_source(engine, source, from_dir=tmp_path)

    with engine.connect() as conn:
        after = {r.source_id: r for r in conn.execute(select(L).where(L.c.source == source.name))}
    assert len(after) == len(before) == 3
    for sid, first, last in before:
        assert after[sid].first_seen == first
        assert after[sid].last_seen > last
    assert after["7"].site_name == "Alpha (renamed)"


def flaky_client(name, fail_on):
    """Serve fixture pages for ``name``; answer request number ``fail_on`` with HTTP 404."""
    bodies = [p.body for p in read_capture(FIXTURES, SOURCES[name])]
    seen = []

    def handler(request):
        seen.append({k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()})
        n = len(seen)
        if n == fail_on:
            return httpx.Response(404)
        index = n - 1 if fail_on is None or n < fail_on else n - 2
        return httpx.Response(200, json=bodies[index])

    return PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(handler)), seen


def test_failed_live_sync_resumes_from_cursor(engine):
    source = SOURCES["wikiapiary"]
    client, _ = flaky_client("wikiapiary", fail_on=2)
    first = sync_source(engine, source, client=client)
    assert (first.status, first.pages, first.listings) == ("failed", 1, 2)
    assert "HTTP 404" in first.error
    (run,) = runs(engine, "wikiapiary")
    assert run.cursor == {"gcmcontinue": "page|4b4c|1003", "continue": "gcmcontinue||"}

    # the server now answers page 2 onwards; the resumed run must ask for page 2 first
    bodies = [p.body for p in read_capture(FIXTURES, source)][1:]
    seen = []

    def handler(request):
        seen.append({k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()})
        return httpx.Response(200, json=bodies[len(seen) - 1])

    client = PoliteClient("TestBot/1", min_interval=0, transport=httpx.MockTransport(handler))
    second = sync_source(engine, source, client=client)
    assert second.resumed and second.run_id == first.run_id
    assert seen[0]["gcmcontinue"] == "page|4b4c|1003"
    assert (second.status, second.pages, second.listings) == ("done", 3, 6)
    (run,) = runs(engine, "wikiapiary")
    assert run.status == "done" and run.error is None and run.cursor is None
    assert counts(engine)["wikiapiary"] == 6


def test_restart_ignores_failed_run(engine):
    source = SOURCES["wikiapiary"]
    sync_source(engine, source, client=flaky_client("wikiapiary", fail_on=2)[0])
    client, seen = flaky_client("wikiapiary", fail_on=None)
    result = sync_source(engine, source, client=client, restart=True)
    assert not result.resumed and result.status == "done"
    assert "gcmcontinue" not in seen[0]
    assert [r.status for r in runs(engine, "wikiapiary")] == ["failed", "done"]


def test_max_pages_marks_partial_and_does_not_resume(engine):
    source = SOURCES["wikiapiary"]
    client, _ = flaky_client("wikiapiary", fail_on=None)
    assert sync_source(engine, source, client=client, max_pages=1).status == "partial"
    client, seen = flaky_client("wikiapiary", fail_on=None)
    result = sync_source(engine, source, client=client)
    assert not result.resumed and "gcmcontinue" not in seen[0]


def test_one_sync_per_source_at_a_time(engine):
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(hashtext('everymediawiki:sync:miraheze'))"))
        with pytest.raises(RuntimeError, match="Another sync of miraheze"):
            sync_source(engine, SOURCES["miraheze"], from_dir=FIXTURES)
        sync_source(engine, SOURCES["wikimedia"], from_dir=FIXTURES)  # other sources are unaffected
        other.execute(text("SELECT pg_advisory_unlock_all()"))


def test_capture_round_trip(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(SOURCES["miraheze"], "limit", 3)  # the fixture pages hold 3 and 2 wikis
    client, _ = flaky_client("miraheze", fail_on=None)
    assert capture(SOURCES["miraheze"], client, tmp_path, max_pages=None) == 2
    saved = json.loads((tmp_path / "miraheze" / "page-0002.json").read_text())
    assert saved["cursor"] == {"wdoffset": 3} and saved["next_cursor"] is None
    assert sync_source(engine, SOURCES["miraheze"], from_dir=tmp_path).listings == 5


def test_capture_respects_max_pages(tmp_path):
    client, seen = flaky_client("wikiapiary", fail_on=None)
    assert capture(SOURCES["wikiapiary"], client, tmp_path, max_pages=2) == 2
    assert len(seen) == 2


def test_cli_sources_sync(pg_url, monkeypatch, capsys):
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    assert main(["sources", "sync", "wikimedia", "--from-dir", str(FIXTURES)]) == 2  # schema missing
    assert main(["--init-db", "sources", "sync", "--from-dir", str(FIXTURES)]) == 0
    out = capsys.readouterr().out
    assert "wikimedia: done, 1 page(s), 16 listing(s), 0 without a usable domain" in out
    assert "wikiapiary: done, 3 page(s), 6 listing(s), 1 without a usable domain" in out


def test_cli_rejects_unknown_source(monkeypatch):
    monkeypatch.setenv("EMW_DATABASE_URL", "postgresql://unused/unused")
    with pytest.raises(SystemExit):
        main(["sources", "sync", "fandom"])

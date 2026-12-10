"""End to end: the ``emw`` command line from an empty database to a living registry.

Every source is loaded from ``tests/fixtures`` and every wiki is checked
against a simulated web in which each fixture host runs MediaWiki, except a
few that are private, dead or not wikis at all. The scenario then runs the
collector the way the timers do, week after week, and checks what an exporter
would see: everything once, then only real changes.
"""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from everymediawiki import checker, cli
from everymediawiki.fetcher import WikiFetcher

pytestmark = pytest.mark.postgres

FIXTURES = Path(__file__).parent / "fixtures"
# The sources this scenario was written for; newer sources have their own tests.
E2E_SOURCES = ("wikiapiary", "wikimedia", "miraheze", "wikibase-world", "wikibase-cloud")


class SimulatedWeb:
    """Every host is a MediaWiki wiki unless told otherwise."""

    def __init__(self):
        self.private = {"advisors.wikimedia.org"}
        self.dead = {"dead.example.net"}           # connection refused
        self.not_wiki = {"gone.miraheze.org"}      # answers 404 to everything
        self.api_path = {"later.example.com": "/api.php", "xn--bcher-kva.example": "/mw/api.php"}
        self.version: dict[str, str] = {}
        self.extensions: dict[str, list[dict]] = {}
        self.server = {"example.wikibase.cloud": "https://www.example-alias.org"}
        self.hosts_seen: set[str] = set()

    def siteinfo(self, host: str) -> dict:
        return {"batchcomplete": True, "query": {
            "general": {"generator": f"MediaWiki {self.version.get(host, '1.43.1')}",
                        "server": self.server.get(host, f"//{host}"),
                        "scriptpath": self.api_path.get(host, "/w/api.php").rsplit("/", 1)[0],
                        "articlepath": "/wiki/$1", "sitename": host.split(".")[0].title(), "lang": "en",
                        "phpversion": "8.3.1", "dbtype": "mysql", "dbversion": "10.11.6-MariaDB",
                        "time": datetime.now(UTC).isoformat()},
            "extensions": self.extensions.get(host, [{"type": "parserhook", "name": "Cite"}]),
            "skins": [{"code": "vector", "name": "Vector", "default": True}],
            "libraries": [],
            "namespaces": {"0": {"id": 0, "name": "", "content": True}},
            "interwikimap": [],
            "statistics": {"pages": 10, "articles": 5, "edits": 100, "images": 0, "users": 3,
                           "activeusers": 1, "admins": 1, "jobs": 0},
        }}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode()
        self.hosts_seen.add(host)
        if host in self.dead:
            raise httpx.ConnectError("connection refused", request=request)
        if host in self.not_wiki:
            return httpx.Response(404, text="nothing here")
        api = self.api_path.get(host, "/w/api.php")
        if request.url.path == api:
            if request.url.params.get("action") != "query":
                return httpx.Response(200, json={"error": {"code": "badvalue"}})
            if host in self.private:
                return httpx.Response(200, json={"error": {"code": "readapidenied", "info": "private"}})
            return httpx.Response(200, json=self.siteinfo(host))
        if request.url.path in ("/", "/wiki/Main_Page"):
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                f'<html><head><link rel="EditURI" type="application/rsd+xml" '
                f'href="//{host}{api}?action=rsd"></head><body>Main Page</body></html>'))
        return httpx.Response(404, text="not found")


@pytest.fixture
def web(monkeypatch):
    sim = SimulatedWeb()
    transport = httpx.MockTransport(sim)

    class Fetcher(WikiFetcher):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": transport})

    monkeypatch.setattr(checker, "WikiFetcher", Fetcher)
    return sim


@pytest.fixture
def emw(pg_url, tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.toml"
    config.write_text('dns_precheck = false\nhost_interval = 0.0\nexclude_domains = ["fandom.com"]\n')
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    monkeypatch.delenv("EMW_CONFIG", raising=False)

    def run(*args: str, expect: int = 0) -> str:
        code = cli.main(["--config", str(config), *args])
        out = capsys.readouterr()
        assert code == expect, out.err
        return out.out
    return run


def sql(engine, query, **params):
    with engine.begin() as conn:
        result = conn.execute(text(query), params)
        return result.all() if result.returns_rows else result.rowcount


def db_now(engine):
    return sql(engine, "SELECT now()")[0][0]


def by_source(engine) -> dict[str, dict]:
    """"source/source_id" -> the wiki row that listing is linked to."""
    return {f"{r.source}/{r.source_id}": r._asdict() for r in sql(engine, """
        SELECT l.source, l.source_id, w.id, w.status, w.status_reason, w.site_name, w.api_url, w.consecutive_failures
        FROM source_listing l JOIN wiki w ON w.id = l.wiki_id""")}


def changed_since(engine, t) -> set[int]:
    return {r[0] for r in sql(engine, "SELECT wiki_id FROM wikis_changed_since(:t)", t=t)}


def a_week_passes(engine):
    """Make every check due, as if the scheduled interval had elapsed."""
    sql(engine, """UPDATE wiki SET next_check_at = now() - interval '1 minute',
                   last_checked_at = last_checked_at - interval '8 days' WHERE status <> 'excluded'""")


def test_collector_lifecycle(engine, emw, web):
    t0 = db_now(engine)

    # Week 1: load every directory, merge, check everything.
    out = emw("sources", "sync", "--from-dir", str(FIXTURES), *E2E_SOURCES)
    assert "31 new wiki(s)" in out and "1 newly excluded" in out
    out = emw("check")
    assert "check: 30 wiki(s)" in out
    w = by_source(engine)
    assert w["wikimedia/enwiki"]["status"] == "online" and w["wikimedia/enwiki"]["site_name"] == "English Wikipedia"
    assert w["wikimedia/enwiki"]["api_url"] == "https://en.wikipedia.org/w/api.php"   # found through EditURI
    assert w["wikiapiary/1003"]["api_url"] == "https://later.example.com/api.php"
    assert w["wikiapiary/1005"]["status"] == "online"                                  # an IDN host
    assert (w["wikimedia/advisorswiki"]["status"], w["wikimedia/advisorswiki"]["status_reason"]) == ("private", "readapidenied")
    assert w["wikimedia/advisorswiki"]["consecutive_failures"] == 0
    for gone in ("wikiapiary/1004", "miraheze/gonewiki"):
        assert (w[gone]["status"], w[gone]["consecutive_failures"]) == ("unreachable", 1)
    assert w["wikiapiary/1002"]["status"] == "excluded"
    assert "x.fandom.com" not in web.hosts_seen                             # excluded: never contacted
    online = {r["id"] for r in w.values() if r["status"] == "online"}
    assert len(online) == 27
    # The wiki's own server became one of its locations.
    assert sql(engine, "SELECT 1 FROM wiki_domain WHERE wiki_id = :id AND domain_key = 'example-alias.org'",
               id=w["wikibase-world/Q11"]["id"])

    # The exporter's first read sees every wiki.
    assert changed_since(engine, t0) == {r["id"] for r in w.values()}

    report = json.loads(emw("report", "--json", "--since", t0.isoformat()))
    assert report["wikis"]["by_status"] == {"candidate": 0, "online": 27, "private": 1,
                                            "unreachable": 2, "defunct": 0, "excluded": 1}
    assert {x["outcome"]: x["n"] for x in report["checks"]["by_outcome"]} == {"ok": 27, "private": 1, "failed": 2}
    assert report["checks"]["backlog"]["due"] == 0
    assert report["mw_versions"] == [{"version": "1.43", "wikis": 27}]

    # Week 2: the same directories and the same wikis. Nothing changes, so the
    # exporter sees nothing, and no new statistics rows are written.
    t1 = db_now(engine)
    stats_before = sql(engine, "SELECT count(*) FROM statistics")[0][0]
    out = emw("sources", "sync", "--from-dir", str(FIXTURES), *E2E_SOURCES)
    assert "0 new wiki(s)" in out and "0 renamed" in out and "0 new conflict(s)" in out
    a_week_passes(engine)
    emw("check")
    assert changed_since(engine, t1) == set()
    assert sql(engine, "SELECT count(*) FROM statistics")[0][0] == stats_before
    assert sql(engine, "SELECT count(*) FROM check_log")[0][0] == 60

    # Week 3: English Wikipedia is upgraded; the dead host fails a third time.
    t2 = db_now(engine)
    web.version["en.wikipedia.org"] = "1.44.0-wmf.3"
    web.extensions["en.wikipedia.org"] = [{"type": "parserhook", "name": "Cite"},
                                          {"type": "other", "name": "Score", "version": "1.0"}]
    a_week_passes(engine)
    out = emw("check")
    assert "2 newly defunct" in out
    w = by_source(engine)
    assert w["wikiapiary/1004"]["status"] == "defunct" and w["miraheze/gonewiki"]["status"] == "defunct"
    assert changed_since(engine, t2) == {w["wikimedia/enwiki"]["id"], w["wikiapiary/1004"]["id"], w["miraheze/gonewiki"]["id"]}
    versions = sql(engine, """SELECT value #>> '{}', valid_to IS NULL FROM wiki_fact
                              WHERE wiki_id = :id AND key = 'mw_version' ORDER BY valid_from""",
                   id=w["wikimedia/enwiki"]["id"])
    assert versions == [("1.43.1", False), ("1.44.0-wmf.3", True)]
    assert sql(engine, """SELECT c.name FROM wiki_component wc JOIN component c ON c.id = wc.component_id
                          WHERE wc.wiki_id = :id AND wc.valid_from > :t""", id=w["wikimedia/enwiki"]["id"], t=t2) \
        == [("Score",)]

    # Later: the dead host comes back and is noticed on its rare recheck.
    t3 = db_now(engine)
    web.dead.clear()
    a_week_passes(engine)
    emw("check")
    w = by_source(engine)
    assert (w["wikiapiary/1004"]["status"], w["wikiapiary/1004"]["consecutive_failures"]) == ("online", 0)
    assert w["miraheze/gonewiki"]["status"] == "defunct"
    assert changed_since(engine, t3) == {w["wikiapiary/1004"]["id"]}

    text_report = emw("report", "--since", t0.isoformat())
    assert "Wikis: 31  candidate 0, online 28, private 1, unreachable 0, defunct 1, excluded 1" in text_report
    assert "newly defunct:" in text_report and "Open merge conflicts: 0" in text_report

    assert "partition(s) created" in emw("maintain")


def test_unknown_source_is_refused(emw):
    with pytest.raises(SystemExit) as exc:
        emw("sources", "sync", "nosuchsource")
    assert exc.value.code == 2


def test_command_line_runs_as_a_program(pg_url, tmp_path):
    """The real entry point, in a fresh interpreter: no test fixtures in the way."""
    env = {**os.environ, "EMW_DATABASE_URL": pg_url}
    env.pop("EMW_CONFIG", None)

    def emw(*args):
        done = subprocess.run([sys.executable, "-m", "everymediawiki.cli", *args],
                              env=env, capture_output=True, text=True, timeout=120)
        assert "Traceback" not in done.stderr, done.stderr
        return done

    assert emw("report").returncode == 2                     # schema missing: refused, not crashed
    assert emw("--init-db").returncode == 0
    done = emw("sources", "sync", "--from-dir", str(FIXTURES), "wikimedia")
    assert done.returncode == 0 and "16 new wiki(s)" in done.stdout
    report = json.loads(emw("report", "--json").stdout)
    assert report["wikis"]["by_status"]["candidate"] == 16
    assert emw("maintain", "--dry-run").returncode == 0

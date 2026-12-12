"""Resolving merge conflicts (see the rules in everymediawiki.conflicts)."""

import pytest
from sqlalchemy import func, select, text, update

from everymediawiki import schema
from everymediawiki.cli import main
from everymediawiki.config import Settings
from everymediawiki.conflicts import apply, keep_separate, merge_wikis, open_conflicts
from everymediawiki.merge import merge
from everymediawiki.sources import Listing
from everymediawiki.sync import upsert_listings

pytestmark = pytest.mark.postgres

SETTINGS = Settings()
W, D, L, C = schema.wiki, schema.wiki_domain, schema.source_listing, schema.merge_conflict


def add(engine, *listings):
    with engine.begin() as conn:
        upsert_listings(conn, listings)
    merge(engine, SETTINGS)
    with engine.connect() as conn:
        return [conn.execute(select(L.c.wiki_id).where(L.c.source == l.source, L.c.source_id == l.source_id))
                .scalar_one() for l in listings]


def set_api(engine, wid, api_url):
    with engine.begin() as conn:
        conn.execute(update(W).where(W.c.id == wid).values(api_url=api_url, status="online"))


def conflict(engine, domain_key, ids, path=""):
    with engine.begin() as conn:
        return conn.execute(schema.merge_conflict.insert().values(
            domain_key=domain_key, path=path, wiki_ids=sorted(ids), sources=["siteinfo"]
        ).returning(C.c.id)).scalar_one()


def rows(engine, table, **where):
    with engine.connect() as conn:
        q = select(table)
        for k, v in where.items():
            q = q.where(table.c[k] == v)
        return conn.execute(q).all()


def test_merge_wikis_moves_locations_and_listings_and_drops_the_rest(engine):
    keep, drop = add(engine, Listing("wikiapiary", "1", site_url="https://new.example"),
                     Listing("wikidata", "Q1", site_url="https://old.example"))
    third, = add(engine, Listing("wikiapiary", "3", site_url="https://other.example"))
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO check_log (wiki_id, checked_at, outcome) VALUES (:w, now(), 'ok')"),
                     {"w": drop})
    cid = conflict(engine, "other.example", [drop, third])
    with engine.begin() as conn:
        merge_wikis(conn, keep, drop, "same wiki")
    assert rows(engine, W, id=drop) == []
    assert sorted(r.domain_key for r in rows(engine, D, wiki_id=keep)) == ["new.example", "old.example"]
    assert {r.wiki_id for r in rows(engine, L)} == {keep, third}
    assert rows(engine, schema.check_log, wiki_id=drop) == []
    assert rows(engine, C, id=cid)[0].wiki_ids == sorted([keep, third])  # renamed, still open


def test_apply_merges_wikis_that_answer_at_one_api(engine):
    keep, drop = add(engine, Listing("wikiapiary", "1", site_url="https://addictedseries.fandom.com"),
                     Listing("wikiapiary", "2", site_url="https://addicted-series.fandom.com"))
    for w in (keep, drop):
        set_api(engine, w, "https://addictedseries.fandom.com/api.php")
    cid = conflict(engine, "addictedseries.fandom.com", [keep, drop])
    r = apply(engine, SETTINGS)
    assert r.merged == [(drop, keep)] and r.resolved == 1 and r.still_open == 0
    assert rows(engine, C, id=cid)[0].resolution.startswith("same wiki")
    assert rows(engine, W, id=drop) == []


def test_apply_leaves_different_wikis_open(engine):
    a, b = add(engine, Listing("wikiapiary", "1", site_url="https://thesimswiki.com"),
               Listing("wikiapiary", "2", site_url="https://sims.fandom.com"))
    set_api(engine, a, "https://thesimswiki.com/api.php")
    set_api(engine, b, "https://sims.fandom.com/api.php")
    conflict(engine, "thesimswiki.com", [a, b])
    r = apply(engine, SETTINGS)
    assert r.merged == [] and r.still_open == 1


def test_apply_marks_wikis_redirecting_to_a_farm_hub_defunct(engine):
    # The first closed wiki checked took the hub's location from its own redirect.
    first, second = add(engine, Listing("wikiapiary", "1", site_url="https://inhuman.fandom.com"),
                        Listing("wikiapiary", "2", site_url="https://abw.fandom.com"))
    hub = "https://community.fandom.com/api.php"
    for w in (first, second):
        set_api(engine, w, hub)
    with engine.begin() as conn:
        conn.execute(D.insert().values(wiki_id=first, domain="community.fandom.com",
                                       domain_key="community.fandom.com", path="", learned_from="siteinfo"))
    conflict(engine, "community.fandom.com", [first, second])
    r = apply(engine, SETTINGS)
    assert r.hub_detached == [(first, "community.fandom.com")]
    assert sorted(r.hub_defunct) == sorted([first, second]) and r.still_open == 0
    for w in (first, second):
        row = rows(engine, W, id=w)[0]
        assert (row.status, row.api_url, row.status_reason) == ("defunct", None, f"redirects to {hub}")


def test_kept_separate_is_not_raised_again(engine):
    a, = add(engine, Listing("wikiapiary", "a", api_url="https://a.example/w/api.php",
                             site_url="https://a.example"))
    b, = add(engine, Listing("wikiapiary", "b", api_url="https://b.example/w/api.php",
                             site_url="https://a.example"))
    [c] = open_conflicts(engine)
    assert {w["id"] for w in c["wikis"]} == {a, b}
    assert keep_separate(engine, [c["id"]]) == 1
    r = merge(engine, SETTINGS)
    assert r.conflicts_new == 0 and r.conflicts == []
    assert open_conflicts(engine) == []
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(C)).scalar_one() == 1


def test_cli(engine, pg_url, monkeypatch, capsys):
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    a, = add(engine, Listing("wikiapiary", "a", api_url="https://a.example/w/api.php",
                             site_url="https://a.example"))
    add(engine, Listing("wikiapiary", "b", api_url="https://b.example/w/api.php", site_url="https://a.example"))
    assert main(["conflicts", "list"]) == 0
    out = capsys.readouterr().out
    assert "a.example" in out and "1 open conflict(s)" in out
    assert main(["conflicts", "apply"]) == 0
    assert "0 resolved, 1 still open" in capsys.readouterr().out
    cid = open_conflicts(engine)[0]["id"]
    assert main(["conflicts", "keep-separate", str(cid), "999"]) == 0
    assert "1 closed as different wikis; 1 were not open" in capsys.readouterr().out

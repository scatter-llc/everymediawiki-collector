"""Merging listings into wikis (see the rules in everymediawiki.merge)."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from everymediawiki import schema
from everymediawiki.cli import main
from everymediawiki.config import Settings
from everymediawiki.merge import merge
from everymediawiki.sources import Listing
from everymediawiki.sync import upsert_listings

pytestmark = pytest.mark.postgres

FIXTURES = Path(__file__).parent / "fixtures"
SETTINGS = Settings(exclude_domains=("fandom.com", "wikia.com", "wikia.org"))
W, D, L, C = schema.wiki, schema.wiki_domain, schema.source_listing, schema.merge_conflict


def load(engine, *listings):
    with engine.begin() as conn:
        upsert_listings(conn, listings)


def wiki_of(engine, source, source_id):
    with engine.connect() as conn:
        return conn.execute(select(L.c.wiki_id).where(L.c.source == source, L.c.source_id == source_id)).scalar_one()


def domains(engine, wid):
    with engine.connect() as conn:
        return sorted(conn.execute(select(D.c.domain, D.c.path).where(D.c.wiki_id == wid)).all())


def wiki_row(engine, wid):
    with engine.connect() as conn:
        return conn.execute(select(W).where(W.c.id == wid)).one()


def assert_locations_unique(engine):
    with engine.connect() as conn:
        shared = conn.execute(text(
            "SELECT domain_key, path FROM wiki_domain GROUP BY 1, 2 HAVING count(DISTINCT wiki_id) > 1"
        )).all()
    assert shared == []


def test_sources_agreeing_on_a_location_share_one_wiki(engine):
    load(engine,
         Listing("wikiapiary", "1", site_name="X Wiki (WA)", api_url="https://www.x.org/w/api.php",
                 site_url="https://www.x.org/wiki/Main_Page"),
         Listing("miraheze", "xwiki", site_name="X Wiki", site_url="https://x.org"))
    r = merge(engine, SETTINGS)
    assert (r.wikis_created, r.listings_linked, r.conflicts_new) == (1, 2, 0)
    wid = wiki_of(engine, "wikiapiary", "1")
    assert wiki_of(engine, "miraheze", "xwiki") == wid
    assert domains(engine, wid) == [("www.x.org", ""), ("x.org", "")]
    row = wiki_row(engine, wid)
    assert (row.status, row.site_name) == ("candidate", "X Wiki")  # Miraheze outranks WikiApiary for names
    assert row.next_check_at is not None


def test_wikis_on_one_host_with_different_paths_stay_apart(engine):
    load(engine,
         Listing("wikiapiary", "en", api_url="https://farm.example/en/w/api.php"),
         Listing("wikiapiary", "es", api_url="https://farm.example/es/w/api.php"),
         Listing("wikiapiary", "root", api_url="https://farm.example/w/api.php"))
    assert merge(engine, SETTINGS).wikis_created == 3
    ids = {wiki_of(engine, "wikiapiary", s) for s in ("en", "es", "root")}
    assert len(ids) == 3
    assert_locations_unique(engine)


def test_short_url_site_address_is_not_taken_for_a_path(engine):
    load(engine, Listing("wikiapiary", "1", api_url="https://y.org/w/api.php", site_url="https://y.org/Main_Page"))
    r = merge(engine, SETTINGS)
    assert r.secondary_skipped == 1
    assert domains(engine, wiki_of(engine, "wikiapiary", "1")) == [("y.org", "")]


def test_secondary_url_adds_a_domain_that_later_listings_join(engine):
    load(engine, Listing("wikibase-world", "Q1", site_url="https://a.wikibase.cloud",
                         extra_urls=("https://data.custom.example/wiki/Main_Page",)))
    merge(engine, SETTINGS)
    wid = wiki_of(engine, "wikibase-world", "Q1")
    assert domains(engine, wid) == [("a.wikibase.cloud", ""), ("data.custom.example", "")]

    load(engine, Listing("wikibase-cloud", "7", site_url="https://data.custom.example"))
    r = merge(engine, SETTINGS)
    assert (r.wikis_created, r.listings_linked) == (0, 1)
    assert wiki_of(engine, "wikibase-cloud", "7") == wid


def test_secondary_url_held_by_another_wiki_is_a_conflict_not_a_merge(engine):
    load(engine,
         Listing("wikibase-cloud", "7", site_url="https://a.wikibase.cloud"),
         Listing("wikibase-cloud", "8", site_url="https://b.wikibase.cloud"),
         Listing("wikibase-world", "Q1", site_url="https://a.wikibase.cloud",
                 extra_urls=("https://b.wikibase.cloud",)))
    r = merge(engine, SETTINGS)
    a, b = wiki_of(engine, "wikibase-cloud", "7"), wiki_of(engine, "wikibase-cloud", "8")
    assert a != b
    assert wiki_of(engine, "wikibase-world", "Q1") == a
    assert r.conflicts_new == 1
    (c,) = r.conflicts
    assert (c["domain_key"], c["path"], c["wiki_ids"], c["sources"]) == ("b.wikibase.cloud", "", sorted([a, b]), ["wikibase-world"])
    assert c["detail"]["listings"] == [{"source": "wikibase-world", "source_id": "Q1", "url": "https://b.wikibase.cloud"}]
    assert domains(engine, a) == [("a.wikibase.cloud", "")]
    assert_locations_unique(engine)

    again = merge(engine, SETTINGS)  # still reported, not recorded twice
    assert (again.conflicts_new, len(again.conflicts)) == (0, 1)
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(C)).scalar_one() == 1
        conn.execute(text("UPDATE merge_conflict SET resolved_at = now()"))
        conn.commit()
    r = merge(engine, SETTINGS)  # a resolved conflict stays decided: not raised again
    assert r.conflicts_new == 0 and r.conflicts == []


def test_merge_is_idempotent(engine):
    load(engine,
         Listing("wikimedia", "enwiki", site_name="English Wikipedia", site_url="https://en.wikipedia.org"),
         Listing("wikiapiary", "9", api_url="https://en.wikipedia.org/w/api.php"))
    merge(engine, SETTINGS)
    with engine.connect() as conn:
        before = conn.execute(select(D.c.id, D.c.first_seen, D.c.last_seen)).all()
    r = merge(engine, SETTINGS)
    assert (r.wikis_created, r.listings_linked, r.listings_relinked, r.domains_added, r.conflicts_new,
            r.excluded, r.unexcluded) == (0, 0, 0, 0, 0, 0, 0)
    with engine.connect() as conn:
        after = {i: (f, l) for i, f, l in conn.execute(select(D.c.id, D.c.first_seen, D.c.last_seen))}
    assert set(after) == {i for i, _, _ in before}
    for i, first, last in before:
        assert after[i][0] == first and after[i][1] > last


def test_wikimedia_names_win(engine):
    load(engine, Listing("wikiapiary", "1", site_name="enwp", api_url="https://en.wikipedia.org/w/api.php"))
    merge(engine, SETTINGS)
    wid = wiki_of(engine, "wikiapiary", "1")
    assert wiki_row(engine, wid).site_name == "enwp"
    load(engine, Listing("wikimedia", "enwiki", site_name="English Wikipedia", site_url="https://en.wikipedia.org"))
    r = merge(engine, SETTINGS)
    assert r.renamed == 1 and wiki_row(engine, wid).site_name == "English Wikipedia"
    assert merge(engine, SETTINGS).renamed == 0


def test_listing_that_moves_follows_its_location(engine):
    load(engine, Listing("wikiapiary", "1", api_url="https://old.example/w/api.php"))
    merge(engine, SETTINGS)
    old = wiki_of(engine, "wikiapiary", "1")
    load(engine, Listing("wikiapiary", "1", api_url="https://new.example/w/api.php"))
    r = merge(engine, SETTINGS)
    assert (r.wikis_created, r.listings_relinked) == (1, 1)
    new = wiki_of(engine, "wikiapiary", "1")
    assert new != old
    assert domains(engine, old) == [("old.example", "")]  # history kept


def test_unlocated_listings_stay_unlinked(engine):
    load(engine, Listing("wikiapiary", "1", site_url="not a url"), Listing("wikibase-world", "Q2"))
    r = merge(engine, SETTINGS)
    assert (r.listings, r.unlocated, r.wikis_created) == (2, 2, 0)
    assert wiki_of(engine, "wikiapiary", "1") is None


def test_exclusions(engine):
    load(engine,
         Listing("wikiapiary", "f", api_url="https://x.fandom.com/es/api.php"),
         Listing("wikiapiary", "w", api_url="https://old.wikia.org/api.php"),
         Listing("wikiapiary", "ok", api_url="https://fine.example/api.php"))
    r = merge(engine, SETTINGS)
    assert r.excluded == 2
    f = wiki_row(engine, wiki_of(engine, "wikiapiary", "f"))
    assert (f.status, f.status_reason, f.next_check_at) == ("excluded", "excluded domain: fandom.com", None)
    assert wiki_row(engine, wiki_of(engine, "wikiapiary", "w")).status_reason == "excluded domain: wikia.org"

    # a manual exclusion is left alone; a source exclusion applies to existing wikis
    ok = wiki_of(engine, "wikiapiary", "ok")
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET status = 'online' WHERE id = :id"), {"id": ok})
    stricter = replace(SETTINGS, exclude_sources=("wikiapiary",))
    assert merge(engine, stricter).excluded == 1
    assert wiki_row(engine, ok).status_reason == "excluded source: wikiapiary"

    # dropping an exclusion from the config makes its wikis candidates again
    with engine.begin() as conn:
        conn.execute(text("UPDATE wiki SET status_reason = 'manual: spam' WHERE id = :id"),
                     {"id": wiki_of(engine, "wikiapiary", "w")})
    r = merge(engine, replace(SETTINGS, exclude_domains=(), exclude_sources=()))
    assert r.unexcluded == 2
    row = wiki_row(engine, ok)
    assert (row.status, row.status_reason) == ("candidate", None) and row.next_check_at is not None
    assert wiki_row(engine, wiki_of(engine, "wikiapiary", "w")).status == "excluded"


def test_one_merge_at_a_time(engine):
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(hashtext('everymediawiki:merge'))"))
        with pytest.raises(RuntimeError, match="Another merge"):
            merge(engine, SETTINGS, wait=False)
        other.execute(text("SELECT pg_advisory_unlock_all()"))


def test_fixtures_merge(engine):
    from everymediawiki.sources import SOURCES
    from everymediawiki.sync import sync_source

    for source in SOURCES.values():
        sync_source(engine, source, from_dir=FIXTURES)
    r = merge(engine, SETTINGS)
    assert (r.listings, r.unlocated) == (53, 3)
    assert r.wikis_created == 50
    fandom = wiki_row(engine, wiki_of(engine, "wikiapiary", "1002"))
    assert fandom.status == "excluded"
    assert wiki_row(engine, wiki_of(engine, "wikidata", "Q101550220")).status == "excluded"  # on fandom.com
    q11 = wiki_of(engine, "wikibase-world", "Q11")
    assert domains(engine, q11) == [("example.wikibase.cloud", ""), ("www.example-alias.org", "")]
    assert_locations_unique(engine)


def test_cli_sync_runs_merge(pg_url, monkeypatch, capsys):
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    assert main(["--init-db", "sources", "sync", "--no-merge", "--from-dir", str(FIXTURES)]) == 0
    assert "merge:" not in capsys.readouterr().out
    assert main(["sources", "sync", "wikimedia", "--from-dir", str(FIXTURES)]) == 0
    assert "merge: 53 listing(s), 3 without a location; 50 new wiki(s)" in capsys.readouterr().out
    assert main(["sources", "merge"]) == 0
    assert "0 new wiki(s)" in capsys.readouterr().out


def test_large_writes_are_chunked(engine):
    """More rows than fit in one statement's 65535 parameters."""
    listings = [Listing("wikiapiary", str(i), api_url=f"https://w{i}.example/api.php",
                        site_url=f"https://www.w{i}.example/") for i in range(7000)]
    load(engine, *listings)  # 7000 rows x 12 columns > 65535
    r = merge(engine, SETTINGS)
    assert (r.wikis_created, r.domains_added) == (7000, 14000)

"""Schema tests against a real PostgreSQL server."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import inspect, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from everymediawiki import db, schema
from everymediawiki.cli import main

pytestmark = pytest.mark.postgres

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _new_wiki(conn, **values) -> int:
    return conn.execute(insert(schema.wiki).values(**values).returning(schema.wiki.c.id)).scalar_one()


def test_upgrade_is_idempotent(pg_url):
    engine = db.make_engine(pg_url)
    assert db.current_revision(engine) is None
    db.upgrade(engine)
    assert db.current_revision(engine) == db.head_revision() is not None
    db.upgrade(engine)
    assert db.current_revision(engine) == db.head_revision()
    engine.dispose()


def test_downgrade_removes_everything(engine):
    from alembic import command

    cfg = db._alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "base")
    tables = set(inspect(engine).get_table_names()) - {"alembic_version"}
    assert tables == set()


def test_core_tables_match_database(engine):
    insp = inspect(engine)
    for table in schema.metadata.sorted_tables:
        live = {c["name"]: c for c in insp.get_columns(table.name)}
        assert set(live) == set(table.c.keys()), table.name
        for col in table.c:
            assert live[col.name]["nullable"] == col.nullable, f"{table.name}.{col.name}"


def test_partitions_created_ahead(engine):
    with engine.connect() as conn:
        names = set(
            conn.execute(
                text(
                    "SELECT c.relname FROM pg_inherits i "
                    "JOIN pg_class c ON c.oid = i.inhrelid "
                    "WHERE i.inhparent = 'statistics'::regclass"
                )
            ).scalars()
        )
    month = datetime.now(UTC).replace(day=1)
    expected = {"statistics_default"}
    for _ in range(4):
        expected.add(f"statistics_{month:%Y_%m}")
        month = (month + timedelta(days=32)).replace(day=1)
    assert names == expected
    assert db.ensure_partitions(engine) == 0  # idempotent


def test_rows_land_in_monthly_partition(engine):
    now = datetime.now(UTC)
    with engine.begin() as conn:
        wid = _new_wiki(conn)
        conn.execute(insert(schema.statistics).values(wiki_id=wid, observed_at=now, edits=5))
        conn.execute(insert(schema.check_log).values(wiki_id=wid, checked_at=now, outcome="ok"))
        assert conn.execute(text("SELECT count(*) FROM statistics_default")).scalar_one() == 0
        assert conn.execute(text(f"SELECT count(*) FROM statistics_{now:%Y_%m}")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM check_log_default")).scalar_one() == 0


def test_status_trigger(engine):
    with engine.begin() as conn:
        wid = _new_wiki(conn)
        conn.execute(text("UPDATE wiki SET status_changed_at = :t WHERE id = :id"), {"t": T0, "id": wid})
    with engine.begin() as conn:
        conn.execute(update(schema.wiki).where(schema.wiki.c.id == wid).values(status="candidate", site_name="x"))
        assert conn.execute(select(schema.wiki.c.status_changed_at)).scalar_one() == T0
    with engine.begin() as conn:
        conn.execute(update(schema.wiki).where(schema.wiki.c.id == wid).values(status="online"))
        assert conn.execute(select(schema.wiki.c.status_changed_at)).scalar_one() > T0


def test_status_check_constraint(engine):
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _new_wiki(conn, status="alive")


def test_component_identity_treats_null_version_as_equal(engine):
    stmt = text(
        "INSERT INTO component (kind, name, version, url) VALUES ('extension', 'Cite', NULL, NULL)"
    )
    with engine.begin() as conn:
        conn.execute(stmt)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(stmt)
    with engine.begin() as conn:  # a different version is a different component
        conn.execute(
            text("INSERT INTO component (kind, name, version) VALUES ('extension', 'Cite', '1.0')")
        )


def test_one_current_interval_per_wiki_component(engine):
    with engine.begin() as conn:
        wid = _new_wiki(conn)
        cid = conn.execute(
            insert(schema.component).values(kind="skin", name="Vector").returning(schema.component.c.id)
        ).scalar_one()
        row = dict(wiki_id=wid, component_id=cid, last_confirmed=T0)
        conn.execute(insert(schema.wiki_component).values(**row, valid_from=T0, valid_to=T0 + timedelta(days=1)))
        conn.execute(insert(schema.wiki_component).values(**row, valid_from=T0 + timedelta(days=2)))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert(schema.wiki_component).values(**row, valid_from=T0 + timedelta(days=3)))


def test_wikis_share_a_host_under_different_paths(engine):
    with engine.begin() as conn:
        en, es = _new_wiki(conn), _new_wiki(conn)
        for wid, path in ((en, ""), (es, "/es")):
            conn.execute(insert(schema.wiki_domain).values(
                wiki_id=wid, domain="x.fandom.com", domain_key="x.fandom.com", path=path, learned_from="test"))
        rows = conn.execute(
            select(schema.wiki_domain.c.wiki_id)
            .where(schema.wiki_domain.c.domain_key == "x.fandom.com", schema.wiki_domain.c.path == "/es")
        ).scalars().all()
        assert rows == [es]
    with pytest.raises(IntegrityError), engine.begin() as conn:  # same location twice on one wiki
        conn.execute(insert(schema.wiki_domain).values(
            wiki_id=es, domain="x.fandom.com", domain_key="x.fandom.com", path="/es", learned_from="other"))


@pytest.mark.parametrize("bad", ["/", "es", "/es/", "//es"])
def test_path_check_constraint(engine, bad):
    with pytest.raises(IntegrityError), engine.begin() as conn:
        wid = _new_wiki(conn)
        conn.execute(insert(schema.wiki_domain).values(
            wiki_id=wid, domain="x.org", domain_key="x.org", path=bad, learned_from="test"))


def test_wikis_changed_since(engine):
    day = timedelta(days=1)
    with engine.begin() as conn:
        quiet, new_ext, dropped_fact, new_domain, status = (_new_wiki(conn) for _ in range(5))
        conn.execute(text("UPDATE wiki SET status_changed_at = :t"), {"t": T0})
        cid = conn.execute(
            insert(schema.component).values(kind="extension", name="Cite").returning(schema.component.c.id)
        ).scalar_one()

        # quiet: old data, re-confirmed recently -> not a change
        conn.execute(insert(schema.wiki_component).values(
            wiki_id=quiet, component_id=cid, valid_from=T0, last_confirmed=T0 + 10 * day))
        conn.execute(insert(schema.wiki_fact).values(
            wiki_id=quiet, key="mw_version", value="1.43.0", valid_from=T0, last_confirmed=T0 + 10 * day))
        conn.execute(insert(schema.wiki_domain).values(
            wiki_id=quiet, domain="quiet.example", domain_key="quiet.example", learned_from="test",
            first_seen=T0, last_seen=T0 + 10 * day))

        conn.execute(insert(schema.wiki_component).values(
            wiki_id=new_ext, component_id=cid, valid_from=T0 + 5 * day, last_confirmed=T0 + 5 * day))
        conn.execute(insert(schema.wiki_fact).values(
            wiki_id=dropped_fact, key="logo", value='"x.png"', valid_from=T0,
            valid_to=T0 + 6 * day, last_confirmed=T0 + 6 * day))
        conn.execute(insert(schema.wiki_domain).values(
            wiki_id=new_domain, domain="www.new.example", domain_key="new.example", learned_from="test",
            first_seen=T0 + 7 * day, last_seen=T0 + 7 * day))
        conn.execute(text("UPDATE wiki SET status = 'defunct' WHERE id = :id"), {"id": status})

    def changed(since):
        with engine.connect() as conn:
            return dict(conn.execute(text("SELECT * FROM wikis_changed_since(:t)"), {"t": since}).all())

    result = changed(T0 + 2 * day)
    assert set(result) == {new_ext, dropped_fact, new_domain, status}
    assert result[new_ext] == T0 + 5 * day
    assert result[dropped_fact] == T0 + 6 * day
    assert result[new_domain] == T0 + 7 * day
    assert set(changed(T0 + 6 * day)) == {new_domain, status}
    assert set(changed(T0 - day)) == {quiet, new_ext, dropped_fact, new_domain, status}


def test_cli_init_db(pg_url, monkeypatch, caplog):
    monkeypatch.setenv("EMW_DATABASE_URL", pg_url)
    caplog.set_level("INFO")
    assert main(["--init-db"]) == 0
    head = db.head_revision()
    assert f"upgraded from empty to {head}" in caplog.text
    assert main(["--init-db"]) == 0
    assert f"already at revision {head}" in caplog.text


def test_cli_init_db_without_url(monkeypatch):
    monkeypatch.delenv("EMW_DATABASE_URL", raising=False)
    monkeypatch.delenv("EMW_CONFIG", raising=False)
    assert main(["--init-db"]) == 2


def test_chunked():
    rows = list(range(10))
    assert list(db.chunked(rows, columns=3, limit=9)) == [[0, 1, 2], [3, 4, 5], [6, 7, 8], [9]]
    assert list(db.chunked(rows, columns=100, limit=9)) == [[r] for r in rows]
    assert list(db.chunked([], columns=3)) == []

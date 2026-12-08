"""Shared fixtures.

Postgres tests need ``EMW_TEST_DATABASE_URL`` pointing at a server where that
role may CREATE DATABASE. Each test gets a fresh, uniquely named database that
is dropped afterwards, so the URL's own database is never modified.
"""

import os
import uuid

import pytest
from sqlalchemy import text

from everymediawiki import db

TEST_URL_ENV = "EMW_TEST_DATABASE_URL"


@pytest.fixture
def pg_url():
    base = os.environ.get(TEST_URL_ENV)
    if not base:
        pytest.skip(f"{TEST_URL_ENV} not set")
    admin = db.make_engine(base, isolation_level="AUTOCOMMIT")
    name = f"emw_test_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = admin.url.set(database=name)
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def engine(pg_url):
    eng = db.make_engine(pg_url)
    db.upgrade(eng)
    yield eng
    eng.dispose()

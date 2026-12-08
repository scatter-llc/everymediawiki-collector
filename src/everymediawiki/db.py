"""Database connection and schema management."""

from __future__ import annotations

from collections.abc import Iterator
from importlib.resources import files

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

PARTITIONED_TABLES = ("statistics", "check_log")

# Postgres accepts at most 65535 bind parameters per statement.
MAX_PARAMS = 65535


def chunked(rows: list, columns: int, limit: int = MAX_PARAMS) -> Iterator[list]:
    """Split ``rows`` into batches small enough for one multi-row statement."""
    size = max(1, limit // max(1, columns))
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def make_engine(database_url: str, **kwargs) -> Engine:
    """Create an engine, using psycopg 3 for plain ``postgresql://`` URLs."""
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        raise ValueError(f"Only PostgreSQL is supported, got {url.get_backend_name()!r}")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    return create_engine(url, **kwargs)


def _alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(files("everymediawiki") / "migrations"))
    return cfg


def upgrade(engine: Engine, revision: str = "head") -> None:
    """Apply migrations up to ``revision`` and prepare upcoming partitions."""
    cfg = _alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, revision)
    ensure_partitions(engine)


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def head_revision() -> str | None:
    return ScriptDirectory.from_config(_alembic_config()).get_current_head()


def ensure_partitions(engine: Engine, months_ahead: int = 3) -> int:
    """Create monthly partitions from this month to ``months_ahead`` months ahead.

    Safe to run repeatedly; the checker calls it at start-up.
    """
    created = 0
    with engine.begin() as conn:
        for table in PARTITIONED_TABLES:
            created += conn.execute(
                text("SELECT ensure_monthly_partitions(CAST(:t AS regclass), :n)"),
                {"t": table, "n": months_ahead},
            ).scalar_one()
    return created

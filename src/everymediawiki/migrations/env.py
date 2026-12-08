"""Alembic environment. Run migrations through ``emw --init-db``, not ``alembic``.

The connection is passed in by :func:`everymediawiki.db.upgrade` via
``config.attributes["connection"]``; no URL is read from alembic.ini.
"""

from alembic import context

connection = context.config.attributes.get("connection")
if connection is None:
    raise RuntimeError("Run migrations via everymediawiki.db.upgrade() (emw --init-db).")

context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
with context.begin_transaction():
    context.run_migrations()

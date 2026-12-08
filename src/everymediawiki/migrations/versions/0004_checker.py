"""Checker support: defunct wikis stay on a (slow) schedule; richer check log.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
DROP INDEX wiki_due_idx;
CREATE INDEX wiki_due_idx ON wiki (next_check_at) WHERE status <> 'excluded';
COMMENT ON COLUMN wiki.next_check_at IS 'When the checker is next due. Defunct wikis keep a slow recheck so revivals are noticed; excluded wikis have none.';

ALTER TABLE check_log
    ADD COLUMN api_url text,
    ADD COLUMN detail  text;
COMMENT ON COLUMN check_log.outcome IS 'ok, private, failed, or skipped (not the wiki''s fault, e.g. a local proxy refused).';
COMMENT ON COLUMN check_log.error_class IS 'dns, timeout, connect, tls, http, too_large, invalid_json, not_mediawiki, api_error, ...';
""")


def downgrade() -> None:
    op.execute(r"""
ALTER TABLE check_log DROP COLUMN detail, DROP COLUMN api_url;
DROP INDEX wiki_due_idx;
CREATE INDEX wiki_due_idx ON wiki (next_check_at) WHERE status IN ('candidate', 'online', 'unreachable');
""")

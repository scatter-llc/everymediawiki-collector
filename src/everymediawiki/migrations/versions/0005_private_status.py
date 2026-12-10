"""Private wikis get their own status instead of ``unreachable`` with reason ``private``.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
ALTER TABLE wiki DROP CONSTRAINT wiki_status_check;
ALTER TABLE wiki ADD CONSTRAINT wiki_status_check
    CHECK (status IN ('candidate', 'online', 'private', 'unreachable', 'defunct', 'excluded'));
COMMENT ON COLUMN wiki.status IS 'candidate (never checked), online, private (a MediaWiki that refuses anonymous reads), unreachable, defunct or excluded.';
UPDATE wiki SET status = 'private', status_reason = NULL
    WHERE status = 'unreachable' AND status_reason = 'private';
COMMENT ON COLUMN check_log.outcome IS 'ok, private, redirected (answered from its farm''s home wiki: defunct), failed, or skipped (not the wiki''s fault, e.g. a local proxy refused).';
""")


def downgrade() -> None:
    op.execute(r"""
UPDATE wiki SET status = 'unreachable', status_reason = 'private' WHERE status = 'private';
ALTER TABLE wiki DROP CONSTRAINT wiki_status_check;
ALTER TABLE wiki ADD CONSTRAINT wiki_status_check
    CHECK (status IN ('candidate', 'online', 'unreachable', 'defunct', 'excluded'));
COMMENT ON COLUMN wiki.status IS NULL;
COMMENT ON COLUMN check_log.outcome IS 'ok, private, failed, or skipped (not the wiki''s fault, e.g. a local proxy refused).';
""")

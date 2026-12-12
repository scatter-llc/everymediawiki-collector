"""Record how a merge conflict was resolved.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
ALTER TABLE merge_conflict ADD COLUMN resolution text;
COMMENT ON COLUMN merge_conflict.resolution IS 'How it was resolved: same wiki (merged), farm hub, or kept separate. A resolved conflict is not raised again for the same wikis.';
COMMENT ON COLUMN check_log.outcome IS 'ok, private, redirected (answered from its farm''s home wiki or hub: defunct), failed, or skipped (not the wiki''s fault, e.g. a local proxy refused). A check that finds the wiki is another wiki''s second address merges it into that one, and its history goes with it.';
""")


def downgrade() -> None:
    op.execute("ALTER TABLE merge_conflict DROP COLUMN resolution;")

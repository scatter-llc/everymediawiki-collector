"""Keep each listing's site URL and secondary URLs, for merging.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
ALTER TABLE source_listing
    ADD COLUMN site_url   text,
    ADD COLUMN extra_urls text[] NOT NULL DEFAULT '{}';
COMMENT ON COLUMN source_listing.site_url IS 'The wiki''s address as the source gives it. The location comes from api_url when there is one, else from this.';
COMMENT ON COLUMN source_listing.extra_urls IS 'Other addresses the source gives for the same wiki (e.g. Wikibase World items with several P1 values).';
""")


def downgrade() -> None:
    op.execute("ALTER TABLE source_listing DROP COLUMN extra_urls, DROP COLUMN site_url")

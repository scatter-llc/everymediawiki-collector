"""Record source sync runs, so long syncs can resume and stale listings can be found.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
CREATE TABLE source_sync (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source       text NOT NULL,
    origin       text NOT NULL DEFAULT 'live',
    status       text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'done', 'partial', 'failed')),
    started_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    cursor       jsonb,
    pages        integer NOT NULL DEFAULT 0,
    listings     integer NOT NULL DEFAULT 0,
    unlocated    integer NOT NULL DEFAULT 0,
    error        text
);
COMMENT ON COLUMN source_sync.origin IS '''live'' or the directory of a capture the run was loaded from.';
COMMENT ON COLUMN source_sync.status IS 'done: the whole source was read; partial: stopped early on purpose (--max-pages); failed: stopped by an error, resumable from cursor.';
COMMENT ON COLUMN source_sync.cursor IS 'Where to resume: the cursor after the last committed page.';
COMMENT ON COLUMN source_sync.unlocated IS 'Listings whose URL gave no usable domain.';
CREATE INDEX source_sync_source_idx ON source_sync (source, started_at DESC);
""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS source_sync")

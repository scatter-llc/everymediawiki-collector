"""Librarybase export: the statements the exporter wrote, by claim id.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-14
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
CREATE TABLE lb_claim (
    guid text PRIMARY KEY,
    qid text NOT NULL REFERENCES lb_item(qid) ON DELETE CASCADE,
    property text NOT NULL CHECK (property ~ '^P[1-9][0-9]*$'),
    recorded_by text NOT NULL CHECK (recorded_by IN ('written', 'inferred')),
    recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX lb_claim_qid_idx ON lb_claim (qid);
COMMENT ON TABLE lb_claim IS 'Statements on Librarybase the exporter wrote, and so may change. Others are never changed.';
COMMENT ON COLUMN lb_claim.recorded_by IS 'written: recorded from the edit that made it; inferred: on an item read before claim ids were recorded, it cited one of the exporter''s datasets by P22 the way the exporter wrote them.';
ALTER TABLE lb_item ADD COLUMN claims_recorded_at timestamptz;
COMMENT ON COLUMN lb_item.claims_recorded_at IS 'When the exporter''s statements on the item were first recorded in lb_claim; null until then.';
""")


def downgrade() -> None:
    op.execute("ALTER TABLE lb_item DROP COLUMN claims_recorded_at; DROP TABLE lb_claim;")

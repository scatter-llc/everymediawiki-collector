"""World News export: the Librarybase entity for each key, and the claims the exporter wrote.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-14
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
CREATE TABLE news_lb_entity (
    key text PRIMARY KEY,
    entity_id text NOT NULL CHECK (entity_id ~ '^[PQ][1-9][0-9]*$'),
    kind text NOT NULL CHECK (kind IN ('property', 'website', 'publication', 'organization', 'class', 'place', 'source', 'item')),
    matched_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    exported_at timestamptz,
    exported_hash text,
    revision bigint
);
CREATE INDEX news_lb_entity_id_idx ON news_lb_entity (entity_id);
COMMENT ON TABLE news_lb_entity IS 'Librarybase entity for each World News key: prop:<name>, site:<domain key>, wd:<Wikidata QID> (stub items linked by P1), lb:<QID> (existing items used as is).';
COMMENT ON COLUMN news_lb_entity.matched_by IS 'created (by the exporter), or how an existing entity was found: label (properties), P1, P72, everymediawiki (lb_item).';

CREATE TABLE news_lb_claim (
    claim_id text PRIMARY KEY,
    entity_id text NOT NULL,
    property text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX news_lb_claim_entity_idx ON news_lb_claim (entity_id);
COMMENT ON TABLE news_lb_claim IS 'Statements the World News exporter wrote. Only these may be changed later (a new end time, a new current value); everyone else''s are left alone.';
""")


def downgrade() -> None:
    op.execute("DROP TABLE news_lb_claim; DROP TABLE news_lb_entity;")

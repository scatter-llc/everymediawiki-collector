"""Librarybase export: which item describes each wiki, and which item each
extension or skin is.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
CREATE TABLE lb_item (
    qid text PRIMARY KEY CHECK (qid ~ '^Q[1-9][0-9]*$'),
    wiki_id bigint REFERENCES wiki(id) ON DELETE SET NULL,
    matched_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    exported_at timestamptz,
    exported_hash text,
    revision bigint
);
CREATE INDEX lb_item_wiki_idx ON lb_item (wiki_id);
COMMENT ON TABLE lb_item IS 'Librarybase items that describe a wiki. A wiki with more than one item (two wikis merged after both were exported) is reported and not written to until the items are merged on Librarybase.';
COMMENT ON COLUMN lb_item.matched_by IS 'created (by the exporter), or the property an existing item was matched on: P72, P41, P1, P34.';
COMMENT ON COLUMN lb_item.exported_hash IS 'Hash of the statements last written or confirmed; an unchanged wiki is skipped without reading its item.';

CREATE TABLE lb_component (
    key text PRIMARY KEY,
    qid text NOT NULL CHECK (qid ~ '^Q[1-9][0-9]*$'),
    kind text NOT NULL CHECK (kind IN ('extension', 'skin'))
);
CREATE INDEX lb_component_qid_idx ON lb_component (qid);
COMMENT ON TABLE lb_component IS 'Librarybase items for extensions and skins. key is page:<mediawiki.org title> or name:<kind>:<folded name>; several keys may name one item.';
""")


def downgrade() -> None:
    op.execute("DROP TABLE lb_component; DROP TABLE lb_item;")

"""World News: news websites, their source listings, checks and Wikidata matches.

Separate from the wiki tables: a news website is identified by its domain key
alone (no path prefix), and is checked with a plain GET of its home page.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-14
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
CREATE TABLE news_site (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    domain text NOT NULL,
    domain_key text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate', 'online', 'unreachable', 'defunct')),
    status_changed_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    next_check_at timestamptz DEFAULT now(),
    last_checked_at timestamptz,
    last_success_at timestamptz,
    consecutive_failures integer NOT NULL DEFAULT 0,
    lease_owner text,
    lease_expires_at timestamptz,
    promoted_at timestamptz,
    promotion_reason text
);
CREATE INDEX news_site_due_idx ON news_site (next_check_at);
COMMENT ON TABLE news_site IS 'One row per website, identified by domain key (lowercase IDNA host without a leading www.). Subdomains are separate websites.';
COMMENT ON COLUMN news_site.status IS 'candidate (never checked), online (answered the last check, including 401/403/429 and bot walls), unreachable, defunct.';
COMMENT ON COLUMN news_site.promotion_reason IS 'Why the site qualifies for an item: seed:<source>, evidence:<source>, or independent:<source>+<source>. NULL while held in staging.';

CREATE TABLE news_listing (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL,
    source_id text NOT NULL,
    url text,
    domain text,
    domain_key text,
    name text,
    labels jsonb NOT NULL DEFAULT '{}',
    record_url text,
    raw jsonb,
    site_id bigint REFERENCES news_site(id) ON DELETE SET NULL,
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id)
);
CREATE INDEX news_listing_domain_idx ON news_listing (domain_key);
CREATE INDEX news_listing_site_idx ON news_listing (site_id);
COMMENT ON TABLE news_listing IS 'A website as one source lists it, kept as given. labels holds the source''s own category and place labels, unmapped.';
COMMENT ON COLUMN news_listing.record_url IS 'Where the listing came from: the exact record or file, cited as reference URL on export.';

CREATE TABLE news_check_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site_id bigint NOT NULL REFERENCES news_site(id) ON DELETE CASCADE,
    checked_at timestamptz NOT NULL DEFAULT now(),
    outcome text NOT NULL CHECK (outcome IN ('answered', 'blocked', 'failed', 'skipped')),
    http_status integer,
    url text,
    final_url text,
    error_class text,
    duration_ms integer,
    detail text
);
CREATE INDEX news_check_log_site_idx ON news_check_log (site_id, checked_at);
COMMENT ON COLUMN news_check_log.outcome IS 'answered; blocked (401/403/429 or a bot wall: counts as answering); failed; skipped (our fault, e.g. a local proxy).';

CREATE TABLE news_observation (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site_id bigint NOT NULL REFERENCES news_site(id) ON DELETE CASCADE,
    key text NOT NULL,
    value jsonb NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_to timestamptz,
    last_confirmed timestamptz NOT NULL
);
CREATE UNIQUE INDEX news_observation_open_idx ON news_observation (site_id, key) WHERE valid_to IS NULL;
COMMENT ON TABLE news_observation IS 'What the checker saw, as intervals: final_host, html_lang, site_name, title, feeds, sitemaps, news_sitemaps.';

CREATE TABLE news_wd_entity (
    qid text NOT NULL CHECK (qid ~ '^Q[1-9][0-9]*$'),
    data_hash text NOT NULL,
    data jsonb NOT NULL,
    first_retrieved timestamptz NOT NULL,
    last_retrieved timestamptz NOT NULL,
    PRIMARY KEY (qid, data_hash)
);
COMMENT ON TABLE news_wd_entity IS 'Every Wikidata value read while matching, one row per distinct version of an entity, with the dates it was seen.';

CREATE TABLE news_wd_match (
    site_id bigint NOT NULL REFERENCES news_site(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('website', 'publication')),
    qid text CHECK (qid ~ '^Q[1-9][0-9]*$'),
    decision text NOT NULL CHECK (decision IN ('matched', 'ambiguous', 'none')),
    candidates text[] NOT NULL DEFAULT '{}',
    rule text,
    decided_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site_id, role)
);
COMMENT ON TABLE news_wd_match IS 'Wikidata match for a website, in each role. matched: exactly one candidate passed the rule; ambiguous: several did (kept for review); none: no candidate did.';

CREATE TABLE news_place (
    scheme text NOT NULL,
    code text NOT NULL,
    qid text CHECK (qid ~ '^Q[1-9][0-9]*$'),
    label text,
    retrieved_at timestamptz NOT NULL,
    PRIMARY KEY (scheme, code)
);
COMMENT ON TABLE news_place IS 'A source''s place code mapped to Wikidata, e.g. (fips, SG) -> Senegal through Wikidata P901. qid NULL: no unique match.';
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE news_place; DROP TABLE news_wd_match; DROP TABLE news_wd_entity;
DROP TABLE news_observation; DROP TABLE news_check_log; DROP TABLE news_listing; DROP TABLE news_site;
""")

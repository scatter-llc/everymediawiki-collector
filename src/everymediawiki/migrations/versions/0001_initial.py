"""Initial schema.

Revision ID: 0001
Revises:
Create Date: 2026-12-08

Replaces the upstream WikiApiary ``w8y_*`` tables. Main differences:

* wikis have their own identity and many locations (domain + path prefix),
  instead of a WikiApiary page ID;
* observed values are stored as validity intervals (``valid_from``/``valid_to``)
  instead of per-scrape version sets, so unchanged data is never rewritten;
* ``statistics`` and ``check_log`` are partitioned by month.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE = r"""
CREATE TABLE wiki (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    api_url               text,
    site_name             text,
    status                text NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate', 'online', 'unreachable', 'defunct', 'excluded')),
    status_reason         text,
    status_changed_at     timestamptz NOT NULL DEFAULT now(),
    created_at            timestamptz NOT NULL DEFAULT now(),
    check_interval        interval NOT NULL DEFAULT interval '7 days',
    next_check_at         timestamptz,
    last_checked_at       timestamptz,
    last_success_at       timestamptz,
    consecutive_failures  integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    lease_owner           text,
    lease_expires_at      timestamptz
);
COMMENT ON COLUMN wiki.api_url IS 'Canonical API URL, set by the checker once siteinfo answers.';
COMMENT ON COLUMN wiki.status_changed_at IS 'Maintained by trigger; read by wikis_changed_since().';

CREATE INDEX wiki_due_idx ON wiki (next_check_at)
    WHERE status IN ('candidate', 'online', 'unreachable');
CREATE INDEX wiki_status_changed_idx ON wiki (status_changed_at);

CREATE FUNCTION wiki_touch_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        NEW.status_changed_at := now();
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER wiki_touch_status BEFORE UPDATE OF status ON wiki
    FOR EACH ROW EXECUTE FUNCTION wiki_touch_status();


CREATE TABLE wiki_domain (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wiki_id      bigint NOT NULL REFERENCES wiki (id) ON DELETE CASCADE,
    domain       text NOT NULL,
    domain_key   text NOT NULL,
    path         text NOT NULL DEFAULT '',
    learned_from text NOT NULL,
    first_seen   timestamptz NOT NULL DEFAULT now(),
    last_seen    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (wiki_id, domain, path),
    CHECK (path = '' OR path ~ '^(/[^/]+)+$')
);
COMMENT ON TABLE wiki_domain IS 'Locations a wiki answers on. Identity for matching is (domain_key, path).';
COMMENT ON COLUMN wiki_domain.domain IS 'Literal host (lowercase, punycode, www. kept).';
COMMENT ON COLUMN wiki_domain.path IS 'Path prefix separating wikis on one host: '''' for the root, else /seg[/seg...].';
COMMENT ON COLUMN wiki_domain.learned_from IS 'Source name, or ''siteinfo'' for the wiki''s own server value.';
CREATE INDEX wiki_domain_key_idx ON wiki_domain (domain_key, path);
CREATE INDEX wiki_domain_first_seen_idx ON wiki_domain (first_seen);


CREATE TABLE source_listing (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source         text NOT NULL,
    source_id      text NOT NULL,
    domain         text,
    domain_key     text,
    path           text,
    api_url        text,
    site_name      text,
    source_status  text[] NOT NULL DEFAULT '{}',
    raw            jsonb,
    wiki_id        bigint REFERENCES wiki (id) ON DELETE SET NULL,
    first_seen     timestamptz NOT NULL DEFAULT now(),
    last_seen      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id)
);
COMMENT ON COLUMN source_listing.source_status IS 'Source''s own flags, e.g. {active,public}. Never trusted for liveness.';
COMMENT ON COLUMN source_listing.domain_key IS 'NULL when the source gave no usable host.';
CREATE INDEX source_listing_domain_key_idx ON source_listing (domain_key, path);
CREATE INDEX source_listing_wiki_idx ON source_listing (wiki_id);


CREATE TABLE merge_conflict (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    domain_key   text NOT NULL,
    path         text NOT NULL DEFAULT '',
    wiki_ids     bigint[] NOT NULL,
    sources      text[] NOT NULL DEFAULT '{}',
    detail       jsonb,
    detected_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at  timestamptz
);
CREATE INDEX merge_conflict_open_idx ON merge_conflict (domain_key, path) WHERE resolved_at IS NULL;


CREATE TABLE component (
    id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind     text NOT NULL CHECK (kind IN ('extension', 'skin', 'library', 'smw')),
    name     text NOT NULL,
    version  text,
    url      text
);
-- Expression index instead of NULLS NOT DISTINCT so this works before Postgres 15.
CREATE UNIQUE INDEX component_identity_idx
    ON component (kind, name, coalesce(version, ''), coalesce(url, ''));


CREATE TABLE wiki_component (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wiki_id         bigint NOT NULL REFERENCES wiki (id) ON DELETE CASCADE,
    component_id    bigint NOT NULL REFERENCES component (id),
    valid_from      timestamptz NOT NULL,
    valid_to        timestamptz,
    last_confirmed  timestamptz NOT NULL,
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);
CREATE UNIQUE INDEX wiki_component_current_idx
    ON wiki_component (wiki_id, component_id) WHERE valid_to IS NULL;
CREATE INDEX wiki_component_component_idx ON wiki_component (component_id) WHERE valid_to IS NULL;
CREATE INDEX wiki_component_from_idx ON wiki_component (valid_from);
CREATE INDEX wiki_component_to_idx ON wiki_component (valid_to);


CREATE TABLE wiki_fact (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wiki_id         bigint NOT NULL REFERENCES wiki (id) ON DELETE CASCADE,
    key             text NOT NULL,
    value           jsonb NOT NULL,
    valid_from      timestamptz NOT NULL,
    valid_to        timestamptz,
    last_confirmed  timestamptz NOT NULL,
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);
COMMENT ON TABLE wiki_fact IS 'Scalar siteinfo values (mw_version, php_version, lang, server, ...) and JSON ones (namespaces, interwikimap).';
CREATE UNIQUE INDEX wiki_fact_current_idx ON wiki_fact (wiki_id, key) WHERE valid_to IS NULL;
CREATE INDEX wiki_fact_from_idx ON wiki_fact (valid_from);
CREATE INDEX wiki_fact_to_idx ON wiki_fact (valid_to);


CREATE TABLE statistics (
    wiki_id       bigint NOT NULL REFERENCES wiki (id) ON DELETE CASCADE,
    observed_at   timestamptz NOT NULL,
    pages         bigint,
    articles      bigint,
    edits         bigint,
    images        bigint,
    users         bigint,
    active_users  bigint,
    admins        bigint,
    jobs          bigint,
    PRIMARY KEY (wiki_id, observed_at)
) PARTITION BY RANGE (observed_at);
COMMENT ON TABLE statistics IS 'One row per check whose counts differ from the previous row.';
CREATE TABLE statistics_default PARTITION OF statistics DEFAULT;


CREATE TABLE check_log (
    id           bigint GENERATED ALWAYS AS IDENTITY,
    wiki_id      bigint NOT NULL REFERENCES wiki (id) ON DELETE CASCADE,
    checked_at   timestamptz NOT NULL,
    outcome      text NOT NULL,
    http_status  integer,
    error_class  text,
    duration_ms  integer,
    PRIMARY KEY (id, checked_at)
) PARTITION BY RANGE (checked_at);
CREATE INDEX check_log_wiki_idx ON check_log (wiki_id, checked_at);
CREATE TABLE check_log_default PARTITION OF check_log DEFAULT;


-- Monthly partitions are created ahead of time by ensure_monthly_partitions();
-- the DEFAULT partitions only catch rows outside the prepared range.
CREATE FUNCTION ensure_monthly_partitions(parent regclass, months_ahead integer DEFAULT 3)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    month_start date := date_trunc('month', now())::date;
    part_name   text;
    created     integer := 0;
    base_name     text;
    parent_schema text;
BEGIN
    SELECT c.relname, n.nspname INTO base_name, parent_schema
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = parent;
    FOR i IN 0..months_ahead LOOP
        part_name := format('%s_%s', base_name, to_char(month_start, 'YYYY_MM'));
        IF to_regclass(format('%I.%I', parent_schema, part_name)) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE %I.%I PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
                parent_schema, part_name, parent, month_start, (month_start + interval '1 month')::date
            );
            created := created + 1;
        END IF;
        month_start := (month_start + interval '1 month')::date;
    END LOOP;
    RETURN created;
END;
$$;


-- The exporter interface: every wiki with a change after `since`.
-- Routine re-confirmation (last_confirmed, last_seen) is deliberately not a change.
CREATE FUNCTION wikis_changed_since(since timestamptz)
RETURNS TABLE (wiki_id bigint, changed_at timestamptz)
LANGUAGE sql STABLE AS $$
    SELECT c.wiki_id, max(c.ts)
    FROM (
        SELECT id, status_changed_at FROM wiki WHERE status_changed_at > since
        UNION ALL SELECT wiki_id, first_seen FROM wiki_domain    WHERE first_seen > since
        UNION ALL SELECT wiki_id, valid_from FROM wiki_component WHERE valid_from > since
        UNION ALL SELECT wiki_id, valid_to   FROM wiki_component WHERE valid_to   > since
        UNION ALL SELECT wiki_id, valid_from FROM wiki_fact      WHERE valid_from > since
        UNION ALL SELECT wiki_id, valid_to   FROM wiki_fact      WHERE valid_to   > since
    ) AS c (wiki_id, ts)
    GROUP BY c.wiki_id
$$;
"""

DOWNGRADE = r"""
DROP FUNCTION IF EXISTS wikis_changed_since(timestamptz);
DROP FUNCTION IF EXISTS ensure_monthly_partitions(regclass, integer);
DROP TABLE IF EXISTS check_log, statistics, wiki_fact, wiki_component, component,
    merge_conflict, source_listing, wiki_domain, wiki CASCADE;
DROP FUNCTION IF EXISTS wiki_touch_status();
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)

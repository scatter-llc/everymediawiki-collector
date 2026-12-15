"""SQLAlchemy Core table definitions for queries.

The schema itself is created by the Alembic migrations in ``migrations/``; these
definitions mirror it for building parameterized queries and are checked
against the live database by ``tests/test_db.py``.
"""

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Column,
    ForeignKey,
    Identity,
    Integer,
    Interval,
    MetaData,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP

metadata = MetaData()
TZ = TIMESTAMP(timezone=True)

wiki = Table(
    "wiki",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("api_url", Text),
    Column("site_name", Text),
    Column("status", Text, nullable=False),
    Column("status_reason", Text),
    Column("status_changed_at", TZ, nullable=False),
    Column("created_at", TZ, nullable=False),
    Column("check_interval", Interval, nullable=False),
    Column("next_check_at", TZ),
    Column("last_checked_at", TZ),
    Column("last_success_at", TZ),
    Column("consecutive_failures", Integer, nullable=False),
    Column("lease_owner", Text),
    Column("lease_expires_at", TZ),
)

wiki_domain = Table(
    "wiki_domain",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id"), nullable=False),
    Column("domain", Text, nullable=False),
    Column("domain_key", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("learned_from", Text, nullable=False),
    Column("first_seen", TZ, nullable=False),
    Column("last_seen", TZ, nullable=False),
)

source_listing = Table(
    "source_listing",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("source", Text, nullable=False),
    Column("source_id", Text, nullable=False),
    Column("domain", Text),
    Column("domain_key", Text),
    Column("path", Text),
    Column("api_url", Text),
    Column("site_url", Text),
    Column("extra_urls", ARRAY(Text), nullable=False),
    Column("site_name", Text),
    Column("source_status", ARRAY(Text), nullable=False),
    Column("raw", JSONB),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id")),
    Column("first_seen", TZ, nullable=False),
    Column("last_seen", TZ, nullable=False),
)

merge_conflict = Table(
    "merge_conflict",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("domain_key", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("wiki_ids", ARRAY(BigInteger), nullable=False),
    Column("sources", ARRAY(Text), nullable=False),
    Column("detail", JSONB),
    Column("detected_at", TZ, nullable=False),
    Column("resolved_at", TZ),
    Column("resolution", Text),
)

component = Table(
    "component",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("version", Text),
    Column("url", Text),
)

wiki_component = Table(
    "wiki_component",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id"), nullable=False),
    Column("component_id", BigInteger, ForeignKey("component.id"), nullable=False),
    Column("valid_from", TZ, nullable=False),
    Column("valid_to", TZ),
    Column("last_confirmed", TZ, nullable=False),
)

wiki_fact = Table(
    "wiki_fact",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id"), nullable=False),
    Column("key", Text, nullable=False),
    Column("value", JSONB, nullable=False),
    Column("valid_from", TZ, nullable=False),
    Column("valid_to", TZ),
    Column("last_confirmed", TZ, nullable=False),
)

statistics = Table(
    "statistics",
    metadata,
    Column("wiki_id", BigInteger, ForeignKey("wiki.id"), primary_key=True),
    Column("observed_at", TZ, primary_key=True),
    Column("pages", BigInteger),
    Column("articles", BigInteger),
    Column("edits", BigInteger),
    Column("images", BigInteger),
    Column("users", BigInteger),
    Column("active_users", BigInteger),
    Column("admins", BigInteger),
    Column("jobs", BigInteger),
)

check_log = Table(
    "check_log",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id"), nullable=False),
    Column("checked_at", TZ, primary_key=True),
    Column("outcome", Text, nullable=False),
    Column("http_status", Integer),
    Column("error_class", Text),
    Column("duration_ms", Integer),
    Column("api_url", Text),
    Column("detail", Text),
)

lb_item = Table(
    "lb_item",
    metadata,
    Column("qid", Text, primary_key=True),
    Column("wiki_id", BigInteger, ForeignKey("wiki.id")),
    Column("matched_by", Text, nullable=False),
    Column("created_at", TZ, nullable=False),
    Column("exported_at", TZ),
    Column("exported_hash", Text),
    Column("revision", BigInteger),
    Column("claims_recorded_at", TZ),
)

lb_claim = Table(
    "lb_claim",
    metadata,
    Column("guid", Text, primary_key=True),
    Column("qid", Text, ForeignKey("lb_item.qid"), nullable=False),
    Column("property", Text, nullable=False),
    Column("recorded_by", Text, nullable=False),
    Column("recorded_at", TZ, nullable=False),
)

lb_component = Table(
    "lb_component",
    metadata,
    Column("key", Text, primary_key=True),
    Column("qid", Text, nullable=False),
    Column("kind", Text, nullable=False),
)

source_sync = Table(
    "source_sync",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("source", Text, nullable=False),
    Column("origin", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("started_at", TZ, nullable=False),
    Column("updated_at", TZ, nullable=False),
    Column("finished_at", TZ),
    Column("cursor", JSONB),
    Column("pages", Integer, nullable=False),
    Column("listings", Integer, nullable=False),
    Column("unlocated", Integer, nullable=False),
    Column("error", Text),
)

# --- World News (migration 0008) ---

news_site = Table(
    "news_site",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("domain", Text, nullable=False),
    Column("domain_key", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("status_changed_at", TZ, nullable=False),
    Column("created_at", TZ, nullable=False),
    Column("next_check_at", TZ),
    Column("last_checked_at", TZ),
    Column("last_success_at", TZ),
    Column("consecutive_failures", Integer, nullable=False),
    Column("lease_owner", Text),
    Column("lease_expires_at", TZ),
    Column("promoted_at", TZ),
    Column("promotion_reason", Text),
)

news_listing = Table(
    "news_listing",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("source", Text, nullable=False),
    Column("source_id", Text, nullable=False),
    Column("url", Text),
    Column("domain", Text),
    Column("domain_key", Text),
    Column("name", Text),
    Column("labels", JSONB, nullable=False),
    Column("record_url", Text),
    Column("raw", JSONB),
    Column("site_id", BigInteger, ForeignKey("news_site.id")),
    Column("first_seen", TZ, nullable=False),
    Column("last_seen", TZ, nullable=False),
)

news_check_log = Table(
    "news_check_log",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("site_id", BigInteger, ForeignKey("news_site.id"), nullable=False),
    Column("checked_at", TZ, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("http_status", Integer),
    Column("url", Text),
    Column("final_url", Text),
    Column("error_class", Text),
    Column("duration_ms", Integer),
    Column("detail", Text),
)

news_observation = Table(
    "news_observation",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("site_id", BigInteger, ForeignKey("news_site.id"), nullable=False),
    Column("key", Text, nullable=False),
    Column("value", JSONB, nullable=False),
    Column("valid_from", TZ, nullable=False),
    Column("valid_to", TZ),
    Column("last_confirmed", TZ, nullable=False),
)

news_wd_entity = Table(
    "news_wd_entity",
    metadata,
    Column("qid", Text, primary_key=True),
    Column("data_hash", Text, primary_key=True),
    Column("data", JSONB, nullable=False),
    Column("first_retrieved", TZ, nullable=False),
    Column("last_retrieved", TZ, nullable=False),
)

news_wd_match = Table(
    "news_wd_match",
    metadata,
    Column("site_id", BigInteger, ForeignKey("news_site.id"), primary_key=True),
    Column("role", Text, primary_key=True),
    Column("qid", Text),
    Column("decision", Text, nullable=False),
    Column("candidates", ARRAY(Text), nullable=False),
    Column("rule", Text),
    Column("decided_at", TZ, nullable=False),
)

news_place = Table(
    "news_place",
    metadata,
    Column("scheme", Text, primary_key=True),
    Column("code", Text, primary_key=True),
    Column("qid", Text),
    Column("label", Text),
    Column("retrieved_at", TZ, nullable=False),
)

news_lb_entity = Table(
    "news_lb_entity",
    metadata,
    Column("key", Text, primary_key=True),
    Column("entity_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("matched_by", Text, nullable=False),
    Column("created_at", TZ, nullable=False),
    Column("exported_at", TZ),
    Column("exported_hash", Text),
    Column("revision", BigInteger),
)

news_lb_claim = Table(
    "news_lb_claim",
    metadata,
    Column("claim_id", Text, primary_key=True),
    Column("entity_id", Text, nullable=False),
    Column("property", Text, nullable=False),
    Column("created_at", TZ, nullable=False),
)

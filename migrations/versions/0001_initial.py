"""initial schema for S4-SITE-029 membership application

Revision ID: 0001_membership
Revises:
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_membership"
down_revision = None
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())


def _tenant_columns() -> list[sa.Column]:
    return [
        sa.Column("id", UUID, primary_key=True),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("site_id", UUID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_by", sa.String(64), nullable=False, server_default="system"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def _enable_rls(table: str) -> None:
    """Row-level security as defence in depth (see scripts/db_migrate.py --rls-role).

    Superusers bypass RLS, which is why the pytest suite (superuser connection) does not depend on it;
    the API layer also filters every query by site_id.
    """
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    # FORCE: policies apply to the table owner too (superusers still bypass RLS by design), so a
    # SET ROLE <application role> session is fenced to the site it selected.
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {table} "
               "USING (site_id = current_setting('app.site_id', true)::uuid)");


def upgrade() -> None:
    op.create_table(
        "membership_sites", *_tenant_columns(),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
    )
    op.create_table(
        "sms_verification_codes", *_tenant_columns(),
        sa.Column("phone_e164", sa.String(20), nullable=False),
        sa.Column("code_hash", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.SmallInteger, nullable=False, server_default="0"),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("request_ip", sa.String(64), nullable=True),
    )
    op.create_index("ix_sms_codes_site_phone_created", "sms_verification_codes",
                    ["site_id", "phone_e164", "created_at"])

    op.create_table(
        "membership_attachments", *_tenant_columns(),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("object_key", sa.String(255), nullable=False),
        sa.Column("original_name", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_bucket", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("linked_application_id", UUID, nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("size_bytes > 0", name="ck_attachments_size_positive"),
    )
    op.create_index("ix_attachments_site_created", "membership_attachments", ["site_id", "created_at"])

    op.create_table(
        "membership_applications", *_tenant_columns(),
        sa.Column("application_no", sa.String(32), nullable=False),
        sa.Column("dedupe_key", sa.String(128), nullable=False),
        sa.Column("company_name", sa.String(200), nullable=False),
        sa.Column("industry_direction", sa.String(200), nullable=False),
        sa.Column("contact_name", sa.String(64), nullable=False),
        sa.Column("position_title", sa.String(64), nullable=False),
        sa.Column("phone_e164", sa.String(20), nullable=False),
        sa.Column("intention_types", JSONB, nullable=False),
        sa.Column("privacy_version", sa.String(32), nullable=False),
        sa.Column("message", sa.Text, nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="submitted"),
    )
    op.create_index("ix_applications_site_dedupe_created", "membership_applications",
                    ["site_id", "dedupe_key", "created_at"])
    op.create_index("ix_applications_site_phone_created", "membership_applications",
                    ["site_id", "phone_e164", "created_at"])
    # Tenant-scoped number: each site has its own daily sequence (see app/services/applications.py).
    op.create_unique_constraint("uq_applications_site_application_no", "membership_applications",
                                ["site_id", "application_no"])

    op.create_table(
        "application_counters", *_tenant_columns(),
        sa.Column("day_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seq", sa.Integer, nullable=False, server_default="0"),
        sa.UniqueConstraint("site_id", "day_start", name="uq_application_counters_site_day"),
    )

    op.create_table(
        "domain_events", *_tenant_columns(),
        sa.Column("event_name", sa.String(64), nullable=False),
        sa.Column("aggregate_type", sa.String(64), nullable=False),
        sa.Column("aggregate_id", UUID, nullable=False),
        sa.Column("dedupe_key", sa.String(160), nullable=False, unique=True),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
    )
    op.create_index("ix_domain_events_name_status", "domain_events", ["event_name", "status"])

    op.create_table(
        "captcha_tickets", *_tenant_columns(),
        sa.Column("ticket", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("subject_hash", sa.String(64), nullable=True),
    )

    op.create_table(
        "privacy_consent_versions", *_tenant_columns(),
        sa.Column("version", sa.String(32), nullable=False, unique=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_current", sa.Integer, nullable=False, server_default="0"),
    )

    for t in ("sms_verification_codes", "membership_attachments", "membership_applications",
              "application_counters", "domain_events", "captcha_tickets"):
        _enable_rls(t)

    op.execute("INSERT INTO privacy_consent_versions (id, org_id, site_id, version, published_at, is_current, created_by) "
               "VALUES (gen_random_uuid(), '00000000-0000-0000-0000-000000000000', "
               "'00000000-0000-0000-0000-000000000000', 'v1.0', now(), 0, 'seed')")
    op.execute("INSERT INTO privacy_consent_versions (id, org_id, site_id, version, published_at, is_current, created_by) "
               "VALUES (gen_random_uuid(), '00000000-0000-0000-0000-000000000000', "
               "'00000000-0000-0000-0000-000000000000', 'v1.1', now(), 1, 'seed')")



def downgrade() -> None:
    for t in ("privacy_consent_versions", "captcha_tickets", "domain_events", "application_counters",
              "membership_applications", "membership_attachments", "sms_verification_codes", "membership_sites"):
        op.drop_table(t)

"""SQLAlchemy 2.0 ORM models. Money is never stored here; every amount-like column would be BigInteger cents."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TenantColumns:
    """The client's mandatory column set for every business table."""

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, server_default="system")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DomainEvent(Base):
    """Transactional outbox = the event queue the acceptance test inspects."""

    __tablename__ = "domain_events"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_domain_events_dedupe_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_name: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, server_default="system")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MembershipSite(Base, TenantColumns):
    __tablename__ = "membership_sites"

    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)


class SmsVerificationCode(Base, TenantColumns):
    __tablename__ = "sms_verification_codes"
    __table_args__ = (Index("ix_sms_codes_site_phone_created", "site_id", "phone_e164", "created_at"),)

    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)  # "salt:hmac-sha256"
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Attachment(Base, TenantColumns):
    __tablename__ = "membership_attachments"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_attachments_token_hash"),
        CheckConstraint("size_bytes > 0", name="ck_attachments_size_positive"),
        Index("ix_attachments_site_created", "site_id", "created_at"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    object_key: Mapped[str] = mapped_column(String(255), nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_bucket: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    linked_application_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MembershipApplication(Base, TenantColumns):
    __tablename__ = "membership_applications"
    __table_args__ = (
        # Application numbers are tenant-scoped: the daily counter restarts at 1 for every site, so the
        # uniqueness key must include site_id. A global UNIQUE(application_no) made the second site of the
        # day collide on MBM-<date>-000001, and the submit path mistook that for a duplicate application.
        UniqueConstraint("site_id", "application_no", name="uq_applications_site_application_no"),
        # the duplicate guard is enforced by the database, not only by the read-then-write check,
        # because a partial unique index cannot span a time window the guard also does the 30-day
        # lookup in has_duplicate(); dedupe_key is the window key (client-generated idempotency key).
        Index("ix_applications_site_dedupe_created", "site_id", "dedupe_key", "created_at"),
        Index("ix_applications_site_phone_created", "site_id", "phone_e164", "created_at"),
    )

    application_no: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    industry_direction: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_name: Mapped[str] = mapped_column(String(64), nullable=False)
    position_title: Mapped[str] = mapped_column(String(64), nullable=False)
    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False)
    intention_types: Mapped[list] = mapped_column(JSONB, nullable=False)
    privacy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="submitted")


class CaptchaTicket(Base, TenantColumns):
    """One-time graphic-captcha ticket issued by the captcha service (external or stub)."""

    __tablename__ = "captcha_tickets"
    __table_args__ = (UniqueConstraint("ticket", name="uq_captcha_ticket"),)

    ticket: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    subject_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ApplicationCounter(Base, TenantColumns):
    """Per-site daily application counter; row-locked so application_no is gap-free and unique."""

    __tablename__ = "application_counters"
    __table_args__ = (UniqueConstraint("site_id", "day_start", name="uq_application_counters_site_day"),)

    day_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class PrivacyConsentVersion(Base, TenantColumns):
    __tablename__ = "privacy_consent_versions"
    __table_args__ = (UniqueConstraint("version", name="uq_privacy_version"),)

    version: Mapped[str] = mapped_column(String(32), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_current: Mapped[bool] = mapped_column(Integer, nullable=False, server_default="0")

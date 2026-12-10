"""Membership application submit: required-field gate, SMS + captcha proof, 30-day duplicate guard.

Duplicate guard (AC3): the answer is HTTP 200 (problem statement), body is exactly
{"status": "duplicate", "message": <single unified hint>} - no application_no, no id, no timestamps,
no echo of the original payload. Duplicate-ness = same dedupe_key OR same phone within 30 days, so a
re-submit with a fresh idempotency key from the same phone is caught too (the guard is on the human,
not only on the client key).

Order of checks on purpose:
  1. duplicate pre-check  -> no SMS code is burned for a request that will be answered "duplicate";
  2. captcha ticket (one-time) and answer;
  3. SMS code (one-time, 5 min, attempts capped);
  4. per-phone advisory lock + duplicate re-check -> race-free insert;
  5. attachments linked, event emitted - all inside the caller's single transaction.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import CaptchaTicket, MembershipApplication, PrivacyConsentVersion
from .ports import CaptchaVerifier
from .sms import SmsCodeInvalid, SmsCodeService

DUPLICATE_MESSAGE = "已收到您的申请，招商顾问会尽快联系"

INTENTION_TYPES = {
    "space_rental": "场地合作",
    "resource_match": "资源对接",
    "investment": "投融资",
    "service_procurement": "服务采购",
}
PRIVACY_VERSIONS = ("v1.0", "v1.1")  # fallback when the site has no row in privacy_consent_versions


class ValidationError(Exception):
    def __init__(self, field: str, code: str, message: str):
        super().__init__(message)
        self.field = field
        self.code = code
        self.message = message


@dataclass
class ApplicationInput:
    company_name: str | None = None
    industry_direction: str | None = None
    contact_name: str | None = None
    position_title: str | None = None
    phone: str | None = None
    sms_code: str | None = None
    intention_types: list[str] | None = None
    privacy_version: str | None = None
    captcha_ticket: str | None = None
    captcha_answer: str | None = None
    dedupe_key: str | None = None
    attachment_tokens: list[str] = field(default_factory=list)
    message: str | None = None


@dataclass
class SubmitResult:
    status: str  # "submitted" | "duplicate"
    application_no: str | None = None
    application_id: uuid.UUID | None = None
    message: str | None = None
    attachment_ids: list[uuid.UUID] = field(default_factory=list)


def _require(value, field_name: str) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValidationError(field_name, "required", f"{field_name} is required")
    return value.strip() if isinstance(value, str) else value


def next_sequence(db: Session, site_id: uuid.UUID, org_id: uuid.UUID, day_start: datetime) -> int:
    """Read+lock the per-site daily counter row, so application numbers never collide."""
    from ..models import ApplicationCounter
    db.execute(
        text("INSERT INTO application_counters (id, org_id, site_id, day_start, last_seq, created_by) "
             "VALUES (gen_random_uuid(), :org, :site, :day, 0, 'system:membership') "
             "ON CONFLICT (site_id, day_start) DO NOTHING"),
        {"org": org_id, "site": site_id, "day": day_start},
    )
    row = db.execute(
        select(ApplicationCounter).where(ApplicationCounter.site_id == site_id,
                                        ApplicationCounter.day_start == day_start).with_for_update()
    ).scalar_one()
    row.last_seq = row.last_seq + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()
    return row.last_seq


def application_no_for(prefix: str, now: datetime, seq: int) -> str:
    return f"{prefix}-{now:%Y%m%d}-{seq:06d}"


def phone_lock_key(site_id: uuid.UUID, phone: str) -> int:
    h = hashlib.sha256(("app|" + str(site_id) + "|" + phone).encode()).digest()
    return int.from_bytes(h[:8], "big", signed=True)


def dedupe_lock_key(site_id: uuid.UUID, dedupe_key: str) -> int:
    """Second lock: two different phones may present the same client dedupe_key concurrently."""
    h = hashlib.sha256(("dedupe|" + str(site_id) + "|" + dedupe_key).encode()).digest()
    return int.from_bytes(h[:8], "big", signed=True)


class DuplicateRollback(Exception):
    """Internal: a concurrent submit won the race; the caller rolls back and answers duplicate."""


class ApplicationService:
    def __init__(self, settings: Settings, sms: SmsCodeService, captcha: CaptchaVerifier,
                 attachment_service=None):
        self.settings = settings
        self.sms = sms
        self.captcha = captcha
        self.attachments = attachment_service

    # -- validation ----------------------------------------------------------------------------
    def current_privacy_versions(self, db: Session, site_id: uuid.UUID) -> tuple[str, ...]:
        """Current consent version = privacy_consent_versions.is_current (a row, editable without a deploy)."""
        row = db.execute(
            select(PrivacyConsentVersion.version)
            .where(PrivacyConsentVersion.is_current == 1)
            .order_by(PrivacyConsentVersion.published_at.desc())
            .limit(1)
        ).scalar()
        if row:
            return (row,)
        # The fallback exists only for an unseeded database. Once the table has rows, "no row is current"
        # means the published version was retired on purpose - falling back to the literals would keep
        # accepting the very version that was just switched off.
        has_rows = db.execute(select(func.count()).select_from(PrivacyConsentVersion)).scalar_one()
        return () if has_rows else PRIVACY_VERSIONS

    def validate(self, data: ApplicationInput, *, db: Session, site_id: uuid.UUID) -> dict:
        out = {
            "company_name": _require(data.company_name, "company_name"),
            "industry_direction": _require(data.industry_direction, "industry_direction"),
            "contact_name": _require(data.contact_name, "contact_name"),
            "position_title": _require(data.position_title, "position_title"),
            "phone": _require(data.phone, "phone"),
            "sms_code": _require(data.sms_code, "sms_code"),
            "privacy_version": _require(data.privacy_version, "privacy_version"),
            "captcha_ticket": _require(data.captcha_ticket, "captcha_ticket"),
        }
        sms_code = str(data.sms_code)
        if not sms_code.isdigit() or len(sms_code) != 6:
            raise ValidationError("sms_code", "invalid_format", "sms_code must be 6 digits")
        intents = list(data.intention_types or [])
        if not intents:
            raise ValidationError("intention_types", "required", "at least one intention type is required")
        unknown = [i for i in intents if i not in INTENTION_TYPES]
        if unknown:
            raise ValidationError("intention_types", "invalid_value", "unknown intention type: " + ",".join(unknown))
        allowed = self.current_privacy_versions(db, site_id)
        if out["privacy_version"] not in allowed:
            raise ValidationError("privacy_version", "stale_privacy_version",
                                  "privacy consent version is not current, please re-consent")
        if data.captcha_answer is None or not str(data.captcha_answer).strip():
            raise ValidationError("captcha_answer", "required", "captcha_answer is required")
        key = data.dedupe_key
        if key is None or not str(key).strip():
            key = hashlib.sha256(f"{out['phone']}|{out['company_name'].lower()}".encode()).hexdigest()
        if len(str(key)) > 128:
            raise ValidationError("dedupe_key", "too_long", "dedupe_key must be <= 128 chars")
        key = str(key)
        out["dedupe_key"] = key
        out["sms_code"] = sms_code
        out["intention_types"] = list(dict.fromkeys(intents))
        return out

    # -- duplicate lookup ----------------------------------------------------------------------
    def find_duplicate(self, db: Session, *, site_id: uuid.UUID, dedupe_key: str, phone: str,
                       now: datetime) -> MembershipApplication | None:
        window_start = now - self.settings.dedupe_window
        return db.execute(
            select(MembershipApplication)
            .where(MembershipApplication.site_id == site_id,
                   MembershipApplication.deleted_at.is_(None),
                   MembershipApplication.created_at > window_start,
                   or_(MembershipApplication.dedupe_key == dedupe_key,
                       MembershipApplication.phone_e164 == phone))
            .order_by(MembershipApplication.created_at.desc()).limit(1)
        ).scalar_one_or_none()

    # -- main flow -----------------------------------------------------------------------------
    def submit(self, db: Session, *, site_id: uuid.UUID, org_id: uuid.UUID, data: ApplicationInput,
               now: datetime | None = None) -> SubmitResult:
        from .events import emit_application_submitted

        now = now or datetime.now(timezone.utc)
        clean = self.validate(data, db=db, site_id=site_id)

        existing = self.find_duplicate(db, site_id=site_id, dedupe_key=clean["dedupe_key"], phone=clean["phone"], now=now)
        if existing is not None:
            return SubmitResult(status="duplicate", message=DUPLICATE_MESSAGE)

        ticket = db.execute(
            select(CaptchaTicket).where(CaptchaTicket.site_id == site_id,
                                        CaptchaTicket.ticket == clean["captcha_ticket"],
                                        CaptchaTicket.deleted_at.is_(None)).with_for_update()
        ).scalar_one_or_none()
        if ticket is None or ticket.consumed_at is not None or ticket.expires_at <= now:
            raise ValidationError("captcha_ticket", "captcha_invalid_or_expired", "captcha ticket invalid or expired")
        if not self.captcha.verify(clean["captcha_ticket"], data.captcha_answer, site_id=site_id):
            raise ValidationError("captcha_answer", "captcha_mismatch", "captcha answer is incorrect")

        try:
            self.sms.consume(db, site_id=site_id, phone=clean["phone"], code=clean["sms_code"], now=now)
        except SmsCodeInvalid as exc:
            raise ValidationError("sms_code", exc.reason, "verification code invalid") from exc

        ticket.consumed_at = now
        ticket.updated_at = now

        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": phone_lock_key(site_id, clean["phone"])})
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": dedupe_lock_key(site_id, clean["dedupe_key"])})
        if self.find_duplicate(db, site_id=site_id, dedupe_key=clean["dedupe_key"], phone=clean["phone"], now=now):
            raise DuplicateRollback()

        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        seq = next_sequence(db, site_id, org_id, day_start)
        app = MembershipApplication(
            site_id=site_id, org_id=org_id,
            application_no=application_no_for(self.settings.application_no_prefix, now, seq),
            dedupe_key=clean["dedupe_key"], company_name=clean["company_name"],
            industry_direction=clean["industry_direction"], contact_name=clean["contact_name"],
            position_title=clean["position_title"], phone_e164=clean["phone"],
            intention_types=clean["intention_types"], privacy_version=clean["privacy_version"],
            message=data.message, status="submitted", created_by="site:membership",
            created_at=now, updated_at=now,
        )
        db.add(app)
        # No IntegrityError -> duplicate mapping here: the only unique keys on this table are the
        # tenant-scoped application_no and the primary key, so a conflict is an internal error (the
        # dedupe race is already closed by the two advisory locks above). Swallowing it as "duplicate"
        # used to hide a real numbering bug behind a misleading 200.
        db.flush()

        linked = []
        if self.attachments is not None and data.attachment_tokens:
            linked = self.attachments.resolve_and_link(db, site_id=site_id, tokens=list(data.attachment_tokens),
                                                       application=app, now=now)
        emit_application_submitted(db, app)
        return SubmitResult(status="submitted", application_no=app.application_no, application_id=app.id,
                            attachment_ids=[a.id for a in linked])

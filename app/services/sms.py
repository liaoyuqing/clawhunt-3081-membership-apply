"""SMS verification-code service: 6 digits, 5 minutes TTL, 60s resend guard, 5 per day.

Two layers, deliberately:
  * check_throttle() -> read-only pre-check so the API can answer 429 before any row is written;
  * issue_code()     -> authoritative attempt; it holds PostgreSQL transaction-level advisory locks
                        keyed by (site_id, phone) so concurrent requests cannot both pass the 60-second
                        guard, and a daily counter cannot be raced past the cap.

A failed send rolls the transaction back, so a gateway error does not burn the 60-second quota.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import SmsVerificationCode
from .ports import SmsSender, SmsSenderError


class SmsThrottled(Exception):
    def __init__(self, reason: str, retry_after: int, limit: str, status_code: int = 429):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = max(0, int(retry_after))
        self.limit = limit
        self.status_code = status_code


def _retry_after(remaining: timedelta, cap: timedelta) -> int:
    """Whole seconds a client must wait: never 0, never longer than the window itself.

    The old int(...) + 1 reported 61 seconds for the 60-second cooldown (and could overshoot the daily
    window too); ceil + clamp keeps the value inside the documented bound.
    """
    seconds = math.ceil(max(remaining.total_seconds(), 0.0))
    return max(1, min(seconds, int(cap.total_seconds())))


class SmsSendFailed(Exception):
    pass


class SmsCodeInvalid(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _pepper() -> bytes:
    return os.environ.get("SMS_CODE_PEPPER", "dev-only-pepper-change-me").encode()


def hash_code(code: str) -> str:
    """Salted HMAC-SHA256 with a process pepper from the environment; the plain code is never stored."""
    salt = secrets.token_hex(8)
    return salt + ":" + hmac.new(_pepper(), (salt + code).encode(), hashlib.sha256).hexdigest()


def verify_hash(stored: str, code: str) -> bool:
    try:
        salt, digest = stored.split(":", 1)
    except ValueError:
        return False
    expect = hmac.new(_pepper(), (salt + code).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, digest)


@dataclass
class IssuedCode:
    expires_at: datetime
    cooldown_seconds: int


def advisory_keys(site_id: uuid.UUID, phone: str) -> tuple[int, int]:
    h = hashlib.sha256((str(site_id) + "|" + phone).encode()).digest()
    return int.from_bytes(h[:4], "big", signed=True), int.from_bytes(h[4:8], "big", signed=True)


class SmsCodeService:
    def __init__(self, settings: Settings, sender: SmsSender):
        self.settings = settings
        self.sender = sender

    def check_throttle(self, db: Session, *, site_id: uuid.UUID, phone: str, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        period_start = now - self.settings.sms_period
        last = db.execute(
            select(SmsVerificationCode.created_at)
            .where(SmsVerificationCode.site_id == site_id, SmsVerificationCode.phone_e164 == phone,
                   SmsVerificationCode.created_at > period_start)
            .order_by(SmsVerificationCode.created_at.desc()).limit(1)
        ).scalar_one_or_none()
        if last is not None and (now - last) < self.settings.sms_resend_interval:
            retry_after = _retry_after(self.settings.sms_resend_interval - (now - last),
                                       self.settings.sms_resend_interval)
            raise SmsThrottled("resend_interval", retry_after, "1 per 60 seconds")
        count = db.execute(
            select(func.count()).select_from(SmsVerificationCode)
            .where(SmsVerificationCode.site_id == site_id, SmsVerificationCode.phone_e164 == phone,
                   SmsVerificationCode.created_at > period_start)
        ).scalar_one()
        if count >= self.settings.sms_daily_limit:
            oldest = db.execute(
                select(SmsVerificationCode.created_at)
                .where(SmsVerificationCode.site_id == site_id, SmsVerificationCode.phone_e164 == phone,
                       SmsVerificationCode.created_at > period_start)
                .order_by(SmsVerificationCode.created_at.asc()).limit(1)
            ).scalar_one()
            retry_after = _retry_after(oldest + self.settings.sms_period - now, self.settings.sms_period)
            raise SmsThrottled("daily_limit", retry_after, "5 per day")

    def issue_code(self, db: Session, *, site_id: uuid.UUID, org_id: uuid.UUID, phone: str,
                   request_ip: str | None, now: datetime | None = None) -> IssuedCode:
        now = now or datetime.now(timezone.utc)
        k1, k2 = advisory_keys(site_id, phone)
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": k1})
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": k2})
        self.check_throttle(db, site_id=site_id, phone=phone, now=now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = now + self.settings.sms_code_ttl
        db.add(SmsVerificationCode(
            site_id=site_id, org_id=org_id, phone_e164=phone, code_hash=hash_code(code),
            expires_at=expires_at, request_ip=request_ip, created_by="site:membership",
            created_at=now, updated_at=now,
        ))
        db.flush()
        try:
            self.sender.send_code(phone, code, int(self.settings.sms_code_ttl.total_seconds()))
        except SmsSenderError as exc:
            raise SmsSendFailed(str(exc)) from exc
        return IssuedCode(expires_at=expires_at,
                          cooldown_seconds=int(self.settings.sms_resend_interval.total_seconds()))

    def consume(self, db: Session, *, site_id: uuid.UUID, phone: str, code: str,
                now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        row = db.execute(
            select(SmsVerificationCode)
            .where(SmsVerificationCode.site_id == site_id, SmsVerificationCode.phone_e164 == phone,
                   SmsVerificationCode.consumed_at.is_(None))
            .order_by(SmsVerificationCode.created_at.desc()).limit(1).with_for_update()
        ).scalar_one_or_none()
        if row is None:
            raise SmsCodeInvalid("sms_code_missing")
        if row.expires_at <= now:
            raise SmsCodeInvalid("sms_code_expired")
        if row.attempts >= self.settings.sms_max_attempts:
            raise SmsCodeInvalid("sms_code_attempts_exceeded")
        if not verify_hash(row.code_hash, code):
            row.attempts = row.attempts + 1
            db.flush()
            raise SmsCodeInvalid("sms_code_mismatch")
        row.consumed_at = now
        row.updated_at = now
        db.flush()

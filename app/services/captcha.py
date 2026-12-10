"""Graphic captcha ticket issuance (对接点 3 —— the real captcha service lives outside this order).

For the standalone service we mint one-time tickets so the submit path can prove a graphic captcha was
solved; the answer is verified by app/services/ports.py:StubCaptchaVerifier. In the integrated platform
the ticket is issued and verified by the platform captcha gateway; this module then only stores/purges
tickets.
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from ..config import Settings
from ..models import CaptchaTicket


def issue_ticket(db: Session, *, settings: Settings, site_id: uuid.UUID, org_id: uuid.UUID,
                 ttl: timedelta | None = None, now: datetime | None = None) -> tuple[str, datetime]:
    now = now or datetime.now(timezone.utc)
    ttl = ttl or settings.captcha_ttl
    ticket = secrets.token_urlsafe(24)
    db.add(CaptchaTicket(site_id=site_id, org_id=org_id, ticket=ticket, expires_at=now + ttl,
                         created_by="site:membership", created_at=now, updated_at=now))
    db.flush()
    return ticket, now + ttl

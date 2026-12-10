"""FastAPI dependencies: the service container and the site (tenant) context.

Tenant isolation: X-Site-Id names the public site; the row's org_id is the operator tenant. Every
write in this service copies (site_id, org_id) from that membership_sites row and every read filters by
site_id, so two sites on the same deployment can never see each other's SMS codes, attachments or
applications.
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request
from sqlalchemy import select

from ..db import session_scope
from ..models import MembershipSite
from ..services.applications import ApplicationService
from ..services.attachments import AttachmentService
from ..services.ports import CaptchaVerifier, ObjectStorage, SmsSender
from ..services.sms import SmsCodeService


@dataclass
class Services:
    settings: object
    sms: SmsCodeService
    attachments: AttachmentService
    applications: ApplicationService
    storage: ObjectStorage
    captcha: CaptchaVerifier
    sms_sender: SmsSender


@dataclass(frozen=True)
class SiteContext:
    site_id: uuid.UUID
    org_id: uuid.UUID


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_site(x_site_id: str | None = Header(default=None, alias="X-Site-Id")) -> SiteContext:
    if not x_site_id:
        raise HTTPException(status_code=400, detail={"code": "site_required", "message": "X-Site-Id header is required"})
    try:
        sid = uuid.UUID(x_site_id)
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "site_required", "message": "X-Site-Id must be a UUID"})
    with session_scope() as db:
        row = db.execute(select(MembershipSite).where(MembershipSite.id == sid,
                                                     MembershipSite.deleted_at.is_(None))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "site_not_found", "message": "unknown site"})
    return SiteContext(site_id=row.id, org_id=row.org_id)


def require_admin(x_admin_token: str | None = Header(default=None, alias="X-Admin-Token")) -> None:
    expected = os.environ.get("ADMIN_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail={"code": "admin_disabled", "message": "ADMIN_TOKEN is not configured"})
    if x_admin_token != expected:
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "invalid admin token"})

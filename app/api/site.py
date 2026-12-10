"""Public site (官网) membership endpoints. No login: visitor proofs are SMS code + captcha ticket."""
from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from ..db import session_scope
from ..schemas import (
    ApplicationDuplicate, ApplicationRequest, ApplicationSubmitted, AttachmentResponse, ErrorResponse,
    RateLimited, SmsCodeRequest, SmsCodeResponse,
)
from ..services.applications import DUPLICATE_MESSAGE, ApplicationInput, DuplicateRollback, ValidationError
from ..services.attachments import AttachmentRejected, AttachmentTokenInvalid, ReceivedFile
from ..services.sms import SmsSendFailed, SmsThrottled
from .deps import Services, SiteContext, get_services, get_site

router = APIRouter(prefix="/api/site/membership", tags=["site-membership"])


@router.post("/sms-code", response_model=SmsCodeResponse,
             responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
                        429: {"model": RateLimited, "description": "60s resend guard / 5 per day cap"},
                        502: {"model": ErrorResponse}})
def send_sms_code(payload: SmsCodeRequest, request: Request, site: SiteContext = Depends(get_site),
                  svc: Services = Depends(get_services)):
    """发送 6 位验证码：5 分钟有效；同一手机号 60 秒 1 次、每天 5 次，超出返回 429。"""
    try:
        with session_scope() as db:
            issued = svc.sms.issue_code(db, site_id=site.site_id, org_id=site.org_id, phone=payload.phone,
                                        request_ip=request.client.host if request.client else None)
    except SmsThrottled as exc:
        body = RateLimited(error={"code": exc.reason, "message": "too many requests: " + exc.limit},
                           retry_after=exc.retry_after).model_dump()
        return JSONResponse(status_code=429, content=body,
                            headers={"Retry-After": str(exc.retry_after), "X-RateLimit-Limit": exc.limit})
    except SmsSendFailed:
        return JSONResponse(status_code=502, content={"error": {"code": "sms_send_failed",
                                                               "message": "sms gateway error"}})
    return SmsCodeResponse(expires_in=int(svc.settings.sms_code_ttl.total_seconds()),
                           cooldown_seconds=issued.cooldown_seconds)


@router.post("/attachments", response_model=AttachmentResponse,
             responses={404: {"model": ErrorResponse}, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}})
def upload_attachment(file: UploadFile = File(...), site: SiteContext = Depends(get_site),
                      svc: Services = Depends(get_services)):
    """附件预上传：PDF（扩展名 + 魔术字节 %PDF- + EOF 标记），≤10MB，存私有桶，返回 24h 有效的 attachment_token。"""
    limit = svc.settings.attachment_max_bytes
    buf = bytearray()
    while True:
        chunk = file.file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail={"code": "file_too_large", "message": "file exceeds 10MB",
                                                         "field": "file"})
    data = bytes(buf)
    rec = ReceivedFile(filename=file.filename or "", content_type=file.content_type or "", size=len(data),
                       sha256=hashlib.sha256(data).hexdigest(), data=data,
                       head=data[:64], tail=data[-2048:])
    try:
        with session_scope() as db:
            stored = svc.attachments.store(db, site_id=site.site_id, org_id=site.org_id, file=rec)
    except AttachmentRejected as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"code": exc.code, "message": exc.message, "field": "file"})
    return AttachmentResponse(attachment_token=stored.attachment_token, attachment_id=str(stored.attachment_id),
                              size_bytes=stored.size_bytes, expires_at=stored.expires_at)


@router.post("/applications", response_model=ApplicationSubmitted, status_code=201,
             responses={200: {"model": ApplicationDuplicate, "description": "30 天内重复申请：只返回统一提示"},
                        404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
def submit_application(payload: ApplicationRequest, site: SiteContext = Depends(get_site),
                       svc: Services = Depends(get_services)):
    """提交入会申请。同一 dedupe_key（或同一手机号）30 天内已有申请时返回 200 + status=duplicate。"""
    data = ApplicationInput(**payload.model_dump())
    try:
        with session_scope() as db:
            result = svc.applications.submit(db, site_id=site.site_id, org_id=site.org_id, data=data)
    except DuplicateRollback:
        return JSONResponse(status_code=200, content={"status": "duplicate", "message": DUPLICATE_MESSAGE})
    except ValidationError as exc:
        return JSONResponse(status_code=422, content={"error": {"field": exc.field, "code": exc.code,
                                                               "message": exc.message}})
    except AttachmentTokenInvalid as exc:
        return JSONResponse(status_code=422, content={"error": {"field": "attachment_tokens", "code": str(exc),
                                                               "message": "attachment token is not usable"}})
    if result.status == "duplicate":
        return JSONResponse(status_code=200, content={"status": "duplicate", "message": result.message})
    return JSONResponse(status_code=201, content={"status": "submitted", "application_no": result.application_no})

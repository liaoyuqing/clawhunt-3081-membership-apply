"""Pydantic models - these *are* the OpenAPI contract (served at /openapi.json)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DUPLICATE_MESSAGE = "已收到您的申请，招商顾问会尽快联系"
INTENTION = Literal["space_rental", "resource_match", "investment", "service_procurement"]


class SmsCodeRequest(BaseModel):
    phone: str = Field(..., min_length=8, max_length=20, description="E.164 phone, e.g. +86138xxxxxxxx",
                       examples=["+8613800000001"])
    scene: Literal["membership_apply"] = "membership_apply"


class SmsCodeResponse(BaseModel):
    status: Literal["sent"] = "sent"
    expires_in: int = Field(..., description="verification code ttl in seconds", examples=[300])
    cooldown_seconds: int = Field(..., description="seconds until the next send is allowed", examples=[60])


class AttachmentResponse(BaseModel):
    attachment_token: str
    attachment_id: str
    size_bytes: int
    content_type: Literal["application/pdf"] = "application/pdf"
    expires_at: datetime


class ApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_name: str = Field(..., min_length=1, max_length=200)
    industry_direction: str = Field(..., min_length=1, max_length=200)
    contact_name: str = Field(..., min_length=1, max_length=64)
    position_title: str = Field(..., min_length=1, max_length=64)
    phone: str = Field(..., min_length=8, max_length=20, examples=["+8613800000001"])
    sms_code: str = Field(..., pattern=r"^[0-9]{6}$")
    intention_types: list[INTENTION] = Field(..., min_length=1, description="at least one")
    privacy_version: str = Field(..., description="privacy consent version the visitor agreed to",
                                 examples=["v1.1"])
    captcha_ticket: str = Field(..., min_length=8)
    captcha_answer: str = Field(..., min_length=1)
    dedupe_key: str | None = Field(None, max_length=128,
                                   description="client idempotency key; default = sha256(phone|company_name)")
    attachment_tokens: list[str] = Field(default_factory=list, max_length=10)
    message: str | None = Field(None, max_length=2000)


class ApplicationSubmitted(BaseModel):
    status: Literal["submitted"] = "submitted"
    application_no: str = Field(..., examples=["MBM-20261210-000001"])


class ApplicationDuplicate(BaseModel):
    status: Literal["duplicate"] = "duplicate"
    message: str = DUPLICATE_MESSAGE


class FieldError(BaseModel):
    code: str
    message: str
    field: str | None = None


class ErrorResponse(BaseModel):
    error: FieldError


class RateLimited(ErrorResponse):
    retry_after: int


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    db_schema: str
    app_version: str

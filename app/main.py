"""Application factory. All wiring comes from environment variables (see README)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import ops, site
from .api.deps import Services
from .config import get_settings
from .db import dispose, get_schema, init_engine
from .schemas import HealthResponse
from .services.applications import ApplicationService
from .services.attachments import AttachmentService
from .services.ports import CaptchaVerifier, InMemoryPrivateObjectStorage, MockSmsSender, ObjectStorage, SmsSender, StubCaptchaVerifier
from .services.sms import SmsCodeService

APP_VERSION = "1.0.0"


def build_services(settings, sms_sender: SmsSender | None = None, storage: ObjectStorage | None = None,
                   captcha: CaptchaVerifier | None = None) -> Services:
    sender = sms_sender or MockSmsSender()
    store = storage or InMemoryPrivateObjectStorage()
    verifier = captcha or StubCaptchaVerifier()
    sms = SmsCodeService(settings, sender)
    attachments = AttachmentService(settings, store)
    applications = ApplicationService(settings, sms, verifier, attachment_service=attachments)
    return Services(settings=settings, sms=sms, attachments=attachments, applications=applications,
                    storage=store, captcha=verifier, sms_sender=sender)


def create_app(settings=None, *, sms_sender=None, storage=None, captcha=None) -> FastAPI:
    settings = settings or get_settings()
    init_engine(settings.database_url, settings.db_schema, echo=settings.echo_sql,
                pool_size=settings.pool_size, pool_max_overflow=settings.pool_max_overflow)
    services = build_services(settings, sms_sender, storage, captcha)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        dispose()

    app = FastAPI(title="Site membership application API", version=APP_VERSION, lifespan=lifespan,
                  description="S4-SITE-029 入会申请提交接口：短信验证、附件预上传与重复拦截")
    app.state.services = services
    app.include_router(site.router)
    app.include_router(ops.router)

    @app.get("/healthz", tags=["ops"], response_model=HealthResponse)
    def healthz():
        return HealthResponse(db_schema=get_schema(), app_version=APP_VERSION)

    return app


def factory_from_env() -> FastAPI:  # uvicorn app.main:factory_from_env --factory
    return create_app()

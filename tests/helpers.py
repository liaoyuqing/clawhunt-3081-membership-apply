"""Test helpers: fixtures-free utilities shared by the suite.

SQL rule (see conftest._commit): every helper that writes through the fixture-level session ENDS with
db.commit(). A session that keeps an open transaction would block the API's own transaction and the two
processes would wait for each other, so the rule is enforced here once instead of at every call site.
"""
from __future__ import annotations

import uuid


def new_phone() -> str:
    return "+86139" + uuid.uuid4().hex[:8]


def pdf_bytes(body: str = "hello membership", trailer: bool = True, pad: int = 0) -> bytes:
    front = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\nstartxref\n0\n"
    middle = body.encode() + (b" " * pad)
    return front + middle + (b"\n%%EOF\n" if trailer else b"")


def fake_pdf_with_wrong_magic() -> bytes:
    """A '.pdf' whose bytes are a PNG: the extension lies, the magic bytes do not."""
    return bytes.fromhex("89504e470d0a1a0a") + b"\x00\x00\x00\rIHDR" + b"not a pdf at all"


def upload(client, headers, content: bytes, filename="company-profile.pdf", content_type="application/pdf"):
    return client.post("/api/site/membership/attachments", headers=headers,
                       files={"file": (filename, content, content_type)})


def cleanup_stale_test_schemas() -> list[str]:
    """Best-effort: drop <schema>_* leftovers from killed runs (only schemas matching our exact prefix)."""
    import psycopg

    from app.config import get_settings
    from tests.conftest import DB_SCHEMA_PREFIX, libpq_url

    url = get_settings().database_url
    dropped = []
    try:
        with psycopg.connect(libpq_url(url), autocommit=True, connect_timeout=10) as conn:
            rows = conn.execute(
                "SELECT nspname FROM pg_namespace WHERE nspname LIKE %s", (DB_SCHEMA_PREFIX + "\\_%",)
            ).fetchall()
            for (name,) in rows:
                conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
                dropped.append(name)
    except Exception:  # pragma: no cover - best effort only
        return dropped
    return dropped


def issue_captcha(site) -> dict:
    """Mint a one-time captcha ticket through the service (the real captcha gateway is 对接点 3)."""
    from app.api.deps import get_services
    from app.db import session_scope
    from app.services.captcha import issue_ticket

    with session_scope() as s:
        ticket, _expires = issue_ticket(s, settings=_settings(), site_id=site["site_id"], org_id=site["org_id"])
    return {"captcha_ticket": ticket, "captcha_answer": ticket[-4:].upper()}


def _settings():
    from app.config import get_settings

    return get_settings()


def send_sms(client, headers, phone):
    r = client.post("/api/site/membership/sms-code", headers=headers, json={"phone": phone})
    assert r.status_code == 200, r.text
    return r


def application_payload(client, headers, sms_sender, phone=None, **overrides) -> dict:
    phone = phone or new_phone()
    send_sms(client, headers, phone)
    code = sms_sender.last_code(phone)
    assert code is not None, "mock SMS sender saw no message"
    payload = {
        "company_name": "样例智造科技有限公司",
        "industry_direction": "智能制造",
        "contact_name": "赵样例",
        "position_title": "商务总监",
        "phone": phone,
        "sms_code": code,
        "intention_types": ["space_rental"],
        "privacy_version": "v1.1",
        "message": "希望了解场地与资源对接",
    }
    payload.update(overrides)
    return payload


def count_events(db, application_id=None, event_name="membership_application.submitted", site_id=None) -> int:
    from sqlalchemy import text

    db.commit()  # fresh snapshot: the events were written by the API's own transactions
    if application_id is not None:
        return db.execute(text("SELECT count(*) FROM domain_events WHERE event_name = :n AND aggregate_id = :a"),
                          {"n": event_name, "a": application_id}).scalar_one()
    return db.execute(text("SELECT count(*) FROM domain_events WHERE event_name = :n AND site_id = :s"),
                      {"n": event_name, "s": site_id}).scalar_one()


def backdate_attachment(db, token=None, seconds: int = 0):
    from datetime import timedelta

    from sqlalchemy import text

    from app.services.attachments import hash_token

    db.execute(text("UPDATE membership_attachments SET created_at = created_at - :d WHERE token_hash = :h"),
               {"d": timedelta(seconds=seconds), "h": hash_token(token)})
    db.commit()


def backdate_application(db, application_id, seconds: int):
    from datetime import timedelta

    from sqlalchemy import text

    db.execute(text("UPDATE membership_applications SET created_at = created_at - :d WHERE id = :id"),
               {"d": timedelta(seconds=seconds), "id": application_id})
    db.commit()


def backdate_sms(db, phone, seconds):
    """Move every code row of this phone back in time (seconds>0) - the throttles count created_at."""
    from datetime import timedelta

    from sqlalchemy import text

    db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - :d WHERE phone_e164 = :p"),
               {"d": timedelta(seconds=seconds), "p": phone})
    db.commit()


def get_application(db, site_id, phone):
    from sqlalchemy import text

    db.commit()  # fresh snapshot: the application was written by the API's own transaction

    return db.execute(text("SELECT id, application_no, created_at FROM membership_applications "
                           "WHERE site_id = :s AND phone_e164 = :p ORDER BY created_at DESC LIMIT 1"),
                      {"s": site_id, "p": phone}).one_or_none()


def submit(client, site, payload):
    return client.post("/api/site/membership/applications", headers=site["headers"], json=payload)

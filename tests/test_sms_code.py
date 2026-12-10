"""POST /api/site/membership/sms-code"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from helpers import backdate_sms, new_phone as phone, send_sms


def test_sends_six_digit_code_and_stores_only_a_hash(client, site, sms_sender, db):
    p = phone()
    r = send_sms(client, site["headers"], p)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "sent"
    assert body["expires_in"] == 300, "code must be valid for 5 minutes"
    assert body["cooldown_seconds"] == 60
    code = sms_sender.last_code(p)
    stored = db.execute(text("SELECT code_hash FROM sms_verification_codes WHERE phone_e164 = :p"),
                        {"p": p}).scalar_one()
    assert code not in stored, "plain code must never be stored"
    assert ":" in stored


def test_ac2_second_request_within_60_seconds_returns_429(client, site, sms_sender):
    p = phone()
    assert send_sms(client, site["headers"], p).status_code == 200
    second = client.post("/api/site/membership/sms-code", headers=site["headers"], json={"phone": p})
    assert second.status_code == 429, second.text
    body = second.json()
    assert body["error"]["code"] == "resend_interval"
    assert 1 <= body["retry_after"] <= 60
    assert int(second.headers["Retry-After"]) == body["retry_after"]
    assert len([m for m in sms_sender.outbox if m["phone"] == p]) == 1, "the 429 must not send a second SMS"


def test_other_phone_is_not_throttled_and_other_site_is_isolated(client, site, db, make_site):
    p = phone()
    assert send_sms(client, site["headers"], p).status_code == 200
    assert send_sms(client, site["headers"], phone()).status_code == 200
    other = make_site()
    r = client.post("/api/site/membership/sms-code", headers=other["headers"], json={"phone": p})
    assert r.status_code == 200, "same phone on another site is a separate bucket"


def test_ac2_boundary_59s_throttled_61s_allowed(client, site, db):
    p = phone()
    assert send_sms(client, site["headers"], p).status_code == 200
    backdate_sms(db, p, seconds=59)
    r = client.post("/api/site/membership/sms-code", headers=site["headers"],
                       json={"phone": p})
    assert r.status_code == 429, r.text
    assert r.json()["error"]["code"] == "resend_interval"
    backdate_sms(db, p, seconds=61 - 59)
    r = client.post("/api/site/membership/sms-code", headers=site["headers"],
                       json={"phone": p})
    assert r.status_code == 200, r.text


def test_sixth_send_of_the_same_day_returns_429(client, site):
    from app.db import session_scope

    p = phone()
    for i in range(5):
        if i:
            with session_scope() as db:
                db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - interval '61 seconds' "
                        "WHERE phone_e164 = :p"), {"p": p})
        r = client.post("/api/site/membership/sms-code", headers=site["headers"], json={"phone": p})
        assert r.status_code == 200, f"send #{i + 1} failed: {r.text}"
    with session_scope() as db:
        db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - interval '61 seconds' "
                        "WHERE phone_e164 = :p"), {"p": p})
    sixth = client.post("/api/site/membership/sms-code", headers=site["headers"], json={"phone": p})
    assert sixth.status_code == 429, sixth.text
    assert sixth.json()["error"]["code"] == "daily_limit"


def test_daily_cap_rolls_over_after_24h(client, site):
    from app.db import session_scope

    p = phone()
    for i in range(5):
        send_sms(client, site["headers"], p)
        if i < 4:
            with session_scope() as db:
                db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - interval '61 seconds' "
                        "WHERE phone_e164 = :p"), {"p": p})
    with session_scope() as db:
        db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - interval '24 hours 5 seconds' "
                        "WHERE phone_e164 = :p"), {"p": p})
    assert client.post("/api/site/membership/sms-code", headers=site["headers"],
                       json={"phone": p}).status_code == 200


def test_missing_site_header_is_400(client):
    r = client.post("/api/site/membership/sms-code", json={"phone": phone()})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "site_required"


def test_unknown_site_is_404(client):
    r = client.post("/api/site/membership/sms-code", headers={"X-Site-Id": str(uuid.uuid4())}, json={"phone": phone()})
    assert r.status_code == 404


def test_gateway_failure_does_not_burn_the_quota(client, site):
    from app.services.ports import SmsSender, SmsSenderError

    class Broken(SmsSender):
        def send_code(self, phone_e164, code, ttl_seconds):
            raise SmsSenderError("gateway down")

    svc = client.app.state.services
    original = svc.sms.sender
    p = phone()
    svc.sms.sender = Broken()
    try:
        r = client.post("/api/site/membership/sms-code", headers=site["headers"], json={"phone": p})
        assert r.status_code == 502
    finally:
        svc.sms.sender = original
    r2 = client.post("/api/site/membership/sms-code", headers=site["headers"], json={"phone": p})
    assert r2.status_code == 200, "failed send rolled back, so no 60s cooldown applies"

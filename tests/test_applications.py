"""POST /api/site/membership/applications: required gate, duplicate guard (AC3), event (AC4)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from helpers import (application_payload, backdate_application, count_events, get_application, issue_captcha,
                     new_phone, submit)

DUPLICATE_MESSAGE = "已收到您的申请，招商顾问会尽快联系"


def test_submit_returns_application_no_and_emits_event(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    r = submit(client, site, payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "submitted"
    assert body["application_no"].startswith("MBM-")
    assert set(body) == {"status", "application_no"}
    app = get_application(db, site["site_id"], payload["phone"])
    assert count_events(db, app.id) == 1


def test_ac3_duplicate_returns_status_duplicate_without_original_fields(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), dedupe_key="key-A")
    first = submit(client, site, payload)
    assert first.status_code == 201, first.text
    original_no = first.json()["application_no"]
    app = get_application(db, site["site_id"], payload["phone"])

    again = dict(payload, **issue_captcha(site))  # fresh captcha ticket, same dedupe_key
    second = submit(client, site, again)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body == {"status": "duplicate", "message": DUPLICATE_MESSAGE}

    raw = second.text
    for leaked in (original_no, str(app.id), payload["phone"], payload["company_name"],
                   payload["contact_name"], "application_no", "created_at", "dedupe_key"):
        assert leaked not in raw, f"duplicate response leaked {leaked!r}: {raw}"
    assert count_events(db, app.id) == 1, "a duplicate must not emit a second event"


def test_ac3_same_phone_grows_into_duplicate_even_with_new_dedupe_key(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), dedupe_key="key-B")
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    again = dict(payload, dedupe_key="key-B2", **issue_captcha(site))
    r = submit(client, site, again)
    assert r.status_code == 200
    assert r.json() == {"status": "duplicate", "message": DUPLICATE_MESSAGE}


def test_dedupe_key_window_boundary_29_days_duplicate_31_days_new(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), dedupe_key="key-C")
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    app = get_application(db, site["site_id"], payload["phone"])
    backdate_application(db, app.id, 29 * 86400)
    another = dict(payload, **issue_captcha(site), phone=new_phone())
    # the phone differs, so only the dedupe_key can make this a duplicate (inside the 30-day window)
    r_dup = submit(client, site, another)
    assert r_dup.status_code == 200 and r_dup.json()["status"] == "duplicate", r_dup.text
    backdate_application(db, app.id, 2 * 86400)  # now 31 days old: the window has rolled over
    # A fresh SMS code is required: the first submit consumed the one still sitting in payload, and
    # reusing it would make this case fail on sms_code_missing instead of exercising the window boundary.
    third = application_payload(client, site["headers"], sms_sender, **issue_captcha(site),
                                phone=new_phone(), dedupe_key="key-C")
    r_new = submit(client, site, third)
    assert r_new.status_code == 201, r_new.text


@pytest.mark.parametrize("missing", ["company_name", "industry_direction", "contact_name", "position_title",
                                     "phone", "sms_code", "privacy_version", "captcha_ticket"])
def test_each_required_field_is_enforced(client, site, sms_sender, missing):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    payload.pop(missing)
    r = submit(client, site, payload)
    assert r.status_code == 422, f"{missing} missing should be 422, got {r.status_code}: {r.text}"


def test_blank_field_is_rejected(client, site, sms_sender):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), contact_name="   ")
    r = submit(client, site, payload)
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "contact_name"


def test_at_least_one_intention_type(client, site, sms_sender):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), intention_types=[])
    r = submit(client, site, payload)
    assert r.status_code == 422, r.text


def test_stale_privacy_version_is_rejected(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), privacy_version="v0.9")
    r = submit(client, site, payload)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "stale_privacy_version"
    assert count_events(db, site_id=site["site_id"]) == 0


def test_wrong_sms_code_is_rejected_and_captcha_ticket_not_consumed(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    payload["sms_code"] = "000000" if payload["sms_code"] != "000000" else "111111"
    r = submit(client, site, payload)
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "sms_code"
    consumed = db.execute(text("SELECT consumed_at FROM captcha_tickets WHERE id = ("
                               " SELECT id FROM captcha_tickets WHERE site_id = :s ORDER BY created_at DESC LIMIT 1)"),
                          {"s": site["site_id"]}).scalar_one()
    assert consumed is None
    assert count_events(db, site_id=site["site_id"]) == 0


def test_expired_sms_code_is_rejected(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    db.commit()  # fresh snapshot
    db.execute(text("UPDATE sms_verification_codes SET created_at = created_at - interval '5 minutes 1 second', "
                    "expires_at = expires_at - interval '5 minutes 1 second' WHERE phone_e164 = :p"),
               {"p": payload["phone"]})
    db.commit()  # publish the backdate: the API runs in its own transaction and would block on it
    r = submit(client, site, payload)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "sms_code_expired"


def test_sms_code_is_single_use(client, site, sms_sender):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    other = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    other["sms_code"] = payload["sms_code"]  # another visitor replaying a consumed code
    r = submit(client, site, other)
    assert r.status_code == 422


def test_captcha_ticket_is_one_time(client, site, sms_sender):
    captcha = issue_captcha(site)
    payload = application_payload(client, site["headers"], sms_sender, **captcha)
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    payload2 = application_payload(client, site["headers"], sms_sender, **captcha)
    assert submit(client, site, payload2).status_code == 422


def test_wrong_captcha_answer_is_rejected(client, site, sms_sender):
    captcha = issue_captcha(site)
    captcha["captcha_answer"] = "ZZZZ"
    payload = application_payload(client, site["headers"], sms_sender, **captcha)
    r = submit(client, site, payload)
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "captcha_answer"


def test_ac4_exactly_one_submitted_event_and_no_duplicate_on_retry(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), dedupe_key="key-E")
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    app = get_application(db, site["site_id"], payload["phone"])
    for _ in range(3):  # three retries of the same submit
        retry = dict(payload, **issue_captcha(site))
        assert submit(client, site, retry).json()["status"] == "duplicate"
    rows = db.execute(text("SELECT count(*) FROM domain_events WHERE event_name = 'membership_application.submitted'"
                           " AND aggregate_id = :a"), {"a": app.id}).scalar_one()
    assert rows == 1
    ev = db.execute(text("SELECT payload FROM domain_events WHERE aggregate_id = :a"), {"a": app.id}).scalar_one()
    assert "phone" not in (ev or {}) and payload["phone"] not in str(ev)


def test_event_is_rollback_safe_when_attachment_token_is_bad(client, site, sms_sender, db):
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    payload["attachment_tokens"] = ["not-a-real-token"]
    r = submit(client, site, payload)
    assert r.status_code == 422, r.text
    assert count_events(db, site_id=site["site_id"]) == 0
    assert get_application(db, site["site_id"], payload["phone"]) is None


def test_tenant_isolation_between_sites(client, site, sms_sender, db, make_site):
    other = make_site()
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), dedupe_key="key-F")
    assert submit(client, site, payload).status_code == 201, "first submit must be accepted"
    # the very same dedupe_key on another site is a different tenant: it must NOT be answered duplicate
    fresh = application_payload(client, other["headers"], sms_sender, **issue_captcha(other), dedupe_key="key-F")
    r = submit(client, other, fresh)
    assert r.status_code == 201, r.text
    n = db.execute(text("SELECT count(*) FROM membership_applications WHERE site_id = :s"), {"s": other["site_id"]}).scalar_one()
    assert n == 1

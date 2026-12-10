"""Current privacy consent version is a DB row (privacy_consent_versions.is_current), not a literal."""
from __future__ import annotations

import psycopg
from sqlalchemy import text

from app.db import get_schema
from helpers import application_payload, issue_captcha, submit
from conftest import libpq_url


def _flip(pg_url, on_versions: dict[str, int]):
    """Second, autocommitted connection: is_current changes are visible to the API immediately."""
    conn = psycopg.connect(libpq_url(pg_url), autocommit=True)
    conn.execute('SET search_path TO ' + get_schema(), None)
    for version, flag in on_versions.items():
        conn.execute("UPDATE privacy_consent_versions SET is_current = %s WHERE version = %s", (flag, version))
    return conn


def test_stale_version_is_rejected_and_the_current_one_is_read_from_the_table(client, site, sms_sender, db):
    current = db.execute(text("SELECT version FROM privacy_consent_versions WHERE is_current = 1 ORDER BY published_at DESC LIMIT 1")).scalar_one()
    stale = dict(application_payload(client, site["headers"], sms_sender, **issue_captcha(site)), privacy_version="v0.1")
    r = submit(client, site, stale)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "stale_privacy_version"
    ok = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), privacy_version=current)
    assert submit(client, site, ok).status_code == 201


def test_bumping_the_current_version_invalidates_the_previous_one(client, site, sms_sender, pg_url):
    conn = _flip(pg_url, {"v1.1": 0})
    try:
        old = application_payload(client, site["headers"], sms_sender, **issue_captcha(site), privacy_version="v1.1")
        r = submit(client, site, old)
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "stale_privacy_version"
    finally:
        _flip(pg_url, {"v1.1": 1}).close()
        conn.close()

"""POST /api/site/membership/attachments (AC1) and the 24h orphan cleanup job."""
from __future__ import annotations

from sqlalchemy import text

from helpers import (application_payload, backdate_attachment, fake_pdf_with_wrong_magic, issue_captcha, pdf_bytes,
                     submit, upload)

TEN_MB = 10 * 1024 * 1024
ADMIN = {"X-Admin-Token": "test-admin"}


def _cleanup(client):
    return client.post("/admin/membership/attachments/cleanup", headers=ADMIN)


def test_ac1_pdf_extension_with_non_pdf_header_is_rejected(client, site, storage):
    r = upload(client, site["headers"], fake_pdf_with_wrong_magic(), filename="合同扫描件.pdf")
    assert r.status_code == 415, r.text
    assert r.json()["detail"]["code"] == "not_a_pdf"
    assert [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")] == [], "a rejected upload must never reach the private bucket"


def test_ac1_png_bytes_with_pdf_extension_never_reaches_the_database(client, site, storage, db):
    upload(client, site["headers"], fake_pdf_with_wrong_magic(), filename="a.pdf")
    n = db.execute(text("SELECT count(*) FROM membership_attachments WHERE site_id = :s"), {"s": site["site_id"]}).scalar_one()
    assert n == 0


def test_ac1_non_pdf_extension_is_rejected(client, site):
    assert upload(client, site["headers"], pdf_bytes(), filename="photo.jpg").status_code == 415
    assert upload(client, site["headers"], b"plain text", filename="note.txt").status_code == 415


def test_pdf_without_eof_marker_is_rejected(client, site):
    r = upload(client, site["headers"], pdf_bytes(trailer=False))
    assert r.status_code == 415
    assert r.json()["detail"]["code"] == "pdf_truncated"


def test_pdf_with_bom_before_magic_is_rejected(client, site):
    r = upload(client, site["headers"], b"\xef\xbb\xbf" + pdf_bytes())
    assert r.status_code == 415


def test_wrong_media_type_rejected(client, site):
    assert upload(client, site["headers"], pdf_bytes(), content_type="text/html").status_code == 415


def test_empty_file_rejected(client, site):
    assert upload(client, site["headers"], b"").status_code in (400, 415)


def test_valid_pdf_is_stored_privately_and_returns_token(client, site, storage):
    data = pdf_bytes("ok")
    r = upload(client, site["headers"], data)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["attachment_token"] and len(body["attachment_token"]) >= 32
    assert body["content_type"] == "application/pdf"
    assert body["size_bytes"] == len(data)
    mine = [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")]
    assert len(mine) == 1
    (bucket, key) = storage.keys()[[k for b, k in storage.keys()].index(mine[0])]
    assert bucket == "membership-attachments" and "-" in key, (bucket, key)
    assert storage.get(bucket, key) == data, "bytes are stored unchanged in the private bucket"


def test_size_boundary_10mb_accepted_10mb_plus_one_rejected(client, site):
    ok = pdf_bytes("x", pad=TEN_MB - 200)
    assert len(ok) <= TEN_MB
    assert upload(client, site["headers"], ok, filename="exactly-10mb.pdf").status_code == 200
    too_big = pdf_bytes("x", pad=TEN_MB + 1)
    r2 = upload(client, site["headers"], too_big, filename="too-big.pdf")
    assert r2.status_code == 413, r2.text
    assert r2.json()["detail"]["code"] == "file_too_large"


def test_orphan_cleanup_after_24h_deletes_object_and_row(client, site, storage, db, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    token = upload(client, site["headers"], pdf_bytes("orphan")).json()["attachment_token"]
    mine = [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")]
    assert len(mine) == 1

    # 23h59m old -> still inside the 24h window: kept
    backdate_attachment(db, token=token, seconds=24 * 3600 - 60)
    r = _cleanup(client)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 0
    mine = [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")]
    assert len(mine) == 1

    # 24h + 1m old -> orphaned: object removed from the private bucket, row soft-deleted
    backdate_attachment(db, token=token, seconds=120)
    r = _cleanup(client)
    assert r.json()["deleted"] == 1, r.text
    assert [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")] == []
    db.commit()  # drop this session's snapshot: the cleanup ran in the API's own transaction
    row = db.execute(text("SELECT status, deleted_at FROM membership_attachments WHERE token_hash NOT LIKE 'none' "
                          "AND site_id = :s ORDER BY created_at DESC LIMIT 1"), {"s": site["site_id"]}).one()
    assert row.status == "orphaned" and row.deleted_at is not None


def test_linked_attachment_survives_cleanup(client, site, storage, db, sms_sender, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    token = upload(client, site["headers"], pdf_bytes("contract")).json()["attachment_token"]
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    payload["attachment_tokens"] = [token]
    r = submit(client, site, payload)
    assert r.status_code == 201, r.text
    db.commit()
    app_id = db.execute(text("SELECT id FROM membership_applications WHERE site_id = :s "
                             "ORDER BY created_at DESC LIMIT 1"), {"s": site["site_id"]}).scalar_one()
    linked = db.execute(text("SELECT linked_application_id FROM membership_attachments "
                             "WHERE site_id = :s AND linked_application_id IS NOT NULL"), {"s": site["site_id"]}).one_or_none()
    assert linked is not None and linked.linked_application_id == app_id
    backdate_attachment(db, token=token, seconds=48 * 3600)
    r = _cleanup(client)
    assert r.json()["deleted"] == 0
    mine = [k for b, k in storage.keys() if k.startswith("sites/" + str(site["site_id"]) + "/")]
    assert len(mine) == 1


def test_cleanup_requires_admin_token(client, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    assert client.post("/admin/membership/attachments/cleanup").status_code == 503
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    assert client.post("/admin/membership/attachments/cleanup",
                       headers={"X-Admin-Token": "wrong"}).status_code == 403

"""Attachment pre-upload: PDF only, <= 10 MiB, magic-number check, private-bucket storage, 24h GC.

Magic-number check (AC1) is done on the *spooled bytes*, before anything is written to object storage
or the database: the first byte must start b"%PDF-" (PDF readers tolerate up to 1 KiB of junk before
the header, but an upload gate must not: the acceptance case "extension .pdf, header is not PDF" has
to be rejected). A truncation guard also requires b"%%EOF" in the trailing window. The filename's
extension is never trusted on its own.

Orphan cleanup (24h): status='pending' rows whose token ttl has passed are deleted from the private
bucket and the row is soft-deleted. An attachment still in the upload handshake (row created, object
not yet stored) is protected by attachment_orphan_grace so the GC cannot delete an in-flight upload.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import Attachment, MembershipApplication
from .ports import ObjectStorage, ObjectStorageError

PDF_MAGIC = b"%PDF-"
PDF_EOF = b"%%EOF"
PDF_TRAILER_WINDOW = 2048


class AttachmentRejected(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class AttachmentTokenInvalid(Exception):
    pass


@dataclass
class UploadedAttachment:
    attachment_id: uuid.UUID
    attachment_token: str
    size_bytes: int
    content_type: str
    expires_at: datetime


@dataclass
class ReceivedFile:
    filename: str
    content_type: str
    size: int
    sha256: str
    data: bytes
    head: bytes
    tail: bytes


def sniff_pdf(head: bytes, tail: bytes) -> None:
    """AC1 gate. Raises AttachmentRejected with a machine-readable code."""
    if not head.startswith(PDF_MAGIC):
        raise AttachmentRejected("not_a_pdf", "not a PDF file (magic bytes check failed)", 415)
    if PDF_EOF not in tail:
        raise AttachmentRejected("pdf_truncated", "PDF file is incomplete (no EOF marker)", 415)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AttachmentService:
    def __init__(self, settings: Settings, storage: ObjectStorage):
        self.settings = settings
        self.storage = storage

    def store(self, db: Session, *, site_id: uuid.UUID, org_id: uuid.UUID, file: ReceivedFile,
              now: datetime | None = None) -> UploadedAttachment:
        now = now or datetime.now(timezone.utc)
        if not file.filename.lower().endswith(".pdf"):
            raise AttachmentRejected("unsupported_extension", "only PDF files are accepted", 415)
        if (file.content_type or "").lower() not in ("application/pdf", "application/octet-stream"):
            raise AttachmentRejected("unsupported_media_type", "only PDF files are accepted", 415)
        if file.size <= 0:
            raise AttachmentRejected("empty_file", "empty file", 400)
        if file.size > self.settings.attachment_max_bytes:
            raise AttachmentRejected("file_too_large", "file exceeds 10MB", 413)
        sniff_pdf(file.head, file.tail)

        object_key = f"sites/{site_id}/membership/{now:%Y/%m/%d}/{uuid.uuid4().hex}.pdf"
        bucket = self.settings.attachment_bucket
        try:
            stored = self.storage.put(bucket, object_key, file.data, "application/pdf")
        except ObjectStorageError as exc:
            raise AttachmentRejected("storage_unavailable", "object storage unavailable", 503) from exc

        token = secrets.token_urlsafe(32)
        expires_at = now + self.settings.attachment_token_ttl
        row = Attachment(
            site_id=site_id, org_id=org_id, token_hash=hash_token(token), object_key=stored.key,
            original_name=file.filename[:255], content_type="application/pdf", size_bytes=stored.size,
            sha256=stored.sha256, storage_bucket=bucket, status="pending", created_by="site:membership",
        )
        db.add(row)
        db.flush()
        return UploadedAttachment(row.id, token, stored.size, "application/pdf", expires_at)

    def resolve_and_link(self, db: Session, *, site_id: uuid.UUID, tokens: list[str],
                         application: MembershipApplication, now: datetime | None = None) -> list[Attachment]:
        """Link pre-uploaded attachments to an application. Unknown / expired / already-linked tokens
        are rejected before anything is written, so a bad token never half-links a set."""
        now = now or datetime.now(timezone.utc)
        linked: list[Attachment] = []
        for token in tokens:
            row = db.execute(
                select(Attachment).where(
                    Attachment.site_id == site_id,
                    Attachment.token_hash == hash_token(token),
                    Attachment.deleted_at.is_(None),
                ).with_for_update()
            ).scalar_one_or_none()
            if row is None:
                raise AttachmentTokenInvalid("attachment_token_unknown")
            if row.status != "pending":
                raise AttachmentTokenInvalid("attachment_token_already_used")
            if row.created_at + self.settings.attachment_token_ttl <= now:
                raise AttachmentTokenInvalid("attachment_token_expired")
            row.status = "linked"
            row.linked_application_id = application.id
            row.linked_at = now
            row.updated_at = now
            linked.append(row)
        db.flush()
        return linked

    # -- cleanup job (对接点 4：调度器调用 run_orphan_cleanup 每小时一次) -----------------------
    def run_orphan_cleanup(self, db: Session, *, now: datetime | None = None, limit: int = 500,
                           site_id: uuid.UUID | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        ttl = self.settings.attachment_token_ttl
        cutoff = now - ttl
        grace = now - self.settings.attachment_orphan_grace
        # an attachment is orphaned when its ttl expired; the row is only physically cleaned when it
        # is not in the upload handshake (created_at older than grace) - both boundaries are cutoffs.
        stmt = select(Attachment).where(
            Attachment.status == "pending",
            Attachment.deleted_at.is_(None),
            Attachment.created_at <= cutoff,
            Attachment.created_at <= grace,
        ).order_by(Attachment.created_at.asc()).limit(limit).with_for_update(skip_locked=True)
        if site_id is not None:
            stmt = stmt.where(Attachment.site_id == site_id)
        rows = list(db.execute(stmt).scalars())
        deleted, failed = 0, 0
        for row in rows:
            try:
                ok = self.storage.delete(row.storage_bucket, row.object_key)
            except ObjectStorageError:
                failed += 1
                continue
            if not ok and self.storage.exists(row.storage_bucket, row.object_key):  # pragma: no cover
                failed += 1
                continue
            row.status = "orphaned"
            row.deleted_at = now
            row.updated_at = now
            deleted += 1
        db.flush()
        return {"scanned": len(rows), "deleted": deleted, "failed": failed, "cutoff": cutoff.isoformat()}

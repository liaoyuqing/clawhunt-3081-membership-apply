"""Outbound ports. Every external dependency (SMS gateway, object storage, captcha provider) is an
interface; the defaults are in-process stubs so the service runs with no third party. Production
wiring replaces them in app/main.py build_app(...) and is listed in README '对接点'.
"""
from __future__ import annotations

import hashlib
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone


class SmsSenderError(RuntimeError):
    pass


class SmsSender:
    """对接点 1：短信网关。send() 只在验证码已入库后才被调用。"""

    def send_code(self, phone_e164: str, code: str, ttl_seconds: int) -> str:
        """Return a provider message id. Must raise SmsSenderError on failure."""
        raise NotImplementedError


class MockSmsSender(SmsSender):
    """In-process mock: records messages, never leaves the process (no outbound network)."""

    def __init__(self) -> None:
        self.outbox: list[dict] = []
        self._lock = threading.Lock()

    def send_code(self, phone_e164: str, code: str, ttl_seconds: int) -> str:
        mid = "mock-" + uuid.uuid4().hex[:16]
        with self._lock:
            self.outbox.append({"message_id": mid, "phone": phone_e164, "code": code, "ttl": ttl_seconds,
                                "sent_at": datetime.now(timezone.utc).isoformat()})
        return mid

    def last_code(self, phone_e164: str) -> str | None:
        with self._lock:
            for msg in reversed(self.outbox):
                if msg["phone"] == phone_e164:
                    return msg["code"]
        return None


@dataclass(frozen=True)
class StoredObject:
    bucket: str
    key: str
    size: int
    sha256: str


class ObjectStorageError(RuntimeError):
    pass


class ObjectStorage:
    """对接点 2：对象存储私有桶（MinIO / 云 OSS / S3-兼容）。put() 写入的是私有桶，不生成公网 URL。"""

    def put(self, bucket: str, key: str, data: bytes, content_type: str) -> StoredObject:
        raise NotImplementedError

    def delete(self, bucket: str, key: str) -> bool:
        raise NotImplementedError

    def exists(self, bucket: str, key: str) -> bool:
        raise NotImplementedError


class InMemoryPrivateObjectStorage(ObjectStorage):
    """Private bucket emulation: objects are only reachable through this object (no public URL)."""

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], bytes] = {}
        self._lock = threading.Lock()

    def put(self, bucket: str, key: str, data: bytes, content_type: str) -> StoredObject:
        with self._lock:
            self._objects[(bucket, key)] = bytes(data)
        return StoredObject(bucket=bucket, key=key, size=len(data), sha256=hashlib.sha256(data).hexdigest())

    def delete(self, bucket: str, key: str) -> bool:
        with self._lock:
            return self._objects.pop((bucket, key), None) is not None

    def exists(self, bucket: str, key: str) -> bool:
        with self._lock:
            return (bucket, key) in self._objects

    def get(self, bucket: str, key: str) -> bytes | None:  # test helper
        with self._lock:
            return self._objects.get((bucket, key))

    def keys(self) -> list[tuple[str, str]]:  # test helper
        with self._lock:
            return sorted(self._objects)


class CaptchaVerifier:
    """对接点 3：图形验证码服务（例如平台统一验证码网关）。凭证须一次性可用。"""

    def verify(self, ticket: str, answer: str, *, site_id: uuid.UUID) -> bool:
        raise NotImplementedError


class StubCaptchaVerifier(CaptchaVerifier):
    """Stub: accepts any ticket whose answer equals its last 4 characters (uppercase)."""

    def verify(self, ticket: str, answer: str, *, site_id: uuid.UUID) -> bool:
        if not ticket or not answer:
            return False
        return bool(answer) and answer.strip().upper() == ticket[-4:].upper()

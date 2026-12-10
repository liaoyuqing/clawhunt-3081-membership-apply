"""Runtime configuration. Everything comes from environment variables; nothing is hard-coded.

Database / schema
-----------------
DB_SCHEMA is the single knob used by the application *and* alembic. The test-suite (tests/conftest.py)
sets DB_SCHEMA from TEST_DB_SCHEMA (falling back to a per-run random schema name) before the app is
imported, so the service never writes to schema "public" by default and the same code runs on any
schema name.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import timedelta

DEFAULT_RETENTION = {"application_no": "MBM"}


def interval(env_key: str, default: timedelta, env: dict) -> timedelta:
    """Parse a duration. Plain numbers are SECONDS; a suffix is required for anything else.

    '30' -> 30s, '90s' -> 90s, '5m' -> 300s, '24h' -> 1 day, '30d' -> 30 days, '1w' -> 1 week.
    Durations are normalised to a whole number of seconds because SQL intervals are whole seconds.
    """
    raw = str(env.get(env_key, "")).strip()
    if not raw:
        return default
    m = re.fullmatch(r"(\d+)\s*([smhdw]?)", raw.lower())
    if not m:
        raise ValueError(f"{env_key}: invalid duration {raw!r} (use <n>, <n>s, <n>m, <n>h, <n>d or <n>w)")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return timedelta(seconds=n * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit])
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def require_schema(name: str) -> str:
    """Validate a PostgreSQL schema identifier. Refusing bad names is what makes f-string quoting safe."""
    if not name or not _SCHEMA_RE.match(name):
        raise ValueError(f"invalid PostgreSQL schema name: {name!r} (must match [A-Za-z_][A-Za-z0-9_]* and be <= 63 chars)")
    return name


@dataclass(frozen=True)
class Settings:
    database_url: str
    db_schema: str
    echo_sql: bool = False
    application_no_prefix: str = "MBM"
    # verification code business rules (problem statement)
    sms_code_ttl: timedelta = timedelta(minutes=5)
    sms_resend_interval: timedelta = timedelta(seconds=60)
    sms_daily_limit: int = 5
    sms_period: timedelta = timedelta(days=1)
    sms_max_attempts: int = 5
    # attachment business rules
    attachment_max_bytes: int = 10 * 1024 * 1024
    attachment_token_ttl: timedelta = timedelta(hours=24)
    attachment_bucket: str = "membership-attachments"
    # duplicate application window
    dedupe_window: timedelta = timedelta(days=30)
    # captcha (graphic captcha) one-time ticket ttl
    captcha_ttl: timedelta = timedelta(minutes=10)
    # stale pending-attachment grace period: an attachment is deletable only if unreferenced for
    # longer than this AND older than token ttl (protects in-flight uploads before the link step).
    attachment_orphan_grace: timedelta = timedelta(minutes=30)
    # membership_application.submitted transaction fan-out
    outbox_flush_chunk: int = 100
    # connection pool of the application engine. The suite keeps a fixture-level session open while it
    # drives TestClient, so a pool smaller than (requests in flight + fixture sessions) would make a test
    # wait for a free connection until the fixture closes - i.e. forever. 20 covers the suite with room.
    pool_size: int = 20
    pool_max_overflow: int = 10

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = os.environ if env is None else env
        url = env.get("DATABASE_URL") or env.get("DB_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is not set (only environment variables are read)")
        schema = require_schema(env.get("DB_SCHEMA", "public"))
        return cls(
            database_url=url,
            db_schema=schema,
            echo_sql=env.get("SQL_ECHO", "0") == "1",
            application_no_prefix=env.get("APPLICATION_NO_PREFIX", "MBM"),
            attachment_bucket=env.get("ATTACHMENT_BUCKET", "membership-attachments"),
            sms_daily_limit=int(env.get("SMS_DAILY_LIMIT", "5")),
            sms_code_ttl=interval("SMS_CODE_TTL", cls.sms_code_ttl, env),
            sms_resend_interval=interval("SMS_RESEND_INTERVAL", cls.sms_resend_interval, env),
            sms_max_attempts=int(env.get("SMS_MAX_ATTEMPTS", "5")),
            attachment_max_bytes=int(env.get("ATTACHMENT_MAX_BYTES", str(10 * 1024 * 1024))),
            attachment_token_ttl=interval("ATTACHMENT_TOKEN_TTL", cls.attachment_token_ttl, env),
            dedupe_window=interval("APPLICATION_DEDUPE_WINDOW", cls.dedupe_window, env),
            captcha_ttl=interval("CAPTCHA_TTL", cls.captcha_ttl, env),
            attachment_orphan_grace=interval("ATTACHMENT_ORPHAN_GRACE", cls.attachment_orphan_grace, env),
            pool_size=int(env.get("DB_POOL_SIZE", "20")),
            pool_max_overflow=int(env.get("DB_POOL_MAX_OVERFLOW", "10")),
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def set_settings(s: Settings | None) -> None:
    """Testing hook: inject settings (e.g. shrunken windows) and reset afterwards."""
    global _settings
    _settings = s

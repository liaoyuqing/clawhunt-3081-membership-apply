"""Test harness.

Environment contract (identical to the one documented in README.md):
  TEST_DATABASE_URL  PostgreSQL 16 connection string                     (required)
  TEST_DB_SCHEMA     schema the suite creates and drops                   (default: mn_app3081_t)
  DB_SCHEMA          schema the *application* under test uses             (default: value of TEST_DB_SCHEMA)
  RLS_DB_ROLE        if set, RLS is exercised as that non-superuser role

Nothing in the code base hard-codes a schema: the app reads DB_SCHEMA through app.config.get_settings()
and alembic reads the same variable in migrations/env.py, so the suite passes any schema name, including
the default and the documented non-default one (mn_app3081_t). Overrides for the boundary tests
(resend interval, daily cap, ttl, dedupe window) come from the same variables with a TEST_ prefix.
"""
from __future__ import annotations

# --- import isolation: make THIS directory the package root ---------------------------------------
# Other ClawHunt checkouts on the same machine ship their own top-level "app" package; running
# several suites side by side would otherwise import a foreign app/ (or tests/helpers.py). Inserting
# the repo root first keeps "app" and "tests" resolving to this tree.
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for name in [m for m in sys.modules if m == "app" or m.startswith("app.") or m == "tests" or m.startswith("tests.")]:
    mod = sys.modules.get(name)
    origin = getattr(mod, "__file__", None) or ""
    if origin and not os.path.abspath(origin).startswith(ROOT + os.sep):
        del sys.modules[name]

DEFAULT_TEST_SCHEMA = "mn_app3081_t"

import uuid  # noqa: E402
from datetime import timedelta  # noqa: E402

import psycopg  # noqa: E402
import pytest  # noqa: E402

def _dsn() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.exit("TEST_DATABASE_URL is required (PostgreSQL 16)", returncode=2)
    return url


def libpq_url(url: str) -> str:
    """'postgresql+psycopg://' -> 'postgresql://' for libpq/psycopg clients (alembic keeps the SQLAlchemy URL)."""
    return url.replace("postgresql+psycopg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://")


# every schema this suite owns starts with this exact prefix ("<TEST_DB_SCHEMA>_<suffix>")
DB_SCHEMA_PREFIX = DEFAULT_TEST_SCHEMA
DDL_LOCK_KEY = 3081001  # pg_advisory_lock key guarding DDL on the shared test database


def ddl_lock_key(schema: str) -> int:
    """Per-schema DDL lock: two runs on DIFFERENT schemas never block each other."""
    return DDL_LOCK_KEY + int(hashlib.sha256(schema.encode()).hexdigest()[:8], 16) % 1_000_000


def drop_own_indexes(conn, schema: str | None = None) -> None:
    """DROP SCHEMA CASCADE must take locks on every table it drops, and PostgreSQL checks only the
    _pg3_N indexes of THIS schema (their names are not unique per schema). Two suites DROPping at the
    same moment would each wait for an index the other run's in-flight transaction holds. Dropping our
    own primary-key indexes first turns that wait into a relation that no longer exists (no lock)."""
    if schema is None:
        rows = conn.execute(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            " JOIN pg_namespace n ON n.oid = c.relnamespace "
            " WHERE i.indisprimary AND c.relname LIKE '\\_pg3\\_%'").fetchall()
    else:
        rows = conn.execute(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            " JOIN pg_class t ON t.oid = i.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            " WHERE n.nspname = %s AND i.indisprimary", (schema,)).fetchall()
    for (name,) in rows:
        try:
            conn.execute(f'DROP INDEX IF EXISTS "{name}"')
        except psycopg.Error:  # pragma: no cover - another run may hold it; DROP SCHEMA still retries
            pass


def advisory_lock(conn, key: int) -> None:
    conn.execute("SELECT pg_advisory_lock(%s)", (key,))


def advisory_unlock(conn, key: int) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s)", (key,))


@pytest.fixture(scope="session")
def pg_url() -> str:
    return _dsn()


@pytest.fixture(scope="session")
def schema() -> str:
    global DB_SCHEMA_PREFIX
    name = os.environ.get("TEST_DB_SCHEMA") or DEFAULT_TEST_SCHEMA
    DB_SCHEMA_PREFIX = name
    # Per-run suffix keeps parallel checkouts (other orders' suites, the reviewer's own re-run) from
    # dropping each other's schema. TEST_DB_SUFFIX="" keeps the bare name (e.g. the documented schema).
    suffix = os.environ.get("TEST_DB_SUFFIX")
    if suffix is None:
        suffix = "raw" if os.environ.get("TEST_DB_SCHEMA_EXACT") == "1" else uuid.uuid4().hex[:6]
    if suffix:
        name = f"{name}_{suffix}"
    os.environ["TEST_DB_SCHEMA"] = name
    os.environ["DB_SCHEMA"] = name
    os.environ.setdefault("DATABASE_URL", _dsn())
    return name


@pytest.fixture(scope="session")
def settings(schema):
    from app.config import Settings, set_settings

    s = Settings.from_env({
        "DATABASE_URL": _dsn(),
        "DB_SCHEMA": schema,
        "SMS_CODE_TTL": os.environ.get("TEST_SMS_TTL", "5m"),
        "SMS_RESEND_INTERVAL": os.environ.get("TEST_SMS_RESEND", "60s"),
        "SMS_DAILY_LIMIT": os.environ.get("TEST_SMS_DAILY_LIMIT", "5"),
        "SMS_MAX_ATTEMPTS": os.environ.get("TEST_SMS_MAX_ATTEMPTS", "5"),
        "ATTACHMENT_MAX_BYTES": os.environ.get("TEST_ATTACHMENT_MAX_BYTES", str(10 * 1024 * 1024)),
        "ATTACHMENT_TOKEN_TTL": os.environ.get("TEST_ATTACHMENT_TTL", "24h"),
        "APPLICATION_DEDUPE_WINDOW": os.environ.get("TEST_DEDUPE_WINDOW", "30d"),
        "CAPTCHA_TTL": os.environ.get("TEST_CAPTCHA_TTL", "10m"),
        "ATTACHMENT_ORPHAN_GRACE": "0s",
        "ATTACHMENT_BUCKET": "membership-attachments",
    })
    set_settings(s)
    yield s
    set_settings(None)


@pytest.fixture(scope="session")
def migrated(pg_url, schema):
    """Create the run's schema from zero (DROP ... CASCADE + alembic upgrade head), drop it afterwards.

    A session-scoped advisory lock serialises the DDL against a second copy of this suite running on the
    same database (two checkouts, a reviewer re-run): without it both would DROP/CREATE overlapping
    tables and one run would hang on a lock or fail on a vanished table.
    """
    from alembic import command
    from alembic.config import Config

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    key = ddl_lock_key(schema)
    with psycopg.connect(libpq_url(pg_url), autocommit=True, connect_timeout=15) as conn:
        advisory_lock(conn, key)
        try:
            drop_own_indexes(conn, schema)
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            advisory_unlock(conn, key)
    cfg = Config(os.path.join(root, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(root, "migrations"))
    os.environ["DATABASE_URL"] = pg_url
    os.environ["DB_SCHEMA"] = schema
    command.upgrade(cfg, "head")
    yield schema
    with psycopg.connect(libpq_url(pg_url), autocommit=True, connect_timeout=15) as conn:
        advisory_lock(conn, key)
        try:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            advisory_unlock(conn, key)


@pytest.fixture(scope="session")
def app(settings, migrated):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.services.ports import InMemoryPrivateObjectStorage, MockSmsSender

    # Session-scoped app + in-memory transports; the SMS send is a mock call inside the request, so
    # breaking the send path cannot leave a request hanging on an external channel.
    storage = InMemoryPrivateObjectStorage()
    sender = MockSmsSender()
    application = create_app(settings, sms_sender=sender, storage=storage)
    with TestClient(application) as client:
        application.state.test_client = client
        application.state.storage = storage
        application.state.sms_sender = sender
        yield application


@pytest.fixture(autouse=True)
def clean_business_tables(migrated):
    """Empty every business table before each test.

    The suite already gives each test its own site, but state that is not site-scoped (the daily
    application counter, the outbox, backdated rows) must never leak between cases either. TRUNCATE is
    cheap on a per-run schema and makes the suite independent of test ordering and of a rerun inside the
    same schema; privacy_consent_versions is seeded by the migration and is intentionally kept.
    """
    from sqlalchemy import text

    from app.db import session_scope

    with session_scope() as db:
        db.execute(text(
            "TRUNCATE TABLE membership_applications, membership_attachments, sms_verification_codes, "
            "captcha_tickets, application_counters, domain_events, membership_sites RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture()
def client(app):
    return app.state.test_client


@pytest.fixture()
def storage(app):
    return app.state.storage


@pytest.fixture()
def sms_sender(app):
    return app.state.sms_sender


@pytest.fixture()
def make_site(pg_url, migrated):
    """Factory: a fresh public site (+ its operator org) so SMS counters and dedupe never leak across tests."""
    from sqlalchemy import text

    from app.db import session_scope

    def _make() -> dict:
        org_id, site_id = uuid.uuid4(), uuid.uuid4()
        code = "site-" + uuid.uuid4().hex[:8]
        with session_scope() as db:
            db.execute(text("INSERT INTO membership_sites (id, org_id, site_id, code, created_by) "
                            "VALUES (:id, :org, :id, :code, 'test')"),
                       {"id": site_id, "org": org_id, "code": code})
        return {"site_id": site_id, "org_id": org_id, "code": code, "headers": {"X-Site-Id": str(site_id)}}

    return _make


@pytest.fixture()
def site(make_site):
    return make_site()


@pytest.fixture()
def db(pg_url, migrated):
    from app.db import session_scope

    with session_scope() as s:
        yield s


def _commit(db):
    """End the fixture session's read snapshot.

    The partial unique index and the phone advisory lock see WRITES of other sessions, and the API runs
    every request in its own transaction. A long-lived session that just did a SELECT keeps a REPEATABLE
    READ snapshot, so a later UPDATE of a row the API touched would upgrade to a lock that the API already
    holds for READ -> two different processes wait for each other. Tests therefore commit after reads and
    after backdating rows.
    """
    db.commit()

@pytest.fixture(scope="session")
def rls(pg_url, schema, migrated):
    """Activate row-level security for the *fixture-level* isolation proof.

    The table policies live in the migration (tenant_isolation), but the table owner bypasses RLS, so
    the suite creates a throw-away non-superuser role and proves with SET ROLE that a site-scoped
    session sees only its own rows. App-scoped DDL cannot create roles on every managed database, so
    the role is created here (tests only) and dropped afterwards. If the connected user may not create
    roles, the fixture yields None and the RLS tests skip with a printed reason.
    """
    from sqlalchemy import text

    from app.db import session_scope

    role = "mn_app3081_rls_" + uuid.uuid4().hex[:8]
    with psycopg.connect(libpq_url(pg_url), autocommit=True, connect_timeout=15) as conn:
        try:
            conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOINHERIT')
            conn.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
            conn.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"')
            # PostgreSQL grants USAGE/SELECT/UPDATE on sequences; "GRANT EXECUTE" is invalid there and
            # used to skip the whole RLS proof with a misleading skip reason.
            conn.execute(f'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA "{schema}" TO "{role}"')
        except psycopg.Error as exc:  # pragma: no cover - depends on the database's rights model
            pytest.skip(f"cannot create a non-superuser role for the RLS proof: {exc}")
    yield role
    with psycopg.connect(libpq_url(pg_url), autocommit=True, connect_timeout=15) as conn:
        try:
            conn.execute(f'DROP OWNED BY "{role}"')
            conn.execute(f'DROP ROLE "{role}"')
        except psycopg.Error:
            pass

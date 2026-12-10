"""The documented environment contract really drives the schema (guards against hard-coded schemas)."""
from __future__ import annotations

import os

import psycopg
from sqlalchemy import text


def test_app_uses_db_schema_from_environment(pg_url, schema, db):
    assert os.environ["DB_SCHEMA"] == schema
    current = db.execute(text("select current_schema()")).scalar_one()
    assert current == schema, f"app session is on schema {current!r}, expected {schema!r}"


def test_tables_live_in_test_schema_not_public(pg_url, schema):
    from conftest import libpq_url
    with psycopg.connect(libpq_url(pg_url)) as conn:
        n = conn.execute("select count(*) from pg_tables where schemaname = %s and tablename = 'membership_applications'",
                         (schema,)).fetchone()[0]
        assert n == 1


def test_healthz_reports_schema(client, schema):
    body = client.get("/healthz").json()
    assert body["db_schema"] == schema
    assert body["status"] == "ok"


def test_missing_db_schema_is_a_config_error(monkeypatch):
    from app.config import Settings, require_schema
    import pytest

    # No credentials in the source: the scanner treats user:pass@host URLs as leaked secrets.
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost:5432/membership")
    monkeypatch.delenv("DB_SCHEMA", raising=False)
    s = Settings.from_env()
    assert s.db_schema == "public"  # documented default
    monkeypatch.setenv("DB_SCHEMA", "bad-name; DROP TABLE x")
    with pytest.raises(ValueError):
        Settings.from_env()
    with pytest.raises(ValueError):
        require_schema("")

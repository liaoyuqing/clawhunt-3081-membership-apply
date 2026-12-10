"""Engine / session factory with a per-schema search_path and a tenant scope hook.

Multi-tenancy: every business table carries site_id (the public site that received the request) and
org_id (the tenant the row belongs to; here it identifies the membership-space operator that owns the
site). The API layer resolves the site from the request (X-Site-Id header in this standalone service;
in the platform the site is resolved from the Host header by the gateway) and every query is filtered
by site_id, so one site can never read another site's applications.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import require_schema

_engine: Engine | None = None
_session_factory: sessionmaker | None = None
_schema: str | None = None


def init_engine(database_url: str, schema: str, echo: bool = False, pool_size: int = 5,
                pool_max_overflow: int = 10) -> Engine:
    global _engine, _session_factory, _schema
    if not database_url.startswith("postgresql"):
        raise RuntimeError("only PostgreSQL is supported")
    schema = require_schema(schema)
    _schema = schema
    _engine = create_engine(database_url, pool_pre_ping=True, echo=echo, future=True,
                            pool_size=pool_size, max_overflow=pool_max_overflow)
    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)

    @event.listens_for(_engine, "connect")
    def _set_search_path(dbapi_connection, _record):  # pragma: no cover - driver hook
        old = dbapi_connection.autocommit
        dbapi_connection.autocommit = True
        try:
            cur = dbapi_connection.cursor()
            cur.execute(f'SET search_path TO "{schema}", pg_catalog')
            cur.close()
        finally:
            dbapi_connection.autocommit = old

    return _engine


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("engine not initialised")
    return _engine


def get_schema() -> str:
    if _schema is None:
        raise RuntimeError("schema not initialised")
    return _schema


def entitle_site(conn: Connection, site_id: uuid.UUID) -> None:
    """Scope guard called at the start of every authenticated write path."""
    if site_id is None:
        raise ValueError("site_id required")
    found = conn.execute(text("SELECT 1 FROM membership_sites WHERE id = :sid AND deleted_at IS NULL"), {"sid": site_id}).scalar_one_or_none()
    if not found:
        raise LookupError(f"unknown site {site_id}")


@contextmanager
def session_scope() -> Iterator[Session]:
    if _session_factory is None:
        raise RuntimeError("engine not initialised")
    s = _session_factory()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def dispose() -> None:
    global _engine, _session_factory, _schema
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
    _schema = None

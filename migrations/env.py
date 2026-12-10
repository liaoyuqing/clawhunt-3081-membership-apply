"""Alembic environment. URL and schema come from DATABASE_URL and DB_SCHEMA (never hard-coded).

The schema is created if missing and used as version_table_schema, so a migrate run is self-contained
on any schema name and never touches schema "public".
"""
from __future__ import annotations

import os
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import require_schema  # noqa: E402
from app.models import Base  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url_and_schema() -> tuple[str, str]:
    url = os.environ.get("DATABASE_URL") or os.environ.get("DB_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return url, require_schema(os.environ.get("DB_SCHEMA", "public"))


def run_migrations_offline() -> None:
    url, schema = _url_and_schema()
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True,
                      version_table_schema=schema, include_schemas=True,
                      include_object=lambda obj, name, type_, reflected, compare_to:
                      getattr(obj, "schema", schema) in (None, schema))
    with context.begin_transaction():
        context.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        context.run_migrations()


def run_migrations_online() -> None:
    url, schema = _url_and_schema()
    engine = create_engine(url, future=True)
    with engine.connect() as connection:
        connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        connection.execute(text(f'SET search_path TO "{schema}", pg_catalog'))
        connection.commit()
        context.configure(connection=connection, target_metadata=target_metadata,
                          version_table_schema=schema, include_schemas=True,
                          include_object=lambda obj, name, type_, reflected, compare_to:
                          getattr(obj, "schema", None) in (None, schema))
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

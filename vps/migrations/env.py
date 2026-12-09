"""Alembic environment for CrossMarket.

The database URL is taken from the DATABASE_URL environment variable and the
scheme is normalized to the psycopg 3 driver (postgresql+psycopg://). The
offline mode is not supported: migrations always run against a live database.
"""
import os
import sys
from pathlib import Path

import sqlalchemy
from alembic import context

config = context.config

# Make sqlrun.py (next to this file) importable from version scripts.
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _normalized_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is required")
    if url.startswith("postgresql+psycopg://"):
        return url
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


config.set_main_option("sqlalchemy.url", _normalized_url())

target_metadata = None


def run_migrations_offline() -> None:
    raise RuntimeError("Alembic offline mode is not supported; a live DATABASE_URL is required")


def run_migrations_online() -> None:
    connectable = sqlalchemy.create_engine(config.get_main_option("sqlalchemy.url"))
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
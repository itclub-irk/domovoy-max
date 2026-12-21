"""Alembic environment.

Конфиг строится по двум правилам:
1. `sqlalchemy.url` берётся не из alembic.ini, а из `settings.database_url`,
   но с подменой драйвера: для миграций используем синхронный `psycopg`,
   потому что Alembic 1.x не работает напрямую с asyncpg DDL-транзакциями
   без дополнительных гонок. Приложение продолжает работать на asyncpg.
2. `target_metadata` берётся из `Base.metadata`, в который импортируются
   все доменные модели через `app.db.models.__init__`.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import settings
from app.db.base import Base
from app.db import models  # noqa: F401 — регистрирует таблицы в Base.metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _sync_url(async_url: str) -> str:
    """Превращает 'postgresql+asyncpg://...' в 'postgresql+psycopg://...'."""
    return async_url.replace("+asyncpg", "+psycopg")


def run_migrations_offline() -> None:
    url = _sync_url(settings.database_url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    cfg = config.get_section(config.config_ini_section) or {}
    cfg["sqlalchemy.url"] = _sync_url(settings.database_url)
    connectable = engine_from_config(
        cfg,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

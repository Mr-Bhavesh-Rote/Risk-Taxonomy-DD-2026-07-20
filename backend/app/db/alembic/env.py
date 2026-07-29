"""Alembic migration environment.

The sync (psycopg) URL from settings is injected so Alembic can run offline/online without
asyncpg. Target metadata is the ORM Base so `alembic revision --autogenerate` works.
"""
from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import get_settings
from app.db.models import Base
from app.db.session import _sync_url, _SYNC_STRIP

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Build a clean psycopg URL: strip params psycopg rejects (ssl, search_path,
# server_settings, options) and replace ssl=require with sslmode=require.
# Also escape % to %% so configparser doesn't treat URL-encoded password
# chars as interpolation syntax.
def _alembic_url(raw: str) -> str:
    base = _sync_url(raw)
    if "?" not in base:
        return base.replace("%", "%%")
    host, qs = base.split("?", 1)
    kept = []
    has_ssl = False
    for part in qs.split("&"):
        key = part.split("=")[0]
        if key in _SYNC_STRIP:
            if key == "ssl":
                has_ssl = True
        else:
            kept.append(part)
    if has_ssl:
        kept.append("sslmode=require")
    result = host + ("?" + "&".join(kept) if kept else "")
    return result.replace("%", "%%")

config.set_main_option("sqlalchemy.url", _alembic_url(get_settings().database_url))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

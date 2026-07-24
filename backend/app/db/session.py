"""Async + sync DB engines/sessions.

The FastAPI app uses the async engine. The background worker runs the LangGraph workflow
synchronously (LangGraph nodes here are sync) and uses a sync engine/session derived from
the same DATABASE_URL.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def _sync_url(url: str) -> str:
    # postgresql+asyncpg://...  ->  postgresql+psycopg://...
    return url.replace("+asyncpg", "+psycopg")


_settings = get_settings()

def _async_connect_args(url: str) -> dict:
    """Return asyncpg connect_args needed for the given URL."""
    args: dict = {}
    # If the URL contains a search_path hint (for RDS schemas), pass it via
    # server_settings — asyncpg doesn't accept it as a URL query parameter.
    import urllib.parse as _up
    parsed = _up.urlparse(url)
    qs = _up.parse_qs(parsed.query)
    sp = qs.get("search_path") or qs.get("server_settings")
    if sp:
        args["server_settings"] = {"search_path": sp[0].replace("search_path=", "")}
    return args


async_engine = create_async_engine(
    # Strip any search_path/server_settings query params — asyncpg rejects them in the URL.
    _settings.database_url.split("?")[0] + (
        "?" + "&".join(
            p for p in _settings.database_url.split("?")[1].split("&")
            if not p.startswith("search_path") and not p.startswith("server_settings") and not p.startswith("options")
        ) if "?" in _settings.database_url else ""
    ),
    pool_pre_ping=True,
    future=True,
    connect_args=_async_connect_args(_settings.database_url),
)
AsyncSessionLocal = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

def _sync_connect_args(url: str) -> dict:
    args: dict = {"prepare_threshold": None}
    import urllib.parse as _up
    parsed = _up.urlparse(url)
    qs = _up.parse_qs(parsed.query)
    sp = qs.get("search_path") or qs.get("server_settings")
    if sp:
        search_path = sp[0].replace("search_path=", "")
        args["options"] = f"-c search_path={search_path}"
    # psycopg uses sslmode= not ssl=
    if qs.get("ssl"):
        args["sslmode"] = "require"
    return args


# Strip params psycopg doesn't accept in the URL: ssl, search_path, server_settings, options
_SYNC_STRIP = {"ssl", "search_path", "server_settings", "options"}
_sync_base_url = _sync_url(_settings.database_url).split("?")[0] + (
    "?" + "&".join(
        p for p in _sync_url(_settings.database_url).split("?")[1].split("&")
        if p.split("=")[0] not in _SYNC_STRIP
    ) if "?" in _settings.database_url else ""
)

sync_engine = create_engine(
    _sync_base_url,
    pool_pre_ping=True,
    future=True,
    connect_args=_sync_connect_args(_settings.database_url),
)
SyncSessionLocal = sessionmaker(sync_engine, class_=Session, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding an async session."""
    async with AsyncSessionLocal() as session:
        yield session


@asynccontextmanager
async def async_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session


@contextmanager
def sync_session() -> Iterator[Session]:
    session = SyncSessionLocal()
    try:
        yield session
    finally:
        session.close()

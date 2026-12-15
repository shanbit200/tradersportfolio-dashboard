"""Database engine setup.

Neon notes:
- Use the POOLED connection string (host contains ``-pooler``). It runs PgBouncer in
  transaction mode, so asyncpg's prepared-statement cache must be disabled.
- Neon scales compute to zero when idle, so idle connections get dropped:
  ``pool_pre_ping`` and a short ``pool_recycle`` handle that transparently.
- Neon / Heroku URLs use ``postgres://`` or ``postgresql://`` with ``sslmode=require``;
  asyncpg doesn't understand ``sslmode``, so it is translated into ``ssl`` connect args.
"""

from collections.abc import AsyncIterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    def as_dict(self) -> dict:
        return {c.key: getattr(self, c.key) for c in self.__mapper__.column_attrs}


def normalize_db_url(url: str) -> tuple[str, dict]:
    """Turn a Neon/Heroku-style URL into an SQLAlchemy async URL plus asyncpg connect args."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+asyncpg://" + url[len(prefix):]
            break
    if not url.startswith("postgresql+asyncpg://"):
        return url, {}

    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    query["prepared_statement_cache_size"] = "0"  # SQLAlchemy-side cache

    connect_args: dict = {
        "statement_cache_size": 0,  # asyncpg-side cache (PgBouncer transaction mode)
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
    }
    host = parts.hostname or ""
    if (sslmode and sslmode != "disable") or host.endswith("neon.tech"):
        connect_args["ssl"] = "require"
    return urlunsplit(parts._replace(query=urlencode(query))), connect_args


def make_engine(url: str | None = None):
    db_url, connect_args = normalize_db_url(url or get_settings().database_url)
    if db_url.startswith("sqlite"):
        return create_async_engine(db_url)
    return create_async_engine(
        db_url,
        connect_args=connect_args,
        pool_size=3,  # a single Eco dyno needs very few connections
        max_overflow=2,
        pool_pre_ping=True,
        pool_recycle=240,  # Neon suspends idle compute after ~5 min
    )


engine = make_engine()
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session

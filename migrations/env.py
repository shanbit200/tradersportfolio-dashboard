"""Alembic env: runs migrations with the same Neon-aware async engine as the app.

On Heroku this runs in the release phase (Procfile: `release: alembic upgrade head`).
Tip: for migrations Neon recommends the DIRECT (non-pooler) host; set MIGRATION_DATABASE_URL
to it if a migration ever fails through PgBouncer.
"""

import asyncio
import os
from logging.config import fileConfig

from alembic import context

from app import models  # noqa: F401  (registers tables on Base.metadata)
from app.db import Base, make_engine

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def do_run(connection):
    context.configure(connection=connection, target_metadata=target_metadata,
                      render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


async def run_async() -> None:
    engine = make_engine(os.environ.get("MIGRATION_DATABASE_URL"))
    async with engine.connect() as conn:
        await conn.run_sync(do_run)
    await engine.dispose()


asyncio.run(run_async())

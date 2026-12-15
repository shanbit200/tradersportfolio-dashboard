import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="tradefolio-test-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db"
os.environ["CANDLE_STORE"] = f"{_tmp}/candles"
os.environ["UNIVERSE"] = "ICICIBANK,SBIN"

import pytest

from app.db import Base, engine


@pytest.fixture(autouse=True)
async def fresh_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield

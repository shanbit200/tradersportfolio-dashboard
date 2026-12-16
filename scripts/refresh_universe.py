"""Update the NSE/BSE stock list, closing prices and the most-traded ranking.

The nightly scripts.sync_candles does this already. Run it by hand to set up a new database:
    python -m scripts.refresh_universe
The first run loads daily history for every share, which takes about 20 minutes.
"""

import asyncio
import sys

from app import instruments
from app.db import SessionLocal
from app.dhan import DhanClient, DhanError
from scripts.sync_candles import fresh_token


async def run() -> None:
    client = DhanClient(access_token=await fresh_token())
    try:
        async with SessionLocal() as session:
            await instruments.refresh(session, client, log=lambda m: print(m, flush=True))
    finally:
        await client.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except DhanError as e:
        print(f"[error] {e}", file=sys.stderr)
        sys.exit(1)

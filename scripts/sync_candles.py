"""Incremental candle sync from Dhan into Parquet storage.

Run nightly via Heroku Scheduler (one-off Eco dyno, a few minutes):
    python -m scripts.sync_candles --interval 5
It first updates the NSE/BSE stock list and closing prices (app/instruments.py), which also picks
the CANDLE_TOP_N most-traded shares, then downloads candles for those, the watchlist, shares
added in the scanner, and any with an open paper order or an enabled alert.
First run backfills SYNC_LOOKBACK_DAYS; later runs fetch only new days.
After syncing 5-minute candles it also updates paper-order fills (skip with --no-fills)
and checks enabled alert rules (skip with --no-alerts).
"""

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app import instruments
from app.alerts import check_alerts
from app.config import get_settings
from app.db import SessionLocal
from app.dhan import DhanAuthError, DhanClient, DhanError, DhanThrottled, _ist
from app.dhan_token import current_token, renew
from app.instruments import IST
from app.models import Instrument
from app.paper import process_fills
from app.storage import CandleStore

WORKERS = 8


async def fresh_token() -> str:
    """Current Dhan token, renewed first if it has under 12 hours left.

    A failed renewal isn't fatal while the token still works: the sync carries on and the
    hourly scripts.refresh_dhan_token job retries (and warns on Telegram)."""
    async with SessionLocal() as session:
        try:
            r = await renew(session, min_remaining=timedelta(hours=12))
        except DhanAuthError:
            raise
        except DhanError as e:
            info = await current_token(session)
            print(f"[warn] {e}; continuing with the current token")
            return info.token
    if r["renewed"]:
        print(f"[token] Dhan token renewed; valid until {_ist(r['expires_at'])}")
    return r["token"]


@dataclass
class Target:
    symbol: str
    security_id: str
    segment: str


async def pick_targets(symbols: list[str] | None, refresh_list: bool, token: str) -> list[Target]:
    """The shares to sync: `symbols`, or the top N plus watchlist, added and in-use shares."""
    async with SessionLocal() as session:
        empty = not await session.scalar(select(func.count()).select_from(Instrument))
        if refresh_list or empty:
            client = DhanClient(access_token=token)
            try:
                await instruments.refresh(session, client, log=lambda m: print(m, flush=True))
            except DhanThrottled as e:  # carry on with the list as it stands
                print(f"[warn] {e}")
            finally:
                await client.aclose()
        if symbols:
            stocks = (await session.scalars(
                select(Instrument).where(Instrument.symbol.in_(symbols)))).all()
            for sym in sorted(set(symbols) - {i.symbol for i in stocks}):
                print(f"[skip] {sym}: not in Dhan's NSE/BSE share list")
        else:
            stocks = await instruments.candle_symbols(session)
        return [Target(i.symbol, i.security_id, i.segment) for i in stocks]


async def sync(interval: int, targets: list[Target], lookback_days: int, token: str) -> list[str]:
    """Sync shares in parallel. Returns those that failed (a token error stops the whole run).

    Dhan's request limit is shared by all the workers (see app.dhan.RateLimiter); running
    several at once keeps it busy while others wait on storage."""
    store = CandleStore()
    client = DhanClient(access_token=token)
    today = datetime.now(IST).date()
    gate = asyncio.Semaphore(WORKERS)
    failed: list[str] = []
    counts = {"done": 0, "added": 0}
    throttled = False

    async def one(t: Target) -> None:
        nonlocal throttled
        async with gate:
            if throttled:
                failed.append(t.symbol)
                return
            try:
                old = await asyncio.to_thread(store.read, t.symbol, interval)
                start = (old["ts"].max().date() if old is not None and old.height
                         else today - timedelta(days=lookback_days))
                df = await client.intraday(t.security_id, interval, start, today, t.segment)
                if df.height:
                    total = await asyncio.to_thread(store.write, t.symbol, interval, df)
                    counts["added"] += total - (old.height if old is not None else 0)
            except DhanAuthError:
                raise
            except DhanThrottled as e:
                if not throttled:
                    print(f"[warn] {e}")
                throttled = True
                failed.append(t.symbol)
            except Exception as e:  # noqa: BLE001 - one bad share shouldn't stop the rest
                print(f"[fail] {t.symbol}: {type(e).__name__}: {e}")
                failed.append(t.symbol)
        counts["done"] += 1
        if counts["done"] % 50 == 0 or counts["done"] == len(targets):
            print(f"[candles] {counts['done']}/{len(targets)} shares, "
                  f"{counts['added']:,} new candles", flush=True)

    try:
        async with asyncio.TaskGroup() as group:  # cancels the rest if the token is rejected
            for t in targets:
                group.create_task(one(t))
    except ExceptionGroup as group_error:
        raise group_error.exceptions[0] from None
    finally:
        await client.aclose()
    return failed


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=5, choices=[1, 5, 15, 25, 60])
    ap.add_argument("--symbols", default="",
                    help="comma-separated; default: the most-traded shares plus those in use")
    ap.add_argument("--no-refresh", action="store_true",
                    help="don't update the stock list and closing prices first")
    ap.add_argument("--lookback-days", type=int, default=s.sync_lookback_days)
    ap.add_argument("--no-fills", action="store_true", help="don't update paper-order fills")
    ap.add_argument("--no-alerts", action="store_true", help="don't check alert rules")
    a = ap.parse_args()
    symbols = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    try:
        failed = asyncio.run(run(a, symbols))
    except DhanAuthError as e:
        print(f"[error] {e}", file=sys.stderr)
        sys.exit(1)
    except SQLAlchemyError as e:
        msg = str(e.orig if getattr(e, "orig", None) else e).splitlines()[0]
        hint = (" The database has no tables yet: run `alembic upgrade head` (Heroku runs it on "
                "deploy)." if "does not exist" in msg else "")
        print(f"[error] Database error: {msg}.{hint}", file=sys.stderr)
        sys.exit(1)
    if failed:
        print(f"[error] {len(failed)} symbol(s) failed: {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)


async def run(a: argparse.Namespace, symbols: list[str]) -> list[str]:
    token = await fresh_token()
    targets = await pick_targets(symbols, not symbols and not a.no_refresh, token)
    print(f"[candles] syncing {len(targets)} shares")
    failed = await sync(a.interval, targets, a.lookback_days, token)
    async with SessionLocal() as session:
        if a.interval == 5 and not a.no_fills:
            r = await process_fills(session)
            print(f"[paper] checked {r['checked']} active orders, {r['changed']} updated")
        if not a.no_alerts:
            r = await check_alerts(session)
            print(f"[alerts] checked {r['rules_checked']} rules, {r['new_events']} new signals, "
                  f"{r['notified']} sent to Telegram"
                  + (f" ({r['notify_error']})" if r["notify_error"] else ""))
    return failed


if __name__ == "__main__":
    main()

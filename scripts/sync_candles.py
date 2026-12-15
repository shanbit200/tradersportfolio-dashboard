"""Incremental candle sync from Dhan into Parquet storage.

Run nightly via Heroku Scheduler (one-off Eco dyno, a few minutes):
    python -m scripts.sync_candles --interval 5
First run backfills SYNC_LOOKBACK_DAYS; later runs fetch only new days.
After syncing 5-minute candles it also updates paper-order fills (skip with --no-fills)
and checks enabled alert rules (skip with --no-alerts).
"""

import argparse
import asyncio
import sys
from datetime import date, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.alerts import check_alerts
from app.config import get_settings
from app.db import SessionLocal
from app.dhan import DhanAuthError, DhanClient, DhanError, _ist
from app.dhan_token import current_token, renew
from app.paper import process_fills
from app.storage import CandleStore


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


async def sync(interval: int, symbols: list[str], lookback_days: int,
               token: str | None = None) -> list[str]:
    """Sync each symbol. Returns the symbols that failed (auth errors stop the whole run)."""
    store = CandleStore()
    client = DhanClient(access_token=token)  # raises DhanAuthError if missing or expired
    failed: list[str] = []
    try:
        ids = await client.security_ids(symbols)
        today = date.today()
        for sym in symbols:
            sid = ids.get(sym)
            if not sid:
                print(f"[skip] {sym}: no Dhan security id (set DHAN_SECURITY_IDS)")
                continue
            existing = store.read(sym, interval)
            start = (existing["ts"].max().date() if existing is not None and existing.height
                     else today - timedelta(days=lookback_days))
            try:
                df = await client.intraday(sid, interval, start, today)
            except DhanAuthError:
                raise
            except DhanError as e:  # one bad symbol shouldn't stop the rest
                print(f"[fail] {sym}: {e}")
                failed.append(sym)
                continue
            if df.height == 0:
                print(f"[ok] {sym}: up to date")
                continue
            total = store.write(sym, interval, df)
            print(f"[ok] {sym}: +{df.height} candles ({total} stored)")
    finally:
        await client.aclose()
    return failed


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=5, choices=[1, 5, 15, 25, 60])
    ap.add_argument("--symbols", default=",".join(s.symbols))
    ap.add_argument("--lookback-days", type=int, default=s.sync_lookback_days)
    ap.add_argument("--no-fills", action="store_true", help="don't update paper-order fills")
    ap.add_argument("--no-alerts", action="store_true", help="don't check alert rules")
    a = ap.parse_args()
    symbols = [x.strip().upper() for x in a.symbols.split(",")]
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
    failed = await sync(a.interval, symbols, a.lookback_days, token)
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

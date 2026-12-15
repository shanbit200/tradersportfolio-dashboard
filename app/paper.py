"""Paper-order fill engine: matches simulated orders against stored 5-minute candles.

There is no always-on live feed on an Eco dyno, so fills are worked out from candles once
they are stored (after the nightly sync, or whenever "Update fills" is pressed).
Every run recomputes each active order from scratch, so results are deterministic.

Rules (intraday / MIS style):
- Entry is a LIMIT order, valid for the first trading session after it is placed.
  BUY fills when a candle's low reaches the entry price, SELL when the high reaches it.
  If the candle opens past the limit, it fills at the (better) open price.
- Only candles that START at or after the placement time count (no look-back).
- No new fills at or after 15:15. Unfilled at the end of the session -> EXPIRED.
- After the fill: stop is checked before target in each candle (conservative).
  A candle that opens beyond the stop or target exits at the open (gap).
- Still open at 15:15 -> squared off at that candle's close (EOD).
- P&L = (exit - fill) x qty (reversed for SELL) - a flat round-trip cost.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import polars as pl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import PaperOrder
from app.storage import CandleStore

IST = ZoneInfo("Asia/Kolkata")
SQUARE_OFF = time(15, 15)
ACTIVE = ("PENDING", "FILLED")
INTERVAL = 5


@dataclass
class FillResult:
    status: str  # PENDING | FILLED | CLOSED | EXPIRED
    fill_price: float | None = None
    fill_time: datetime | None = None
    exit_price: float | None = None
    exit_time: datetime | None = None
    exit_reason: str | None = None
    last_price: float | None = None
    pnl: float | None = None


def to_ist(dt: datetime) -> datetime:
    """Database timestamp (UTC; naive on SQLite) -> naive IST, matching candle times."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST).replace(tzinfo=None)


def simulate(*, side: str, entry: float, stop: float, target: float, qty: int,
             placed_at_ist: datetime, candles: pl.DataFrame | None, cost: float) -> FillResult:
    if candles is None or candles.height == 0:
        return FillResult("PENDING")
    later = candles.filter(pl.col("ts") >= placed_at_ist).sort("ts")
    if later.height == 0:
        return FillResult("PENDING")

    session_day = later["ts"][0].date()
    bars = later.filter(pl.col("ts").dt.date() == session_day).to_dicts()
    # The session is over once we have its 15:15 candle or any candle from a later day.
    session_done = bars[-1]["ts"].time() >= SQUARE_OFF or later.height > len(bars)
    buy = side == "BUY"

    fill_i, fill_price = None, None
    for i, b in enumerate(bars):
        if b["ts"].time() >= SQUARE_OFF:
            break
        if buy and b["low"] <= entry:
            fill_i, fill_price = i, min(b["open"], entry)
            break
        if not buy and b["high"] >= entry:
            fill_i, fill_price = i, max(b["open"], entry)
            break
    if fill_i is None:
        return FillResult("EXPIRED" if session_done else "PENDING")

    direction = 1 if buy else -1
    res = FillResult("FILLED", fill_price=fill_price, fill_time=bars[fill_i]["ts"])
    for i in range(fill_i, len(bars)):
        b = bars[i]
        ref = fill_price if i == fill_i else b["open"]  # price the candle "starts" at for us
        if buy:
            hit_stop, hit_target = b["low"] <= stop, b["high"] >= target
            stop_px, target_px = min(ref, stop), max(ref, target)
        else:
            hit_stop, hit_target = b["high"] >= stop, b["low"] <= target
            stop_px, target_px = max(ref, stop), min(ref, target)
        if hit_stop:
            return _close(res, stop_px, b["ts"], "STOP", qty, direction, cost)
        if hit_target:
            return _close(res, target_px, b["ts"], "TARGET", qty, direction, cost)
        if b["ts"].time() >= SQUARE_OFF:
            return _close(res, b["close"], b["ts"], "EOD", qty, direction, cost)

    if session_done:  # data gap before 15:15 but the day is over: square off at last close
        return _close(res, bars[-1]["close"], bars[-1]["ts"], "EOD", qty, direction, cost)
    res.last_price = bars[-1]["close"]
    return res


def _close(res: FillResult, price: float, ts: datetime, reason: str, qty: int, direction: int,
           cost: float) -> FillResult:
    res.status, res.exit_price, res.exit_time, res.exit_reason = "CLOSED", price, ts, reason
    res.last_price = price
    res.pnl = round((price - res.fill_price) * qty * direction - cost, 2)
    return res


def _iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else None


async def process_fills(session: AsyncSession, store: CandleStore | None = None) -> dict:
    """Update every PENDING/FILLED order from stored candles. Returns status counts."""
    store = store or CandleStore()
    cost = get_settings().paper_cost_per_trade
    orders = (await session.scalars(
        select(PaperOrder).where(PaperOrder.status.in_(ACTIVE)))).all()
    symbols = sorted({o.symbol for o in orders})
    loaded = await asyncio.to_thread(lambda: {s: store.read(s, INTERVAL) for s in symbols})

    changed = 0
    for o in orders:
        r = simulate(side=o.side, entry=o.entry, stop=o.stop, target=o.target, qty=o.qty,
                     placed_at_ist=to_ist(o.created_at), candles=loaded.get(o.symbol), cost=cost)
        new = {"status": r.status, "fill_price": r.fill_price,
               "fill_time_ist": _iso(r.fill_time), "exit_price": r.exit_price,
               "exit_time_ist": _iso(r.exit_time), "exit_reason": r.exit_reason,
               "last_price": r.last_price, "pnl": r.pnl}
        if any(getattr(o, k) != v for k, v in new.items()):
            changed += 1
            for k, v in new.items():
                setattr(o, k, v)
    await session.commit()
    return {"checked": len(orders), "changed": changed}


async def account_summary(session: AsyncSession) -> dict:
    s = get_settings()
    orders = (await session.scalars(
        select(PaperOrder).where(PaperOrder.status.in_(("PENDING", "FILLED", "CLOSED"))))).all()
    closed = [o for o in orders if o.status == "CLOSED"]
    filled = [o for o in orders if o.status == "FILLED"]
    realized = round(sum(o.pnl or 0 for o in closed), 2)
    unrealized = round(sum(
        ((o.last_price or o.fill_price) - o.fill_price) * o.qty * (1 if o.side == "BUY" else -1)
        for o in filled), 2)
    wins = sum(1 for o in closed if (o.pnl or 0) > 0)
    return {
        "starting_capital": s.starting_capital,
        "realized_pnl": realized,
        "unrealized_pnl": unrealized,
        "balance": round(s.starting_capital + realized, 2),
        "pending": sum(1 for o in orders if o.status == "PENDING"),
        "filled": len(filled),
        "closed_trades": len(closed),
        "win_rate_pct": round(wins / len(closed) * 100, 1) if closed else None,
        "risk_per_trade": s.max_trade_risk,
    }

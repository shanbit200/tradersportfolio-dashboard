"""Alert checking: run each enabled rule's strategy on stored candles and record new signals.

Runs after the nightly candle sync and when "Check now" is pressed. Like paper fills, it uses
stored candles, so signals show up after the sync, not live during market hours.

- Only candles from the time the rule was created onward count (no backfilled history).
- Each run re-scans from the start of the last day already checked, so a day that was only
  partly synced is completed next time. A rule + signal candle is stored at most once.
- 15m candles are built from 5m candles when no 15m file is stored. 1m needs a 1m sync
  (python -m scripts.sync_candles --interval 1).
- If TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set, new signals are sent to Telegram.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime

import httpx
import polars as pl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.strategies import STRATEGIES, prepare
from app.config import Settings, get_settings
from app.models import AlertEvent, AlertRule, utcnow
from app.paper import to_ist
from app.risk import inr
from app.storage import CandleStore

TIMEFRAME_MINUTES = {"1m": 1, "5m": 5, "15m": 15}


@dataclass
class FoundSignal:
    ts: datetime
    side: str
    price: float
    stop: float


def resample(df: pl.DataFrame, minutes: int) -> pl.DataFrame:
    """Combine smaller candles into `minutes` candles (aligned to 09:15 for 5/15m)."""
    return (
        df.sort("ts")
        .group_by_dynamic("ts", every=f"{minutes}m", closed="left", label="left")
        .agg(pl.col("open").first(), pl.col("high").max(), pl.col("low").min(),
             pl.col("close").last(), pl.col("volume").sum())
    )


def load_candles(store: CandleStore, symbol: str, timeframe: str
                 ) -> tuple[pl.DataFrame | None, str | None]:
    minutes = TIMEFRAME_MINUTES[timeframe]
    df = store.read(symbol, minutes)
    if df is not None and df.height:
        return df, None
    if minutes == 15:
        base = store.read(symbol, 5)
        if base is not None and base.height:
            return resample(base, 15), None
    hint = " (run the 1-minute sync)" if minutes == 1 else ""
    return None, f"No {timeframe} candles stored for {symbol}{hint}"


def find_signals(df: pl.DataFrame, strategy: str, since: datetime) -> list[FoundSignal]:
    """Signals whose confirming candle starts at or after `since` (naive IST)."""
    fn = STRATEGIES[strategy][1]
    prepared = prepare(df)  # indicators over the full history, so EMAs are warmed up
    recent = prepared.filter(pl.col("date") >= since.date())
    found = []
    for _, day in recent.group_by(["date"], maintain_order=True):
        rows = day.to_dicts()
        for sig in fn(day, {}):
            bar = rows[sig.bar]
            if bar["ts"] >= since:
                found.append(FoundSignal(bar["ts"], sig.side, bar["close"], sig.stop))
    return found


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _scan_start(rule: AlertRule) -> datetime:
    since = to_ist(rule.created_at)
    if rule.last_candle_ist:
        last_day = datetime.fromisoformat(rule.last_candle_ist).replace(hour=0, minute=0, second=0)
        since = max(since, last_day)
    return since


async def check_alerts(session: AsyncSession, store: CandleStore | None = None,
                       http: httpx.AsyncClient | None = None) -> dict:
    store = store or CandleStore()
    rules = (await session.scalars(
        select(AlertRule).where(AlertRule.enabled.is_(True)).order_by(AlertRule.id))).all()
    new_events: list[AlertEvent] = []

    for rule in rules:
        rule.last_checked_at = utcnow()
        if rule.strategy not in STRATEGIES or rule.timeframe not in TIMEFRAME_MINUTES:
            rule.last_note = "Unsupported strategy or time frame"
            continue
        df, note = await asyncio.to_thread(load_candles, store, rule.symbol, rule.timeframe)
        if df is None:
            rule.last_note = note
            continue
        since = _scan_start(rule)
        signals = await asyncio.to_thread(find_signals, df, rule.strategy, since)
        seen = set((await session.scalars(
            select(AlertEvent.signal_time_ist).where(AlertEvent.rule_id == rule.id))).all())
        added = 0
        for s in signals:
            key = _iso(s.ts)
            if key in seen:
                continue
            event = AlertEvent(rule_id=rule.id, strategy=rule.strategy, symbol=rule.symbol,
                               timeframe=rule.timeframe, side=s.side, signal_time_ist=key,
                               price=round(s.price, 2), stop=round(s.stop, 2))
            session.add(event)
            new_events.append(event)
            seen.add(key)
            added += 1
        rule.last_candle_ist = _iso(df["ts"].max())
        rule.last_note = f"{added} new signal{'s' if added != 1 else ''}" if added else "No new signals"
    await session.commit()

    notified, notify_error = await notify(session, new_events, http=http)
    return {"rules_checked": len(rules), "new_events": len(new_events),
            "notified": notified, "notify_error": notify_error}


# ---------- Telegram ----------

def telegram_configured(s: Settings | None = None) -> bool:
    s = s or get_settings()
    return bool(s.telegram_bot_token and s.telegram_chat_id)


def format_event(e: AlertEvent) -> str:
    name = STRATEGIES[e.strategy][0] if e.strategy in STRATEGIES else e.strategy
    when = datetime.fromisoformat(e.signal_time_ist).strftime("%d %b %H:%M")
    return (f"Tradefolio alert: {name} · {e.symbol} · {e.timeframe}\n"
            f"{e.side} signal at {inr(e.price, 2)} (stop {inr(e.stop, 2)})\n"
            f"Signal candle {when} IST\n"
            f"Paper-trading alert from stored candles, not a live quote.")


async def notify(session: AsyncSession, events: list[AlertEvent],
                 http: httpx.AsyncClient | None = None) -> tuple[int, str | None]:
    """Send events to Telegram if configured. Returns (sent count, error or None)."""
    s = get_settings()
    if not events or not telegram_configured(s):
        return 0, None
    url = f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage"
    client = http or httpx.AsyncClient(timeout=15)
    sent, error = 0, None
    try:
        for e in events:
            resp = await client.post(url, json={"chat_id": s.telegram_chat_id,
                                                "text": format_event(e)})
            if resp.status_code != 200:
                # Don't echo the URL: it contains the bot token.
                error = f"Telegram returned {resp.status_code}"
                break
            e.notified = True
            sent += 1
    except httpx.HTTPError as exc:
        error = f"Telegram request failed: {type(exc).__name__}"
    finally:
        if http is None:
            await client.aclose()
    await session.commit()
    return sent, error


async def send_telegram(text: str, http: httpx.AsyncClient | None = None) -> str | None:
    """Send one plain message to the configured chat. Returns an error string or None."""
    s = get_settings()
    if not telegram_configured(s):
        return "Telegram is not configured"
    client = http or httpx.AsyncClient(timeout=15)
    try:
        resp = await client.post(f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage",
                                 json={"chat_id": s.telegram_chat_id, "text": text})
        return None if resp.status_code == 200 else f"Telegram returned {resp.status_code}"
    except httpx.HTTPError as exc:
        return f"Telegram request failed: {type(exc).__name__}"
    finally:
        if http is None:
            await client.aclose()

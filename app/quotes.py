"""Live prices for the watchlist and index ticker, from Dhan's market-quote API.

- Last price and today's volume: POST /v2/marketfeed/quote (one request for everything).
- Change %: against the previous session's close from Dhan daily candles, because the quote's
  own `net_change` comes back as 0. Previous closes are fetched once per IST day and cached.
- RVOL: today's volume against the 20-day average, scaled by how much of the session
  (09:15-15:30 IST) has passed, so it is comparable mid-day.
Quotes are cached for a few seconds: Dhan allows about one quote request per second and
every open browser tab polls.
"""

import asyncio
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import polars as pl
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dhan import DhanAuthError, DhanClient
from app.dhan_token import current_token

IST = ZoneInfo("Asia/Kolkata")
QUOTE_TTL_SECONDS = 5
SESSION_OPEN, SESSION_CLOSE = (9, 15), (15, 30)
SESSION_MINUTES = 375
INDICES = [  # label, Dhan security id (IDX_I segment), from the scrip master
    ("NIFTY 50", "13"), ("BANK NIFTY", "25"), ("SENSEX", "51"), ("INDIA VIX", "21")]

_lock = asyncio.Lock()
_cache: dict = {"at": 0.0, "data": None}
_ids: dict[str, str] = {}
_daily: dict = {"day": None, "stats": {}}  # key -> {"prev_close", "avg_volume", "prev_day"}


def now_ist() -> datetime:
    return datetime.now(IST)


def market_open(now: datetime | None = None) -> bool:
    """NSE cash session on a weekday (exchange holidays aren't known here)."""
    now = now or now_ist()
    t = (now.hour, now.minute)
    return now.weekday() < 5 and SESSION_OPEN <= t < SESSION_CLOSE


def session_fraction(now: datetime | None = None) -> float:
    now = now or now_ist()
    start = now.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1], second=0, microsecond=0)
    elapsed = (now - start).total_seconds() / 60
    return min(1.0, max(elapsed / SESSION_MINUTES, 15 / SESSION_MINUTES))


def daily_stats(df: pl.DataFrame, today: date) -> dict | None:
    """Previous close and 20-session average volume from daily candles before `today`."""
    past = df.filter(pl.col("ts").dt.date() < today).sort("ts")
    if past.height == 0:
        return None
    last = past.row(-1, named=True)
    vols = past["volume"].tail(20)
    return {"prev_close": float(last["close"]), "prev_day": last["ts"].date().isoformat(),
            "avg_volume": float(vols.mean()) if vols.len() and vols.sum() > 0 else None}


async def _load_daily(client: DhanClient, today: date, stock_ids: dict[str, str]) -> None:
    if _daily["day"] == today and all(f"EQ:{s}" in _daily["stats"] for s in stock_ids):
        return
    stats = {} if _daily["day"] != today else dict(_daily["stats"])
    start = today - timedelta(days=45)
    jobs = [(f"EQ:{sym}", sid, "NSE_EQ", "EQUITY") for sym, sid in stock_ids.items()]
    jobs += [(f"IDX:{label}", sid, "IDX_I", "INDEX") for label, sid in INDICES]
    for key, sid, seg, inst in jobs:
        if key in stats:
            continue
        try:
            df = await client.daily(sid, seg, inst, start, today + timedelta(days=1))
            stats[key] = daily_stats(df, today)
        except DhanAuthError:
            raise
        except Exception:  # noqa: BLE001 - one missing history shouldn't hide the rest
            stats[key] = None
        await asyncio.sleep(0.25)
    _daily.update(day=today, stats=stats)


def _row(last: float | None, stats: dict | None, volume: float | None, frac: float) -> dict:
    prev = stats["prev_close"] if stats else None
    change = round((last - prev) / prev * 100, 2) if last is not None and prev else None
    avg = stats.get("avg_volume") if stats else None
    rvol = round(volume / (avg * frac), 2) if volume and avg else None
    return {"ltp": last, "prev_close": prev, "change_pct": change, "volume": volume,
            "rvol": rvol, "prev_day": stats["prev_day"] if stats else None}


async def live_quotes(session: AsyncSession) -> dict:
    async with _lock:
        if _cache["data"] and time.monotonic() - _cache["at"] < QUOTE_TTL_SECONDS:
            return _cache["data"]
        s = get_settings()
        info = await current_token(session, s)
        client = DhanClient(s, access_token=info.token if info else None)
        try:
            symbols = s.symbols
            if any(sym not in _ids for sym in symbols):
                _ids.update(await client.security_ids(symbols))
            stock_ids = {sym: _ids[sym] for sym in symbols if sym in _ids}
            today = now_ist().date()
            await _load_daily(client, today, stock_ids)
            q = await client.quotes({"NSE_EQ": list(stock_ids.values()),
                                     "IDX_I": [sid for _, sid in INDICES]})
        finally:
            await client.aclose()
        now = now_ist()
        frac = session_fraction(now)
        eq, idx = q.get("NSE_EQ", {}), q.get("IDX_I", {})
        stocks, last_trade = {}, None
        for sym, sid in stock_ids.items():
            quote = eq.get(sid) or {}
            stocks[sym] = _row(quote.get("last_price"), _daily["stats"].get(f"EQ:{sym}"),
                               quote.get("volume"), frac)
            last_trade = max(filter(None, [last_trade, _trade_time(quote)]), default=None)
        indices = [{"name": label, **_row((idx.get(sid) or {}).get("last_price"),
                                          _daily["stats"].get(f"IDX:{label}"), None, frac)}
                   for label, sid in INDICES]
        data = {"source": "dhan", "market_open": market_open(now),
                "as_of": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "last_trade": last_trade, "stocks": stocks, "indices": indices}
        _cache.update(at=time.monotonic(), data=data)
        return data


def _trade_time(quote: dict) -> str | None:
    """Dhan's "15/12/2026 15:58:23" -> ISO, for comparing and display."""
    raw = quote.get("last_trade_time")
    try:
        return datetime.strptime(raw, "%d/%m/%Y %H:%M:%S").isoformat() if raw else None
    except ValueError:
        return None

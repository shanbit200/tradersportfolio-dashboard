"""Live prices from Dhan: the watchlist and index ticker, and the scanner over every share.

- Last price and volume come from POST /v2/marketfeed/quote: one request per 1,000 shares,
  at most about one per second, so the whole market (~5,600 shares) takes about 7 seconds.
- Change % is against the previous session's close saved by app.instruments, because the
  quote's own `net_change` comes back as 0.
- RVOL is today's volume against the ~20-session average, scaled by how much of the session
  (09:15-15:30 IST) has passed, so it is comparable mid-day.

Results are cached and shared by every browser tab. The full-market snapshot is refreshed only
while someone is using the scanner; an old snapshot is returned at once and renewed behind it.
"""

import asyncio
import time
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal
from app.dhan import DhanClient, DhanError
from app.dhan_token import current_token
from app.instruments import IST, history_state, trade_time
from app.models import Instrument

WATCH_TTL = 10
MARKET_TTL_OPEN, MARKET_TTL_CLOSED = 30, 300
STOCKS_TTL = 600  # the nightly job updates the table from another dyno
SESSION_OPEN, SESSION_CLOSE = (9, 15), (15, 30)
SESSION_MINUTES = 375
STALE_DAYS = 10  # shares with no trade for this long are suspended or dormant
CRORE = 1e7
INDICES = [  # label, Dhan security id (IDX_I segment), from the scrip master
    ("NIFTY 50", "13"), ("BANK NIFTY", "25"), ("SENSEX", "51"), ("INDIA VIX", "21")]

_locks = {"watch": asyncio.Lock(), "market": asyncio.Lock()}
_watch: dict = {"at": 0.0, "data": None}
_market: dict = {"at": 0.0, "data": None, "task": None}
_stocks: dict = {"at": 0.0, "rows": []}
_index_days: dict = {"day": None, "stats": {}}


def reset_caches() -> None:
    _watch.update(at=0.0, data=None)
    _market.update(at=0.0, data=None, task=None)
    _stocks.update(at=0.0, rows=[])
    _index_days.update(day=None, stats={})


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


async def _load_stocks(session: AsyncSession) -> list[Instrument]:
    if not _stocks["rows"] or time.monotonic() - _stocks["at"] > STOCKS_TTL:
        rows = (await session.scalars(
            select(Instrument).where(Instrument.active.is_(True)))).all()
        session.expunge_all()
        _stocks.update(at=time.monotonic(), rows=rows)
    if not _stocks["rows"]:
        raise DhanError("The stock list is empty. Run: python -m scripts.refresh_universe")
    return _stocks["rows"]


async def _load_index_days(client: DhanClient, today: date) -> dict:
    """Previous close of each index, fetched once per IST day."""
    if _index_days["day"] != today:
        _index_days.update(day=today, stats={})
    for label, sid in INDICES:
        if _index_days["stats"].get(label) is None:
            try:
                df = await client.daily(sid, "IDX_I", "INDEX", today - timedelta(days=15), today)
                _index_days["stats"][label] = history_state(df, today.isoformat())
            except DhanError:
                _index_days["stats"][label] = None
    return _index_days["stats"]


def closes_are_current(stocks: list[Instrument], nifty: dict | None) -> bool:
    """False if a nightly run was missed: the saved closes are then too old for "change %"."""
    newest = max((i.close_day for i in stocks if i.close_day), default="")
    return not nifty or newest >= nifty["close_day"]


def _pct(last: float | None, base: float | None) -> float | None:
    return round((last - base) / base * 100, 2) if last and base else None


def stock_row(i: Instrument, quote: dict, now: datetime, current: bool = True) -> dict | None:
    last, traded = quote.get("last_price"), trade_time(quote)
    if not last or not traded or traded.date() < now.date() - timedelta(days=STALE_DAYS):
        return None
    day = traded.date().isoformat()
    if i.close_day and i.close_day < day:
        base = i.close
    elif i.prev_day and i.prev_day < day:
        base = i.prev_close
    else:
        base = None
    volume = quote.get("volume") or 0
    frac = session_fraction(now) if traded.date() == now.date() else 1.0
    return {
        "symbol": i.symbol, "name": i.name, "exchange": i.exchange, "series": i.series,
        "intraday": i.intraday, "pinned": i.pinned,
        "candles": i.tracked or i.pinned or i.symbol in get_settings().symbols,
        "ltp": last, "prev_close": base if current else None,
        "change_pct": _pct(last, base) if current else None,
        "volume": volume, "turnover_cr": round(last * volume / CRORE, 2),
        "rvol": round(volume / (i.avg_volume * frac), 2) if i.avg_volume else None,
        "last_trade": traded.isoformat(),
    }


def _by_segment(stocks: list[Instrument]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for i in stocks:
        out.setdefault(i.segment, []).append(i.security_id)
    return out


async def _client(session: AsyncSession) -> DhanClient:
    info = await current_token(session)
    return DhanClient(access_token=info.token if info else None)


async def live_quotes(session: AsyncSession) -> dict:
    """Watchlist (UNIVERSE) prices and the index ticker."""
    async with _locks["watch"]:
        if _watch["data"] and time.monotonic() - _watch["at"] < WATCH_TTL:
            return _watch["data"]
        stocks = await _load_stocks(session)
        wanted = set(get_settings().symbols)
        watch = [i for i in stocks if i.symbol in wanted]
        client = await _client(session)
        try:
            days = await _load_index_days(client, now_ist().date())
            q = await client.quotes(_by_segment(watch) | {"IDX_I": [sid for _, sid in INDICES]})
        finally:
            await client.aclose()
        now = now_ist()
        current = closes_are_current(stocks, days.get("NIFTY 50"))
        rows = [stock_row(i, q.get(i.segment, {}).get(i.security_id) or {}, now, current)
                for i in watch]
        rows = [r for r in rows if r]
        indices = []
        for label, sid in INDICES:
            last = (q.get("IDX_I", {}).get(sid) or {}).get("last_price")
            prev = (days.get(label) or {}).get("close")
            indices.append({"name": label, "ltp": last, "prev_close": prev,
                            "change_pct": _pct(last, prev)})
        data = {"source": "dhan", "market_open": market_open(now),
                "as_of": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "last_trade": max((r["last_trade"] for r in rows), default=None),
                "stocks": {r["symbol"]: r for r in rows}, "indices": indices}
        _watch.update(at=time.monotonic(), data=data)
        return data


# ---------- Whole market ----------

def _market_age() -> float:
    return time.monotonic() - _market["at"]


async def _refresh_market() -> dict:
    async with _locks["market"]:
        if _market["data"] and _market_age() < MARKET_TTL_OPEN / 2:
            return _market["data"]  # another request refreshed it while we waited
        async with SessionLocal() as session:
            stocks = await _load_stocks(session)
            client = await _client(session)
        try:
            days = await _load_index_days(client, now_ist().date())
            q = await client.quotes(_by_segment(stocks))
        finally:
            await client.aclose()
        now = now_ist()
        current = closes_are_current(stocks, days.get("NIFTY 50"))
        rows = [stock_row(i, q.get(i.segment, {}).get(i.security_id) or {}, now, current)
                for i in stocks]
        rows = [r for r in rows if r]
        last_trade = max((r["last_trade"] for r in rows), default=None)
        today_rows = [r for r in rows if last_trade and r["last_trade"][:10] == last_trade[:10]]
        data = {
            "rows": rows, "market_open": market_open(now),
            "as_of": now.strftime("%Y-%m-%dT%H:%M:%S"), "last_trade": last_trade,
            "summary": {
                "stocks": len(rows),
                "nse": sum(r["exchange"] == "NSE" for r in rows),
                "bse_only": sum(r["exchange"] == "BSE" for r in rows),
                "up": sum((r["change_pct"] or 0) > 0 for r in today_rows),
                "down": sum((r["change_pct"] or 0) < 0 for r in today_rows),
                "with_candles": sum(r["candles"] for r in rows),
            },
        }
        _market.update(at=time.monotonic(), data=data)
        return data


async def market_snapshot() -> dict:
    if _market["data"] is None:
        return await _refresh_market()
    ttl = MARKET_TTL_OPEN if market_open() else MARKET_TTL_CLOSED
    task = _market["task"]
    if _market_age() > ttl and (task is None or task.done()):
        _market["task"] = task = asyncio.create_task(_refresh_market())
        # A failed background refresh keeps the old prices; `as_of` shows their age.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return _market["data"]


SORTS = ("turnover_cr", "change_pct", "volume", "rvol", "ltp", "symbol")


def scan(rows: list[dict], *, search: str = "", exchange: str = "", intraday: bool = False,
         candles: bool = False, min_turnover: float = 0, min_rvol: float = 0,
         sort: str = "turnover_cr", desc: bool = True) -> list[dict]:
    text = search.strip().upper()
    out = [r for r in rows
           if (not exchange or r["exchange"] == exchange)
           and (not intraday or r["intraday"]) and (not candles or r["candles"])
           and r["turnover_cr"] >= min_turnover
           and (not min_rvol or (r["rvol"] or 0) >= min_rvol)
           and (not text or text in r["symbol"] or text in r["name"].upper())]
    known = [r for r in out if r[sort] is not None]
    known.sort(key=lambda r: r[sort], reverse=desc)
    out = known + [r for r in out if r[sort] is None]
    if text:  # best matches first, keeping the chosen order within each group
        out.sort(key=lambda r: 0 if r["symbol"] == text else 1 if r["symbol"].startswith(text)
                 else 2 if text in r["symbol"] else 3)
    return out


def mark_pinned(symbol: str, pinned: bool) -> None:
    """Reflect a pin change in the caches without refetching the market."""
    for i in _stocks["rows"]:
        if i.symbol == symbol:
            i.pinned = pinned
            for r in (_market["data"] or {}).get("rows", []):
                if r["symbol"] == symbol:
                    r["pinned"] = pinned
                    r["candles"] = i.tracked or pinned or symbol in get_settings().symbols

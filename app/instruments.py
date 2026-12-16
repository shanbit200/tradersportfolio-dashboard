"""The stock list: every NSE and BSE share, with the figures the scanner and sync need.

`refresh` runs at the start of the nightly sync (or by hand: scripts.refresh_universe):
1. Download Dhan's instrument list and merge the two exchanges by ISIN. A company listed on
   both is kept once, as its NSE listing. BSE-only shares get a ".BSE" suffix.
2. After the close, save each share's closing price and roll its ~20-session average volume.
3. Load daily history for shares that have none yet, or whose price jumped 20%+ (splits).
4. Mark the CANDLE_TOP_N most-traded intraday shares as `tracked`: they get 5-minute candles.
"""

import asyncio
import io
from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import polars as pl
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.dhan import DhanAuthError, DhanClient, DhanError, DhanThrottled
from app.models import AlertRule, Instrument, PaperOrder

IST = ZoneInfo("Asia/Kolkata")
# Series that can be bought and sold the same day. The rest (BE, T, XT, SME boards...) are
# trade-for-trade, i.e. delivery only, or don't offer intraday.
INTRADAY_SERIES = {("NSE", "EQ"), ("BSE", "A"), ("BSE", "B"), ("BSE", "X")}
MASTER_COLUMNS = ["EXCH_ID", "SEGMENT", "SECURITY_ID", "ISIN", "INSTRUMENT", "INSTRUMENT_TYPE",
                  "UNDERLYING_SYMBOL", "DISPLAY_NAME", "SERIES"]
MIN_EXPECTED_SHARES = 3000  # fewer means a broken download: don't deactivate everything
JUMP = 0.20
AVG_SESSIONS = 20
HISTORY_BATCH = 500


# ---------- Stock list ----------

async def download_master(s: Settings) -> bytes:
    async with httpx.AsyncClient(timeout=180) as http:
        resp = await http.get(s.dhan_scrip_master_url)
        resp.raise_for_status()
        return resp.content


def parse_master(csv: bytes) -> list[dict]:
    """Dhan's detailed scrip master -> one row per company."""
    df = pl.read_csv(io.BytesIO(csv), columns=MASTER_COLUMNS, infer_schema_length=0).filter(
        (pl.col("SEGMENT") == "E") & (pl.col("INSTRUMENT") == "EQUITY")
        & (pl.col("INSTRUMENT_TYPE") == "ES") & pl.col("EXCH_ID").is_in(["NSE", "BSE"])
        & pl.col("ISIN").is_not_null())
    rows = df.to_dicts()
    # NSE before BSE, and tradeable series first, so the best listing claims the ISIN and symbol.
    rows.sort(key=lambda r: (r["EXCH_ID"] != "NSE", (r["EXCH_ID"], r["SERIES"]) not in
                             INTRADAY_SERIES, r["SECURITY_ID"]))
    out: dict[str, dict] = {}
    seen_isin: set[str] = set()
    for r in rows:
        if r["ISIN"] in seen_isin:
            continue
        seen_isin.add(r["ISIN"])
        ex, series = r["EXCH_ID"], r["SERIES"] or ""
        symbol = (r["UNDERLYING_SYMBOL"] or r["SECURITY_ID"]).strip().upper().replace("/", "-")
        if ex == "BSE":
            symbol += ".BSE"
        if symbol in out:
            symbol = f"{symbol}-{r['SECURITY_ID']}"
        out[symbol] = {"symbol": symbol, "name": (r["DISPLAY_NAME"] or symbol).strip()[:200],
                       "exchange": ex, "security_id": r["SECURITY_ID"], "isin": r["ISIN"],
                       "series": series, "intraday": (ex, series) in INTRADAY_SERIES,
                       "active": True}
    return list(out.values())


async def save_master(session: AsyncSession, rows: list[dict]) -> dict:
    if len(rows) < MIN_EXPECTED_SHARES:
        raise DhanError(f"Dhan's stock list has only {len(rows)} shares; keeping the old list.")
    current = {i.symbol: i for i in (await session.scalars(select(Instrument))).all()}
    new, changed = [], []
    for r in rows:
        old = current.pop(r["symbol"], None)
        if old is None:
            new.append(r | {"tracked": False, "pinned": False})
        elif any(getattr(old, k) != v for k, v in r.items()):
            changed.append(r)
    gone = [{"symbol": sym, "active": False} for sym, i in current.items() if i.active]
    if new:
        await session.execute(insert(Instrument), new)
    for batch in (changed, gone):
        if batch:
            await session.execute(update(Instrument), batch)
    await session.commit()
    session.expire_all()
    return {"total": len(rows), "new": len(new), "changed": len(changed), "removed": len(gone)}


# ---------- Closing prices ----------

def trade_time(quote: dict) -> datetime | None:
    """Dhan's "15/12/2026 15:58:23" (IST) as a naive datetime."""
    try:
        return datetime.strptime(quote.get("last_trade_time") or "", "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None


def trade_day(quote: dict) -> str | None:
    t = trade_time(quote)
    return t.date().isoformat() if t else None


def session_over(day: str, now: datetime) -> bool:
    return day < now.date().isoformat() or (now.hour, now.minute) >= (15, 30)


def history_state(df: pl.DataFrame, before: str) -> dict | None:
    """Close, previous close and average volume from daily candles up to (not incl.) `before`."""
    past = df.filter(pl.col("ts").dt.date() < date.fromisoformat(before)).sort("ts")
    if past.height == 0:
        return None
    last = past.row(-1, named=True)
    prev = past.row(-2, named=True) if past.height > 1 else None
    return {"close": last["close"], "close_day": last["ts"].date().isoformat(),
            "prev_close": prev["close"] if prev else None,
            "prev_day": prev["ts"].date().isoformat() if prev else None,
            "avg_volume": float(past["volume"].tail(AVG_SESSIONS).mean())}


def roll_close(state: dict, quote: dict) -> dict:
    """Add a finished session (from its closing quote) to a share's state."""
    day, last, vol = trade_day(quote), quote.get("last_price"), quote.get("volume") or 0
    if not day or not last or (state["close_day"] and day <= state["close_day"]):
        return state
    avg = state["avg_volume"]
    return {"close": last, "close_day": day,
            "prev_close": state["close"], "prev_day": state["close_day"],
            "avg_volume": vol if avg is None else avg + (vol - avg) / AVG_SESSIONS}


STATE = ("close", "close_day", "prev_close", "prev_day", "avg_volume")


async def save_closes(session: AsyncSession, client: DhanClient, now: datetime,
                      log: Callable[[str], None] = print) -> dict:
    """Store closing prices for every share, loading daily history where it's needed.

    Loading history can take 20 minutes, and Neon drops a connection left open that long. So
    results are saved in batches, with no connection held while downloading. An interrupted
    run keeps what it saved, and the next one loads only the rest."""
    stocks = (await session.scalars(
        select(Instrument).where(Instrument.active.is_(True)))).all()
    session.expunge_all()
    await session.commit()  # hands the connection back
    by_seg: dict[str, list[str]] = {}
    for i in stocks:
        by_seg.setdefault(i.segment, []).append(i.security_id)
    quotes = await client.quotes(by_seg)

    today = now.date()
    recent = (today - timedelta(days=10)).isoformat()
    nifty = await client.daily("13", "IDX_I", "INDEX", today - timedelta(days=15), today)
    sessions = [d.date().isoformat() for d in nifty["ts"] if d.date() < today]
    last_session = max(sessions, default="")

    ready, todo = [], []
    for i in stocks:
        q = quotes.get(i.segment, {}).get(i.security_id) or {}
        day = trade_day(q)
        if not q.get("last_price") or not day or day < recent:
            continue  # suspended or not traded lately
        # No saved close, a split-sized jump, or a close older than the last session. The last
        # means a missed night, or simply no trades that day; history settles which.
        stale = (i.close is None or abs(q["last_price"] / i.close - 1) >= JUMP
                 or (i.close_day or "") < last_session)
        (todo if stale else ready).append((i, q, day))

    saved = failed = 0

    async def save(batch: list[tuple[Instrument, dict, dict, str]]) -> None:
        nonlocal saved
        updates = []
        for i, state, q, day in batch:
            if session_over(day, now):
                state = roll_close(state, q)
            if any(getattr(i, k) != state[k] for k in STATE):
                updates.append({"symbol": i.symbol} | state)
        if updates:
            await session.execute(update(Instrument), updates)
            await session.commit()
        saved += len(updates)

    async def load(i: Instrument, q: dict, day: str, gate: asyncio.Semaphore):
        nonlocal failed
        async with gate:
            try:
                df = await client.daily(i.security_id, i.segment, "EQUITY",
                                        today - timedelta(days=45), today + timedelta(days=1))
            except (DhanAuthError, DhanThrottled):
                raise
            except DhanError:
                failed += 1
                return None
        return i, history_state(df, day) or {k: getattr(i, k) for k in STATE}, q, day

    await save([(i, {k: getattr(i, k) for k in STATE}, q, day) for i, q, day in ready])
    if todo:
        log(f"[stocks] loading daily history for {len(todo)} shares "
            f"(about {max(1, round(len(todo) * 0.24 / 60))} min)")
    gate = asyncio.Semaphore(8)
    for k in range(0, len(todo), HISTORY_BATCH):
        loaded = await asyncio.gather(*(load(*t, gate) for t in todo[k: k + HISTORY_BATCH]))
        await save([x for x in loaded if x])
        if len(todo) > HISTORY_BATCH:
            log(f"[stocks] {min(k + HISTORY_BATCH, len(todo))}/{len(todo)} histories saved")
    return {"quoted": len(ready) + len(todo), "updated": saved,
            "history": len(todo) - failed, "failed": failed}


# ---------- Which shares get 5-minute candles ----------

async def rank(session: AsyncSession, top_n: int, today: date) -> int:
    """Mark the top N intraday shares by average daily turnover."""
    recent = (today - timedelta(days=10)).isoformat()
    stocks = (await session.scalars(select(Instrument))).all()
    eligible = [i for i in stocks if i.active and i.intraday and i.turnover > 0
                and (i.close_day or "") >= recent]
    top = {i.symbol for i in sorted(eligible, key=lambda i: -i.turnover)[:top_n]}
    changes = [{"symbol": i.symbol, "tracked": i.symbol in top}
               for i in stocks if i.tracked != (i.symbol in top)]
    if changes:
        await session.execute(update(Instrument), changes)
    await session.commit()
    session.expire_all()
    return len(top)


async def refresh(session: AsyncSession, client: DhanClient, *, now: datetime | None = None,
                  log: Callable[[str], None] = print) -> None:
    s = get_settings()
    now = now or datetime.now(IST)
    rows = await asyncio.to_thread(parse_master, await download_master(s))
    r = await save_master(session, rows)
    log(f"[stocks] {r['total']} shares listed ({r['new']} new, {r['removed']} removed)")
    try:
        r = await save_closes(session, client, now, log)
    finally:  # rank with whatever was saved, even if Dhan's limit ended the load early
        n = await rank(session, s.candle_top_n, now.date())
        log(f"[stocks] {n} most-traded shares selected for candles")
    log(f"[stocks] {r['quoted']} traded recently, {r['updated']} closing prices saved"
        + (f", {r['failed']} histories failed" if r["failed"] else ""))


async def candle_symbols(session: AsyncSession) -> list[Instrument]:
    """Shares the nightly sync downloads: top N, pinned, watchlist, and any in use."""
    used = set(get_settings().symbols)
    used |= set((await session.scalars(
        select(AlertRule.symbol).where(AlertRule.enabled.is_(True)))).all())
    used |= set((await session.scalars(
        select(PaperOrder.symbol).where(PaperOrder.status.in_(("PENDING", "FILLED"))))).all())
    stocks = (await session.scalars(select(Instrument).where(
        Instrument.active.is_(True),
        Instrument.tracked | Instrument.pinned | Instrument.symbol.in_(used)))).all()
    return sorted(stocks, key=lambda i: -i.turnover)


async def top_symbols(session: AsyncSession, n: int) -> list[str]:
    stocks = (await session.scalars(
        select(Instrument).where(Instrument.tracked.is_(True)))).all()
    return [i.symbol for i in sorted(stocks, key=lambda i: -i.turnover)[:n]]


async def symbol_error(session: AsyncSession, symbol: str, *, intraday: bool = True) -> str | None:
    """Why `symbol` can't be used for an order or alert, or None if it can."""
    if symbol in get_settings().symbols:
        return None
    i = await session.get(Instrument, symbol)
    if i is None or not i.active:
        if not await session.scalar(select(func.count()).select_from(Instrument)):
            return f"{symbol or 'Symbol'} is not in the watchlist, and the full stock list isn't loaded yet."
        return f"{symbol or 'Symbol'} is not a listed NSE or BSE share."
    if intraday and not i.intraday:
        return f"{symbol} is delivery-only (series {i.series}), so it can't be traded intraday."
    return None

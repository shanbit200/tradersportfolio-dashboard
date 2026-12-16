"""REST API used by the Tradefolio frontend."""

import asyncio
from typing import Annotated, Literal

import polars as pl
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import alerts, instruments, jobs, journal, paper, quotes
from app.backtest.strategies import STRATEGIES
from app.config import get_settings
from app.db import get_session
from app.dhan import DhanAuthError, DhanError
from app.dhan_token import token_status as dhan_token_status
from app.models import AlertEvent, AlertRule, Backtest, Instrument, JournalNote, PaperOrder
from app.risk import OpenPosition, position_size, validate_order
from app.storage import CandleStore

router = APIRouter(prefix="/api")
Session = Annotated[AsyncSession, Depends(get_session)]


@router.get("/health")
async def health(session: Session):
    await session.execute(select(1))  # also wakes Neon compute
    return {"status": "ok"}


@router.get("/dhan/token")
async def dhan_token(session: Session):
    """Expiry of the current Dhan access token (the token itself is never returned)."""
    return await dhan_token_status(session)


# ---------- Market data ----------

def _quotes_unavailable(e: DhanError) -> HTTPException:
    status = 503 if isinstance(e, DhanAuthError) else 502
    return HTTPException(status, f"Live quotes unavailable: {e}")


@router.get("/market/quotes")
async def market_quotes(session: Session):
    """Live LTP, change % and RVOL for the watchlist plus index ticker, from Dhan."""
    try:
        return await quotes.live_quotes(session)
    except DhanError as e:
        raise _quotes_unavailable(e) from e


@router.get("/market/stocks")
async def market_stocks(
    search: str = Query("", max_length=60),
    exchange: Literal["", "NSE", "BSE"] = "",
    intraday: bool = False,
    candles: bool = False,
    min_turnover: float = Query(0, ge=0, description="Today's traded value, in crore rupees"),
    min_rvol: float = Query(0, ge=0),
    sort: Literal["turnover_cr", "change_pct", "volume", "rvol", "ltp", "symbol"] = "turnover_cr",
    desc: bool = True,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
):
    """Scanner over every NSE and BSE share, with live prices."""
    try:
        m = await quotes.market_snapshot()
    except DhanError as e:
        raise _quotes_unavailable(e) from e
    found = quotes.scan(m["rows"], search=search, exchange=exchange, intraday=intraday,
                        candles=candles, min_turnover=min_turnover, min_rvol=min_rvol,
                        sort=sort, desc=desc)
    return {"total": len(found), "page": page, "size": size,
            "rows": found[(page - 1) * size: page * size],
            **{k: m[k] for k in ("summary", "market_open", "as_of", "last_trade")}}


@router.put("/market/stocks/{symbol}/pin")
async def pin_stock(symbol: str, session: Session):
    """Add a share to the nightly candle sync."""
    symbol = symbol.upper()
    if error := await instruments.symbol_error(session, symbol, intraday=False):
        raise HTTPException(404, error)
    stock = await session.get(Instrument, symbol)
    if stock is None:
        raise HTTPException(404, f"{symbol} isn't in the stock list yet.")
    if not stock.pinned:
        limit = get_settings().max_pinned
        pinned = await session.scalar(
            select(func.count()).select_from(Instrument).where(Instrument.pinned.is_(True)))
        if pinned >= limit:
            raise HTTPException(409, f"You can add up to {limit} shares. Remove one first.")
        stock.pinned = True
        await session.commit()
    quotes.mark_pinned(symbol, True)
    return {"symbol": symbol, "pinned": True}


@router.delete("/market/stocks/{symbol}/pin")
async def unpin_stock(symbol: str, session: Session):
    stock = await session.get(Instrument, symbol.upper())
    if stock is None:
        raise HTTPException(404, "Share not found")
    stock.pinned = False
    await session.commit()
    quotes.mark_pinned(stock.symbol, False)
    return {"symbol": stock.symbol, "pinned": False}


@router.get("/market/universe")
async def universe(interval: int = 5):
    s = get_settings()
    return {"configured": s.symbols,
            "with_data": await asyncio.to_thread(CandleStore().available, interval)}


@router.get("/market/candles")
async def candles(symbol: str, interval: int = 5, limit: int = Query(375, le=5000)):
    df = await asyncio.to_thread(CandleStore().read, symbol, interval)
    if df is None:
        raise HTTPException(404, f"No {interval}m candles stored for {symbol}")
    df = df.tail(limit).with_columns(pl.col("ts").dt.strftime("%Y-%m-%dT%H:%M:%S"))
    return df.to_dicts()


# ---------- Backtests ----------

class BacktestIn(BaseModel):
    strategy: str = "orb"
    interval: int = 5
    symbols: list[str] | None = Field(None, max_length=500)  # default: the watchlist
    top: int | None = Field(None, ge=1, le=500)  # or the N most-traded shares
    params: dict = Field(default_factory=dict)


@router.get("/strategies")
async def strategies():
    return [{"key": k, "name": name} for k, (name, _) in STRATEGIES.items()]


@router.post("/backtests", status_code=202)
async def create_backtest(body: BacktestIn, session: Session):
    if body.strategy not in STRATEGIES:
        raise HTTPException(422, f"Unknown strategy. Options: {', '.join(STRATEGIES)}")
    symbols = [x.upper() for x in (body.symbols or get_settings().symbols)]
    if body.top:
        symbols = await instruments.top_symbols(session, body.top)
        if not symbols:
            raise HTTPException(409, "The most-traded list isn't ready yet. It is built by the "
                                     "nightly sync, or run scripts.refresh_universe.")
    job = Backtest(strategy=body.strategy, interval=body.interval, symbols=symbols,
                   params=body.params, status="queued")
    session.add(job)
    await session.commit()
    jobs.submit(job.id)
    return {"id": job.id, "status": job.status}


@router.get("/backtests")
async def list_backtests(session: Session, limit: int = Query(20, le=100)):
    rows = (await session.scalars(
        select(Backtest).order_by(Backtest.id.desc()).limit(limit))).all()
    return [{"id": b.id, "strategy": b.strategy, "status": b.status, "metrics": b.metrics,
             "created_at": b.created_at} for b in rows]


@router.get("/backtests/{job_id}")
async def get_backtest(job_id: int, session: Session):
    b = await session.get(Backtest, job_id)
    if b is None:
        raise HTTPException(404, "Backtest not found")
    return {"id": b.id, "strategy": b.strategy, "interval": b.interval, "symbols": b.symbols,
            "params": b.params, "status": b.status, "error": b.error, "metrics": b.metrics,
            "progress": {"done": jobs.progress.get(b.id, 0), "total": len(b.symbols)},
            "equity": b.equity, "trades": b.trades, "created_at": b.created_at,
            "finished_at": b.finished_at}


# ---------- Paper trading ----------

class OrderIn(BaseModel):
    symbol: str
    side: Literal["BUY", "SELL"]
    qty: int
    entry: float
    stop: float
    target: float


ORDER_VIEWS = {
    "active": paper.ACTIVE,  # PENDING + FILLED
    "history": ("CLOSED", "EXPIRED", "CANCELLED"),
}


@router.get("/paper/orders")
async def list_orders(session: Session,
                      view: Literal["active", "history"] = "active",
                      limit: int = Query(100, le=500)):
    q = select(PaperOrder).where(PaperOrder.status.in_(ORDER_VIEWS[view]))
    q = q.order_by(PaperOrder.id if view == "active" else PaperOrder.id.desc()).limit(limit)
    return [r.as_dict() for r in (await session.scalars(q)).all()]


@router.post("/paper/process")
async def process_paper_fills(session: Session):
    """Match active orders against stored candles, then return the account summary."""
    result = await paper.process_fills(session)
    return result | {"summary": await paper.account_summary(session)}


@router.get("/paper/summary")
async def paper_summary(session: Session):
    return await paper.account_summary(session)


@router.post("/paper/orders", status_code=201)
async def place_order(body: OrderIn, session: Session):
    s = get_settings()
    open_orders = (await session.scalars(
        select(PaperOrder).where(PaperOrder.status.in_(paper.ACTIVE)))).all()
    errors = validate_order(
        side=body.side, entry=body.entry, stop=body.stop, target=body.target, qty=body.qty,
        open_positions=[OpenPosition(o.entry, o.qty) for o in open_orders],
        capital=s.starting_capital, max_trade_risk=s.max_trade_risk,
        max_open_orders=s.max_open_orders,
    )
    symbol = body.symbol.strip().upper()
    if error := await instruments.symbol_error(session, symbol):
        errors.append(error)
    if errors:
        raise HTTPException(422, {"errors": errors})
    order = PaperOrder(**body.model_dump() | {"symbol": symbol})
    session.add(order)
    await session.commit()
    return order.as_dict()


@router.post("/paper/orders/{order_id}/cancel")
async def cancel_order(order_id: int, session: Session):
    order = await session.get(PaperOrder, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    if order.status != "PENDING":
        # A filled position exits only at its stop, target or the 15:15 square-off.
        raise HTTPException(409, f"Only pending orders can be cancelled (this one is {order.status}).")
    order.status = "CANCELLED"
    await session.commit()
    return order.as_dict()


@router.get("/risk/position-size")
async def risk_position_size(entry: float, stop: float, capital: float | None = None,
                             risk_pct: float | None = None):
    s = get_settings()
    cap, rp = capital or s.starting_capital, risk_pct or s.risk_per_trade_pct
    qty = position_size(cap, rp, entry, stop)
    return {"qty": qty, "capital_required": round(qty * entry, 2),
            "planned_loss": round(qty * abs(entry - stop), 2),
            "target_2r": round(entry + 2 * (entry - stop), 2)}


# ---------- Journal ----------

@router.get("/journal/summary")
async def journal_summary(session: Session, period: journal.Period = "month"):
    trades = await journal.closed_trades(session, period, limit=10_000)
    return journal.summarise(trades) | {"period": period, "month": journal.current_month_ist(),
                                        "review_tags": journal.REVIEW_TAGS}


@router.get("/journal/trades")
async def journal_trades(session: Session, period: journal.Period = "month",
                         limit: int = Query(200, le=1000)):
    return [t.as_dict() for t in await journal.closed_trades(session, period, limit)]


class ReviewIn(BaseModel):
    review: str | None = None  # one of journal.REVIEW_TAGS, or null to clear


@router.put("/journal/trades/{order_id}/review")
async def set_review(order_id: int, body: ReviewIn, session: Session):
    if body.review is not None and body.review not in journal.REVIEW_TAGS:
        raise HTTPException(422, f"Review must be one of: {', '.join(journal.REVIEW_TAGS)}")
    order = await session.get(PaperOrder, order_id)
    if order is None or order.status != "CLOSED":
        raise HTTPException(404, "Closed trade not found")
    order.review = body.review
    await session.commit()
    return order.as_dict()


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    order_id: int | None = None  # optionally attach the note to a trade


@router.get("/journal/notes")
async def list_notes(session: Session, limit: int = Query(100, le=500)):
    return [r.as_dict() for r in (await session.scalars(
        select(JournalNote).order_by(JournalNote.id.desc()).limit(limit))).all()]


@router.post("/journal/notes", status_code=201)
async def add_note(body: NoteIn, session: Session):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Note can't be empty")
    if body.order_id is not None and await session.get(PaperOrder, body.order_id) is None:
        raise HTTPException(422, "Linked trade not found")
    note = JournalNote(text=text, order_id=body.order_id)
    session.add(note)
    await session.commit()
    return note.as_dict()


@router.delete("/journal/notes/{note_id}", status_code=204)
async def delete_note(note_id: int, session: Session):
    note = await session.get(JournalNote, note_id)
    if note is None:
        raise HTTPException(404, "Note not found")
    await session.delete(note)
    await session.commit()


# ---------- Alerts ----------
# Enabled rules are checked against stored candles by app/alerts.py (after the nightly sync,
# or via POST /api/alerts/check). New signals become alert events.

ALERT_TIMEFRAMES = ["5m", "15m", "1m"]


class AlertIn(BaseModel):
    strategy: str  # strategy key, e.g. "orb"
    symbol: str
    timeframe: str = "5m"


def _alert_out(rule: AlertRule) -> dict:
    name = STRATEGIES[rule.strategy][0] if rule.strategy in STRATEGIES else rule.strategy
    return rule.as_dict() | {"strategy_name": name}


async def _get_alert(session: AsyncSession, alert_id: int) -> AlertRule:
    rule = await session.get(AlertRule, alert_id)
    if rule is None:
        raise HTTPException(404, "Alert not found")
    return rule


@router.get("/alerts/options")
async def alert_options():
    """Choices for the Create alert form."""
    return {
        "strategies": [{"key": k, "name": name} for k, (name, _) in STRATEGIES.items()],
        "symbols": get_settings().symbols,
        "timeframes": ALERT_TIMEFRAMES,
        "telegram_configured": alerts.telegram_configured(),
    }


@router.get("/alerts")
async def list_alerts(session: Session):
    counts = dict((await session.execute(
        select(AlertEvent.rule_id, func.count()).group_by(AlertEvent.rule_id))).all())
    return [_alert_out(r) | {"events": counts.get(r.id, 0)} for r in (await session.scalars(
        select(AlertRule).order_by(AlertRule.id))).all()]


@router.post("/alerts/check")
async def check_alerts(session: Session):
    """Run every enabled rule against stored candles; record and notify new signals."""
    return await alerts.check_alerts(session)


@router.get("/alerts/events")
async def list_alert_events(session: Session, limit: int = Query(50, le=500)):
    events = (await session.scalars(select(AlertEvent).order_by(
        AlertEvent.signal_time_ist.desc(), AlertEvent.id.desc()).limit(limit))).all()
    unread = await session.scalar(
        select(func.count()).select_from(AlertEvent).where(AlertEvent.read.is_(False)))
    return {"unread": unread, "events": [
        e.as_dict() | {"strategy_name": STRATEGIES.get(e.strategy, (e.strategy,))[0]}
        for e in events]}


@router.post("/alerts/events/read")
async def mark_alert_events_read(session: Session):
    await session.execute(update(AlertEvent).where(AlertEvent.read.is_(False)).values(read=True))
    await session.commit()
    return {"unread": 0}


@router.post("/alerts", status_code=201)
async def add_alert(body: AlertIn, session: Session):
    symbol = body.symbol.strip().upper()
    errors = []
    if body.strategy not in STRATEGIES:
        errors.append(f"Unknown strategy. Options: {', '.join(STRATEGIES)}")
    if error := await instruments.symbol_error(session, symbol):
        errors.append(error)
    if body.timeframe not in ALERT_TIMEFRAMES:
        errors.append(f"Time frame must be one of: {', '.join(ALERT_TIMEFRAMES)}")
    if errors:
        raise HTTPException(422, {"errors": errors})
    duplicate = await session.scalar(select(AlertRule).where(
        AlertRule.strategy == body.strategy, AlertRule.symbol == symbol,
        AlertRule.timeframe == body.timeframe))
    if duplicate:
        raise HTTPException(409, f"An alert for {symbol} · {body.timeframe} with this strategy "
                                 f"already exists (#{duplicate.id}).")
    rule = AlertRule(strategy=body.strategy, symbol=symbol, timeframe=body.timeframe)
    session.add(rule)
    await session.commit()
    return _alert_out(rule)


@router.post("/alerts/{alert_id}/toggle")
async def toggle_alert(alert_id: int, session: Session):
    rule = await _get_alert(session, alert_id)
    rule.enabled = not rule.enabled
    await session.commit()
    return _alert_out(rule)


@router.delete("/alerts/{alert_id}", status_code=204)
async def delete_alert(alert_id: int, session: Session):
    rule = await _get_alert(session, alert_id)
    # Explicit, because SQLite doesn't enforce ON DELETE CASCADE by default.
    await session.execute(delete(AlertEvent).where(AlertEvent.rule_id == rule.id))
    await session.delete(rule)
    await session.commit()

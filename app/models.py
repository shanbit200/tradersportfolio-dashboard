from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class Backtest(Base):
    __tablename__ = "backtests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy: Mapped[str] = mapped_column(String(50))
    interval: Mapped[int] = mapped_column(Integer, default=5)
    symbols: Mapped[list] = mapped_column(JSON)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    equity: Mapped[list | None] = mapped_column(JSON, nullable=True)
    trades: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PaperOrder(Base):
    __tablename__ = "paper_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(30))
    side: Mapped[str] = mapped_column(String(4))  # BUY / SELL
    qty: Mapped[int] = mapped_column(Integer)
    entry: Mapped[float] = mapped_column(Float)
    stop: Mapped[float] = mapped_column(Float)
    target: Mapped[float] = mapped_column(Float)
    # PENDING -> FILLED -> CLOSED, or PENDING -> EXPIRED / CANCELLED
    status: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Fill details. Times are candle times in IST ("YYYY-MM-DDTHH:MM:SS").
    fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fill_time_ist: Mapped[str | None] = mapped_column(String(19), nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_time_ist: Mapped[str | None] = mapped_column(String(19), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(10), nullable=True)  # TARGET/STOP/EOD
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)  # for open P&L
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)  # after costs, when CLOSED
    review: Mapped[str | None] = mapped_column(String(30), nullable=True)  # journal tag


class JournalNote(Base):
    __tablename__ = "journal_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("paper_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AlertRule(Base):
    __tablename__ = "alert_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy: Mapped[str] = mapped_column(String(50))
    symbol: Mapped[str] = mapped_column(String(30))
    timeframe: Mapped[str] = mapped_column(String(10), default="5m")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Result of the most recent check (see app/alerts.py)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_candle_ist: Mapped[str | None] = mapped_column(String(19), nullable=True)
    last_note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class AlertEvent(Base):
    """A signal found for an alert rule. One per rule per signal candle."""

    __tablename__ = "alert_events"
    __table_args__ = (UniqueConstraint("rule_id", "signal_time_ist", name="uq_alert_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("alert_rules.id", ondelete="CASCADE"), index=True)
    strategy: Mapped[str] = mapped_column(String(50))
    symbol: Mapped[str] = mapped_column(String(30))
    timeframe: Mapped[str] = mapped_column(String(10))
    side: Mapped[str] = mapped_column(String(5))  # LONG / SHORT
    signal_time_ist: Mapped[str] = mapped_column(String(19))  # start of the confirming candle
    price: Mapped[float] = mapped_column(Float)  # close of the confirming candle
    stop: Mapped[float] = mapped_column(Float)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)  # sent to Telegram
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BrokerToken(Base):
    """Latest broker access token. Dhan tokens last 24h and are renewed by
    scripts.refresh_dhan_token, so the current one lives here rather than in a config var."""
    __tablename__ = "broker_tokens"

    broker: Mapped[str] = mapped_column(String(20), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(30))
    access_token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(20))  # "renewed"
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class Instrument(Base):
    """One NSE/BSE share. A company listed on both exchanges is stored once, as its NSE listing.

    Filled by app.instruments.refresh (nightly). Days are IST dates as "YYYY-MM-DD"."""
    __tablename__ = "instruments"

    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)  # BSE-only: "XYZ.BSE"
    name: Mapped[str] = mapped_column(String(200))
    exchange: Mapped[str] = mapped_column(String(3))
    security_id: Mapped[str] = mapped_column(String(20))
    isin: Mapped[str] = mapped_column(String(20), index=True)
    series: Mapped[str] = mapped_column(String(5))
    intraday: Mapped[bool] = mapped_column(Boolean, default=False)  # False: delivery only
    active: Mapped[bool] = mapped_column(Boolean, default=True)  # still in Dhan's list

    close: Mapped[float | None] = mapped_column(Float)
    close_day: Mapped[str | None] = mapped_column(String(10))
    prev_close: Mapped[float | None] = mapped_column(Float)
    prev_day: Mapped[str | None] = mapped_column(String(10))
    avg_volume: Mapped[float | None] = mapped_column(Float)  # ~20 sessions

    tracked: Mapped[bool] = mapped_column(Boolean, default=False)  # in the top N by turnover
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)  # added by a user

    @property
    def segment(self) -> str:
        return f"{self.exchange}_EQ"

    @property
    def turnover(self) -> float:
        return (self.avg_volume or 0) * (self.close or 0)

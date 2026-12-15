from datetime import UTC, datetime, timedelta

import httpx
import polars as pl

from app.db import SessionLocal
from app.main import app
from app.models import PaperOrder
from app.paper import simulate, to_ist
from app.storage import CandleStore

DAY = "2026-12-01"


def bars(*rows, day=DAY):
    """rows: (HH:MM, open, high, low, close)"""
    return pl.DataFrame(
        [(datetime.fromisoformat(f"{day}T{t}"), o, h, low, c, 1000.0) for t, o, h, low, c in rows],
        schema=["ts", "open", "high", "low", "close", "volume"], orient="row",
    )


def run(df, side="BUY", entry=100, stop=98, target=104, qty=10, placed="09:16", cost=0):
    return simulate(side=side, entry=entry, stop=stop, target=target, qty=qty,
                    placed_at_ist=datetime.fromisoformat(f"{DAY}T{placed}"), candles=df, cost=cost)


def test_buy_fills_then_hits_target():
    df = bars(("09:20", 101, 101.5, 99.8, 100.4), ("09:25", 100.4, 103, 100, 102.8),
              ("09:30", 102.8, 104.5, 102.5, 104.2))
    r = run(df, cost=40)
    assert (r.status, r.fill_price, r.exit_reason, r.exit_price) == ("CLOSED", 100, "TARGET", 104)
    assert r.pnl == 40 - 40  # (104-100)*10 - ₹40 cost
    assert r.fill_time == datetime.fromisoformat(f"{DAY}T09:20")


def test_candles_before_placement_are_ignored():
    df = bars(("09:15", 100, 100, 99, 99.5), ("09:20", 101, 102, 100.5, 101.5))
    assert run(df, placed="09:16").status == "PENDING"  # 09:15 bar is before placement


def test_buy_stop_checked_before_target_in_same_candle():
    df = bars(("09:20", 100.5, 100.8, 99.9, 100.2), ("09:25", 100.2, 105, 97, 101))
    r = run(df)
    assert (r.exit_reason, r.exit_price, r.pnl) == ("STOP", 98, -20)


def test_gap_through_stop_exits_at_open():
    df = bars(("09:20", 100.5, 100.8, 99.9, 100.2), ("09:25", 96, 97, 95, 96.5))
    r = run(df)
    assert (r.exit_reason, r.exit_price) == ("STOP", 96)


def test_limit_fills_at_better_open():
    df = bars(("09:20", 99, 99.5, 98.5, 99.2))
    r = run(df)
    assert (r.status, r.fill_price) == ("FILLED", 99)  # session not over: still open
    assert r.last_price == 99.2


def test_square_off_at_1515():
    df = bars(("09:20", 100, 100.5, 99.5, 100.2), ("15:10", 101, 101.5, 100.8, 101.2),
              ("15:15", 101.2, 101.6, 101, 101.4))
    r = run(df)
    assert (r.exit_reason, r.exit_price, r.pnl) == ("EOD", 101.4, 14.0)


def test_unfilled_order_expires_at_session_end():
    df = bars(("09:20", 101, 102, 100.5, 101.5), ("15:15", 101.5, 102, 101, 101.8))
    assert run(df).status == "EXPIRED"
    assert run(df.head(1)).status == "PENDING"  # session still in progress


def test_sell_order_mirrors_buy():
    df = bars(("09:20", 99, 100.3, 98.8, 100.1), ("09:25", 100.1, 100.2, 95.5, 95.8))
    r = run(df, side="SELL", entry=100, stop=102, target=96)
    assert (r.fill_price, r.exit_reason, r.exit_price, r.pnl) == (100, "TARGET", 96, 40)


def test_to_ist_handles_naive_utc():
    assert to_ist(datetime(2026, 12, 1, 3, 46)) == datetime(2026, 12, 1, 9, 16)
    assert to_ist(datetime(2026, 12, 1, 3, 46, tzinfo=UTC)) == datetime(2026, 12, 1, 9, 16)


async def test_process_endpoint_updates_orders_and_summary():
    CandleStore().write("PAPERTEST", 5, bars(
        ("09:20", 805, 806, 802.9, 803.5), ("09:25", 803.5, 813.8, 803, 813.5)))
    placed_utc = datetime.fromisoformat(f"{DAY}T09:16") - timedelta(hours=5, minutes=30)
    async with SessionLocal() as s:
        s.add(PaperOrder(symbol="PAPERTEST", side="BUY", qty=10, entry=803, stop=799, target=813,
                         created_at=placed_utc.replace(tzinfo=UTC)))
        s.add(PaperOrder(symbol="PAPERTEST", side="BUY", qty=10, entry=700, stop=690, target=720,
                         created_at=placed_utc.replace(tzinfo=UTC)))
        await s.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = (await c.post("/api/paper/process")).json()
        assert r["changed"] == 1
        summary = r["summary"]
        assert summary["realized_pnl"] == (813 - 803) * 10 - 40
        assert summary["balance"] == 100_000 + 60
        assert (summary["pending"], summary["closed_trades"]) == (1, 1)

        history = (await c.get("/api/paper/orders", params={"view": "history"})).json()
        assert [(o["status"], o["exit_reason"]) for o in history] == [("CLOSED", "TARGET")]
        active = (await c.get("/api/paper/orders")).json()
        assert [o["status"] for o in active] == ["PENDING"]

        closed_id = history[0]["id"]
        assert (await c.post(f"/api/paper/orders/{closed_id}/cancel")).status_code == 409
        assert (await c.post(f"/api/paper/orders/{active[0]['id']}/cancel")).status_code == 200

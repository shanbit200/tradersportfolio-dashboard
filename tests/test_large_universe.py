"""Parallel sync, rate limiting, and backtests over many shares."""

import asyncio
import json
import math
import time
from datetime import datetime, timedelta

import httpx
import polars as pl
import pytest
from httpx import ASGITransport, AsyncClient

from app import dhan, jobs
from app.backtest.engine import BacktestConfig, Trade, _take_while_slots_free, run_backtest
from app.config import Settings
from app.db import SessionLocal
from app.dhan import DhanAuthError, DhanClient, DhanError, DhanThrottled, RateLimiter
from app.main import app
from app.models import Instrument
from app.storage import CandleStore
from scripts import sync_candles
from scripts.sync_candles import Target
from tests.test_instruments import STATE, row


def make_client(handler):
    http = httpx.AsyncClient(base_url="https://dhan.test", transport=httpx.MockTransport(handler))
    return DhanClient(Settings(_env_file=None, dhan_client_id="1", dhan_access_token="t"), http=http)


@pytest.fixture(autouse=True)
def fast_limits(monkeypatch):
    monkeypatch.setattr(dhan, "DATA_LIMIT", RateLimiter(0, 5))
    monkeypatch.setattr(dhan, "QUOTE_LIMIT", RateLimiter(0, 1))
    monkeypatch.setattr(dhan, "PAUSES", (0.02,) * 5)


async def test_rate_limiter_spaces_requests():
    limit, t = RateLimiter(0.05, 1), time.monotonic()
    for _ in range(4):
        await limit.wait()
    assert time.monotonic() - t >= 0.15


async def test_quotes_are_split_into_thousands_and_retried_when_throttled():
    sizes = []

    def handler(request):
        body = json.loads(request.content)
        if len(sizes) == 1:
            sizes.append("429")
            return httpx.Response(429, json={"data": {"805": "Too many requests"}})
        sizes.append(sum(len(v) for v in body.values()))
        return httpx.Response(200, json={"data": {seg: {str(i): {"last_price": 1} for i in ids}
                                                  for seg, ids in body.items()}})
    out = await make_client(handler).quotes(
        {"NSE_EQ": [str(i) for i in range(1500)], "BSE_EQ": [str(i) for i in range(700)]})
    assert sizes == [1000, "429", 1000, 200]
    assert len(out["NSE_EQ"]) == 1500 and len(out["BSE_EQ"]) == 700


async def test_stops_when_pausing_does_not_help():
    calls = []

    def refuse(request):
        calls.append(1)
        return httpx.Response(429, json={"errorCode": "DH-904"})
    c = make_client(refuse)
    with pytest.raises(DhanThrottled, match="about an hour"):
        await c.daily("1", "NSE_EQ", "EQUITY", datetime(2026, 12, 1), datetime(2026, 12, 2))
    assert len(calls) == 6  # the first, then one after each of five pauses


async def test_one_burst_of_refusals_causes_one_pause(monkeypatch):
    """Eight workers refused together must not use up all the pauses."""
    pauses = []

    class Counted(tuple):
        def __getitem__(self, i):
            pauses.append(i)
            return tuple.__getitem__(self, i)
    monkeypatch.setattr(dhan, "PAUSES", Counted((0.02,) * 5))
    state = {"refused": 0}

    async def handler(request):
        refuse = state["refused"] < 8
        state["refused"] += refuse
        await asyncio.sleep(0.005)  # all eight are in flight together
        return httpx.Response(429 if refuse else 200, json={})
    c = make_client(handler)
    await asyncio.gather(*(c.daily(str(n), "NSE_EQ", "EQUITY", datetime(2026, 12, 1),
                                   datetime(2026, 12, 2)) for n in range(8)))
    assert state["refused"] == 8 and len(pauses) == 1


async def test_sync_stops_asking_once_throttled(monkeypatch):
    asked = []

    class Fake:
        def __init__(self, **kw):
            pass

        async def intraday(self, sid, *a):
            asked.append(sid)
            raise DhanThrottled("limit")

        async def aclose(self):
            pass
    monkeypatch.setattr(sync_candles, "DhanClient", Fake)
    failed = await sync_candles.sync(5, [Target(f"T{n}", str(n), "NSE_EQ") for n in range(40)], 30, "t")
    assert len(failed) == 40 and len(asked) <= sync_candles.WORKERS


async def test_sync_uses_exchange_and_survives_one_bad_share(monkeypatch):
    seen = []

    class Fake:
        def __init__(self, **kw):
            pass

        async def intraday(self, sid, interval, start, end, segment):
            seen.append((sid, segment))
            if sid == "2":
                raise DhanError("boom")
            return _bars()

        async def aclose(self):
            pass
    monkeypatch.setattr(sync_candles, "DhanClient", Fake)
    failed = await sync_candles.sync(5, [Target("SYNCA", "1", "NSE_EQ"), Target("SYNCB.BSE", "2", "BSE_EQ"),
                                         Target("M&M", "3", "NSE_EQ")], 30, "t")
    assert failed == ["SYNCB.BSE"] and ("2", "BSE_EQ") in seen
    assert CandleStore().read("M&M", 5).height == 2

    class Rejected(Fake):
        async def intraday(self, *a):
            raise DhanAuthError("token")
    monkeypatch.setattr(sync_candles, "DhanClient", Rejected)
    with pytest.raises(DhanAuthError):
        await sync_candles.sync(5, [Target("SYNCA", "1", "NSE_EQ")] * 3, 30, "t")


def _bars():
    ts = datetime(2026, 12, 15, 9, 15)
    return pl.DataFrame({"ts": [ts, ts + timedelta(minutes=5)], "open": [1.0, 1], "high": [1.0, 1],
                         "low": [1.0, 1], "close": [1.0, 1], "volume": [1.0, 1]})


async def test_targets_are_top_pinned_watchlist_and_in_use():
    async with SessionLocal() as s:
        s.add_all([Instrument(**row("TOP", "1", tracked=True) | STATE),
                   Instrument(**row("PIN", "2", pinned=True) | STATE),
                   Instrument(**row("SBIN", "3") | STATE), Instrument(**row("OTHER", "4") | STATE)])
        await s.commit()
    names = {t.symbol for t in await sync_candles.pick_targets([], False, "t")}
    assert names == {"TOP", "PIN", "SBIN"}


def trade(symbol, entry, exit_):
    return Trade(symbol, "LONG", f"2026-12-15T{entry}", f"2026-12-15T{exit_}", 1, 1, 1, 1, 1, "EOD", 0)


def test_signals_are_skipped_while_slots_are_full():
    got = _take_while_slots_free([
        trade("A", "09:30", "10:00"), trade("B", "09:30", "11:00"), trade("C", "09:30", "09:40"),
        trade("D", "10:00", "10:30"), trade("E", "10:05", "10:30")], 2)
    assert [t.symbol for t in got] == ["A", "B", "E"]  # D starts in the candle A exits in


def test_streamed_backtest_matches_loading_everything():
    data = {}
    for name in ("BTA", "BTB", "BTC"):
        data[name] = _wave(name)
        CandleStore().write(name, 5, data[name])
    whole = run_backtest(data, BacktestConfig(strategy="ema_crossover", cost_per_trade=40, max_positions=3))
    done = []
    streamed = jobs._load_and_run("ema_crossover", 5, ["BTA", "MISSING", "BTB", "BTC"], {}, done.append)
    assert done == [1, 2, 3, 4]
    assert streamed["metrics"].pop("stocks_tested") == 3
    assert streamed == whole and whole["metrics"]["trades"] > 0


def _wave(name):
    rows = []
    for d in (14, 15):
        for k in range(75):
            c = 100 + 3 * math.sin(k / 6 + len(name))
            rows.append((datetime(2026, 12, d, 9, 15) + timedelta(minutes=5 * k), c, c + .3, c - .3, c, 1000.0))
    return pl.DataFrame(rows, schema=["ts", "open", "high", "low", "close", "volume"], orient="row")


async def test_backtest_on_top_shares_and_order_validation():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/backtests", json={"top": 50})).status_code == 409
        async with SessionLocal() as s:
            s.add_all([Instrument(**row("TOP", "1", tracked=True) | STATE),
                       Instrument(**row("SLOW", "2", series="BE", intraday=False) | STATE)])
            await s.commit()
        order = {"side": "BUY", "qty": 1, "entry": 100, "stop": 99, "target": 102}
        ok = await c.post("/api/paper/orders", json=order | {"symbol": "top"})
        assert ok.status_code == 201 and ok.json()["symbol"] == "TOP"
        slow = await c.post("/api/paper/orders", json=order | {"symbol": "SLOW"})
        assert "delivery-only" in slow.text
        assert "not a listed" in (await c.post("/api/paper/orders", json=order | {"symbol": "NOPE"})).text

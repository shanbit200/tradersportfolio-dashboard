from datetime import date, datetime

import polars as pl
import pytest
from sqlalchemy import select

from app import instruments
from app.db import SessionLocal
from app.instruments import (
    IST,
    history_state,
    parse_master,
    rank,
    roll_close,
    save_closes,
    save_master,
)
from app.models import Instrument

HEADER = "EXCH_ID,SEGMENT,SECURITY_ID,ISIN,INSTRUMENT,INSTRUMENT_TYPE,UNDERLYING_SYMBOL,DISPLAY_NAME,SERIES"


def daily_frame(rows):
    return pl.DataFrame({"ts": [datetime.fromisoformat(d) for d, _, _ in rows],
                         "close": [c for _, c, _ in rows], "volume": [v for _, _, v in rows]})


def master(*lines):
    return "\n".join([HEADER, *lines]).encode()


def test_master_merges_exchanges_by_isin():
    rows = {r["symbol"]: r for r in parse_master(master(
        "BSE,E,500112,INE062A01020,EQUITY,ES,SBIN,State Bank,A",
        "NSE,E,3045,INE062A01020,EQUITY,ES,SBIN,State Bank,EQ",
        "BSE,E,999,INE000000001,EQUITY,ES,SBIN,Different Company,X",  # same symbol, other ISIN
        "NSE,E,50,INE000000002,EQUITY,ES,SLOWCO,Slow Co,BE",
        "NSE,E,60,INF000000003,EQUITY,ETF,NIFTYBEES,An ETF,EQ",
        "NSE,D,70,INE000000004,FUTSTK,ES,SBIN,A Future,XX"))}
    assert set(rows) == {"SBIN", "SBIN.BSE", "SLOWCO"}
    assert (rows["SBIN"]["exchange"], rows["SBIN"]["security_id"]) == ("NSE", "3045")
    assert rows["SBIN.BSE"]["intraday"] and not rows["SLOWCO"]["intraday"]


def row(symbol, sid, **kw):
    return {"symbol": symbol, "name": symbol, "exchange": "NSE", "security_id": sid,
            "isin": f"INE{sid}", "series": "EQ", "intraday": True, "active": True} | kw


async def test_save_master_adds_updates_and_deactivates(monkeypatch):
    monkeypatch.setattr(instruments, "MIN_EXPECTED_SHARES", 1)
    async with SessionLocal() as s:
        await save_master(s, [row("A", "1"), row("B", "2")])
        (await s.get(Instrument, "A")).pinned = True
        await s.commit()
        r = await save_master(s, [row("A", "1", series="BE", intraday=False), row("C", "3")])
        assert (r["new"], r["changed"], r["removed"]) == (1, 1, 1)
        a, b = await s.get(Instrument, "A"), await s.get(Instrument, "B")
        assert (a.series, a.pinned, b.active) == ("BE", True, False)
        monkeypatch.setattr(instruments, "MIN_EXPECTED_SHARES", 3000)
        with pytest.raises(instruments.DhanError, match="only 1 shares"):
            await save_master(s, [row("A", "1")])


def test_history_and_rolling_closes():
    st = history_state(daily_frame([("2026-12-11", 10.0, 100), ("2026-12-14", 11.0, 300),
                                    ("2026-12-15", 12.0, 50)]), "2026-12-15")
    assert st == {"close": 11.0, "close_day": "2026-12-14", "prev_close": 10.0,
                  "prev_day": "2026-12-11", "avg_volume": 200.0}
    q = {"last_price": 12.5, "volume": 600, "last_trade_time": "15/12/2026 15:59:00"}
    new = roll_close(st, q)
    assert (new["close"], new["prev_close"], new["avg_volume"]) == (12.5, 11.0, 220.0)
    assert roll_close(new, q) == new  # running twice changes nothing


class FakeDhan:
    def __init__(self, quotes, history):
        self._quotes, self._history, self.asked = quotes, history, []

    async def quotes(self, by_segment):
        return {"NSE_EQ": self._quotes}

    async def daily(self, sid, seg, inst, start, end):
        if seg == "IDX_I":
            return daily_frame([("2026-12-11", 1.0, 1), ("2026-12-14", 1.0, 1)])
        self.asked.append(sid)
        return daily_frame(self._history[sid])


def traded(price, volume=100, when="15/12/2026 15:59:00"):
    return {"last_price": price, "volume": volume, "last_trade_time": when}


async def seed(*rows):
    async with SessionLocal() as s:
        s.add_all([Instrument(**r) for r in rows])
        await s.commit()


STATE = {"close": 100.0, "close_day": "2026-12-14", "prev_close": 99.0, "prev_day": "2026-12-11",
         "avg_volume": 100.0}


async def closes(dhan, hour=16):
    async with SessionLocal() as s:
        await save_closes(s, dhan, datetime(2026, 12, 15, hour, 30, tzinfo=IST), log=lambda m: None)
    async with SessionLocal() as s:
        return {i.symbol: i for i in (await s.scalars(select(Instrument))).all()}


async def test_closes_saved_and_history_only_where_needed():
    await seed(row("KNOWN", "1") | STATE, row("NEW", "2"), row("SPLIT", "3") | STATE,
               row("DEAD", "4"))
    dhan = FakeDhan({"1": traded(101), "2": traded(50), "3": traded(51),
                     "4": traded(9, when="01/01/2026 10:00:00")},
                    {"2": [("2026-12-14", 49.0, 10)], "3": [("2026-12-14", 50.0, 200)]})
    out = await closes(dhan)
    assert sorted(dhan.asked) == ["2", "3"]  # no history, and a 49% "fall" that is a split
    assert (out["KNOWN"].close, out["KNOWN"].prev_close) == (101, 100)
    assert (out["NEW"].close, out["NEW"].prev_close) == (50, 49)
    assert (out["SPLIT"].close, out["SPLIT"].prev_close) == (51, 50)
    assert out["DEAD"].close is None


async def test_unfinished_session_is_not_saved_as_a_close():
    await seed(row("KNOWN", "1") | STATE)
    out = await closes(FakeDhan({"1": traded(101, when="15/12/2026 11:00:00")}, {}), hour=11)
    assert out["KNOWN"].close == 100


async def test_missed_nights_reload_history():
    await seed(row("KNOWN", "1") | STATE | {"close_day": "2026-12-10"})
    dhan = FakeDhan({"1": traded(101)}, {"1": [("2026-12-14", 100.5, 10)]})
    out = await closes(dhan)
    assert dhan.asked == ["1"] and out["KNOWN"].prev_close == 100.5


async def test_rank_picks_most_traded_intraday_shares():
    live = STATE | {"close_day": "2026-12-15"}
    await seed(row("BIG", "1") | live | {"avg_volume": 900.0}, row("MID", "2") | live | {"avg_volume": 500.0},
               row("LOW", "3") | live | {"tracked": True},
               row("NOINTRA", "4", intraday=False) | live | {"avg_volume": 9e9},
               row("HALTED", "5") | live | {"avg_volume": 9e9, "close_day": "2026-11-01"})
    async with SessionLocal() as s:
        assert await rank(s, 2, date(2026, 12, 15)) == 2
        assert await instruments.top_symbols(s, 10) == ["BIG", "MID"]


async def test_no_connection_is_held_while_downloading_and_batches_are_kept(monkeypatch):
    """Neon closes connections left open during the 20-minute first load."""
    monkeypatch.setattr(instruments, "HISTORY_BATCH", 2)
    await seed(*[row(f"S{n}", str(n)) for n in range(1, 5)])
    async with SessionLocal() as s:
        class Dhan(FakeDhan):
            async def daily(self, sid, *a):
                assert not s.in_transaction()
                if len(self.asked) == 3:
                    raise instruments.DhanAuthError("token died")
                return await super().daily(sid, *a)
        dhan = Dhan({str(n): traded(10) for n in range(1, 5)},
                    {str(n): [("2026-12-14", 9.0, 1)] for n in range(1, 5)})
        with pytest.raises(instruments.DhanAuthError):
            await save_closes(s, dhan, datetime(2026, 12, 15, 16, 30, tzinfo=IST), log=lambda m: None)
    async with SessionLocal() as s:
        done = [i.symbol for i in (await s.scalars(select(Instrument))).all() if i.close]
    assert len(done) == 2  # the first batch survived

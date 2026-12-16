from datetime import datetime
from typing import ClassVar

import pytest
from httpx import ASGITransport, AsyncClient

from app import quotes
from app.db import SessionLocal
from app.dhan import DhanAuthError
from app.main import app
from app.models import Instrument

IST = quotes.IST
EVENING = datetime(2026, 12, 15, 20, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def clean_caches(monkeypatch):
    quotes.reset_caches()
    monkeypatch.setattr(quotes, "now_ist", lambda: EVENING)
    yield
    quotes.reset_caches()


def share(symbol, sid, **kw):
    base = {"name": symbol.title(), "exchange": "NSE", "isin": f"INE{sid}", "series": "EQ",
            "intraday": True, "active": True, "tracked": False, "pinned": False,
            "close": 100.0, "close_day": "2026-12-14", "prev_close": 99.0,
            "prev_day": "2026-12-11", "avg_volume": 1000.0}
    return Instrument(symbol=symbol, security_id=sid, **base | kw)


def quote(price, volume=1000, when="15/12/2026 15:58:23"):
    return {"last_price": price, "volume": volume, "last_trade_time": when}


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def test_session_fraction_and_market_hours():
    def at(h, m, day=15):
        return datetime(2026, 12, day, h, m, tzinfo=IST)  # the 15th is a Tuesday
    assert quotes.session_fraction(at(9, 20)) == 15 / 375        # floor for the first minutes
    assert round(quotes.session_fraction(at(12, 22)), 3) == 0.499
    assert quotes.session_fraction(at(18, 0)) == 1.0
    assert quotes.market_open(at(10, 0)) and not quotes.market_open(at(15, 30))
    assert not quotes.market_open(at(11, 0, day=19))  # Saturday


def test_change_uses_the_session_before_the_last_trade():
    s = share("SBIN", "3045", close=1127.1, avg_volume=10e6)
    r = quotes.stock_row(s, quote(1119.4, 4e6), datetime(2026, 12, 15, 12, 22, 30, tzinfo=IST))
    assert r["change_pct"] == -0.68 and r["rvol"] == 0.8  # half the day, so half the average
    # After the nightly run has saved today's close, the base is the one before it.
    s.close, s.close_day, s.prev_close, s.prev_day = 1119.4, "2026-12-15", 1127.1, "2026-12-14"
    assert quotes.stock_row(s, quote(1119.4), EVENING)["change_pct"] == -0.68


def test_dormant_shares_are_hidden_and_old_closes_give_no_change():
    s = share("OLD", "1")
    assert quotes.stock_row(s, quote(5, when="01/10/2026 10:00:00"), EVENING) is None
    assert quotes.stock_row(s, {}, EVENING) is None
    assert quotes.stock_row(s, quote(110), EVENING, current=False)["change_pct"] is None
    assert quotes.closes_are_current([s], {"close_day": "2026-12-14"})
    assert not quotes.closes_are_current([s], {"close_day": "2026-12-15"})


class FakeDhan:
    prices: ClassVar = {"NSE_EQ": {"3045": quote(1119.4, 8577712), "4963": quote(1667.5),
                         "7": quote(50, 5_000_000)},
              "BSE_EQ": {"500": quote(20, 10)}, "IDX_I": {"13": {"last_price": 25900.6}}}

    def __init__(self, *args, **kwargs):
        pass

    async def daily(self, sid, seg, inst, start, end):
        from tests.test_instruments import daily_frame
        return daily_frame([("2026-12-14", 25931.5, 1.0)])

    async def quotes(self, instruments):
        return {seg: {i: q for i, q in self.prices[seg].items() if i in ids}
                for seg, ids in instruments.items()}

    async def aclose(self):
        pass


async def add_shares():
    async with SessionLocal() as s:
        s.add_all([share("SBIN", "3045", close=1127.1), share("ICICIBANK", "4963"),
                   share("SMALLCO", "7", series="BE", intraday=False, name="Small Company"),
                   share("ONLYB.BSE", "500", exchange="BSE", series="X", name="Only On BSE")])
        await s.commit()


async def test_watchlist_quotes(monkeypatch):
    monkeypatch.setattr(quotes, "DhanClient", FakeDhan)
    await add_shares()
    async with client() as c:
        body = (await c.get("/api/market/quotes")).json()
    assert set(body["stocks"]) == {"SBIN", "ICICIBANK"}  # only the watchlist
    assert body["stocks"]["SBIN"]["ltp"] == 1119.4 and body["stocks"]["SBIN"]["change_pct"] == -0.68
    assert body["indices"][0] == {"name": "NIFTY 50", "ltp": 25900.6, "prev_close": 25931.5,
                                  "change_pct": -0.12}
    assert body["market_open"] is False and body["last_trade"] == "2026-12-15T15:58:23"


async def test_scanner_filters_sorts_searches_and_pages(monkeypatch):
    monkeypatch.setattr(quotes, "DhanClient", FakeDhan)
    await add_shares()
    async with client() as c:
        async def names(**q):
            r = (await c.get("/api/market/stocks", params=q)).json()
            return [x["symbol"] for x in r["rows"]], r["total"]
        everything = (await c.get("/api/market/stocks")).json()
        assert everything["total"] == 4
        assert everything["summary"] == {"stocks": 4, "nse": 3, "bse_only": 1, "up": 1,
                                         "down": 3, "with_candles": 2}
        assert (await names())[0][0] == "SBIN"  # highest traded value first
        assert await names(exchange="BSE") == (["ONLYB.BSE"], 1)
        assert await names(search="small comp") == (["SMALLCO"], 1)
        assert (await names(intraday=True))[1] == 3
        assert (await names(sort="change_pct", desc=False))[0][0] == "ONLYB.BSE"
        assert await names(size=1, page=2, sort="symbol", desc=False) == (["ONLYB.BSE"], 4)


async def test_pinning_a_share(monkeypatch):
    monkeypatch.setattr(quotes, "DhanClient", FakeDhan)
    await add_shares()
    async with client() as c:
        assert (await c.get("/api/market/stocks?candles=true")).json()["total"] == 2
        assert (await c.put("/api/market/stocks/smallco/pin")).json()["pinned"] is True
        assert (await c.get("/api/market/stocks?candles=true")).json()["total"] == 3
        assert (await c.delete("/api/market/stocks/SMALLCO/pin")).json()["pinned"] is False
        assert (await c.put("/api/market/stocks/NOPE/pin")).status_code == 404


async def test_quotes_errors(monkeypatch):
    class NoToken(FakeDhan):
        def __init__(self, *a, **k):
            raise DhanAuthError("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
    monkeypatch.setattr(quotes, "DhanClient", NoToken)
    async with client() as c:
        r = await c.get("/api/market/stocks")
        assert r.status_code == 502 and "refresh_universe" in r.json()["detail"]
        await add_shares()
        r = await c.get("/api/market/quotes")
        assert r.status_code == 503 and "DHAN_CLIENT_ID" in r.json()["detail"]

from datetime import date, datetime

import polars as pl
from httpx import ASGITransport, AsyncClient

from app import quotes
from app.dhan import DhanAuthError
from app.main import app

IST = quotes.IST


def daily_frame(rows):
    return pl.DataFrame({"ts": [datetime.fromisoformat(d) for d, _, _ in rows],
                         "close": [c for _, c, _ in rows], "volume": [v for _, _, v in rows]})


def test_daily_stats_uses_session_before_today():
    df = daily_frame([("2026-12-11", 1120.0, 9e6), ("2026-12-14", 1127.1, 11e6),
                      ("2026-12-15", 1119.4, 8e6)])  # today's partial bar must be ignored
    st = quotes.daily_stats(df, date(2026, 12, 15))
    assert st == {"prev_close": 1127.1, "prev_day": "2026-12-14", "avg_volume": 10e6}
    assert quotes.daily_stats(df, date(2026, 12, 11)) is None


def test_session_fraction_and_market_hours():
    at = lambda h, m: datetime(2026, 12, 15, h, m, tzinfo=IST)
    assert quotes.session_fraction(at(9, 20)) == 15 / 375        # floor for the first minutes
    assert round(quotes.session_fraction(at(12, 22)), 3) == 0.499
    assert quotes.session_fraction(at(18, 0)) == 1.0
    assert quotes.market_open(at(10, 0)) and not quotes.market_open(at(15, 30))
    assert not quotes.market_open(datetime(2026, 12, 19, 11, 0, tzinfo=IST))  # Saturday


def test_row_computes_change_and_time_scaled_rvol():
    stats = {"prev_close": 1127.1, "prev_day": "2026-12-14", "avg_volume": 10e6}
    r = quotes._row(1119.4, stats, 4e6, 0.5)
    assert r["change_pct"] == -0.68 and r["rvol"] == 0.8
    assert quotes._row(None, None, None, 1.0)["change_pct"] is None


class FakeDhan:
    def __init__(self, *args, **kwargs):
        pass

    async def security_ids(self, symbols):
        return {"ICICIBANK": "4963", "SBIN": "3045"}

    async def daily(self, sid, seg, inst, start, end):
        close = {"3045": 1127.1, "4963": 1678.4, "13": 25931.5}.get(sid, 100.0)
        return daily_frame([("2026-12-14", close, 10e6)])

    async def quotes(self, instruments):
        assert instruments["NSE_EQ"] == ["4963", "3045"]
        return {"NSE_EQ": {"3045": {"last_price": 1119.4, "volume": 8577712,
                                    "last_trade_time": "15/12/2026 15:58:23"},
                           "4963": {"last_price": 1667.5, "volume": 1}},
                "IDX_I": {"13": {"last_price": 25900.6}}}

    async def aclose(self):
        pass


async def test_quotes_endpoint(monkeypatch):
    monkeypatch.setattr(quotes, "DhanClient", FakeDhan)
    monkeypatch.setattr(quotes, "now_ist", lambda: datetime(2026, 12, 15, 20, 0, tzinfo=IST))
    monkeypatch.setitem(quotes._cache, "data", None)
    monkeypatch.setattr(quotes, "_ids", {})
    monkeypatch.setattr(quotes, "_daily", {"day": None, "stats": {}})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        body = (await c.get("/api/market/quotes")).json()
    sbin = body["stocks"]["SBIN"]
    assert sbin["ltp"] == 1119.4 and sbin["change_pct"] == -0.68 and sbin["prev_close"] == 1127.1
    assert body["indices"][0] == {"name": "NIFTY 50", "ltp": 25900.6, "prev_close": 25931.5,
                                  "change_pct": -0.12, "volume": None, "rvol": None,
                                  "prev_day": "2026-12-14"}
    assert body["market_open"] is False and body["last_trade"] == "2026-12-15T15:58:23"


async def test_quotes_endpoint_reports_missing_token(monkeypatch):
    class NoToken(FakeDhan):
        def __init__(self, *a, **k):
            raise DhanAuthError("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
    monkeypatch.setattr(quotes, "DhanClient", NoToken)
    monkeypatch.setitem(quotes._cache, "data", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/market/quotes")
    assert r.status_code == 503 and "DHAN_CLIENT_ID" in r.json()["detail"]

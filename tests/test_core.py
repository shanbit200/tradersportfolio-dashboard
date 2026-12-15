from datetime import datetime

import polars as pl

from app.backtest.engine import BacktestConfig, run_backtest
from app.db import normalize_db_url
from app.risk import OpenPosition, inr, position_size, validate_order
from scripts.seed_sample_candles import synthetic


def test_neon_url_is_normalised_for_asyncpg():
    url, args = normalize_db_url(
        "postgresql://u:p@ep-x-pooler.us-east-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    )
    assert url.startswith("postgresql+asyncpg://")
    assert "sslmode" not in url and "channel_binding" not in url
    assert "prepared_statement_cache_size=0" in url
    assert args["ssl"] == "require" and args["statement_cache_size"] == 0


def test_sqlite_url_untouched():
    assert normalize_db_url("sqlite+aiosqlite:///x.db") == ("sqlite+aiosqlite:///x.db", {})


def test_position_size_matches_mockup_calculator():
    # ₹1,00,000 capital, 0.5% risk, entry 500, stop 495 -> 100 shares
    assert position_size(100_000, 0.5, 500, 495) == 100
    assert position_size(100_000, 0.5, 500, 500) == 0


def test_order_validation():
    ok = {"side": "BUY", "entry": 100, "stop": 99, "target": 102, "qty": 10, "open_positions": [],
              "capital": 100_000, "max_trade_risk": 500, "max_open_orders": 3}
    assert validate_order(**ok) == []
    assert validate_order(**ok | {"stop": 101})  # wrong direction
    assert validate_order(**ok | {"qty": 1000})  # risk > ₹500
    full = [OpenPosition(10, 1)] * 3
    assert validate_order(**ok | {"open_positions": full})


def _day(rows):
    return pl.DataFrame(rows, schema=["ts", "open", "high", "low", "close", "volume"], orient="row")


def test_orb_long_hits_target():
    d = "2026-12-01 "
    t = lambda s: datetime.fromisoformat(d + s)
    candles = _day([
        (t("09:15"), 100, 101, 99, 100.5, 1000),
        (t("09:20"), 100.5, 101, 99.5, 100, 1000),
        (t("09:25"), 100, 100.8, 99.2, 100.2, 1000),
        (t("09:30"), 100.2, 101.6, 100.1, 101.5, 5000),  # breakout close above 101
        (t("09:35"), 101.5, 102, 101.3, 101.8, 1000),  # entry at 101.5 open
        (t("09:40"), 101.8, 106, 101.7, 105.5, 1000),  # target = 101.5 + 2*2.5 = 106.5, not reached
        (t("09:45"), 105.5, 107, 105, 106.8, 1000),  # target hit here
        (t("15:15"), 106.8, 107, 106, 106.5, 1000),
    ])
    res = run_backtest({"TEST": candles}, BacktestConfig(strategy="orb", slippage_pct=0,
                                                         cost_per_trade=0))
    (trade,) = res["trades"]
    assert trade["side"] == "LONG" and trade["entry"] == 101.5 and trade["stop"] == 99
    assert trade["result"] == "TARGET" and trade["exit"] == 106.5
    assert res["metrics"]["win_rate_pct"] == 100.0


def test_engine_runs_on_synthetic_data():
    candles = {s: synthetic(s, 30) for s in ("ICICIBANK", "SBIN")}
    for key in ("orb", "ema_crossover", "vwap_pullback"):
        res = run_backtest(candles, BacktestConfig(strategy=key))
        m = res["metrics"]
        assert m["trades"] == len(res["trades"]) and m["trades"] > 0
        assert len(res["equity"]) == m["trades"] + 1
        assert m["max_drawdown_pct"] <= 0


def test_inr_uses_indian_grouping():
    assert inr(1265025) == "₹12,65,025"
    assert inr(100000) == "₹1,00,000"
    assert inr(500) == "₹500"
    assert inr(6260, 2) == "₹6,260.00"
    assert inr(-1234567.5, 2) == "-₹12,34,567.50"

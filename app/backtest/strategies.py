"""Rule-based intraday entry signals.

Each strategy receives ONE trading day of candles (sorted, with indicator columns added by
``prepare``) and returns at most a few ``Signal``s. The engine handles entries, exits,
sizing and costs, so strategies stay small and easy to test.

To add a strategy: write a function with the same signature and register it in STRATEGIES.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import time

import polars as pl


@dataclass
class Signal:
    bar: int  # index of the bar whose CLOSE confirms the signal; entry is next bar's open
    side: str  # "LONG" | "SHORT"
    stop: float


StrategyFn = Callable[[pl.DataFrame, dict], list[Signal]]


def prepare(df: pl.DataFrame) -> pl.DataFrame:
    """Add indicators used by the strategies. Input spans many days for one symbol."""
    day = pl.col("ts").dt.date()
    typical = (pl.col("high") + pl.col("low") + pl.col("close")) / 3
    return df.sort("ts").with_columns(
        date=day,
        ema9=pl.col("close").ewm_mean(span=9, adjust=False),
        ema21=pl.col("close").ewm_mean(span=21, adjust=False),
        vwap=(typical * pl.col("volume")).cum_sum().over(day) / pl.col("volume").cum_sum().over(day),
        avg_vol=pl.col("volume").rolling_mean(window_size=20, min_samples=1),
    )


def opening_range_breakout(day: pl.DataFrame, p: dict) -> list[Signal]:
    minutes = int(p.get("opening_range_minutes", 15))
    min_rvol = float(p.get("min_rvol", 1.5))
    rows = day.to_dicts()
    cutoff = rows[0]["ts"].replace(hour=9, minute=15).timestamp() + minutes * 60
    rng = [r for r in rows if r["ts"].timestamp() < cutoff]
    if not rng:
        return []
    hi, lo = max(r["high"] for r in rng), min(r["low"] for r in rng)
    for i in range(len(rng), len(rows)):
        r = rows[i]
        if r["ts"].time() >= time(14, 30):
            break
        if r["volume"] < min_rvol * r["avg_vol"]:
            continue
        if r["close"] > hi:
            return [Signal(i, "LONG", lo)]
        if r["close"] < lo:
            return [Signal(i, "SHORT", hi)]
    return []


def ema_crossover(day: pl.DataFrame, p: dict) -> list[Signal]:
    rows = day.to_dicts()
    for i in range(1, len(rows)):
        r, prev = rows[i], rows[i - 1]
        if r["ts"].time() < time(9, 30) or r["ts"].time() >= time(14, 30):
            continue
        swing = rows[max(0, i - 5): i + 1]
        if prev["ema9"] <= prev["ema21"] and r["ema9"] > r["ema21"]:
            return [Signal(i, "LONG", min(x["low"] for x in swing))]
        if prev["ema9"] >= prev["ema21"] and r["ema9"] < r["ema21"]:
            return [Signal(i, "SHORT", max(x["high"] for x in swing))]
    return []


def vwap_pullback(day: pl.DataFrame, p: dict) -> list[Signal]:
    rows = day.to_dicts()
    for i in range(3, len(rows)):
        r = rows[i]
        if r["ts"].time() < time(9, 45) or r["ts"].time() >= time(14, 30):
            continue
        trend_up = all(x["close"] > x["vwap"] for x in rows[i - 3: i])
        trend_dn = all(x["close"] < x["vwap"] for x in rows[i - 3: i])
        if trend_up and r["low"] <= r["vwap"] < r["close"]:
            return [Signal(i, "LONG", r["low"])]
        if trend_dn and r["high"] >= r["vwap"] > r["close"]:
            return [Signal(i, "SHORT", r["high"])]
    return []


STRATEGIES: dict[str, tuple[str, StrategyFn]] = {
    "orb": ("Opening Range Breakout", opening_range_breakout),
    "ema_crossover": ("EMA Crossover", ema_crossover),
    "vwap_pullback": ("VWAP Pullback", vwap_pullback),
}

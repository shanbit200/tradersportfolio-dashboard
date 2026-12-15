"""Generate synthetic 5-minute candles so you can try backtests without a Dhan subscription.

    python -m scripts.seed_sample_candles --days 120
Data is random-walk noise: useful for wiring, meaningless for strategy evaluation.
"""

import argparse
import random
from datetime import date, datetime, time, timedelta

import polars as pl

from app.config import get_settings
from app.storage import CandleStore

BASE_PRICES = {"ICICIBANK": 1252.5, "RELIANCE": 1478.2, "INFY": 1834.6, "SBIN": 805.4,
               "TATASTEEL": 154.8, "HCLTECH": 1710.8, "MARUTI": 12486.0}


def synthetic(symbol: str, days: int, interval: int = 5, seed: int | None = None) -> pl.DataFrame:
    rng = random.Random(seed if seed is not None else symbol)
    price = BASE_PRICES.get(symbol, 1000.0)
    rows = []
    d = date.today() - timedelta(days=int(days * 1.45))
    produced = 0
    while produced < days:
        d += timedelta(days=1)
        if d.weekday() >= 5:
            continue
        produced += 1
        drift = rng.gauss(0, 0.0001)  # small daily bias, mostly noise
        t = datetime.combine(d, time(9, 15))
        price *= 1 + rng.gauss(0, 0.006)  # overnight gap
        while t.time() < time(15, 30):
            o = price
            c = o * (1 + drift + rng.gauss(0, 0.0025))
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.0012)))
            low = min(o, c) * (1 - abs(rng.gauss(0, 0.0012)))
            vol = rng.randint(20_000, 120_000) * (2.5 if t.time() < time(9, 45) else 1)
            rows.append((t, round(o, 2), round(h, 2), round(low, 2), round(c, 2), float(vol)))
            price = c
            t += timedelta(minutes=interval)
    return pl.DataFrame(rows, schema=["ts", "open", "high", "low", "close", "volume"], orient="row")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()
    store = CandleStore()
    for sym in get_settings().symbols:
        n = store.write(sym, 5, synthetic(sym, a.days))
        print(f"{sym}: {n} synthetic 5m candles -> {store.path(sym, 5)}")


if __name__ == "__main__":
    main()

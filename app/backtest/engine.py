"""Bar-by-bar intraday backtest engine.

Assumptions (deliberately conservative and simple):
- Entry at the OPEN of the bar after the signal bar.
- Stop/target checked on each later bar; if both are hit in the same bar, the STOP wins.
- Any open trade is closed at the close of the first bar at/after ``exit_time`` (MIS square-off).
- Position size = min(risk-based qty, capital/entry) using fixed starting capital, no leverage.
- A flat round-trip cost (brokerage + taxes estimate) plus percentage slippage per side.
"""

from dataclasses import asdict, dataclass, field
from datetime import time

import polars as pl

from app.backtest.strategies import STRATEGIES, prepare
from app.risk import position_size


@dataclass
class BacktestConfig:
    strategy: str = "orb"
    capital: float = 100_000
    risk_pct: float = 0.5
    reward_risk: float = 2.0
    cost_per_trade: float = 40.0
    slippage_pct: float = 0.02
    exit_time: time = time(15, 15)
    params: dict = field(default_factory=dict)


@dataclass
class Trade:
    symbol: str
    side: str
    entry_ts: str
    exit_ts: str
    entry: float
    exit: float
    stop: float
    target: float
    qty: int
    result: str  # TARGET | STOP | EOD
    pnl: float


def run_backtest(candles: dict[str, pl.DataFrame], cfg: BacktestConfig) -> dict:
    if cfg.strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{cfg.strategy}'. Options: {', '.join(STRATEGIES)}")
    strategy = STRATEGIES[cfg.strategy][1]
    slip = cfg.slippage_pct / 100
    trades: list[Trade] = []

    for symbol, raw in candles.items():
        if raw is None or raw.height == 0:
            continue
        df = prepare(raw)
        for (_,), day in df.group_by(["date"], maintain_order=True):
            rows = day.to_dicts()
            for sig in strategy(day, cfg.params):
                if sig.bar + 1 >= len(rows):
                    continue
                t = _simulate(symbol, rows, sig, cfg, slip)
                if t:
                    trades.append(t)

    trades.sort(key=lambda t: t.exit_ts)
    return _summarise(trades, cfg.capital)


def _simulate(symbol, rows, sig, cfg: BacktestConfig, slip: float) -> Trade | None:
    long = sig.side == "LONG"
    bar = rows[sig.bar + 1]
    entry = bar["open"] * (1 + slip if long else 1 - slip)
    risk_per_share = (entry - sig.stop) if long else (sig.stop - entry)
    if risk_per_share <= 0:
        return None  # gapped through the stop before entry
    target = entry + cfg.reward_risk * risk_per_share * (1 if long else -1)
    qty = position_size(cfg.capital, cfg.risk_pct, entry, sig.stop)
    if qty == 0:
        return None

    exit_px, result, exit_bar = rows[-1]["close"], "EOD", rows[-1]
    for r in rows[sig.bar + 1:]:
        hit_stop = r["low"] <= sig.stop if long else r["high"] >= sig.stop
        hit_target = r["high"] >= target if long else r["low"] <= target
        if hit_stop:
            exit_px, result, exit_bar = sig.stop, "STOP", r
            break
        if hit_target:
            exit_px, result, exit_bar = target, "TARGET", r
            break
        if r["ts"].time() >= cfg.exit_time:
            exit_px, result, exit_bar = r["close"], "EOD", r
            break

    exit_px *= (1 - slip) if long else (1 + slip)
    gross = (exit_px - entry) * qty * (1 if long else -1)
    return Trade(symbol, sig.side, bar["ts"].isoformat(), exit_bar["ts"].isoformat(),
                 round(entry, 2), round(exit_px, 2), round(sig.stop, 2), round(target, 2), qty,
                 result, round(gross - cfg.cost_per_trade, 2))


def _summarise(trades: list[Trade], capital: float) -> dict:
    equity, peak, max_dd = capital, capital, 0.0
    curve = [{"ts": None, "equity": capital}]
    for t in trades:
        equity += t.pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
        curve.append({"ts": t.exit_ts, "equity": round(equity, 2)})

    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl <= 0]
    gross_loss = -sum(losses)
    metrics = {
        "trades": len(trades),
        "net_pnl": round(equity - capital, 2),
        "net_return_pct": round((equity - capital) / capital * 100, 2),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "profit_factor": round(sum(wins) / gross_loss, 2) if gross_loss else None,
        "max_drawdown_pct": round(-max_dd * 100, 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
    }
    return {"metrics": metrics, "equity": curve, "trades": [asdict(t) for t in trades]}

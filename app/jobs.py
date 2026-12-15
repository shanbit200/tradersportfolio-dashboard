"""In-process background jobs.

A single Eco dyno can't afford a separate worker dyno (1,000 shared hours/month), so backtests
run inside the web process: the request returns immediately with a job id, the work runs in a
thread (keeping the event loop responsive), and the client polls GET /api/backtests/{id}.

Heroku restarts dynos daily and Eco dynos sleep after 30 min without traffic, so any job left
"running" at startup is marked failed. Client polling keeps the dyno awake during a run.
"""

import asyncio
from datetime import date, datetime

import polars as pl
from sqlalchemy import update

from app.backtest.engine import BacktestConfig, run_backtest
from app.config import get_settings
from app.db import SessionLocal
from app.models import Backtest, utcnow
from app.storage import CandleStore

_tasks: set[asyncio.Task] = set()


def submit(job_id: int) -> None:
    task = asyncio.create_task(_run(job_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def fail_stale_jobs() -> None:
    async with SessionLocal() as s:
        await s.execute(
            update(Backtest)
            .where(Backtest.status.in_(["queued", "running"]))
            .values(status="failed", error="Interrupted by dyno restart", finished_at=utcnow())
        )
        await s.commit()


def _load_and_run(strategy: str, interval: int, symbols: list[str], params: dict) -> dict:
    s = get_settings()
    store = CandleStore()
    start = _parse_date(params.get("from_date"))
    end = _parse_date(params.get("to_date"))
    candles: dict[str, pl.DataFrame] = {}
    for sym in symbols:
        df = store.read(sym, interval)
        if df is None:
            continue
        if start:
            df = df.filter(pl.col("ts") >= datetime.combine(start, datetime.min.time()))
        if end:
            df = df.filter(pl.col("ts") < datetime.combine(end, datetime.max.time()))
        candles[sym] = df
    if not candles:
        raise RuntimeError("No candle data found. Run scripts.sync_candles (or seed_sample_candles).")
    cfg = BacktestConfig(
        strategy=strategy,
        capital=float(params.get("capital", s.starting_capital)),
        risk_pct=float(params.get("risk_pct", s.risk_per_trade_pct)),
        reward_risk=float(params.get("reward_risk", 2.0)),
        cost_per_trade=float(params.get("cost_per_trade", 40.0)),
        slippage_pct=float(params.get("slippage_pct", 0.02)),
        params=params,
    )
    return run_backtest(candles, cfg)


def _parse_date(v) -> date | None:
    return date.fromisoformat(v) if v else None


async def _run(job_id: int) -> None:
    async with SessionLocal() as s:
        job = await s.get(Backtest, job_id)
        if job is None:
            return
        job.status = "running"
        await s.commit()
        try:
            result = await asyncio.to_thread(
                _load_and_run, job.strategy, job.interval, job.symbols, job.params or {}
            )
            job.metrics, job.equity, job.trades = (
                result["metrics"], result["equity"], result["trades"]
            )
            job.status = "done"
        except Exception as e:  # noqa: BLE001 - record any failure on the job
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
        job.finished_at = utcnow()
        await s.commit()

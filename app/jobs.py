"""In-process background jobs.

A single Eco dyno can't afford a separate worker dyno (1,000 shared hours/month), so backtests
run inside the web process: the request returns immediately with a job id, the work runs in a
thread (keeping the event loop responsive), and the client polls GET /api/backtests/{id}.

Heroku restarts dynos daily and Eco dynos sleep after 30 min without traffic, so any job left
"running" at startup is marked failed. Client polling keeps the dyno awake during a run.
"""

import asyncio
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from itertools import islice

import polars as pl
from sqlalchemy import update

from app.backtest.engine import BacktestConfig, run_backtest
from app.config import get_settings
from app.db import SessionLocal
from app.models import Backtest, utcnow
from app.storage import CandleStore

PREFETCH = 4

_tasks: set[asyncio.Task] = set()
progress: dict[int, int] = {}  # job id -> shares finished, while running
_one_at_a_time = asyncio.Semaphore(1)  # memory: two large runs wouldn't fit on an Eco dyno


def submit(job_id: int) -> None:
    task = asyncio.create_task(_run_in_turn(job_id))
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


def _stream_candles(store: CandleStore, symbols: list[str], interval: int, start: date | None,
                    end: date | None, on_done: Callable[[int], None],
                    ) -> Iterator[tuple[str, pl.DataFrame]]:
    """Yield shares one at a time, downloading a few ahead so memory use stays flat."""
    with ThreadPoolExecutor(PREFETCH) as pool:
        waiting: deque = deque()
        todo = iter(symbols)
        for sym in islice(todo, PREFETCH):
            waiting.append((sym, pool.submit(store.read, sym, interval)))
        n = 0
        while waiting:
            sym, future = waiting.popleft()
            df = future.result()
            if (nxt := next(todo, None)) is not None:
                waiting.append((nxt, pool.submit(store.read, nxt, interval)))
            if df is not None:
                if start:
                    df = df.filter(pl.col("ts") >= datetime.combine(start, datetime.min.time()))
                if end:
                    df = df.filter(pl.col("ts") <= datetime.combine(end, datetime.max.time()))
                yield sym, df
            n += 1
            on_done(n)


def _load_and_run(strategy: str, interval: int, symbols: list[str], params: dict,
                  on_done: Callable[[int], None] = lambda n: None) -> dict:
    s = get_settings()
    used = 0

    def candles() -> Iterator[tuple[str, pl.DataFrame]]:
        nonlocal used
        for sym, df in _stream_candles(CandleStore(), symbols, interval,
                                       _parse_date(params.get("from_date")),
                                       _parse_date(params.get("to_date")), on_done):
            used += df.height > 0
            yield sym, df

    cfg = BacktestConfig(
        strategy=strategy,
        capital=float(params.get("capital", s.starting_capital)),
        risk_pct=float(params.get("risk_pct", s.risk_per_trade_pct)),
        reward_risk=float(params.get("reward_risk", 2.0)),
        cost_per_trade=float(params.get("cost_per_trade", 40.0)),
        slippage_pct=float(params.get("slippage_pct", 0.02)),
        max_positions=int(params.get("max_positions", s.max_open_orders)),
        params=params,
    )
    result = run_backtest(candles(), cfg)
    if not used:
        raise RuntimeError("No candle data found for these shares and dates. "
                           "Run scripts.sync_candles first.")
    result["metrics"]["stocks_tested"] = used
    return result


def _parse_date(v) -> date | None:
    return date.fromisoformat(v) if v else None


async def _run_in_turn(job_id: int) -> None:
    async with _one_at_a_time:
        await _run(job_id)


async def _run(job_id: int) -> None:
    async with SessionLocal() as s:
        job = await s.get(Backtest, job_id)
        if job is None:
            return
        job.status = "running"
        await s.commit()
        try:
            result = await asyncio.to_thread(
                _load_and_run, job.strategy, job.interval, job.symbols, job.params or {},
                lambda n: progress.__setitem__(job_id, n),
            )
            job.metrics, job.equity, job.trades = (
                result["metrics"], result["equity"], result["trades"]
            )
            job.status = "done"
        except Exception as e:  # noqa: BLE001 - record any failure on the job
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
        job.finished_at = utcnow()
        await s.commit()
        progress.pop(job_id, None)

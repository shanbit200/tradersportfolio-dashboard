"""Trading journal: reviews of closed paper trades, and stats computed from them."""

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PaperOrder
from app.paper import IST

FOLLOWED_PLAN = "Followed plan"
MISTAKES = ["Early entry", "Weak confirmation", "Moved stop", "Late exit", "Overtrading",
            "Chased price"]
REVIEW_TAGS = [FOLLOWED_PLAN, *MISTAKES]

Period = Literal["month", "all"]


def current_month_ist() -> str:
    return datetime.now(UTC).astimezone(IST).strftime("%Y-%m")


async def closed_trades(session: AsyncSession, period: Period, limit: int = 200
                        ) -> list[PaperOrder]:
    q = select(PaperOrder).where(PaperOrder.status == "CLOSED")
    if period == "month":
        q = q.where(PaperOrder.exit_time_ist.startswith(current_month_ist()))
    q = q.order_by(PaperOrder.exit_time_ist.desc(), PaperOrder.id.desc()).limit(limit)
    return list((await session.scalars(q)).all())


def summarise(trades: list[PaperOrder]) -> dict:
    pnls = [t.pnl or 0 for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    reviewed = [t for t in trades if t.review]
    followed = sum(1 for t in reviewed if t.review == FOLLOWED_PLAN)
    mistakes = {m: sum(1 for t in reviewed if t.review == m) for m in MISTAKES}
    return {
        "trades": len(trades),
        "wins": wins,
        "win_rate_pct": round(wins / len(trades) * 100, 1) if trades else None,
        "net_pnl": round(sum(pnls), 2),
        "reviewed": len(reviewed),
        "followed_plan": followed,
        "adherence_pct": round(followed / len(reviewed) * 100, 1) if reviewed else None,
        "mistakes": dict(sorted(mistakes.items(), key=lambda kv: -kv[1])),
    }

"""Paper-order risk checks (same rules as the mockup's order ticket)."""

from dataclasses import dataclass


def inr(amount: float, decimals: int = 0) -> str:
    """Format rupees with Indian digit grouping: 1265025 -> ₹12,65,025."""
    sign = "-" if amount < 0 else ""
    whole, _, frac = f"{abs(amount):.{decimals}f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    body = ",".join([*groups, tail]) if groups else tail
    return f"{sign}₹{body}" + (f".{frac}" if frac else "")


@dataclass
class OpenPosition:
    entry: float
    qty: int


def validate_order(
    *,
    side: str,
    entry: float,
    stop: float,
    target: float,
    qty: int,
    open_positions: list[OpenPosition],
    capital: float,
    max_trade_risk: float,
    max_open_orders: int,
) -> list[str]:
    errors: list[str] = []
    if min(entry, stop, target) <= 0:
        errors.append("Prices must be positive.")
    if qty <= 0:
        errors.append("Quantity must be a positive whole number.")
    if side == "BUY" and not (stop < entry < target):
        errors.append("For BUY, stop must be below entry and target above it.")
    if side == "SELL" and not (target < entry < stop):
        errors.append("For SELL, stop must be above entry and target below it.")
    risk = abs(entry - stop) * max(qty, 0)
    if risk > max_trade_risk:
        errors.append(f"Planned risk {inr(risk, 2)} exceeds the {inr(max_trade_risk)} limit.")
    notional = entry * qty + sum(p.entry * p.qty for p in open_positions)
    if notional > capital:
        errors.append(f"Total notional {inr(notional)} exceeds capital {inr(capital)}.")
    if len(open_positions) >= max_open_orders:
        errors.append(f"Maximum {max_open_orders} open orders reached.")
    return errors


def position_size(capital: float, risk_pct: float, entry: float, stop: float) -> int:
    """Max shares so that loss at stop <= capital*risk_pct%, without leverage."""
    per_share = abs(entry - stop)
    if capital <= 0 or risk_pct <= 0 or entry <= 0 or per_share <= 0:
        return 0
    return max(0, min(int(capital * risk_pct / 100 // per_share), int(capital // entry)))

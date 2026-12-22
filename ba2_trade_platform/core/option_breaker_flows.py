"""Cash moved in or out of the account is not a gain or a loss: shift the option breaker's peak by it. Pure.

The breaker measures the whole account's equity. A withdrawal read as a drawdown flattens the options; a deposit
lifts the equity over an old peak and hides a real drawdown.

``days`` are the daily checkpoints ``[{"day", "equity", "peak"}]`` (New York dates, oldest first). A transfer is
matched to the step of the equity that shows it, because brokers list it a day or more before or after the money moves
(Alpaca dates it by activity, the equity moves on settlement):

* a step of the transfer's sign and at least half its size, from the day before its date on -> every checkpoint before
  that step, equity and peak, moves by the amount, and the peak is rebuilt from there;
* no such step yet -> it waits (it is not counted) up to ``SETTLE_DAYS``, then it is applied at its own date: the
  broker says the money moved, so a gain or a loss of the same day covers the step;
* dated on or before the first checkpoint and never seen as a step -> already inside every figure we have.

Each transfer is counted once, by the broker's id.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List

from ba2_common.core.account_types import CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_WITHDRAWAL

SETTLE_DAYS = 5
#: Checkpoints kept: longer than SETTLE_DAYS, weekends included.
KEEP_DAYS = 8


@dataclass
class FlowResult:
    peak: float
    days: List[Dict[str, Any]]
    counted: Dict[str, str]
    applied: List[str] = field(default_factory=list)
    waiting: List[str] = field(default_factory=list)


def _day(point: Dict[str, Any]) -> date:
    return date.fromisoformat(point["day"])


def _shift(points: List[Dict[str, Any]], at: int, amount: float) -> None:
    """The money moved between ``points[at - 1]`` and ``points[at]``."""
    for p in points[:at]:
        p["equity"] += amount
        p["peak"] += amount
    running = points[at - 1]["peak"]
    for p in points[at:]:
        # A deposit cannot have inflated the peak above the true one plus itself; a withdrawal leaves peaks from
        # before it inside ``peak``, so after one only the equities count.
        running = max(running, p["equity"], p["peak"] if amount > 0 else p["equity"])
        p["peak"] = running


def apply_transfers(*, days: List[Dict[str, Any]], counted: Dict[str, str], transfers: Iterable[Any],
                    peak: float, equity: float, today: date) -> FlowResult:
    points = [dict(p) for p in days] + [{"day": today.isoformat(), "equity": float(equity), "peak": float(peak)}]
    counted, applied, waiting = dict(counted), [], []
    first = _day(points[0])
    moved = [t for t in transfers if t.event_type in (CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_WITHDRAWAL)
             and t.amount and str(t.external_id) not in counted and t.event_date >= first]
    for t in sorted(moved, key=lambda t: (t.event_date, str(t.external_id))):
        amount = float(t.amount)
        text = f"{'deposit' if amount > 0 else 'withdrawal'} {abs(amount):,.2f} of {t.event_date}"
        at = next((k for k in range(1, len(points))
                   if _day(points[k]) >= t.event_date - timedelta(days=1)
                   and (points[k]["equity"] - points[k - 1]["equity"]) * (1 if amount > 0 else -1)
                   >= abs(amount) / 2.0), None)
        if at is None:
            if (today - t.event_date).days <= SETTLE_DAYS:
                waiting.append(text)
                continue
            if t.event_date > first:
                at = next(k for k in range(1, len(points)) if _day(points[k]) >= t.event_date)
        counted[str(t.external_id)] = t.event_date.isoformat()
        if at is not None:
            _shift(points, at, amount)
            applied.append(text)
    return FlowResult(peak=points[-1]["peak"], days=points[:-1], counted=counted, applied=applied, waiting=waiting)


def checkpoint(result: FlowResult, *, equity: float, today: date) -> None:
    """Append today's point and forget what no later question can reach."""
    result.days.append({"day": today.isoformat(), "equity": float(equity), "peak": max(result.peak, float(equity))})
    result.days = result.days[-KEEP_DAYS:]
    first = result.days[0]["day"]
    result.counted = {k: d for k, d in result.counted.items() if d >= first}

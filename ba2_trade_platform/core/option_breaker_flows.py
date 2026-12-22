"""Cash moved in or out of the account is not a gain or a loss: shift the option breaker's peak by it. Pure.

The breaker measures the whole account's equity. A withdrawal read as a drawdown flattens the options; a deposit lifts
the equity over an old peak and hides a real drawdown.

``days`` are the daily checkpoints ``[{"day", "equity", "peak"}]`` (New York dates, oldest first). The broker's date of
a transfer and the day the equity moves differ by some days either way, so a transfer is placed at the STEP of the
equity that shows it (``_closest``: from ``BEFORE_DAYS`` before its date to ``SETTLE_DAYS`` after): every checkpoint
before that step, equity and peak, moves by the amount, and the peak is rebuilt from there.

A peak that is too LOW hides a real loss, one that is too HIGH trips for nothing: the first is worse, so lowering the
peak needs better evidence than raising it.

    a withdrawal   at once on a step of 0.9 to 1.1 times its size; after SETTLE_DAYS on one of 0.8 to 1.25 times;
                   otherwise it never lowers the peak
    a deposit      at once on a step of 0.5 to 1.5 times its size; after SETTLE_DAYS at the closest step, whatever
                   its size (its money may already be in the first checkpoint: then only on such a step)

Transfers of one date are also tried together. Each is counted once, by the broker's id.

WHAT THIS GUARANTEES (``tests/test_option_breaker_flow_bounds.py``, random transfers, delays and moves). Peak error,
in dollars, against the peak computed from the true settlement days:

* none, once a transfer is listed and settled, when the market's daily moves are small beside it;
* too low by at most: the transfers of the last window (nobody can tell a loss of their size from them yet), plus, for
  each older one, the smaller of its size and what the account really moved within its window;
* too high by at most the sum of the transfers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

from ba2_common.core.account_types import CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_WITHDRAWAL

BEFORE_DAYS = 7
SETTLE_DAYS = 5
#: Checkpoints kept: more than BEFORE_DAYS + SETTLE_DAYS.
KEEP_DAYS = 14

_AT_ONCE = {"withdrawal": (0.9, 1.1), "deposit": (0.5, 1.5)}
_AT_LAST = {"withdrawal": (0.8, 1.25), "deposit": (0.5, 1.5)}


@dataclass
class FlowResult:
    peak: float
    days: List[Dict[str, Any]]
    counted: Dict[str, str]
    applied: List[str] = field(default_factory=list)
    #: Listed, not in the equity yet
    waiting: List[str] = field(default_factory=list)
    #: Given up on: the equity never showed them, the peak was left as it was
    unseen: List[str] = field(default_factory=list)


def _day(point: Dict[str, Any]) -> date:
    return date.fromisoformat(point["day"])


def _closest(points: List[Dict[str, Any]], when: date, amount: float) -> Optional[int]:
    """The step in the window of a transfer dated ``when`` whose size is nearest to ``amount``."""
    window = [k for k in range(1, len(points))
              if when - timedelta(days=BEFORE_DAYS) <= _day(points[k]) <= when + timedelta(days=SETTLE_DAYS)]
    return min(window, key=lambda k: abs(points[k]["equity"] - points[k - 1]["equity"] - amount), default=None)


def _shows(points: List[Dict[str, Any]], at: Optional[int], amount: float, bands: Dict[str, tuple]) -> bool:
    if at is None:
        return False
    low, high = bands["deposit" if amount > 0 else "withdrawal"]
    return low <= (points[at]["equity"] - points[at - 1]["equity"]) / amount <= high


def _shift(points: List[Dict[str, Any]], at: int, amount: float) -> None:
    """The money moved between ``points[at - 1]`` and ``points[at]``: restate what came before it."""
    raw = [p["peak"] for p in points]
    for p in points[:at]:
        p["equity"] += amount
        p["peak"] += amount
    running = points[at - 1]["peak"]
    for k in range(at, len(points)):
        # A new high set during day ``at`` itself was before a withdrawal, after a deposit.
        high = raw[k] + (amount if amount < 0 and k == at else 0.0)
        fresh = high if amount > 0 or raw[k] > raw[k - 1] else points[k]["equity"]
        running = points[k]["peak"] = max(running, points[k]["equity"], fresh)


def apply_transfers(*, days: List[Dict[str, Any]], counted: Dict[str, str], transfers: Iterable[Any],
                    peak: float, equity: float, today: date) -> FlowResult:
    points = [dict(p) for p in days] + [{"day": today.isoformat(), "equity": float(equity), "peak": float(peak)}]
    first = _day(points[0])
    result = FlowResult(peak=peak, days=[], counted=dict(counted))
    left = sorted((t for t in transfers if t.event_type in (CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_WITHDRAWAL)
                   and t.amount and str(t.external_id) not in counted and t.event_date >= first),
                  key=lambda t: (t.event_date, str(t.external_id)))

    def settle(group, at: Optional[int], log: List[str]) -> None:
        amount = sum(float(t.amount) for t in group)
        if at is not None:
            _shift(points, at, amount)
        for t in group:
            result.counted[str(t.external_id)] = t.event_date.isoformat()
            left.remove(t)
            log.append(_text(t))

    def by_date():
        dates = sorted({t.event_date for t in left})
        return [[t for t in left if t.event_date == d] for d in dates]

    for group in [[t] for t in left] + by_date():
        group = [t for t in group if t in left]
        amount = sum(float(t.amount) for t in group)
        if group and amount:
            at = _closest(points, group[0].event_date, amount)
            if _shows(points, at, amount, _AT_ONCE):
                settle(group, at, result.applied)
    for group in by_date():
        when, amount = group[0].event_date, sum(float(t.amount) for t in group)
        if (today - when).days <= SETTLE_DAYS:
            result.waiting += [_text(t) for t in group]
            continue
        at = _closest(points, when, amount) if amount else None
        if amount and (_shows(points, at, amount, _AT_LAST)
                       or (amount > 0 and at is not None and first <= when - timedelta(days=BEFORE_DAYS))):
            settle(group, at, result.applied)
        else:
            settle(group, None, result.unseen if amount else result.applied)
    result.peak, result.days = points[-1]["peak"], points[:-1]
    return result


def _text(t: Any) -> str:
    return f"{'deposit' if t.amount > 0 else 'withdrawal'} {abs(float(t.amount)):,.2f} of {t.event_date}"


def checkpoint(result: FlowResult, *, equity: float, today: date) -> None:
    """Append today's point and forget what no later question can reach."""
    result.days.append({"day": today.isoformat(), "equity": float(equity), "peak": max(result.peak, float(equity))})
    result.days = result.days[-KEEP_DAYS:]
    first = result.days[0]["day"]
    result.counted = {k: d for k, d in result.counted.items() if d >= first}

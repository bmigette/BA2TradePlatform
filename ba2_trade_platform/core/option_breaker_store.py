"""Where the LIVE app keeps the option circuit breaker (peak equity + stand-down) of each expert instance.

One ``AppSetting`` row per expert, ``option_breaker_state:<expert id>``, ``value_json`` = ``{"peak_equity",
"halted", "detail", "updated_at"}`` plus, for the cash flows (``option_breaker_flows``), ``"days"`` (the last daily
checkpoints) and ``"counted"`` (the transfers already in the peak). A shifted peak and the transfers it counts are ONE
write, which is what counts each of them once. NOT an ``ExpertSetting``: those are configuration, copied by the
export / deploy tools, and one sleeve's stand-down must never arrive on another expert.

Installed as the package's seam (``OptionRiskManagement.set_breaker_store``) by ``core.seam_wiring``. The
caching, the write-only-on-change rule and what an unreadable row means live there. ``delete`` is called when
an expert is deleted (SQLite reuses the highest id) and by ``tools/option_breaker.py``.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from sqlmodel import select

from ba2_common.core.db import add_instance, delete_instance, get_db, update_instance
from ba2_common.core.models import AppSetting
from ba2_common.core.option_book import BreakerState
from ba2_common.logger import logger

from . import option_breaker_flows as flows

_NEW_YORK = ZoneInfo("America/New_York")


def state_key(expert_instance_id: int) -> str:
    return f"option_breaker_state:{int(expert_instance_id)}"


def _row(expert_instance_id: int) -> Optional[AppSetting]:
    with get_db() as session:
        row = session.exec(select(AppSetting).where(AppSetting.key == state_key(expert_instance_id))
                           .order_by(AppSetting.id)).first()
        if row is not None:
            session.expunge(row)
        return row


def _today() -> date:
    return datetime.now(_NEW_YORK).date()


class DbBreakerStore:
    """``load`` / ``save`` / ``delete`` for one expert's breaker. Every failure RAISES: the caller decides."""

    def load(self, expert_instance_id: int) -> Optional[BreakerState]:
        """The stored state, or None when nothing was ever stored for this expert."""
        row = _row(expert_instance_id)
        if row is None:
            return None
        stored = row.value_json
        halted, peak = stored["halted"], stored["peak_equity"]
        if not isinstance(halted, bool):
            raise ValueError(f"halted is {halted!r}, expected true or false")
        if peak is not None and (isinstance(peak, bool) or not isinstance(peak, (int, float))
                                 or not math.isfinite(peak)):
            raise ValueError(f"peak_equity is {peak!r}, expected a number or null")
        return BreakerState(peak_equity=None if peak is None else float(peak), halted=halted,
                            detail=str(stored.get("detail") or ""))

    def save(self, expert_instance_id: int, state: BreakerState) -> None:
        self._write(expert_instance_id, _row(expert_instance_id), state)

    def _write(self, expert_instance_id: int, row: Optional[AppSetting], state: BreakerState, **more) -> None:
        value = {**(dict(row.value_json) if row is not None else {}), **more,
                 "peak_equity": state.peak_equity, "halted": state.halted, "detail": state.detail,
                 "updated_at": datetime.now(timezone.utc).isoformat()}
        if row is None:
            add_instance(AppSetting(key=state_key(expert_instance_id), value_json=value))
        else:
            row.value_json = value
            update_instance(row)

    def adjust_for_cash_flows(self, expert_instance_id: int, account, state: BreakerState, equity: float, *,
                              decisive: bool) -> Tuple[Optional[float], str]:
        """``(peak, doubt)``: the peak shifted by the deposits and withdrawals of the last days.

        The broker is asked once per New York day, and when ``decisive`` (the breaker is about to trip, or to lift a
        stand-down); otherwise this is one row read. ``doubt`` is why a drawdown may still be a withdrawal: the
        transfers could not be read, or a withdrawal is listed that the equity has not shown. Empty otherwise.
        """
        row = _row(expert_instance_id)
        stored = row.value_json if row is not None else {}
        days, counted = list(stored.get("days") or []), dict(stored.get("counted") or {})
        today = _today()
        new_day = not days or date.fromisoformat(days[-1]["day"]) < today
        if state.peak_equity is None:
            days, counted, new_day = [], {}, True        # nothing measured yet: this pass is the first checkpoint
        if not new_day and not decisive:
            return state.peak_equity, ""
        transfers, doubts = [], []
        if days:
            since = date.fromisoformat(days[0]["day"])
            # The plain ``get_cash_transfers`` answers [] for a failed read too: only the strict one can be believed.
            read = getattr(account, "get_cash_transfers_strict", None)
            try:
                if read is None:
                    raise NotImplementedError(f"{type(account).__name__} cannot list its cash transfers")
                transfers = read(start_date=since - timedelta(days=1), end_date=None)
            except Exception as e:  # noqa: BLE001 -- the breaker still decides, on the unshifted peak
                doubts.append(f"the cash transfers could not be read ({type(e).__name__}: {e})")
                logger.warning(f"Option breaker of expert {expert_instance_id}: {doubts[0]}", exc_info=True)
        peak = float(equity if state.peak_equity is None else state.peak_equity)
        result = flows.apply_transfers(days=days, counted=counted, transfers=transfers, peak=peak, equity=equity,
                                       today=today)
        if result.applied:
            logger.warning(f"Option breaker of expert {expert_instance_id}: peak equity moved from {peak:,.2f} to "
                           f"{result.peak:,.2f} for cash moved in or out of the account: {'; '.join(result.applied)}")
        if result.unseen:
            logger.warning(f"Option breaker of expert {expert_instance_id}: listed by the broker more than "
                           f"{flows.SETTLE_DAYS} days ago and never seen in the equity, so the peak was NOT moved: "
                           f"{'; '.join(map(flows.describe, result.unseen))}. If the money did move, stop the app and run "
                           f"tools/option_breaker.py --db-file <db> --expert-id {expert_instance_id} --forget")
        # Only a withdrawal can explain a fall.
        missing = [flows.describe(t) for t in result.waiting + result.unseen if t.amount < 0]
        if missing:
            doubts.append(f"listed but not seen in the equity: {'; '.join(missing)}")
        if new_day:
            flows.checkpoint(result, equity=equity, today=today)
        if new_day or result.counted != counted:
            shifted = BreakerState(peak_equity=result.peak, halted=state.halted, detail=state.detail)
            self._write(expert_instance_id, row, shifted, days=result.days, counted=result.counted)
        return result.peak, "; ".join(doubts)

    def delete(self, expert_instance_id: int) -> bool:
        """Forget this expert's breaker entirely. True when there was a row."""
        row = _row(expert_instance_id)
        if row is None:
            return False
        delete_instance(row)
        return True

"""Where the LIVE app keeps the option circuit breaker (peak equity + stand-down) of each expert instance.

One ``AppSetting`` row per expert, ``option_breaker_state:<expert id>``, ``value_json`` = ``{"peak_equity",
"halted", "detail", "updated_at"}``. NOT an ``ExpertSetting``: those are configuration, copied by the
export / deploy tools, and one sleeve's stand-down must never arrive on another expert.

Installed as the package's seam (``OptionRiskManagement.set_breaker_store``) by ``core.seam_wiring``. The
caching, the write-only-on-change rule and what an unreadable row means live there. ``delete`` is called when
an expert is deleted (SQLite reuses the highest id) and by ``tools/option_breaker.py``.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import select

from ba2_common.core.db import add_instance, delete_instance, get_db, update_instance
from ba2_common.core.models import AppSetting
from ba2_common.core.option_book import BreakerState


def state_key(expert_instance_id: int) -> str:
    return f"option_breaker_state:{int(expert_instance_id)}"


def _row(expert_instance_id: int) -> Optional[AppSetting]:
    with get_db() as session:
        row = session.exec(select(AppSetting).where(AppSetting.key == state_key(expert_instance_id))
                           .order_by(AppSetting.id)).first()
        if row is not None:
            session.expunge(row)
        return row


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
        value = {"peak_equity": state.peak_equity, "halted": state.halted, "detail": state.detail,
                 "updated_at": datetime.now(timezone.utc).isoformat()}
        row = _row(expert_instance_id)
        if row is None:
            add_instance(AppSetting(key=state_key(expert_instance_id), value_json=value))
        else:
            row.value_json = value
            update_instance(row)

    def delete(self, expert_instance_id: int) -> bool:
        """Forget this expert's breaker entirely. True when there was a row."""
        row = _row(expert_instance_id)
        if row is None:
            return False
        delete_instance(row)
        return True

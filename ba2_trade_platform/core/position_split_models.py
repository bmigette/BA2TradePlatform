"""The state of one stock split for one account's expert positions (plan 2026-12-22-live-split-handling).

LIVE-ONLY and IN-TREE, like ``allocator_protection_models``; registered by ``main.initialize_system`` before ``init_db()`` and by
``alembic/env.py``. A table and not ``Transaction.meta_data``: a stale transaction object written back must not undo it.
"""
from datetime import datetime as DateTime, timezone
from typing import Any

from sqlalchemy import JSON, UniqueConstraint
from sqlmodel import Column, Field, SQLModel

WATCHING = "WATCHING"        # listed; the broker has not booked it
PULLED = "PULLED"            # as WATCHING, and the old exits are cancelled so they cannot fire at the open
RESTORED = "RESTORED"        # the price shows no split: the old exits were put back
RESCALED = "RESCALED"        # confirmed; positions are on the new shares, exits are being placed
HELD = "HELD"                # cannot be settled by itself: an operator decides (tools/split_position.py)
APPLIED = "APPLIED"          # done
NOT_TAKEN = "NOT_TAKEN"      # it did not happen
DONE = (APPLIED, NOT_TAKEN)
#: The stored levels and entry price may be on the wrong shares: nothing may be sold or decided on them.
UNDECIDED = (WATCHING, PULLED, HELD)


def _utcnow() -> DateTime:
    return DateTime.now(timezone.utc)


class PositionSplit(SQLModel, table=True):
    __tablename__ = "position_split"
    __table_args__ = (UniqueConstraint("account_id", "symbol", "split_day", name="uq_position_split"),)

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="accountdefinition.id", ondelete="CASCADE", index=True)
    symbol: str
    split_day: str = Field(description="ISO date the calendar lists")
    ratio: float | None = Field(default=None, description="New shares per old share; None = not known yet")
    state: str = Field(default=WATCHING)
    shares_before: float | None = Field(default=None, description="The broker's signed share count at the last look before the split")
    avg_before: float | None = Field(default=None, description="The broker's average entry price at that look")
    price_before: float | None = Field(default=None, description="The last price seen before the split could show in it (04:00 New York)")
    split_shown: bool = Field(default=False, description="The last thing the market price said was: split")
    fills_before: Any = Field(default=None, sa_column=Column(JSON), description="Ids of the orders filled at that look")
    attempts: int = Field(default=0, description="Failed placements of the new exits")
    note: str | None = Field(default=None)
    created_at: DateTime = Field(default_factory=_utcnow)
    updated_at: DateTime = Field(default_factory=_utcnow)

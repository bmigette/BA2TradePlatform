"""Every combination of state, evidence, phase and ratio of a listed split, run through the real pass (plan
2026-12-22-live-split-handling, "State x evidence -> action"). Not the actions are asserted here but what must hold after them."""
import itertools

import pytest
from sqlmodel import select

from ba2_trade_platform.core import split_day as sd
from ba2_trade_platform.core.db import get_db, get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import (APPLIED, DONE, HELD, NOT_TAKEN, PULLED, RESCALED, RESTORED, WATCHING,
                                                           PositionSplit)
from ba2_trade_platform.core.types import OrderStatus, OrderType
from tests.test_split_day import DAY, SELL, all_orders, fresh, ny, world  # noqa: F401
from tests.test_split_day import _sl_comment

pytestmark = pytest.mark.usefixtures("reset_test_db")

BARE = "RESTORED, its exit lost"
STATES = (WATCHING, PULLED, RESTORED, BARE, HELD)
BROKER = ("booked", "booked by another ratio", "not booked", "unreadable")
PRICE = ("split", "none", "unknown", "missing")
PHASES = {sd.EVE: ny(19, 20), sd.MORNING: ny(20, 6), sd.OPENING: ny(20, 9, 5), sd.RESTORING: ny(20, 9, 22), sd.SESSION: ny(20, 10),
          sd.LATER: ny(23, 11), sd.LIMIT: ny(25, 11)}
RATIOS = {"known": 8.0, "small": 1.1, "unknown": None}
OLD_STOP = 632.9828
STOP_ON_NEW = {8.0: OLD_STOP / 8, 1.1: OLD_STOP / 1.1}


def set_up(world, state, broker, price, ratio):  # noqa: F811
    """One position of 10 shares bought at 1,119.99, last seen at 720, stop 632.98."""
    txn = world.lot(qty=10.0)
    stop = all_orders(txn)[1]
    if state != WATCHING:
        stop.status = OrderStatus.CANCELED
        update_instance(stop)
    if state == RESTORED:
        world.order(txn, SELL, 10.0, OrderType.SELL_STOP, OrderStatus.NEW, at=ny(20, 9, 20), stop_price=OLD_STOP,
                    comment=_sl_comment(world.definition, txn, 1))
    state = RESTORED if state == BARE else state
    real = ratio or 8.0
    with get_db() as s:
        s.add(PositionSplit(account_id=world.acct.id, symbol="SNDK", split_day=DAY.isoformat(), ratio=ratio, state=state,
                            shares_before=10.0, avg_before=1119.99, price_before=720.0, fills_before=[all_orders(txn)[0].id]))
        s.commit()
    world.listed = {DAY: ratio}
    moved = {"booked": real, "booked by another ratio": 3.0}.get(broker, 1.0)
    world.held, world.avg = 10.0 * moved, 1119.99 / moved
    if broker == "unreadable":
        world.held = None
    world.price = {"split": 720.0 / real, "none": 700.0, "unknown": 720.0, "missing": None}[price]
    sd._FIRST_LOOK[(world.acct.id, "SNDK", DAY.isoformat())] = 719.0
    return txn


def works_at(txn, price):
    return [o for o in all_orders(txn) if o.side == SELL and o.broker_order_id and o.status in (OrderStatus.NEW, OrderStatus.PENDING_CANCEL)
            and o.stop_price is not None and abs(o.stop_price - price) < 0.01]


@pytest.mark.parametrize("kind", RATIOS)
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("phase", PHASES)
def test_the_whole_table(world, monkeypatch, state, kind, phase):  # noqa: F811
    ratio, now = RATIOS[kind], PHASES[phase]
    assert sd.Clock.of(DAY, now).phase == phase
    for broker, price in itertools.product(BROKER, PRICE):
        said = []
        monkeypatch.setattr(sd.logger, "error", lambda m, *a, **k: said.append(str(m)))
        for memory in (sd._FIRST_LOOK, sd._SAID, sd._TRIED):
            memory.clear()
        world.cancels.clear()
        world.submits.clear()
        txn = set_up(world, state, broker, price, ratio)
        where = f"{state} / {broker} / price {price} / {phase} / {kind}"

        world.run(now)
        cancelled = list(world.cancels)
        world.cancels_land()

        with get_db() as s:
            row = s.exec(select(PositionSplit)).one()
        booked = broker.startswith("booked")
        old = [o for o in works_at(txn, OLD_STOP) if o.status == OrderStatus.NEW]
        working = [o for o in all_orders(txn) if o.side == SELL and o.status == OrderStatus.NEW and o.broker_order_id]
        # 1. nothing at the old price once the broker booked it
        if booked and phase != sd.EVE:
            assert old == [], where
        # 2. an exit, or an alarm, while the market is open; no final state without one
        if phase in (sd.SESSION, sd.LATER, sd.LIMIT):
            assert working or any("NO exit order" in m for m in said), where
        if row.state in DONE and kind != "small":
            assert working, where
        # 3. the price alone takes no exit away after the listed session, and never one a price put back
        if not booked and (phase in (sd.LATER, sd.LIMIT) or state in (RESTORED, BARE)) and state != HELD:
            assert cancelled == [], where
        # 4. a small ratio takes nothing away without the broker
        if kind == "small" and not booked:
            assert cancelled == [], where
        # 5. it ends, unless the price shows the split (a disproved listing ends all the same)
        shows = price == "split" and kind != "small"
        if phase == sd.LIMIT and broker == "not booked" and state != HELD and not (shows and state != RESTORED):      # (its exit lost: open, with the alarm)
            assert row.state in (NOT_TAKEN, RESTORED), where
            world.run(now)
            with get_db() as s:
                assert s.exec(select(PositionSplit)).one().state == NOT_TAKEN, where
        if phase == sd.LIMIT and broker == "not booked" and shows and state in (WATCHING, PULLED):
            assert row.state == state and sd.open_question(world.acct.id, "SNDK", now=now), where
        # 6. no exit is placed at an old price while the price shows the split
        if shows:
            assert [s for s in world.submits if abs(get_instance(TradingOrder, s).stop_price - OLD_STOP) < 0.01] == [], where
        # the position is on the new shares exactly when the broker booked the listed ratio (or any clean one, when the listing
        # names none, or one too small to tell)
        applied = broker == "booked" or (broker == "booked by another ratio" and kind != "known")
        assert fresh(txn).quantity == pytest.approx(10.0 * (world.held / 10.0 if applied else 1.0)), where
        if applied:
            assert working and all(abs(o.stop_price - OLD_STOP / (world.held / 10.0)) < 0.01 for o in working), where

        with get_db() as s:
            for model in (TradingOrder, Transaction, PositionSplit):
                for each in s.exec(select(model)).all():
                    s.delete(each)
            s.commit()


def test_every_cell_of_the_plan_is_what_the_function_says():
    """The table of the plan document, row by row, first match wins."""
    any_state, any_phase = (WATCHING, PULLED, RESTORED, HELD, RESCALED), tuple(PHASES)
    late = (sd.RESTORING, sd.SESSION, sd.LATER, sd.LIMIT)
    prices = (sd.SPLIT, sd.NONE, sd.UNKNOWN)
    rest = tuple(p for p in any_phase if p != sd.EVE)
    held = (HELD, RESCALED)
    no = (sd.NOT_BOOKED, sd.UNREADABLE)
    every = (sd.APPLICABLE, sd.BOOKED, *no)
    rows = [
        ((sd.APPLICABLE,), any_state, any_phase, prices, (False, True), sd.APPLY),
        ((sd.BOOKED,), any_state, (sd.EVE,), prices, (False, True), sd.HOLD), (no, held, (sd.EVE,), prices, (False, True), sd.HOLD),
        ((sd.BOOKED,), any_state, rest, prices, (True,), sd.HOLD), (no, held, rest, prices, (True,), sd.HOLD),
        ((sd.BOOKED,), any_state, rest, prices, (False,), sd.HOLD_OUT), (no, held, rest, prices, (False,), sd.HOLD_OUT),
        ((sd.NOT_BOOKED,), any_state, (sd.LIMIT,), prices, (True,), sd.DROP),
        ((sd.NOT_BOOKED,), (RESTORED,), (sd.LIMIT,), prices, (False,), sd.DROP),
        ((sd.NOT_BOOKED,), any_state, (sd.LIMIT,), (sd.NONE, sd.UNKNOWN), (False,), sd.DROP),
        (no, any_state, any_phase, prices, (True,), sd.WAIT),
        (no, (RESTORED,), any_phase, prices, (False,), sd.RESTORE),
        (no, (WATCHING,), (sd.EVE, sd.MORNING), prices, (False,), sd.WAIT),
        (no, (PULLED,), (sd.EVE, sd.MORNING, sd.OPENING), prices, (False,), sd.STAY_OUT),
        (no, any_state, late, (sd.NONE,), (False,), sd.RESTORE),
        (no, (PULLED,), late, prices, (False,), sd.STAY_OUT),
        (no, (WATCHING,), (sd.OPENING, sd.RESTORING), prices, (False,), sd.PULL),
        (no, (WATCHING,), (sd.SESSION,), (sd.SPLIT,), (False,), sd.PULL),
        (no, (WATCHING,), (sd.SESSION, sd.LATER, sd.LIMIT), prices, (False,), sd.WAIT)]
    for state, broker, phase, price, small in itertools.product(any_state, every, any_phase, prices, (False, True)):
        want = next(a for b, s, p, m, r, a in rows if broker in b and state in s and phase in p and price in m and small in r)
        assert sd.decide(state, broker, phase, price, small) == want, (state, broker, phase, price, small)


def test_without_a_listing_nothing_happens_in_any_phase(world, monkeypatch):  # noqa: F811
    world.listed = {}
    txn = world.lot()
    before = [o.model_dump() for o in all_orders(txn)], fresh(txn).model_dump()
    for now in PHASES.values():
        world.run(now)
    assert ([o.model_dump() for o in all_orders(txn)], fresh(txn).model_dump()) == before
    assert (world.asked, world.cancels, world.submits) == (0, [], [])
    with get_db() as s:
        assert s.exec(select(PositionSplit)).all() == []

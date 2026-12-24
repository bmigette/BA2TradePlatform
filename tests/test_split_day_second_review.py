"""The holes a second review found in the split state machine (plan 2026-12-22-live-split-handling, "State x evidence")."""
import threading
import types
from datetime import date, datetime, timedelta, timezone

import pytest

from ba2_trade_platform.core import split_day, split_guard
from ba2_trade_platform.core.db import get_db, get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import (APPLIED, HELD, NOT_TAKEN, PULLED, RESCALED, RESTORED, WATCHING,
                                                           PositionSplit)
from ba2_trade_platform.core.types import AssetClass, OrderDirection, OrderStatus, OrderType, TransactionStatus
from tests.factories import create_trading_order, create_transaction
from tests.test_split_day import BOUGHT, DAY, all_orders, exits, fresh, ny, state, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("reset_test_db")
BUY, SELL = OrderDirection.BUY, OrderDirection.SELL
NEW_STOP = pytest.approx(79.1229, abs=1e-3)


@pytest.fixture
def said(monkeypatch):
    out = []
    monkeypatch.setattr(split_day.logger, "error", lambda m, *a, **k: out.append(str(m)))
    return out


def alarms(said):
    return [m for m in said if "NO exit order" in m]


def an_option():
    call = create_transaction(symbol="SNDK", side=SELL, quantity=1.0, asset_class=AssetClass.OPTION, multiplier=100)
    create_trading_order(1, "SNDK", 1.0, SELL, OrderType.SELL_LIMIT, OrderStatus.FILLED, call.id, filled_qty=1.0,
                         asset_class=AssetClass.OPTION, contract_symbol="SNDK261218C01200000", created_at=BOUGHT)


def wrong_listing(world):  # noqa: F811
    """2-for-1 listed by mistake: bought at 500, now 720, stop 430. Put back at the open."""
    world.listed = {DAY: 2.0}
    txn = world.lot(qty=10.0, cost=500.0, stop=430.0)
    world.held, world.avg, world.price = 10.0, 500.0, 720.0
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 719.0
    world.run(ny(20, 9, 31))
    assert state() == RESTORED and exits(txn) == [(10.0, 430.0, None)]
    return txn


# 1 -------------------------------------------------------------------------------------------------------------------------

def test_a_later_fall_cannot_reopen_a_listing_the_price_disproved(world):  # noqa: F811
    txn = wrong_listing(world)
    world.price = 445.0                                       # -38 %, the stop still has to do its work
    for now in (ny(20, 15), ny(23, 11), ny(24, 11)):
        world.run(now)
        assert exits(txn) == [(10.0, 430.0, None)] and split_day.open_question(world.acct.id, "SNDK", now=now) is None


def test_a_listing_ends_whatever_the_position_cost(world):  # noqa: F811
    txn = wrong_listing(world)
    world.run(ny(24, 16, 30))
    assert state() == NOT_TAKEN and exits(txn) == [(10.0, 430.0, None)]


def test_the_broker_reopens_it(world):  # noqa: F811
    txn = wrong_listing(world)
    world.held, world.avg, world.price = 20.0, 250.0, 358.0
    world.run(ny(23, 11))
    world.cancels_land()
    assert exits(txn) == [(20.0, 215.0, None)]


# 2 -------------------------------------------------------------------------------------------------------------------------

def test_an_unknown_ratio_is_read_from_the_brokers_own_figures(world):  # noqa: F811
    world.listed = {DAY: None}
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    world.cancels_land()
    assert fresh(txn).quantity == 8.0 and exits(txn) == [(8.0, NEW_STOP, None)]


@pytest.mark.parametrize("ratio,held", [(1.5, 150.0), (0.1, 10.0), (0.02, 2.0), (4 / 3, 133.0), (20.0, 2000.0)])
def test_clean_ratios(ratio, held):
    assert split_day.clean_ratio(100.0, 60.0, held, 60.0 / ratio) == pytest.approx(ratio)


@pytest.mark.parametrize("held,avg", [(137.0, 60 / 1.37), (100.0, 30.0), (200.0, 60.0), (200.0, None)])
def test_no_clean_ratio(held, avg):
    assert split_day.clean_ratio(100.0, 60.0, held, avg) is None


def test_a_ratio_that_is_not_clean_is_the_owners_with_the_old_exit_out(world, said):  # noqa: F811
    world.listed = {DAY: None}
    txn = world.lot(qty=100.0, cost=60.0, stop=50.0)
    world.held, world.avg, world.price = 100.0, 60.0, 62.0
    world.run(ny(19, 15, 55))
    world.held, world.avg, world.price = 137.0, 60.0 / 1.37, 45.0
    world.run(ny(20, 5, 0))
    world.cancels_land()
    for minute in range(31, 59):
        world.run(ny(20, 9, minute))
    assert state() == HELD and exits(txn) == [] and fresh(txn).quantity == 100.0 and len(alarms(said)) == 2


def test_a_listed_ratio_the_broker_contradicts_is_the_owners(world):  # noqa: F811
    world.listed = {DAY: 2.0}
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.booked(8.0)
    world.run(ny(20, 9, 40))
    assert state() == HELD and exits(txn) == [] and fresh(txn).quantity == 1.0


def test_an_unknown_ratio_and_a_broker_that_is_late(world):  # noqa: F811
    world.listed = {DAY: None}
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.price = 89.0
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.run(ny(20, 9, 31))
    assert state() == PULLED and exits(txn) == []
    world.booked()
    world.run(ny(20, 9, 32))
    assert exits(txn) == [(8.0, NEW_STOP, None)]


def test_an_unknown_ratio_that_was_nothing_gives_the_stop_back(world):  # noqa: F811
    world.listed = {DAY: None}
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 715.0
    world.run(ny(20, 9, 20))
    assert state() == RESTORED and exits(txn) == [(1.0, 632.9828, None)]


# 3 -------------------------------------------------------------------------------------------------------------------------

def test_a_booked_split_under_an_option_alarms_all_session(world, said):  # noqa: F811
    world.lot()
    an_option()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    world.cancels_land()
    for hour in range(10, 16):
        for minute in range(0, 60, 5):
            world.run(ny(20, hour, minute))
    assert len(alarms(said)) == 24
    world.run(ny(20, 18, 0))
    assert len(alarms(said)) == 24                            # nobody can act on it after the close


@pytest.mark.parametrize("booked", [True, False], ids=["the new exit", "the old exit back"])
def test_a_refused_exit_alarms_and_is_tried_until_it_is_there(world, said, booked):  # noqa: F811
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    good, tried = world.acct.submit_order, []

    def refuse(order, **kw):
        tried.append(order.id)
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.ERROR
        update_instance(o)
    world.acct.submit_order = refuse
    if booked:
        world.booked()
    else:
        world.price = 715.0
    for minute in range(31, 60):
        world.run(ny(20, 9, minute))
    for minute in range(0, 60):
        world.run(ny(20, 10, minute))
    assert state() in (RESCALED, RESTORED) and exits(txn) == []
    assert len(alarms(said)) == 6 and len(tried) <= 3 + 6
    world.acct.submit_order = good
    world.run(ny(20, 11, 30))
    assert len(exits(txn)) == 1


# 4 -------------------------------------------------------------------------------------------------------------------------

def test_long_and_short_in_one_symbol_keep_their_exits_until_the_split_day(world):  # noqa: F811
    a, b = world.lot(qty=10.0), world.lot(qty=4.0, stop=1300.0, side=SELL)
    world.held = 6.0
    world.run(ny(19, 15, 55))
    for now in (ny(19, 16, 5), ny(19, 22), ny(20, 5)):
        world.run(now)
        assert world.cancels == [] and state() == WATCHING
    world.booked()
    world.run(ny(20, 5, 5))
    assert state() == HELD and len(world.cancels) == 2 and fresh(a).quantity == 10.0 and fresh(b).quantity == 4.0


# 5 -------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("what", ["cancel", "put back", "rescale", "place"])
def test_one_position_that_fails_does_not_cost_the_other(world, monkeypatch, said, what):  # noqa: F811
    a, b = world.lot(), world.lot()
    world.held = 2.0
    world.run(ny(19, 15, 55))
    if what in ("cancel", "put back"):
        real = split_day._cancel
        if what == "cancel":
            monkeypatch.setattr(split_day, "_cancel", lambda acct, orders: 1 / 0 if orders[0].transaction_id == a.id
                                else real(acct, orders))
        world.run(ny(20, 9, 0))
        world.cancels_land()
        if what == "cancel":
            assert exits(b) == [] and exits(a)
            return
        world.price = 715.0
    real_adjust = world.acct.adjust_tp_sl
    if what in ("place", "put back"):
        world.acct.adjust_tp_sl = lambda txn, *args, **k: 1 / 0 if txn.id == a.id else real_adjust(txn, *args, **k)
    if what == "rescale":
        real_rescale = split_day.rescale_lot
        monkeypatch.setattr(split_day, "rescale_lot", lambda i, **k: 1 / 0 if i == a.id else real_rescale(i, **k))
    if what != "put back":
        world.booked()
    world.run(ny(20, 9, 25))
    world.cancels_land()
    assert exits(b) == ([(1.0, 632.9828, None)] if what == "put back" else [(8.0, NEW_STOP, None)])
    assert any(f"transaction {a.id}" in m for m in said)


# 6 -------------------------------------------------------------------------------------------------------------------------

def test_a_price_never_releases_the_hold_of_a_booked_split(world, monkeypatch):  # noqa: F811
    """Weeks later: 100 has become 640, near the 720 from before the split. The stored stop is still the old one."""
    txn = world.lot()
    an_option()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 9, 40))
    world.price = 100.0
    world.run(datetime(2026, 12, 15, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(split_guard, "_now", lambda: datetime(2026, 12, 15, 17, tzinfo=timezone.utc))
    assert split_guard.hold_reason(world.acct, fresh(txn), price=620.0, positions=world.positions)


# 7 -------------------------------------------------------------------------------------------------------------------------

def test_a_small_ratio_is_not_dropped_while_the_book_is_unreadable(world):  # noqa: F811
    world.listed = {DAY: 1.05}
    world.lot()
    world.run(ny(19, 15, 55))
    world.held = None
    world.run(ny(24, 16, 30))
    assert state() == WATCHING


def test_an_exit_put_back_today_goes_when_the_broker_books_later(world):  # noqa: F811
    txn = world.lot()
    an_option()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 715.0
    world.run(ny(20, 9, 20))
    for o in all_orders(txn):                                 # as on the day itself
        if o.created_at.date() > date(2026, 12, 1):
            o.created_at = ny(20, 9, 20)
            update_instance(o)
    assert exits(txn) == [(1.0, 632.9828, None)]
    world.booked()
    world.run(ny(20, 9, 40))
    world.cancels_land()
    assert exits(txn) == [] and state() == HELD


def test_an_exit_the_owner_set_on_the_split_day_stays(world):  # noqa: F811
    from ba2_common.core.protective_legs import date_stated_levels
    txn = world.lot()
    an_option()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 9, 40))
    world.cancels_land()
    got = fresh(txn)
    date_stated_levels(got, None, 78.0)
    update_instance(got)
    assert world.acct.adjust_sl(got, 78.0, source="manual")
    world.run(ny(20, 9, 45))
    assert exits(txn) == [(1.0, 78.0, None)]


# a listing on a weekend ------------------------------------------------------------------------------------------------------

def test_a_weekend_listing_belongs_to_the_next_session(world):  # noqa: F811
    """Listed for Saturday 21, first traded on Monday 23: what was placed or stated on Sunday is on the old shares."""
    world.listed = {date(2026, 11, 21): 8.0}
    txn = world.lot()
    stop = all_orders(txn)[1]
    stop.created_at = ny(22, 12)
    update_instance(stop)
    world.run(ny(20, 15, 55))
    world.run(ny(21, 12))
    assert world.cancels == []
    world.run(ny(23, 9, 0))
    assert world.cancels == [stop.id]
    world.booked()
    world.run(ny(23, 9, 25))
    world.cancels_land()
    assert exits(txn) == [(8.0, NEW_STOP, None)]


def test_a_position_opened_the_friday_before_a_weekend_listing(world):  # noqa: F811
    world.listed = {date(2026, 11, 21): 8.0}
    txn = world.lot()
    txn.open_date = ny(20, 10)
    update_instance(txn)
    world.booked()
    world.run(ny(23, 5, 0))
    assert fresh(txn).quantity == 8.0


# the repair tool in another process --------------------------------------------------------------------------------------------

def test_two_processes_cannot_apply_the_same_split_twice(tmp_path, patch_db_engine, monkeypatch):
    """The other process (its own connection, no shared lock) applies it between our look and our write."""
    import json
    import sqlite3
    import ba2_common.core.db as pkg_db
    from sqlmodel import SQLModel, create_engine
    from tests.factories import create_account_definition
    path = tmp_path / "t.sqlite"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": 20})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pkg_db, "_engine", engine)
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=1.0, open_price=1119.99, stop_loss=632.9828)
    order = create_trading_order(account.id, "SNDK", 1.0, BUY, OrderType.MARKET, OrderStatus.FILLED, txn.id, filled_qty=1.0,
                                 open_price=1119.99, broker_order_id="a", created_at=BOUGHT)
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    result = []
    plan = split_day.LotPlan(1.0, 0.0, [order.id])
    mine = threading.Thread(target=lambda: result.append(split_day.rescale_lot(
        txn.id, day=DAY, ratio=8.0, plan=plan, price=None, opens=ny(20, 9, 30), now=ny(20, 5))))
    mine.start()
    mine.join(1.0)
    data = json.dumps({"stock_split": {"day": DAY.isoformat(), "ratio": 8.0, "fraction": 0.0, "fraction_price": None,
                                       "exit_side": "SELL"}})
    other.execute("insert into tradingorder (account_id, symbol, quantity, filled_qty, side, order_type, status, open_type, "
                  "transaction_id, asset_class, data) select account_id, symbol, 7, 7, side, order_type, status, 'EXTERNAL', "
                  "transaction_id, asset_class, ? from tradingorder where id = ?", (data, order.id))
    other.execute("COMMIT")
    other.close()
    mine.join(30)
    assert result == [None]
    assert get_instance(Transaction, txn.id).get_current_open_qty() == 8.0
    engine.dispose()


def test_an_exit_that_only_waits_in_the_app_is_missing_after_five_minutes(world, said):  # noqa: F811
    """Staged behind a cancel the broker never confirms."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 9, 35))
    for o in all_orders(txn):
        if o.status == OrderStatus.WAITING_TRIGGER:
            o.created_at = ny(20, 9, 35)
            update_instance(o)
    world.run(ny(20, 9, 39))
    assert alarms(said) == []
    world.run(ny(20, 9, 41))
    assert len(alarms(said)) == 1


def test_an_unknown_ratio_after_the_old_stop_fired(world):  # noqa: F811
    """SNDK without a ratio in the calendar, the app off at the open: 1 of the 8 shares is sold, the broker holds 7."""
    world.listed = {DAY: None}
    txn = world.lot()
    world.run(ny(19, 15, 55))
    stop = all_orders(txn)[1]
    stop.status, stop.filled_qty, stop.open_price = OrderStatus.FILLED, 1.0, 89.67
    update_instance(stop)
    world.held, world.avg, world.price = 7.0, 1119.99 / 8, 90.0
    world.run(ny(20, 9, 40))
    world.acct.refresh_transactions()
    assert (fresh(txn).status, fresh(txn).quantity) == (TransactionStatus.OPENED, 7.0) and exits(txn) == [(7.0, NEW_STOP, None)]


# third review: the end of a listing whose split shows in the price ------------------------------------------------------------------

def late_broker(world):  # noqa: F811
    """A real 8-for-1 the broker has not booked after three sessions."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 89.0
    world.run(ny(20, 9, 31))
    return txn


@pytest.mark.parametrize("now_priced", [89.0, None, 200.0], ids=["still shown", "no price", "a price that does not say"])
def test_a_split_the_price_showed_never_ends_with_the_old_stop_back(world, said, now_priced):  # noqa: F811
    txn = late_broker(world)
    world.price = now_priced
    for now in (ny(24, 16, 30), ny(25, 11), ny(27, 11), datetime(2026, 12, 21, 16, tzinfo=timezone.utc)):
        said.clear()
        world.run(now)
        world.cancels_land()
        assert exits(txn) == [] and state() == PULLED and split_day.open_question(world.acct.id, "SNDK", now=now)
        assert now == ny(24, 16, 30) or alarms(said)
    world.booked()
    world.run(datetime(2026, 12, 22, 16, tzinfo=timezone.utc))
    assert exits(txn) == [(8.0, NEW_STOP, None)]


def test_it_ends_when_the_price_comes_back(world):  # noqa: F811
    txn = late_broker(world)
    world.price = 700.0
    world.run(ny(25, 11))
    assert exits(txn) == [(1.0, 632.9828, None)]
    world.run(ny(25, 11, 5))
    assert state() == NOT_TAKEN


def test_a_listing_the_price_never_spoke_about_ends(world):  # noqa: F811
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = None
    world.run(ny(24, 16, 30))
    world.run(ny(24, 16, 35))
    assert state() == NOT_TAKEN and exits(txn) == [(1.0, 632.9828, None)]

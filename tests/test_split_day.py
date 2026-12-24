"""A stock split of an open expert position, hour by hour (core/split_day.py; plan 2026-12-22-live-split-handling).

The real case: dev 8080, SNDK transaction 465, 1 share bought at 1,119.99 with a stop at 632.98, 8-for-1 on Friday 2026-11-20. Alpaca
showed 8 shares that morning, the resting stop was neither cancelled nor adjusted and sold 1 share at 89.67 at the open; 7 shares
stayed unknown to the app and the booked result was -1,030.32. The order code is the real AlpacaAccount's; the broker is a fake."""
import types
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlmodel import select

from ba2_trade_platform.core import split_day, split_guard
from ba2_trade_platform.core.db import get_db, get_instance, update_instance
from ba2_trade_platform.core.models import ExpertRecommendation, TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import (APPLIED, HELD, NOT_TAKEN, PULLED, RESCALED, RESTORED, WATCHING,
                                                           PositionSplit)
from ba2_trade_platform.core.TradeManager import TradeManager
from ba2_trade_platform.core.types import (AssetClass, OrderDirection, OrderStatus, OrderType, TransactionStatus)
from tests.factories import (create_account_definition, create_expert_instance, create_recommendation, create_trading_order,
                             create_transaction)
from tests.test_alpaca_exit_legs_leave_working_orders import _account, _sl_comment

pytestmark = pytest.mark.usefixtures("reset_test_db")
BUY, SELL = OrderDirection.BUY, OrderDirection.SELL
DAY = date(2026, 11, 20)


def ny(day, hour, minute=0):
    """New York (winter) as UTC."""
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc) + timedelta(hours=5)


BOUGHT = ny(2, 9, 58)


class World:
    def __init__(self, monkeypatch, definition):
        self.definition = definition
        self.acct, self.cancels, self.submits = _account(monkeypatch, definition)
        self.held, self.avg, self.price, self.others = 1.0, 1119.99, 720.0, []
        self.listed = {DAY: 8.0}
        self.asked = 0
        monkeypatch.setattr(self.acct, "get_instrument_current_price", lambda *a, **k: self.price)
        monkeypatch.setattr(self.acct, "get_positions", self.positions, raising=False)
        monkeypatch.setattr(self.acct, "get_available_position_quantity", lambda s: abs(self.held), raising=False)
        monkeypatch.setattr(self.acct, "is_market_open", lambda: False, raising=False)
        monkeypatch.setattr("ba2_trade_platform.services.split_announcements.events",
                            lambda symbols: {"SNDK": dict(self.listed)} if "SNDK" in symbols and self.listed else {})
        from ba2_trade_platform.services import split_calendar_store as store
        monkeypatch.setattr(store, "split_inputs", lambda symbols, reload=True: store.SplitInputs({}, {}, {}, tuple(symbols)))
        monkeypatch.setattr("ba2_trade_platform.modules.accounts.get_account_class", lambda provider: (lambda _id: self.acct))
        split_day._SAID.clear()
        split_day._FIRST_LOOK.clear()
        split_day._TRIED.clear()

    def positions(self):
        self.asked += 1
        if self.held is None:
            return None
        rows = [types.SimpleNamespace(symbol="SNDK", qty=abs(self.held), side="short" if self.held < 0 else "long",
                                      avg_entry_price=self.avg)]
        return (rows if self.held else []) + self.others

    def lot(self, qty=1.0, cost=1119.99, stop=632.9828, tp=None, side=BUY, expert_id=None, status=TransactionStatus.OPENED, **kw):
        """An open position with its exit resting at the broker."""
        d = self.definition
        txn = create_transaction(symbol="SNDK", side=side, quantity=qty, open_price=cost, stop_loss=stop, take_profit=tp,
                                 status=status, expert_id=expert_id, **kw)
        txn.open_date = BOUGHT
        update_instance(txn)
        entry = self.order(txn, side, qty, OrderType.MARKET, OrderStatus.FILLED, filled_qty=qty, open_price=cost)
        if stop or tp:
            out = SELL if side == BUY else BUY
            kind = (OrderType.OCO if stop and tp else {SELL: OrderType.SELL_STOP, BUY: OrderType.BUY_STOP}[out] if stop
                    else {SELL: OrderType.SELL_LIMIT, BUY: OrderType.BUY_LIMIT}[out])
            self.order(txn, out, qty, kind, OrderStatus.NEW, stop_price=stop, limit_price=tp, comment=_sl_comment(d, txn, entry.id))
        return txn

    def order(self, txn, side, qty, kind, status, *, at=BOUGHT, sent=True, **kw):
        row = create_trading_order(self.definition.id, "SNDK", qty, side, kind, status, txn.id, created_at=at, **kw)
        if sent:
            row.broker_order_id = f"b{row.id}"
            update_instance(row)
        return row

    def booked(self, ratio=8.0):
        """The broker applies the split."""
        self.held, self.avg, self.price = self.held * ratio, self.avg / ratio, 89.67

    def run(self, now):
        split_day.run(self.acct, now=now)

    def cancels_land(self):
        """The broker confirms the cancels, the refresh sends what waited for them."""
        for o in all_orders():
            if o.status == OrderStatus.PENDING_CANCEL:
                o.status = OrderStatus.CANCELED
                update_instance(o)
        TradeManager()._check_all_waiting_trigger_orders()


def all_orders(txn=None):
    with get_db() as s:
        q = select(TradingOrder).order_by(TradingOrder.id)
        return list(s.exec(q if txn is None else q.where(TradingOrder.transaction_id == txn.id)).all())


def exits(txn):
    """(quantity, stop, limit) of what works at the broker for ``txn``."""
    return [(o.quantity, o.stop_price, o.limit_price) for o in all_orders(txn)
            if o.side != txn.side and o.status in (OrderStatus.NEW, OrderStatus.ACCEPTED) and o.broker_order_id]


def state():
    with get_db() as s:
        rows = s.exec(select(PositionSplit)).all()
    return rows[0].state if rows else None


def fresh(txn):
    return get_instance(Transaction, txn.id)


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch, create_account_definition(provider="AlpacaAccount"))


# ----------------------------------------------------------------------------------------------------------- the ordinary day

def test_a_day_without_a_listed_split_does_nothing(world):
    txn = world.lot()
    world.listed = {}
    world.run(ny(20, 9, 0))
    assert (world.asked, world.cancels, world.submits, state()) == (0, [], [], None)
    assert fresh(txn).open_price == 1119.99


def test_the_sndk_split_booked_overnight(world):
    """The whole story: noted the day before, booked in the night, the exit replaced before the open."""
    txn = world.lot(meta_data={"tpsl_anchor": {"stop": 1119.99}, "max_loss_stop": 632.9828})
    world.run(ny(19, 15, 55))
    assert state() == WATCHING and world.cancels == []

    world.booked()
    world.run(ny(20, 5, 0))
    got = fresh(txn)
    assert (got.quantity, got.open_price, got.stop_loss) == (8.0, 1119.99 / 8, pytest.approx(79.1229, abs=1e-3))
    assert got.meta_data["tpsl_anchor"]["stop"] == 1119.99 / 8 and got.meta_data["max_loss_stop"] == pytest.approx(79.12, abs=0.01)
    assert got.get_current_open_qty() == 8.0
    old = all_orders(txn)[1]
    assert old.status == OrderStatus.PENDING_CANCEL and old.stop_price == 632.9828           # the old order stays a fact
    assert all_orders(txn)[0].open_price == 1119.99

    world.cancels_land()
    assert exits(txn) == [(8.0, got.stop_loss, None)]
    world.run(ny(20, 5, 5))
    assert state() == APPLIED and len(world.submits) == 1


def test_what_the_owner_reads(world, monkeypatch):
    said = []
    monkeypatch.setattr(split_day, "log_activity", lambda severity, kind, text, **kw: said.append(text))
    world.lot()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    assert said[0].startswith("8-for-1 split of SNDK: 1 share at 1,119.99 is now 8 at 140.00, stop 632.98 is now 79.12")


def test_it_happens_once(world):
    txn = world.lot()
    world.booked()
    for minute in (0, 5, 10):
        world.run(ny(20, 5, minute))
    assert fresh(txn).quantity == 8.0 and sum("stock_split" in (o.data or {}) for o in all_orders(txn)) == 1
    # a restart that lost the stored state
    with get_db() as s:
        for row in s.exec(select(PositionSplit)).all():
            s.delete(row)
        s.commit()
    world.run(ny(20, 5, 15))
    assert fresh(txn).quantity == 8.0


def test_the_refresh_after_it_changes_nothing(world):
    txn = world.lot()
    world.booked()
    world.run(ny(20, 5, 0))
    before = fresh(txn).model_dump()
    world.acct.refresh_transactions()
    assert fresh(txn).model_dump() == before


# ----------------------------------------------------------------------------------------------- not confirmed before the open

def test_an_unconfirmed_split_changes_nothing_in_the_night(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 6, 0))
    assert world.cancels == [] and fresh(txn).stop_loss == 632.9828


def test_the_old_stop_cannot_fire_at_the_open(world):
    """The broker is late: the stop at 632.98 leaves the market at 09:00, and the new one is there as soon as it is booked."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    assert state() == PULLED and len(world.cancels) == 1
    world.price = 89.0                                        # the market opens on the new shares
    world.cancels_land()
    world.run(ny(20, 9, 25))
    assert exits(txn) == []
    world.booked()
    world.run(ny(20, 9, 31))
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_a_split_that_does_not_take_place_gives_the_old_stop_back_before_the_open(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 715.0                                       # a live quote near yesterday's 720
    world.run(ny(20, 9, 10))
    assert exits(txn) == []
    world.run(ny(20, 9, 20))
    assert state() == RESTORED and exits(txn) == [(1.0, 632.9828, None)]
    world.run(ny(20, 9, 25))
    world.run(ny(20, 9, 35))
    assert len(world.submits) == 1 and fresh(txn).stop_loss == 632.9828


def test_a_quote_from_yesterday_does_not_put_the_old_stop_back(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.run(ny(20, 9, 25))                                  # the price is still exactly yesterday's: it proves nothing
    assert state() == PULLED and exits(txn) == []
    world.price = 718.0
    world.run(ny(20, 9, 31))                                  # the first price of the session does
    assert exits(txn) == [(1.0, 632.9828, None)]


def test_a_restored_stop_is_replaced_when_the_broker_books_late(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.cancels_land()
    world.price = 715.0
    world.run(ny(20, 9, 20))
    world.booked()
    world.run(ny(20, 9, 31))
    world.cancels_land()
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_after_three_sessions_it_did_not_happen(world):
    world.lot()
    world.run(ny(19, 15, 55))
    world.price = 700.0
    world.run(ny(24, 16, 30))
    assert state() == NOT_TAKEN
    assert split_day.open_question(world.acct.id, "SNDK", now=ny(24, 17)) is None


def test_the_unreadable_book_changes_nothing_and_pulls_the_stop(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.held = None
    world.run(ny(20, 9, 0))
    assert state() == PULLED and fresh(txn).quantity == 1.0


# ---------------------------------------------------------------------------------------------------------------- catching up

def test_the_app_was_off_and_the_old_stop_fired(world):
    """SNDK as it happened. The share sold at 89.67 is one of the EIGHT; the other seven stay in the position, with a stop."""
    txn = world.lot()
    stop = all_orders(txn)[1]
    stop.status, stop.filled_qty, stop.open_price = OrderStatus.FILLED, 1.0, 89.67
    update_instance(stop)
    world.held, world.avg, world.price = 7.0, 1119.99 / 8, 90.0
    world.run(ny(20, 9, 40))
    world.acct.refresh_transactions()
    got = fresh(txn)
    assert (got.status, got.quantity, got.open_price) == (TransactionStatus.OPENED, 7.0, 1119.99 / 8)
    assert exits(txn) == [(7.0, got.stop_loss, None)]
    world.order(txn, SELL, 7.0, OrderType.MARKET, OrderStatus.FILLED, at=ny(25, 10), filled_qty=7.0, open_price=95.0)
    world.acct.refresh_transactions()
    got = fresh(txn)
    assert got.status == TransactionStatus.CLOSED
    assert (got.close_price - got.open_price) * got.quantity == pytest.approx(89.67 + 7 * 95 - 1119.99)


def test_catching_up_after_the_open(world):
    txn = world.lot()
    world.booked()
    world.run(ny(23, 11, 0))
    world.cancels_land()
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_a_sale_of_unclear_date_is_settled_by_the_count(world):
    """10 bought, 4 sold long ago at a price that looks like today's; 6 x 2 = 12."""
    world.listed = {DAY: 2.0}
    txn = world.lot(qty=10.0, cost=100.0, stop=80.0)
    world.order(txn, SELL, 4.0, OrderType.SELL_LIMIT, OrderStatus.FILLED, at=BOUGHT + timedelta(days=1), filled_qty=4.0,
                open_price=92.0)
    world.held, world.avg, world.price = 12.0, 50.0, 90.0
    world.run(ny(20, 5, 0))
    assert fresh(txn).get_current_open_qty() == 12.0


# ------------------------------------------------------------------------------------------------------- other shapes of position

def test_several_experts_hold_it_and_someone_else_does_too(world):
    a, b = world.lot(qty=2.0, cost=1100.0), world.lot(qty=3.0, cost=1000.0, stop=700.0, tp=1600.0)
    world.held, world.avg = 9.0, 1050.0                       # 4 shares are not the app's
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    world.cancels_land()
    assert exits(a) == [(16.0, pytest.approx(79.1229, abs=1e-3), None)] and exits(b) == [(24.0, 87.5, 200.0)]


def test_a_reverse_split_with_a_fraction(world):
    """25 shares, 1-for-10: 2 kept, half a share paid in cash. The new stop is never turned into a market sale before the open."""
    world.listed = {DAY: 0.1}
    txn = world.lot(qty=25.0, cost=4.0, stop=3.0)
    world.held, world.avg, world.price = 25.0, 4.0, 3.9
    world.run(ny(19, 15, 55))
    world.held, world.avg, world.price = 2.0, 40.0, 39.0
    world.run(ny(20, 5, 0))
    got = fresh(txn)
    assert (got.quantity, got.open_price, got.stop_loss) == (2.0, 40.0, 30.0) and got.get_current_open_qty() == 2.0
    from ba2_common.core.stock_splits import market_exit_barred
    assert market_exit_barred(got, ny(20, 9, 29)) and not market_exit_barred(got, ny(20, 9, 30))
    world.cancels_land()
    assert exits(txn) == [(2.0, 30.0, None)]
    world.order(txn, SELL, 2.0, OrderType.MARKET, OrderStatus.FILLED, at=ny(25, 10), filled_qty=2.0, open_price=45.0)
    world.acct.refresh_transactions()
    got = fresh(txn)
    assert (got.close_price - got.open_price) * got.quantity == pytest.approx(2 * 45 + 0.5 * 39 - 100)


def test_a_position_the_broker_paid_out_whole_is_left_to_the_owner(world):
    world.listed = {DAY: 0.1}
    txn = world.lot(qty=5.0, cost=4.0, stop=3.0)
    world.held, world.avg, world.price = 5.0, 4.0, 3.9
    world.run(ny(19, 15, 55))
    world.held, world.price = 0.0, 39.0
    world.run(ny(20, 9, 40))
    assert fresh(txn).quantity == 5.0 and state() in (HELD, PULLED)


def test_a_short_position(world):
    world.listed = {DAY: 2.0}
    txn = world.lot(qty=10.0, cost=100.0, stop=120.0, side=SELL)
    world.held, world.avg, world.price = -10.0, 100.0, 95.0
    world.run(ny(19, 15, 55))
    world.held, world.avg, world.price = -20.0, 50.0, 47.0
    world.run(ny(20, 5, 0))
    world.cancels_land()
    got = fresh(txn)
    assert (got.quantity, got.open_price, got.get_current_open_qty()) == (20.0, 50.0, -20.0)
    assert exits(txn) == [(20.0, 60.0, None)]


def test_shares_under_an_option_are_held_for_the_owner(world):
    txn = world.lot(qty=100.0, cost=100.0, stop=None)
    call = create_transaction(symbol="SNDK", side=SELL, quantity=1.0, asset_class=AssetClass.OPTION, multiplier=100,
                              option_strategy="covered_call")
    create_trading_order(world.acct.id, "SNDK", 1.0, SELL, OrderType.SELL_LIMIT, OrderStatus.FILLED, call.id, filled_qty=1.0,
                         asset_class=AssetClass.OPTION, contract_symbol="SNDK261218C01200000", created_at=BOUGHT)
    world.held, world.avg = 100.0, 100.0
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 9, 40))
    assert fresh(txn).quantity == 100.0
    assert "options" in split_day.open_question(world.acct.id, "SNDK", now=ny(20, 10))


def test_a_sale_in_progress_is_cancelled_and_left_to_the_stuck_close_sweep(world):
    txn = world.lot(stop=None, status=TransactionStatus.CLOSING)
    close = world.order(txn, SELL, 1.0, OrderType.MARKET, OrderStatus.ACCEPTED, at=ny(19, 18))
    world.booked()
    world.run(ny(20, 5, 0))
    got = fresh(txn)
    assert (got.status, got.quantity) == (TransactionStatus.CLOSING, 8.0) and world.cancels == [close.id]


def test_a_waiting_entry_is_cancelled(world):
    held = world.lot()
    txn = create_transaction(symbol="SNDK", quantity=2.0, status=TransactionStatus.WAITING, open_price=700.0)
    txn.open_date, txn.created_at = None, ny(18, 12)
    update_instance(txn)
    sent = world.order(txn, BUY, 2.0, OrderType.BUY_LIMIT, OrderStatus.NEW, at=ny(18, 12), limit_price=690.0)
    world.run(ny(20, 6, 0))
    assert world.cancels == []
    world.run(ny(20, 9, 0))
    assert sent.id in world.cancels and fresh(held).quantity == 1.0


def test_an_add_in_flight_goes_before_the_exit_is_sized(world):
    txn = world.lot()
    add = world.order(txn, BUY, 1.0, OrderType.BUY_LIMIT, OrderStatus.NEW, at=ny(19, 12), limit_price=600.0)
    world.booked()
    world.run(ny(20, 5, 0))
    assert add.id in world.cancels and exits(txn) == []
    world.cancels_land()
    world.run(ny(20, 5, 5))
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_a_position_opened_after_the_split_is_not_touched(world):
    world.lot()
    world.booked()
    late = create_transaction(symbol="SNDK", quantity=4.0, open_price=90.0, stop_loss=80.0)
    late.open_date = ny(20, 10)
    update_instance(late)
    world.order(late, BUY, 4.0, OrderType.MARKET, OrderStatus.FILLED, at=ny(20, 10), filled_qty=4.0, open_price=90.0)
    world.held = 12.0
    world.run(ny(20, 10, 30))
    assert (fresh(late).quantity, fresh(late).stop_loss) == (4.0, 80.0)


def test_a_busy_position_is_done_at_the_next_pass(world):
    from ba2_trade_platform.services._locks import transaction_lock
    a, b = world.lot(), world.lot()
    world.held = 2.0
    world.booked()
    lock = transaction_lock(b.id)
    lock.acquire()
    try:
        world.run(ny(20, 5, 0))
    finally:
        lock.release()
    assert (fresh(a).quantity, fresh(b).quantity, state()) == (8.0, 1.0, RESCALED)
    world.run(ny(20, 5, 5))
    assert fresh(b).quantity == 8.0


def test_the_owner_s_locked_levels_are_rescaled_too(world):
    txn = world.lot(sl_manual_override=True)
    world.booked()
    world.run(ny(20, 5, 0))
    world.cancels_land()
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)] and fresh(txn).sl_manual_override


def test_an_account_without_exit_orders_only_gets_its_numbers(world, monkeypatch):
    monkeypatch.setattr(type(world.acct), "supports_protective_legs", False)
    txn = world.lot(stop=None)
    txn.stop_loss = 632.98
    update_instance(txn)
    world.booked()
    world.run(ny(20, 5, 0))
    assert fresh(txn).quantity == 8.0 and all_orders(txn)[-1].data["stock_split"] and world.submits == []


# ------------------------------------------------------------------------------------------------------- refusals of the broker

def test_a_refused_exit_in_the_night_is_tried_again_from_nine(world):
    txn = world.lot()
    world.booked()
    good, world.acct.submit_order = world.acct.submit_order, lambda order, **kw: refuse(order)

    def refuse(order):
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.ERROR
        update_instance(o)
    world.run(ny(20, 5, 0))
    world.cancels_land()
    tried = len(all_orders(txn))
    world.run(ny(20, 5, 5))
    world.run(ny(20, 8, 55))
    assert len(all_orders(txn)) == tried
    world.acct.submit_order = good
    world.run(ny(20, 9, 0))
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_a_stop_the_broker_calls_through_the_market_is_not_sold_at_market_before_the_open(world, monkeypatch):
    """1-for-10: the new stop at 30 against the broker's last trade of 3.90, which is from before the split."""
    from ba2_common.core.interfaces import AccountInterface
    from ba2_common.core.types import BrokerOrderErrorReason
    txn = world.lot(meta_data={"no_market_exit_before": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})
    stop = all_orders(txn)[1]
    monkeypatch.setattr(world.acct, "_classify_order_error", lambda e: BrokerOrderErrorReason.STOP_THROUGH_MARKET)
    assert AccountInterface._handle_order_submit_error(world.acct, stop, RuntimeError("stop price")) is None
    got = get_instance(TradingOrder, stop.id)
    assert (got.status, got.order_type) == (OrderStatus.ERROR, OrderType.SELL_STOP)


# ------------------------------------------------------------------------------------------ what decides on the stored prices

def test_nothing_acts_on_the_old_prices_while_it_is_undecided(world):
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.price = 89.0
    world.run(ny(20, 9, 35))
    assert split_day.open_question(world.acct.id, "SNDK", now=ny(20, 9, 36))
    split_guard_now = split_guard._now
    split_guard._now = lambda: ny(20, 9, 36)
    try:
        assert "not settled" in split_guard.hold_reason(world.acct, fresh(txn), price=89.0, positions=world.positions)
        world.booked()
        world.run(ny(20, 9, 40))
        assert split_day.open_question(world.acct.id, "SNDK", now=ny(20, 9, 41)) is None
        assert split_guard.hold_reason(world.acct, fresh(txn), price=70.0, positions=world.positions) is None
    finally:
        split_guard._now = split_guard_now


def test_the_recommendations_rules_compare_with(world):
    expert = create_expert_instance(world.acct.id)
    rec = create_recommendation(expert.id, "SNDK", price_at_date=1100.0, target_price=1400.0, created_at=ny(18, 10),
                                data={"FMPRating": {"target_low": 800.0, "analysts": 12}})
    today = create_recommendation(expert.id, "SNDK", price_at_date=90.0, created_at=ny(20, 9, 0))
    other = create_recommendation(expert.id, "AAPL", price_at_date=200.0, created_at=ny(18, 10))
    world.lot(), world.lot()
    world.held = 2.0
    world.booked()
    world.run(ny(20, 9, 5))
    got = get_instance(ExpertRecommendation, rec.id)
    assert (got.price_at_date, got.target_price) == (137.5, 175.0)
    assert got.data["FMPRating"] == {"target_low": 100.0, "analysts": 12}
    assert got.data["before_split"]["2026-11-20"] == {"ratio": 8.0, "price_at_date": 1100.0, "target_price": 1400.0,
                                                      "target_low": 800.0}
    assert get_instance(ExpertRecommendation, today.id).price_at_date == 90.0
    assert get_instance(ExpertRecommendation, other.id).price_at_date == 200.0


def test_a_staged_exit_is_rescaled_with_its_reference(world):
    txn = world.lot(stop=None)
    txn.stop_loss = 632.9828
    update_instance(txn)
    staged = world.order(txn, SELL, 1.0, OrderType.SELL_STOP, OrderStatus.WAITING_TRIGGER, sent=False, stop_price=632.9828,
                         depends_on_order=all_orders(txn)[0].id, depends_order_status_trigger=OrderStatus.FILLED,
                         data={"tpsl_reference_price": 1119.99}, comment=_sl_comment(world.definition, txn, 1))
    world.booked()
    world.run(ny(20, 5, 0))
    got = get_instance(TradingOrder, staged.id)
    assert (got.quantity, got.data["tpsl_reference_price"]) == (8.0, 1119.99 / 8)
    world.cancels_land()                                      # sent by the sweep, not moved by the "re-base to the fill"
    assert exits(txn) == [(8.0, pytest.approx(79.1229, abs=1e-3), None)]


def test_the_owner_closes_before_the_app_applied_it(world):
    """The close sells all eight shares, not the one the app knew."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.booked()
    split_day.settle_before_close(world.acct, txn.id, now=ny(20, 9, 32))
    assert fresh(txn).get_current_open_qty() == 8.0


def test_the_owner_s_close_is_never_blocked(world, monkeypatch):
    txn = world.lot()
    monkeypatch.setattr(split_day, "_wanted", lambda *a: 1 / 0)
    split_day.settle_before_close(world.acct, txn.id)
    world.held = None
    monkeypatch.undo()


def test_a_failure_is_reported_and_costs_nobody_else(world, monkeypatch):
    world.lot()
    said = []
    monkeypatch.setattr(split_day.logger, "error", lambda m, *a, **k: said.append(str(m)))
    monkeypatch.setattr(split_day.Case, "step", lambda self: 1 / 0)
    world.run(ny(20, 9, 0))
    assert any("could not be handled" in m for m in said)


def test_the_refresh_runs_it_before_the_transactions(world, monkeypatch):
    order = []
    monkeypatch.setattr(split_day, "run", lambda account, now=None: order.append("split"))
    for name in ("refresh_positions", "refresh_orders", "refresh_transactions"):
        monkeypatch.setattr(world.acct, name, lambda *a, _n=name, **k: order.append(_n), raising=False)
    monkeypatch.setattr(world.acct, "reconcile_externally_closed_transactions", lambda: 0, raising=False)
    TradeManager().refresh_accounts()
    assert order.index("refresh_orders") < order.index("split") < order.index("refresh_transactions")


def test_the_job_around_the_open_costs_nothing_without_a_split(world, monkeypatch):
    world.lot()
    touched = []
    monkeypatch.setattr(world.acct, "refresh_orders", lambda **k: touched.append(1), raising=False)
    monkeypatch.setattr(split_day, "_now", lambda: ny(20, 9, 0))
    world.listed = {}
    TradeManager().run_split_day()
    assert touched == []
    world.listed = {DAY: 8.0}
    TradeManager().run_split_day()
    assert touched == [1]


# ------------------------------------------------------------------------------------------------- the callers that must wait

@pytest.fixture
def undecided(world):
    txn = world.lot()
    today = datetime.now(timezone.utc)
    with get_db() as s:
        s.add(PositionSplit(account_id=world.acct.id, symbol="SNDK", ratio=8.0, state=HELD,
                            split_day=split_day.split_basis.trading_day(today).isoformat()))
        s.commit()
    return txn


def test_an_expert_or_rule_does_not_move_the_stop_meanwhile_the_owner_does(world, undecided):
    assert world.acct.adjust_sl(fresh(undecided), 85.0, source="ruleset") is False
    assert fresh(undecided).stop_loss == 632.9828 and world.cancels == []
    assert world.acct.adjust_sl(fresh(undecided), 85.0, source="manual") is True


def test_a_position_opened_after_the_split_day_is_managed_as_usual(world, undecided):
    now = datetime.now(timezone.utc)
    assert split_day.open_question(world.acct.id, "SNDK", opened=now) is None
    assert split_day.open_question(world.acct.id, "SNDK", opened=now - timedelta(days=5))


def test_the_smart_risk_manager_does_not_close_it(world, undecided):
    from ba2_trade_platform.core.SmartRiskManagerToolkit import SmartRiskManagerToolkit
    kit = object.__new__(SmartRiskManagerToolkit)
    kit.account = types.SimpleNamespace(id=world.acct.id, close_transaction=lambda _id: 1 / 0)
    kit._validate_transaction_ownership = lambda _id: fresh(undecided)
    got = SmartRiskManagerToolkit.close_position(kit, undecided.id, "-92 %")
    assert got["success"] is False and "not settled" in got["message"]


def test_a_level_the_owner_entered_on_the_split_day_is_not_divided_again(world):
    from ba2_common.core.protective_legs import EXIT_LEVELS_SET_AT_KEY
    txn = world.lot(tp=1600.0, stop=632.98)
    world.run(ny(19, 15, 55))
    got = fresh(txn)
    got.stop_loss, got.meta_data = 80.0, {EXIT_LEVELS_SET_AT_KEY: {"sl": ny(20, 8).isoformat(), "tp": ny(3, 8).isoformat()}}
    update_instance(got)
    world.booked()
    world.run(ny(20, 9, 35))
    assert (fresh(txn).stop_loss, fresh(txn).take_profit) == (80.0, 200.0)


def test_the_close_button_settles_the_split_first(monkeypatch):
    from ba2_trade_platform.services import trades
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=1.0)
    create_trading_order(account.id, "SNDK", 1.0, status=OrderStatus.FILLED, transaction_id=txn.id)
    asked, fake = [], types.SimpleNamespace(id=account.id)
    monkeypatch.setattr(trades, "get_account_instance_from_transaction", lambda _id: fake)
    monkeypatch.setattr(split_day, "settle_before_close", lambda acct, _id: asked.append((acct, _id)))
    trades.prepare_close(txn.id).release()
    assert asked == [(fake, txn.id)]


def test_the_job_is_scheduled_around_the_open():
    from apscheduler.schedulers.background import BackgroundScheduler
    from ba2_trade_platform.core import JobManager as JM
    manager = object.__new__(JM.JobManager)
    manager._scheduler, manager._scheduled_jobs = BackgroundScheduler(), {}
    manager._schedule_split_day_job()
    before, *_later = both = manager._scheduled_jobs[JM.SPLIT_DAY_JOB_ID].trigger.triggers
    from zoneinfo import ZoneInfo
    at = datetime(2026, 11, 20, 9, 26, tzinfo=ZoneInfo("America/New_York"))
    looks = []
    for _ in range(3):
        at = min(t.get_next_fire_time(at, at + timedelta(seconds=1)) for t in both)
        looks.append(at.strftime("%H:%M:%S"))
    assert looks == ["09:30:30", "09:31:30", "09:32:30"]
    trigger = before
    fields = {f.name: str(f) for f in trigger.fields}
    assert (fields["hour"], fields["minute"], str(trigger.timezone)) == ("9", "0,10,20,25", "America/New_York")


# ------------------------------------------------------------------------------------------- a listing that is never decided

@pytest.mark.parametrize("ratio", [1.05, 1.15, 0.9])
def test_a_small_ratio_never_blocks_and_ends_after_three_sessions(world, ratio, monkeypatch):
    """A stock dividend cannot be told from a price move: only the broker's figures decide, and nobody waits for them."""
    world.listed = {DAY: ratio}
    txn = world.lot()
    for now in (ny(19, 15, 55), ny(20, 9, 0), ny(20, 9, 31), ny(23, 10)):
        world.run(now)
        assert split_day.open_question(world.acct.id, "SNDK", now=now) is None and world.cancels == []
        monkeypatch.setattr(split_guard, "_now", lambda now=now: now)
        assert split_guard.hold_reason(world.acct, fresh(txn), price=600.0, positions=world.positions) is None
    world.run(ny(24, 16, 30))
    assert state() == NOT_TAKEN and split_day.due_now(ny(26, 9)) is False


def test_a_small_ratio_the_broker_books_is_applied(world):
    world.listed = {DAY: 1.05}
    txn = world.lot(qty=100.0, cost=105.0, stop=84.0)
    world.held, world.avg, world.price = 100.0, 105.0, 110.0
    world.run(ny(19, 15, 55))
    world.held, world.avg = 105.0, 100.0
    world.run(ny(20, 5, 0))
    assert (fresh(txn).quantity, fresh(txn).stop_loss) == (105.0, 80.0)


def test_an_unknown_ratio_is_undecided_for_three_sessions_and_then_dropped(world):
    world.listed = {DAY: None}
    world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 35))
    assert state() == WATCHING and split_day.open_question(world.acct.id, "SNDK", now=ny(20, 10))
    world.run(ny(24, 16, 30))
    assert state() == NOT_TAKEN and split_day.open_question(world.acct.id, "SNDK", now=ny(24, 17)) is None


def test_an_unknown_ratio_the_broker_did_book_is_applied_however_late(world):
    world.listed = {DAY: None}
    world.lot()
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(24, 16, 30))
    assert state() == RESCALED


def test_a_small_ratio_leaves_a_waiting_entry_alone(world):
    world.listed = {DAY: 1.1}
    txn = create_transaction(symbol="SNDK", quantity=2.0, status=TransactionStatus.WAITING, open_price=700.0)
    txn.open_date, txn.created_at = None, ny(18, 12)
    update_instance(txn)
    world.order(txn, BUY, 2.0, OrderType.BUY_LIMIT, OrderStatus.NEW, at=ny(18, 12), limit_price=690.0)
    world.run(ny(20, 9, 0))
    assert world.cancels == []


# --------------------------------------------------------------------------------------------- interrupted between two steps

def test_a_crash_right_after_the_cancel_still_gives_the_stop_back(world):
    """The intention is stored before the first cancel is sent."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    good = world.acct.cancel_order

    def cancel_then_die(order_id):
        good(order_id)
        raise KeyboardInterrupt
    world.acct.cancel_order = cancel_then_die
    with pytest.raises(KeyboardInterrupt):
        world.run(ny(20, 9, 0))
    world.acct.cancel_order = good
    assert state() == PULLED
    world.cancels_land()
    world.price = 715.0
    world.run(ny(20, 9, 31))
    world.price = 716.0
    world.run(ny(20, 9, 32))
    assert exits(txn) == [(1.0, 632.9828, None)]


def test_a_watched_position_without_an_exit_gets_it_back(world):
    """However it was lost, the refresh sweeps do not put it back while the split is undecided."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    stop = all_orders(txn)[1]
    stop.status = OrderStatus.CANCELED
    update_instance(stop)
    world.price = 715.0
    world.run(ny(20, 9, 40))
    world.price = 716.0
    world.run(ny(20, 9, 41))
    assert exits(txn) == [(1.0, 632.9828, None)] and state() == RESTORED


def test_an_exit_the_owner_cancelled_stays_cancelled(world):
    from ba2_common.core.protective_legs import mark_exit_cancelled_by_owner
    txn = world.lot()
    stop, got = all_orders(txn)[1], fresh(txn)
    stop.status = OrderStatus.CANCELED
    update_instance(stop)
    mark_exit_cancelled_by_owner(got, stop.id)
    update_instance(got)
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    assert fresh(txn).quantity == 8.0 and exits(txn) == [] and state() == APPLIED


def test_a_busy_position_does_not_keep_the_other_stop_in_the_market(world):
    from ba2_trade_platform.services._locks import transaction_lock
    a, b = world.lot(), world.lot()
    world.held = 2.0
    world.run(ny(19, 15, 55))
    lock = transaction_lock(a.id)
    lock.acquire()
    try:
        world.run(ny(20, 9, 0))
    finally:
        lock.release()
    assert world.cancels == [all_orders(b)[1].id] and state() == PULLED
    world.run(ny(20, 9, 10))
    assert sorted(world.cancels) == [all_orders(a)[1].id, all_orders(b)[1].id]


def test_a_refused_cancel_is_asked_again_at_every_pass(world):
    world.lot()
    world.run(ny(19, 15, 55))
    good, asked = world.acct.cancel_order, []
    world.acct.cancel_order = lambda order_id: asked.append(order_id)
    for minute in (0, 10, 20):
        world.run(ny(20, 9, minute))
    assert len(asked) == 3
    world.booked()                                            # and in the night, once the broker has booked it
    world.acct.cancel_order = good
    world.run(ny(20, 9, 25))
    assert len(world.cancels) == 1


def test_a_refused_cancel_after_the_booking_is_asked_again_in_the_night(world):
    world.lot()
    world.booked()
    asked = []
    world.acct.cancel_order = lambda order_id: asked.append(order_id)
    for minute in (0, 5, 10, 15):
        world.run(ny(20, 5, minute))
    assert len(asked) == 4


def test_a_busy_refresh_on_a_split_day_is_said_and_tried_again_within_a_minute(world, monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from ba2_trade_platform.core import JobManager as JM, TradeManager as TM
    said = []
    manager = TradeManager()
    monkeypatch.setattr(manager.logger, "error", lambda m, *a, **k: said.append(str(m)))
    monkeypatch.setattr(TM, "_SPLIT_LOCK_SECONDS", 0.01)
    monkeypatch.setattr(split_day, "accounts_due", lambda now=None: [world.acct.id])
    TM._REFRESH_LOCK.acquire()
    try:
        assert manager.run_split_day() is False
    finally:
        TM._REFRESH_LOCK.release()
    assert any("split" in m.lower() for m in said)
    jobs = object.__new__(JM.JobManager)
    jobs._scheduler, jobs._scheduled_jobs = BackgroundScheduler(), {}
    monkeypatch.setattr(TM, "get_trade_manager", lambda: types.SimpleNamespace(run_split_day=lambda: False))
    jobs._execute_split_day()
    retry, = jobs._scheduler.get_jobs()
    assert (retry.trigger.run_date - datetime.now(timezone.utc)).total_seconds() < 60


# ------------------------------------------------------------------------------------- a wrong listing and no pre-market price

def test_a_wrong_listing_is_decided_at_the_first_live_price_after_the_open(world):
    """No quote moved before the open. The first one that does, a minute into the session, gives the stop back."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    for minute in (0, 10, 20, 25):
        world.run(ny(20, 9, minute))
        world.cancels_land()
    world.run(ny(20, 9, 30) + timedelta(seconds=30))          # still yesterday's price: a cached quote proves nothing
    assert exits(txn) == []
    assert split_day.accounts_due(ny(20, 9, 31)) == [world.acct.id]
    world.price = 717.0
    world.run(ny(20, 9, 31) + timedelta(seconds=30))
    assert exits(txn) == [(1.0, 632.9828, None)]
    assert split_day.accounts_due(ny(20, 9, 32)) == []


def test_a_price_that_never_moved_since_the_night_is_not_live(world):
    """The app noted 720 at 15:55, the vendor kept showing the 16:00 close of 718 the next morning."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.price = 718.0
    for minute in (0, 10, 20, 25):
        world.run(ny(20, 9, minute))
        world.cancels_land()
    assert state() == PULLED and exits(txn) == []


def test_the_breached_stop_check_works_on_a_price_of_the_old_shares(world, monkeypatch):
    """A crash on the day of a wrong listing: 720 -> 600, stop 632.98. It is sold; at 90 it is not."""
    txn = world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    monkeypatch.setattr(split_guard, "_now", lambda: ny(20, 9, 35))
    from ba2_trade_platform.services import split_calendar_store as store
    monkeypatch.setattr(store, "split_inputs", lambda symbols, reload=True: store.SplitInputs(
        {"SNDK": [DAY]}, {}, {"SNDK": ny(20, 1)}, ()))
    monkeypatch.setattr(split_day.split_basis, "read_calendar", lambda *a, **k: [(DAY, 8.0)])
    ask = lambda price: split_guard.hold_reason(world.acct, fresh(txn), price=price, positions=world.positions)
    assert ask(720.0) and ask(90.0) and ask(None)
    world.price = 600.0
    world.run(ny(20, 9, 35))                                  # the refresh looks at the split before it looks at the stops
    assert ask(600.0) is None


def test_the_alarm_repeats_while_nothing_settles_it(world, monkeypatch):
    said = []
    monkeypatch.setattr(split_day.logger, "error", lambda m, *a, **k: said.append(str(m)))
    world.lot()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    world.price = None
    for minute in range(31, 59):
        world.run(ny(20, 9, minute))
    assert sum("NO exit order" in m for m in said) == 2


def test_only_the_account_with_the_split_is_looked_at_every_minute(world):
    world.lot()
    other = create_account_definition()
    world.run(ny(19, 15, 55))
    world.run(ny(20, 9, 0))
    assert other.id not in split_day.accounts_due(ny(20, 10, 0))
    assert split_day.accounts_due(ny(23, 10, 0)) == []        # later sessions: the ordinary refresh


# ------------------------------------------------------------------------------------------ the share count alone is not enough

def test_a_manual_buy_of_the_same_size_is_not_a_split(world):
    """10 shares held, 10 bought by hand on the day of a wrong 2-for-1 listing."""
    world.listed = {DAY: 2.0}
    txn = world.lot(qty=10.0, cost=100.0, stop=80.0)
    world.held, world.avg, world.price = 10.0, 100.0, 95.0
    world.run(ny(19, 15, 55))
    world.held, world.avg = 20.0, 97.0
    world.run(ny(20, 5, 0))
    world.price = 94.0
    world.run(ny(20, 9, 35))
    assert fresh(txn).quantity == 10.0 and fresh(txn).stop_loss == 80.0


@pytest.mark.parametrize("avg", [None, 60.0])
def test_the_count_and_the_price_together_confirm(world, avg):
    """A broker without an average price, or one moved by another purchase."""
    world.listed = {DAY: 2.0}
    txn = world.lot(qty=10.0, cost=100.0, stop=80.0)
    world.held, world.avg, world.price = 10.0, 100.0, 95.0
    world.run(ny(19, 15, 55))
    world.held, world.avg = 20.0, avg
    world.run(ny(20, 5, 0))
    assert fresh(txn).quantity == 10.0                        # the price is still yesterday's
    world.price = 48.0
    world.run(ny(20, 9, 5))
    assert fresh(txn).quantity == 20.0


def test_a_small_ratio_needs_the_average_price_too(world):
    world.listed = {DAY: 1.05}
    txn = world.lot(qty=100.0, cost=105.0, stop=84.0)
    world.held, world.avg, world.price = 100.0, 105.0, 110.0
    world.run(ny(19, 15, 55))
    world.held, world.avg = 105.0, 105.2                      # five shares bought by hand
    world.run(ny(20, 9, 35))
    assert fresh(txn).quantity == 100.0


def test_shares_under_an_option_lose_the_old_stop_as_soon_as_the_broker_books_it(world):
    world.lot()
    call = create_transaction(symbol="SNDK", side=SELL, quantity=1.0, asset_class=AssetClass.OPTION, multiplier=100)
    create_trading_order(world.acct.id, "SNDK", 1.0, SELL, OrderType.SELL_LIMIT, OrderStatus.FILLED, call.id, filled_qty=1.0,
                         asset_class=AssetClass.OPTION, contract_symbol="SNDK261218C01200000", created_at=BOUGHT)
    world.run(ny(19, 15, 55))
    world.booked()
    world.run(ny(20, 5, 0))
    assert len(world.cancels) == 1 and state() == HELD and exits(call) == []

"""TastyTrade EXPERT protective legs: the shared ProtectiveLegsMixin plus the adapter's OCO
submission, cancel and refresh, driven through the REAL TastyTradeAccount methods against the FAKE
broker in tests/allocator_protection_fakes.py. No broker is ever contacted (no dry run either).

Design: docs/plans/2026-11-11-tastytrade-expert-trading-design.md section 7.
"""
import inspect
import time
from decimal import Decimal

import pytest
from tastytrade.order import ComplexOrderType, OrderAction, OrderTimeInForce
from tastytrade.order import OrderStatus as TTOrderStatus
from tastytrade.order import OrderType as TTOrderType
from tastytrade.utils import TastytradeError

from ba2_common.core.protective_legs import ProtectiveLegsMixin
import ba2_trade_platform.core.allocator_protection_models  # noqa: F401 -- registers the tables before_sale reads
from ba2_trade_platform.core.db import get_db, get_instance
from ba2_trade_platform.core.models import TradingOrder
from ba2_trade_platform.core.types import (
    BrokerOrderErrorReason, OrderDirection, OrderStatus, OrderType, TransactionStatus)
from ba2_trade_platform.modules.accounts.TastyTradeAccount import TastyTradeAccount
from sqlmodel import select
from tests.allocator_protection_fakes import FakeTastyBroker, make_account, patch_equity
from tests.factories import create_account_definition, create_trading_order, create_transaction


@pytest.fixture
def broker():
    b = FakeTastyBroker()
    b.positions["ABC"] = Decimal(10)
    b.prices["ABC"] = 50.0
    return b


@pytest.fixture
def acct(broker):
    acct_def = create_account_definition(name="Tasty", provider="TastyTrade")
    with patch_equity(broker):
        account = make_account(broker, account_id=acct_def.id)
        # the precision table is a network read in production; whole shares need no guess
        account._quantity_precision_cache = (time.time(), {None: 5})
        # the public price seam answers a single symbol with a float, a list with a dict
        account.get_instrument_current_price = lambda symbols, price_type="bid": (
            broker.prices.get(symbols) if isinstance(symbols, str)
            else {s: broker.prices.get(s) for s in symbols})
        yield account


def _txn(side=OrderDirection.BUY, status=TransactionStatus.OPENED, tp=60.0, sl=45.0):
    return create_transaction(symbol="ABC", quantity=4.0, side=side, status=status,
                              take_profit=tp, stop_loss=sl)


def _oco_row(acct, txn, *, side=OrderDirection.SELL, qty=4.0, tp=60.0, sl=45.0):
    return create_trading_order(account_id=acct.id, symbol="ABC", quantity=qty, side=side,
                                order_type=OrderType.OCO, status=OrderStatus.PENDING,
                                transaction_id=txn.id, limit_price=tp, stop_price=sl,
                                comment="1700000000-TPSL-[ACC:1/TR:1/P:1]")


def _children(parent_id):
    with get_db() as session:
        return session.exec(select(TradingOrder).where(
            TradingOrder.parent_order_id == parent_id)).all()


# ----------------------------------------------------------------------------- capability

def test_tastytrade_now_maintains_protective_legs_through_the_shared_mixin():
    assert issubclass(TastyTradeAccount, ProtectiveLegsMixin)
    assert TastyTradeAccount.supports_protective_legs is True
    assert inspect.unwrap(TastyTradeAccount.adjust_tp_sl) is ProtectiveLegsMixin.adjust_tp_sl
    assert inspect.unwrap(TastyTradeAccount.adjust_tp) is ProtectiveLegsMixin.adjust_tp
    assert inspect.unwrap(TastyTradeAccount.adjust_sl) is ProtectiveLegsMixin.adjust_sl


def test_tastytrade_parks_opening_market_orders_until_the_open():
    assert TastyTradeAccount.waits_for_market_open_before_opening_market_orders is True


def test_modify_in_place_is_still_unsupported(acct):
    assert acct.modify_order("1") is None


# ----------------------------------------------------------------------------- OCO submission

def test_an_oco_row_goes_out_as_one_live_oco_complex_order(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)

    result = acct._submit_order_impl(parent)

    assert [dry for dry, _ in broker.place_calls] == [False]       # ONE live call, never a plain order
    assert broker.single_place_calls == []
    sent = broker.place_calls[0][1]
    assert sent.type == ComplexOrderType.OCO
    tp, sl = sent.orders
    assert tp.order_type == TTOrderType.LIMIT and tp.price == Decimal("60.0")    # credit: positive
    assert sl.order_type == TTOrderType.STOP and sl.stop_trigger == Decimal("45.0")
    assert sl.price is None                                       # a PLAIN stop, not a stop-limit
    for order in (tp, sl):
        assert order.time_in_force == OrderTimeInForce.GTC
        assert [leg.action for leg in order.legs] == [OrderAction.SELL_TO_CLOSE]
        assert order.legs[0].quantity == Decimal(4)

    children = _children(parent.id)
    assert len(children) == 1
    child = children[0]
    # each leg is tagged with ITS OWN row id: refresh_orders syncs each leg onto its row
    assert tp.external_identifier == str(parent.id)
    assert sl.external_identifier == str(child.id)

    members = broker.complex[9000]["members"]
    tp_member = next(m for m in members if m.order_type == TTOrderType.LIMIT)
    sl_member = next(m for m in members if m.order_type == TTOrderType.STOP)
    stored = get_instance(TradingOrder, parent.id)
    assert result is not None and result.id == parent.id
    assert stored.broker_order_id == str(tp_member.id)
    assert stored.status == OrderStatus.ACCEPTED                    # TastyTrade "Live"
    assert stored.data["tastytrade"]["complex_order_id"] == 9000
    assert stored.legs_broker_ids == [str(tp_member.id), str(sl_member.id)]
    assert child.order_type == OrderType.SELL_STOP and child.side == OrderDirection.SELL
    assert child.stop_price == 45.0 and child.quantity == 4.0
    assert child.transaction_id == txn.id
    assert "-OCO-SL-[" in child.comment
    fresh_child = get_instance(TradingOrder, child.id)
    assert fresh_child.broker_order_id == str(sl_member.id)
    assert fresh_child.status == OrderStatus.ACCEPTED


def test_a_short_positions_oco_buys_to_close_and_pays_a_debit(acct, broker):
    txn = _txn(side=OrderDirection.SELL, tp=40.0, sl=55.0)
    parent = _oco_row(acct, txn, side=OrderDirection.BUY, tp=40.0, sl=55.0)

    acct._submit_order_impl(parent)

    tp, sl = broker.place_calls[0][1].orders
    assert tp.price == Decimal("-40.0")                         # debit: negative
    assert sl.stop_trigger == Decimal("55.0")
    assert [l.action for o in (tp, sl) for l in o.legs] == [OrderAction.BUY_TO_CLOSE] * 2
    assert _children(parent.id)[0].order_type == OrderType.BUY_STOP


@pytest.mark.parametrize("qty", [2.5, 0.0])
def test_a_fractional_or_empty_oco_is_refused_before_any_broker_call(acct, broker, qty):
    txn = _txn()
    parent = _oco_row(acct, txn, qty=qty)

    assert acct._submit_order_impl(parent) is None

    assert broker.place_calls == []
    stored = get_instance(TradingOrder, parent.id)
    assert stored.status == OrderStatus.ERROR
    assert "whole" in stored.comment.lower()
    assert _children(parent.id) == []


@pytest.mark.parametrize("tp,sl", [(45.0, 60.0), (50.0, 50.0), (None, 45.0), (60.0, None)])
def test_an_inverted_or_incomplete_oco_is_refused_before_any_broker_call(acct, broker, tp, sl):
    txn = _txn()
    parent = _oco_row(acct, txn, tp=tp, sl=sl)

    assert acct._submit_order_impl(parent) is None

    assert broker.place_calls == []
    assert get_instance(TradingOrder, parent.id).status == OrderStatus.ERROR


def test_a_margin_refusal_marks_both_legs_error_with_the_brokers_words(acct, broker):
    """A deep stop is margin-checked at its trigger (A11): the position is then unprotected,
    and that is said loudly on both rows, classified insufficient funds (no retry)."""
    broker.raise_on_place = TastytradeError(
        "margin_check_failed: Your account does not have sufficient buying power")
    txn = _txn()
    parent = _oco_row(acct, txn)

    assert acct._submit_order_impl(parent) is None

    stored = get_instance(TradingOrder, parent.id)
    assert stored.status == OrderStatus.ERROR
    assert "[insufficient_funds]" in stored.comment and "margin_check_failed" in stored.comment
    children = _children(parent.id)
    assert len(children) == 1 and children[0].status == OrderStatus.ERROR
    assert "margin_check_failed" in children[0].comment


def test_the_margin_refusal_is_classified_insufficient_funds(acct):
    assert acct._classify_order_error(
        TastytradeError("margin_check_failed: nope")) == BrokerOrderErrorReason.INSUFFICIENT_FUNDS


def test_an_oco_row_already_sent_is_never_sent_again(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)

    again = acct._submit_order_impl(get_instance(TradingOrder, parent.id))

    assert len(broker.place_calls) == 1
    assert again.broker_order_id == get_instance(TradingOrder, parent.id).broker_order_id


# ----------------------------------------------------------------------------- open/close action

@pytest.mark.parametrize("order_type,price_field", [(OrderType.SELL_LIMIT, "limit_price"),
                                                    (OrderType.SELL_STOP, "stop_price")])
def test_a_single_exit_leg_sells_to_close_even_without_the_closing_flag(acct, broker, order_type,
                                                                          price_field):
    """The mixin submits its exit rows with is_closing_order=False. TastyTrade encodes open/close
    in the leg ACTION, so a SELL against a long transaction must still be SELL_TO_CLOSE -- a
    SELL_TO_OPEN would open a short beside the long."""
    txn = _txn()
    row = create_trading_order(account_id=acct.id, symbol="ABC", quantity=4.0,
                               side=OrderDirection.SELL, order_type=order_type,
                               status=OrderStatus.PENDING, transaction_id=txn.id,
                               **{price_field: 55.0})

    acct._submit_order_impl(row)

    live = [o for dry, o in broker.single_place_calls if not dry]
    assert len(live) == 1
    assert live[0].legs[0].action == OrderAction.SELL_TO_CLOSE
    assert live[0].time_in_force == OrderTimeInForce.GTC


def test_an_opening_entry_still_buys_to_open(acct, broker):
    txn = _txn(status=TransactionStatus.WAITING)
    entry = create_trading_order(account_id=acct.id, symbol="ABC", quantity=4.0,
                                 side=OrderDirection.BUY, order_type=OrderType.MARKET,
                                 status=OrderStatus.PENDING, transaction_id=txn.id)

    acct._submit_order_impl(entry, tp_price=60.0, sl_price=45.0)    # accepted, legs come from adjust_*

    live = [o for dry, o in broker.single_place_calls if not dry]
    assert [o.legs[0].action for o in live] == [OrderAction.BUY_TO_OPEN]
    assert broker.place_calls == []


def test_a_native_complex_entry_is_still_refused(acct, broker):
    txn = _txn(status=TransactionStatus.WAITING)
    entry = create_trading_order(account_id=acct.id, symbol="ABC", quantity=4.0,
                                 side=OrderDirection.BUY, order_type=OrderType.MARKET,
                                 status=OrderStatus.PENDING, transaction_id=txn.id)
    with pytest.raises(NotImplementedError):
        acct._submit_order_impl(entry, sl_price=45.0, use_complex_order=True)
    assert broker.single_place_calls == [] and broker.place_calls == []


# ----------------------------------------------------------------------------- cancel

def test_cancelling_either_oco_row_deletes_the_complex_order_once(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    child = _children(parent.id)[0]

    assert acct.cancel_order(str(parent.id)) is True
    assert acct.cancel_order(str(child.id)) is True                # the pair is already going

    assert broker.delete_calls == [9000]
    assert broker.single_delete_calls == []                        # never a plain leg delete
    assert get_instance(TradingOrder, parent.id).status == OrderStatus.PENDING_CANCEL
    assert get_instance(TradingOrder, child.id).status == OrderStatus.PENDING_CANCEL


def test_cancelling_the_child_first_also_deletes_the_complex_order(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    child = _children(parent.id)[0]

    assert acct.cancel_order(str(child.id)) is True

    assert broker.delete_calls == [9000]
    assert get_instance(TradingOrder, parent.id).status == OrderStatus.PENDING_CANCEL


def test_a_failed_complex_delete_is_reported_not_assumed(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    broker.raise_on_delete = TastytradeError("delete refused")

    assert acct.cancel_order(str(parent.id)) is False
    assert get_instance(TradingOrder, parent.id).status == OrderStatus.ACCEPTED


def test_refresh_promotes_both_legs_once_the_cancel_is_confirmed(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    child = _children(parent.id)[0]
    acct.cancel_order(str(parent.id))
    broker.external_cancel(9000)                                   # the broker confirms

    assert acct.refresh_orders() is True

    assert get_instance(TradingOrder, parent.id).status == OrderStatus.CANCELED
    assert get_instance(TradingOrder, child.id).status == OrderStatus.CANCELED


# ----------------------------------------------------------------------------- refresh after a fill

def test_a_take_profit_fill_reads_back_as_filled_parent_and_cancelled_stop(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    child = _children(parent.id)[0]
    broker.fill(9000, "TP")

    assert acct.refresh_orders() is True

    stored = get_instance(TradingOrder, parent.id)
    assert stored.status == OrderStatus.FILLED and stored.filled_qty == 4.0
    assert stored.open_price == pytest.approx(60.0)
    assert get_instance(TradingOrder, child.id).status == OrderStatus.CANCELED


def test_a_stop_fill_reads_back_as_filled_child_and_cancelled_parent(acct, broker):
    txn = _txn()
    parent = _oco_row(acct, txn)
    acct._submit_order_impl(parent)
    child = _children(parent.id)[0]
    broker.fill(9000, "SL")

    acct.refresh_orders()

    assert get_instance(TradingOrder, parent.id).status == OrderStatus.CANCELED
    stored_child = get_instance(TradingOrder, child.id)
    assert stored_child.status == OrderStatus.FILLED
    assert stored_child.open_price == pytest.approx(45.0)


# ----------------------------------------------------------------------------- the mixin on a waiting entry

def test_adjust_tp_sl_on_a_waiting_entry_stages_one_db_only_oco_and_sends_nothing(acct, broker):
    """The market-open wait + the ruleset's TP/SL: the exit exists before the open, as a
    WAITING_TRIGGER OCO chained on the entry's fill, and the broker hears nothing."""
    txn = _txn(status=TransactionStatus.WAITING, tp=None, sl=None)
    entry = create_trading_order(account_id=acct.id, symbol="ABC", quantity=4.0,
                                 side=OrderDirection.BUY, order_type=OrderType.MARKET,
                                 status=OrderStatus.WAITING_MARKET_OPEN, transaction_id=txn.id)

    assert acct.adjust_tp_sl(txn, 60.0, 45.0, source="initial_setup") is True

    with get_db() as session:
        legs = session.exec(select(TradingOrder).where(
            TradingOrder.transaction_id == txn.id, TradingOrder.id != entry.id)).all()
    assert len(legs) == 1
    leg = legs[0]
    assert leg.order_type == OrderType.OCO and leg.side == OrderDirection.SELL
    assert leg.status == OrderStatus.WAITING_TRIGGER and leg.broker_order_id is None
    assert leg.depends_on_order == entry.id
    assert leg.depends_order_status_trigger == OrderStatus.FILLED
    assert (leg.limit_price, leg.stop_price) == (60.0, 45.0)
    assert broker.place_calls == [] and broker.single_place_calls == []

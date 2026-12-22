"""The broker ends the stop of an open position: the refresh puts it back, once.

Alpaca ends good-till-cancelled orders after about 90 days. Dev 8080, 2026-12-18 21:05 UTC: it cancelled the stops of eleven
FactorRanker positions (orders 253-276, all sent 2026-09-21). Ten were recorded CANCELED one minute later and nobody acted on
it; the eleventh (BAC order 255, a leg) was not even noticed. Prod reaches the same age in February 2027.

The real ``AlpacaAccount`` bracket code runs on a real DB; only the broker calls are recorded.
"""
import types
from datetime import datetime, timedelta, timezone

import pytest

import ba2_trade_platform.modules.accounts as accounts_mod
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.TradeManager import TradeManager
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_common.core.trade_store import orders_where
from tests.factories import create_account_definition, create_trading_order, create_transaction
from tests.test_alpaca_exit_legs_leave_working_orders import _account
from tests.test_alpaca_unlisted_orders import FakeAlpaca, LISTED, log, raw  # noqa: F401 -- log is a fixture

pytestmark = pytest.mark.usefixtures("reset_test_db")
SENT = datetime.now(timezone.utc) - timedelta(days=88)


class _Log:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda m, *a, **k: self.lines.append((level, str(m)))

    def at(self, level):
        return [m for lvl, m in self.lines if lvl == level]


@pytest.fixture
def w(monkeypatch, log):  # noqa: F811
    definition = create_account_definition(provider="AlpacaAccount")
    acct, cancels, submits = _account(monkeypatch, definition)
    acct._check_authentication = lambda: True
    world = types.SimpleNamespace(definition=definition, acct=acct, cancels=cancels, submits=submits, open=True, price=80.0,
                                  available=14.0, tm=TradeManager())
    world.tm.logger = _Log()
    acct.is_market_open = lambda **k: world.open
    acct.get_instrument_current_price = lambda s, *a, **k: (
        {x: world.price for x in s} if isinstance(s, list) else world.price)
    acct.get_available_position_quantity = lambda s: world.available
    monkeypatch.setattr(accounts_mod, "get_account_class", lambda provider: (lambda _id: acct))
    return world


def _position(w, *, status=TransactionStatus.OPENED, stop=OrderStatus.CANCELED, stop_loss=78.16, take_profit=None,
              qty=14.0, **txn_kw):
    """A long whose stop is a leg of its entry (BAC order 255 under order 254), in ``stop`` status."""
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY, quantity=qty, open_price=100.0, stop_loss=stop_loss,
                             take_profit=take_profit, status=status, **txn_kw)
    entry = _row(w, txn, "b-buy", side=OrderDirection.BUY, order_type=OrderType.MARKET, status=OrderStatus.FILLED,
                 filled_qty=qty, open_price=100.0, quantity=qty)
    leg = _row(w, txn, "b-stop", status=stop, parent_order_id=entry.id, stop_price=stop_loss or 78.16, quantity=qty)
    return txn, leg


def _row(w, txn, broker_id, *, sent=SENT, **kw):
    kw.setdefault("side", OrderDirection.SELL)
    kw.setdefault("order_type", OrderType.SELL_STOP)
    return create_trading_order(account_id=w.definition.id, transaction_id=txn.id, symbol="AAPL", created_at=sent,
                                broker_order_id=broker_id, **kw)


def _new(txn, leg):
    return [o for o in orders_where(transaction_id=txn.id) if o.id > leg.id]


def _sweep(w):
    w.tm._reprotect_lost_exits(w.acct)


def test_a_stop_the_broker_ended_is_found_and_put_back_in_the_same_refresh(w):
    txn, leg = _position(w, stop=OrderStatus.NEW)
    w.acct.client = FakeAlpaca([LISTED], [raw("b-stop", "canceled")])

    w.acct.refresh_orders()
    _sweep(w)

    assert get_instance(TradingOrder, leg.id).status == OrderStatus.CANCELED
    (stop,) = _new(txn, leg)
    assert (stop.order_type, stop.quantity, stop.stop_price, stop.status) == (
        OrderType.SELL_STOP, 14.0, 78.16, OrderStatus.NEW)
    assert w.submits == [stop.id] and w.cancels == []

    _sweep(w)                                                   # it exists now: nothing more
    assert w.submits == [stop.id]


def test_stop_and_take_profit_come_back_as_one_oco(w):
    txn, leg = _position(w, take_profit=130.0, stop=OrderStatus.EXPIRED)
    _sweep(w)
    (oco,) = _new(txn, leg)
    assert (oco.order_type, oco.stop_price, oco.limit_price) == (OrderType.OCO, 78.16, 130.0)


def test_only_the_shares_still_held_are_protected(w):
    """ORCL, dev transaction 7: 10 bought, 5 sold by a rebalance."""
    txn, leg = _position(w)
    _row(w, txn, "b-trim", order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=5.0, quantity=5.0)
    w.available = 9.0
    _sweep(w)
    assert [o.quantity for o in _new(txn, leg) if o.order_type == OrderType.SELL_STOP] == [9.0]


def test_a_manually_locked_stop_is_put_back_too(w):
    """``adjust_tp_sl`` ignores an automatic price for a locked side and answers True without placing anything."""
    txn, leg = _position(w, sl_manual_override=True)
    _sweep(w)
    assert [o.stop_price for o in _new(txn, leg)] == [78.16]


@pytest.mark.parametrize("case", ["stop-works", "replacement-staged", "sale-working", "closing", "no-levels", "suspended",
                                  "never-had-one", "just-cancelled", "just-traded", "flat"])
def test_a_position_that_is_not_naked_is_left_alone(w, case):
    now = datetime.now(timezone.utc)
    kw = {"stop-works": dict(stop=OrderStatus.HELD), "closing": dict(status=TransactionStatus.CLOSING),
          "no-levels": dict(stop_loss=None)}.get(case, {})
    if case == "suspended":
        from ba2_trade_platform.modules.accounts.alpaca_cover_protection import PROTECTION_SUSPENDED_KEY, STAGE_REARM_FAILED
        kw = dict(meta_data={PROTECTION_SUSPENDED_KEY: {"stage": STAGE_REARM_FAILED}})
    txn, leg = _position(w, **kw)
    if case == "replacement-staged":
        _row(w, txn, None, status=OrderStatus.WAITING_TRIGGER, depends_on_order=leg.id,
             depends_order_status_trigger=OrderStatus.CANCELED)
    elif case == "sale-working":
        _row(w, txn, "b-sell", order_type=OrderType.MARKET, status=OrderStatus.NEW, quantity=14.0)
    elif case == "never-had-one":
        leg = get_instance(TradingOrder, leg.id)
        leg.broker_order_id = None
        update_instance(leg)
    elif case == "just-cancelled":
        leg = get_instance(TradingOrder, leg.id)
        leg.data = {"pending_cancel_since": (now - timedelta(minutes=1)).isoformat()}
        update_instance(leg)
    elif case == "just-traded":
        _row(w, txn, "b-trim", sent=now, order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=1.0, quantity=1.0)
    elif case == "flat":
        _row(w, txn, "b-sold", order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=14.0, quantity=14.0)

    _sweep(w)

    assert w.submits == [] and w.cancels == []


def test_shares_the_broker_holds_for_an_order_unknown_here_get_no_second_stop(w):
    txn, leg = _position(w)
    w.available = 0.0
    _sweep(w)
    assert w.submits == [] and _new(txn, leg) == []
    assert any("free" in m and "AAPL" in m for m in w.tm.logger.at("error"))


def test_out_of_hours_a_price_through_the_stop_waits_for_the_open(w):
    """Alpaca would refuse the stop, and the refused stop would be re-sent as a MARKET sale on an after-hours quote."""
    txn, leg = _position(w)
    w.open, w.price = False, 78.0
    _sweep(w)
    assert w.submits == []
    w.price = 80.0
    _sweep(w)
    assert len(w.submits) == 1


def test_a_price_far_through_the_stop_is_closed_at_market_by_the_breached_stop_sweep(w, monkeypatch):
    txn, leg = _position(w)
    w.price = 70.0
    closed = []

    def close(txn_id):
        closed.append(txn_id)
        t = get_instance(Transaction, txn_id)
        t.status = TransactionStatus.CLOSING
        update_instance(t)
        return {"success": True, "message": "closing", "canceled_count": 0, "deleted_count": 0, "close_order_id": 1}
    w.acct.close_transaction = close
    w.acct.get_signed_position_quantity = lambda s: 14.0
    monkeypatch.setattr("ba2_common.core.utils.log_close_order_activity", lambda **kw: None)

    w.tm._force_close_breached_stops(w.acct)
    _sweep(w)

    assert closed == [txn.id] and w.submits == []


def test_a_refused_stop_is_loud_and_tried_again_after_a_while(w):
    txn, leg = _position(w)
    tries = []

    def refuse(order, **kw):
        tries.append(order.id)
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.ERROR
        update_instance(o)
    w.acct.submit_order = refuse
    _sweep(w)
    _sweep(w)
    assert len(tries) == 1 and any("UNPROTECTED" in m for m in w.tm.logger.at("error"))

    failed = get_instance(TradingOrder, tries[0])
    failed.created_at = datetime.now(timezone.utc) - timedelta(minutes=31)
    update_instance(failed)
    _sweep(w)
    assert len(tries) == 2


def test_an_account_that_claims_success_without_placing_anything_is_caught(w):
    txn, leg = _position(w)
    w.acct.adjust_tp_sl = lambda *a, **k: True
    _sweep(w)
    assert any("UNPROTECTED" in m for m in w.tm.logger.at("error"))


def test_a_broker_without_protective_legs_is_skipped(w):
    _position(w)
    w.acct.supports_protective_legs = False
    _sweep(w)
    assert w.submits == []


def test_the_account_refresh_runs_the_sweep(w, monkeypatch):
    txn, leg = _position(w, stop=OrderStatus.NEW)
    w.acct.client = FakeAlpaca([LISTED], [raw("b-stop", "canceled")])
    for name in ("refresh_positions", "refresh_transactions", "reconcile_externally_closed_transactions",
                 "reconcile_externally_closed_option_transactions", "reconcile_suspended_protection"):
        setattr(w.acct, name, lambda *a, **k: 0)
    for name in ("_publish_market_regime", "_publish_benchmark_regime", "_reconcile_account_option_activities"):
        monkeypatch.setattr(w.tm, name, lambda *a, **k: None)

    w.tm.refresh_accounts()

    assert [o.stop_price for o in _new(txn, leg)] == [78.16]


def _syre(w, staged_days_ago=43):
    """Dev transaction 253: OCO 805 CANCELED, its stop leg 814 HELD here, market close 1961 waiting on the leg's CANCELED."""
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY, quantity=12.0, open_price=80.0, stop_loss=74.08,
                             take_profit=125.16, status=TransactionStatus.CLOSING)
    entry = _row(w, txn, "b-buy", side=OrderDirection.BUY, order_type=OrderType.MARKET, status=OrderStatus.FILLED,
                 filled_qty=12.0, open_price=80.0, quantity=12.0)
    oco = _row(w, txn, "b-oco", order_type=OrderType.OCO, status=OrderStatus.CANCELED, filled_qty=0.0, quantity=12.0,
               depends_on_order=entry.id)
    leg = _row(w, txn, "b-leg", order_type=OrderType.SELL_STOP_LIMIT, status=OrderStatus.HELD, filled_qty=0.0, quantity=12.0,
               parent_order_id=oco.id, stop_price=74.08, limit_price=73.71)
    close = _row(w, txn, None, sent=datetime.now(timezone.utc) - timedelta(days=staged_days_ago), order_type=OrderType.MARKET,
                 status=OrderStatus.WAITING_TRIGGER, quantity=12.0, depends_on_order=leg.id,
                 depends_order_status_trigger=OrderStatus.CANCELED, comment=f"Closing position for transaction {txn.id}")
    w.acct.client = FakeAlpaca([LISTED], [raw("b-oco", "canceled", order_class="oco", qty="12"),
                                          raw("b-leg", "canceled", qty="12")])
    w.available = 12.0
    return txn, leg, close


def test_the_sale_staged_behind_a_leg_that_left_the_listing_is_sent_on_the_next_pass(w):
    txn, leg, close = _syre(w)

    w.acct.refresh_orders()
    w.tm._check_all_waiting_trigger_orders()

    assert get_instance(TradingOrder, leg.id).status == OrderStatus.CANCELED
    assert w.submits == [close.id]
    sent = get_instance(TradingOrder, close.id)
    assert (sent.quantity, sent.order_type, sent.side) == (12.0, OrderType.MARKET, OrderDirection.SELL)
    assert any(f"order {close.id} " in m and "43 days" in m for m in w.tm.logger.at("warning"))


def test_a_close_staged_minutes_ago_is_not_called_old(w):
    _, _, close = _syre(w, staged_days_ago=0.01)
    w.acct.refresh_orders()
    w.tm._check_all_waiting_trigger_orders()
    assert w.submits == [close.id]
    assert not any("days ago" in m for m in w.tm.logger.at("warning"))


def test_the_position_left_by_a_sale_that_already_filled_is_not_sold_twice(w):
    _, leg, close = _syre(w)
    w.acct.client.orders["b-leg"] = raw("b-leg", "filled", filled_qty="12", price="74", qty="12")
    w.acct.refresh_orders()
    w.tm._check_all_waiting_trigger_orders()
    assert w.submits == []
    assert get_instance(TradingOrder, close.id).status == OrderStatus.CLOSED

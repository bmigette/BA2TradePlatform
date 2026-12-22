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
from tests.test_split_guard import calendar  # noqa: F401 -- a fixture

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
def w(monkeypatch, log, calendar):  # noqa: F811
    definition = create_account_definition(provider="AlpacaAccount")
    acct, cancels, submits = _account(monkeypatch, definition)
    acct._check_authentication = lambda: True
    world = types.SimpleNamespace(definition=definition, acct=acct, cancels=cancels, submits=submits, open=True, price=80.0,
                                  available=14.0, tm=TradeManager(), calendar=calendar, book=None, said=[])
    monkeypatch.setattr("ba2_trade_platform.core.TradeManager._UNPROTECTED_SAID", {})
    monkeypatch.setattr("ba2_trade_platform.core.TradeManager._LOST_EXIT_BUSY", {}, raising=False)
    monkeypatch.setattr("ba2_trade_platform.core.db.log_activity", lambda *a, **k: world.said.append(k or a))
    acct.client = FakeAlpaca([LISTED])
    acct.get_positions = lambda: world.book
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
    _sweep(w)
    assert w.submits == [] and _new(txn, leg) == []
    assert len([m for m in w.tm.logger.at("error") if "free" in m and "AAPL" in m]) == 1      # said once a day
    assert len(w.said) == 1


def test_the_shares_of_another_naked_position_are_not_taken(w):
    """Two lots of 14, the broker holds 20: a stop for one of them would sell shares of the other."""
    txn, leg = _position(w)
    other, other_leg = _position(w, qty=14.0)
    w.available = 20.0
    _sweep(w)
    assert w.submits == []
    w.available = 28.0
    _sweep(w)
    assert len(w.submits) == 2


def test_another_lot_whose_stop_works_needs_no_free_shares(w):
    txn, leg = _position(w)
    _position(w, qty=14.0, stop=OrderStatus.NEW)
    _sweep(w)
    assert len(w.submits) == 1


def test_a_lot_without_a_stop_level_keeps_its_shares_too(w):
    """CRWD, dev: 3 shares with a lost stop, 1 share of an expert that sets none."""
    txn, leg = _position(w)
    _position(w, qty=1.0, stop_loss=None)
    _sweep(w)
    assert w.submits == []


def test_an_open_sell_order_at_the_broker_the_app_does_not_track_blocks_the_stop(w):
    txn, leg = _position(w)
    w.acct.client = FakeAlpaca([LISTED], [raw("b-by-hand", "new")])
    _sweep(w)
    assert w.submits == []
    assert any("b-by-hand" in m for m in w.tm.logger.at("error"))


def test_the_known_stop_of_another_lot_does_not_block_it_and_one_listing_serves_the_pass(w):
    for _ in range(3):
        _position(w)
    other, live = _position(w, stop=OrderStatus.NEW)
    row = get_instance(TradingOrder, live.id)
    row.broker_order_id = "b-live"
    update_instance(row)
    w.acct.client = FakeAlpaca([LISTED], [raw("b-live", "new")])
    w.available = 42.0
    _sweep(w)
    assert len(w.submits) == 3 and w.acct.client.listings == ["open"]


def test_no_stop_without_the_brokers_open_orders(w):
    _position(w)
    w.acct.client.open_listing_error = RuntimeError("down")
    _sweep(w)
    assert w.submits == []


def test_a_broker_that_does_not_report_held_shares_gets_no_order(w):
    """IBKR publishes the whole position as available: a stop we do not know about would be doubled."""
    _position(w)
    w.acct.reports_shares_held_for_orders = False
    _sweep(w)
    _sweep(w)
    assert w.submits == []
    assert len([m for m in w.tm.logger.at("error") if "UNPROTECTED" in m]) == 1


def test_the_transaction_lock_is_taken_and_a_busy_one_is_left_to_the_next_refresh(w):
    from ba2_trade_platform.services._locks import transaction_lock
    txn, leg = _position(w)
    with transaction_lock(txn.id):
        _sweep(w)
        assert w.submits == [] and w.tm.logger.at("error") == []
    held = []
    place = w.acct.submit_order
    w.acct.submit_order = lambda order, **k: (held.append(transaction_lock(txn.id).locked()), place(order, **k))[1]
    _sweep(w)
    assert held == [True] and not transaction_lock(txn.id).locked()


def test_a_lock_that_stays_busy_is_reported_and_a_free_one_starts_the_count_again(w, monkeypatch):
    from ba2_trade_platform.services._locks import transaction_lock
    monkeypatch.setattr("ba2_trade_platform.core.TradeManager._LOST_EXIT_LOCK_SECONDS", 0.01)
    txn, leg = _position(w)
    w.available = 0.0                                           # nothing gets placed in between
    lock = transaction_lock(txn.id)
    busy = lambda: [m for m in w.tm.logger.at("error") if "UNPROTECTED" in m and "being changed" in m]  # noqa: E731
    for _ in range(2):
        with lock:
            _sweep(w)
    _sweep(w)
    for n in range(4):
        with lock:
            _sweep(w)
        assert len(busy()) == (1 if n >= 2 else 0)              # the third refresh in a row, said once
    assert len(w.said) == 2                                     # that one, and "not free"


def _cancelled_by_owner(txn, order):
    from ba2_common.core.protective_legs import mark_exit_cancelled_by_owner
    row = get_instance(Transaction, txn.id)
    mark_exit_cancelled_by_owner(row, order.id)
    update_instance(row)


def test_a_stop_the_owner_cancelled_in_the_app_stays_cancelled(w):
    txn, leg = _position(w)
    _cancelled_by_owner(txn, leg)
    _sweep(w)
    assert w.submits == []
    assert any("cancelled in the app" in m and str(leg.id) in m for m in w.tm.logger.at("info"))
    assert w.acct.adjust_sl(get_instance(Transaction, txn.id), 77.0, source="manual") is True     # set again: protected again
    assert len(w.submits) == 1


def test_the_owners_cancel_covers_that_order_only(w):
    """A later exit (a rule, the refused-replacement path) that the broker ends is not what the owner cancelled."""
    txn, leg = _position(w)
    _cancelled_by_owner(txn, leg)
    _row(w, txn, "b-later", status=OrderStatus.EXPIRED, stop_price=78.16)
    _sweep(w)
    assert len(w.submits) == 1


@pytest.mark.parametrize("named", ["container", "leg"])
def test_cancelling_an_oco_or_its_leg_covers_both(w, named):
    txn, leg = _position(w, take_profit=130.0)
    oco = _row(w, txn, "b-oco", order_type=OrderType.OCO, status=OrderStatus.CANCELED, quantity=14.0)
    oco_leg = _row(w, txn, "b-oco-leg", status=OrderStatus.CANCELED, quantity=14.0, parent_order_id=oco.id)
    _cancelled_by_owner(txn, oco if named == "container" else oco_leg)
    _sweep(w)
    assert w.submits == []


def test_a_stop_put_back_says_how_to_remove_it_for_good(w):
    txn, leg = _position(w)
    _sweep(w)
    (said,) = [m for m in w.tm.logger.at("warning") if "Live Trades" in m]
    assert f"transaction {txn.id}" in said


@pytest.mark.parametrize("sweep", ["lost", "breached", "refused"])
def test_a_stock_split_sells_nothing_and_places_nothing(w, sweep):
    txn, leg = _position(w, stop=OrderStatus.NEW if sweep == "breached" else OrderStatus.CANCELED)
    row = get_instance(Transaction, txn.id)
    row.open_date = SENT
    update_instance(row)
    w.calendar.split(0, 8.0)
    w.price = 12.5
    w.acct.close_transaction = lambda txn_id: pytest.fail("sold because of a split")
    w.acct.get_signed_position_quantity = lambda s: 14.0
    if sweep == "refused":
        refused = _row(w, txn, None, status=OrderStatus.ERROR, stop_price=78.16, depends_on_order=leg.id,
                       depends_order_status_trigger=OrderStatus.CANCELED, comment="20261101000000-SL-[ACC:1/TR:1/PORD:1]")
        w.tm._reprotect_after_refused_replacement(w.acct, refused)
    else:
        run = _sweep if sweep == "lost" else (lambda w: w.tm._force_close_breached_stops(w.acct))
        run(w)
        run(w)
    assert w.submits == []
    assert len([m for m in w.tm.logger.at("error") if "stock split" in m]) == 1 and len(w.said) == 1


def test_an_oco_is_not_sent_while_the_price_is_through_its_stop(w):
    """The broker refuses it every time; beyond the cushion the breached-stop sweep sells."""
    txn, leg = _position(w, take_profit=130.0)
    w.price = 78.1
    _sweep(w)
    assert w.submits == [] and _new(txn, leg) == []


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


def _age(w, txn, minutes):
    """Time passes: the transaction's orders and the note of the last attempt get older."""
    for o in orders_where(transaction_id=txn.id):
        o.created_at = o.created_at - timedelta(minutes=minutes)
        update_instance(o)
    row = get_instance(Transaction, txn.id)
    tried = row.meta_data["exit_put_back"]
    row.meta_data = {**row.meta_data, "exit_put_back": {
        **tried, "at": (datetime.fromisoformat(tried["at"]) - timedelta(minutes=minutes)).isoformat()}}
    update_instance(row)


def _refused(w, tries):
    def submit(order, **kw):
        tries.append(order.id)
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.ERROR
        update_instance(o)
    return submit


def _accepted_then_ended(w, tries):
    good = w.acct.submit_order

    def submit(order, **kw):
        tries.append(order.id)
        placed = good(order, **kw)
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.CANCELED
        update_instance(o)
        return placed
    return submit


def _no_row(w, tries):
    w.acct.adjust_tp_sl = lambda *a, **k: tries.append(1) or False
    return w.acct.submit_order


@pytest.mark.parametrize("failure", [_refused, _accepted_then_ended, _no_row])
def test_a_stop_that_does_not_stay_is_tried_less_and_less_often(w, failure):
    txn, leg = _position(w)
    tries = []
    w.acct.submit_order = failure(w, tries)
    _sweep(w)
    _sweep(w)
    assert len(tries) == 1
    for expected, wait in enumerate((30, 60, 60, 60, 240, 240), start=2):
        _age(w, txn, wait - 5)
        _sweep(w)
        assert len(tries) == expected - 1, f"attempt {expected} came before {wait} minutes"
        _age(w, txn, 6)
        _sweep(w)
        assert len(tries) == expected, f"no attempt {expected} after {wait} minutes"
    if failure is _refused:
        assert any("UNPROTECTED" in m for m in w.tm.logger.at("error"))


def test_a_stop_that_held_for_days_starts_the_count_again(w):
    txn, leg = _position(w)
    tries = []
    w.acct.submit_order = _accepted_then_ended(w, tries)
    for _ in range(3):
        _sweep(w)
        _age(w, txn, 25 * 60)
    _sweep(w)
    _age(w, txn, 31)                                            # the wait after a FIRST attempt, not after a fourth
    _sweep(w)
    assert len(tries) == 5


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


def test_an_error_in_the_split_check_does_not_hold_up_an_emergency_close(w, monkeypatch):
    txn, leg = _position(w, stop=OrderStatus.NEW)
    w.price = 70.0
    closed = []
    w.acct.get_signed_position_quantity = lambda s: 14.0
    w.acct.close_transaction = lambda i: closed.append(i) or {"success": False, "message": "x", "canceled_count": 0,
                                                              "deleted_count": 0, "close_order_id": None}
    monkeypatch.setattr("ba2_common.core.utils.log_close_order_activity", lambda **kw: None)
    monkeypatch.setattr("ba2_trade_platform.core.split_guard.hold_reason", lambda *a, **k: 1 / 0)
    w.tm._force_close_breached_stops(w.acct)
    assert closed == [txn.id]


def test_the_refresh_keeps_the_split_calendars_of_protected_positions_fresh(w, monkeypatch):
    asked = []
    monkeypatch.setattr("ba2_trade_platform.core.allocator_split_basis.refresh_calendar", lambda s: asked.append(list(s)))
    _position(w)
    w.tm._keep_split_calendars_fresh(w.acct)
    assert asked == [["AAPL"]]

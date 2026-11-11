"""The market-open wait, end to end on fakes: the gate in AccountInterface.submit_order and the
TradeManager step that releases (or gives up on) a waiting entry.

Design: docs/plans/2026-11-11-tastytrade-expert-trading-design.md. No broker is contacted:
MockAccount's ``_submit_order_impl`` is the "broker".
"""
from datetime import datetime, timedelta, timezone

import pytest

import ba2_trade_platform.modules.accounts as accounts_mod
from ba2_trade_platform.core.TradeManager import TradeManager
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.interfaces.AccountInterface import AccountInterface
from ba2_trade_platform.core.models import Transaction, TradingOrder
from ba2_trade_platform.core.types import (
    OrderDirection, OrderStatus, OrderType, TransactionStatus)
from tests.conftest import MockAccount
from tests.factories import (
    create_account_definition, create_expert_instance, create_trading_order, create_transaction)


# =============================================================================== the gate

class _GateAccount(MockAccount):
    """A broker that refuses opening market orders out of hours (TastyTrade's shape)."""
    waits_for_market_open_before_opening_market_orders = True

    def __init__(self, *a, market_open=False, **k):
        super().__init__(*a, **k)
        self.market_open = market_open
        self.market_checks = 0
        self.impl_calls = []
        self.adjust_calls = []

    def is_market_open(self, *, now=None):   # test seam only: real adapters never override it
        self.market_checks += 1
        return self.market_open

    def _validate_trading_order(self, trading_order, is_closing_order=False):
        # The risk checks are not what these tests are about (and need a real expert class);
        # the gate runs AFTER them either way.
        return {"is_valid": True, "errors": []}

    def _submit_order_impl(self, trading_order, tp_price=None, sl_price=None,
                           is_closing_order=False, use_complex_order=False):
        self.impl_calls.append(trading_order.id)
        return super()._submit_order_impl(trading_order, tp_price=tp_price, sl_price=sl_price,
                                          is_closing_order=is_closing_order,
                                          use_complex_order=use_complex_order)

    def adjust_tp_sl(self, transaction, tp_price, sl_price, source=None):
        self.adjust_calls.append(("tp_sl", tp_price, sl_price, source))
        return True

    def adjust_tp(self, transaction, tp_price, source=None):
        self.adjust_calls.append(("tp", tp_price, None, source))
        return True

    def adjust_sl(self, transaction, sl_price, source=None):
        self.adjust_calls.append(("sl", None, sl_price, source))
        return True


def _expert_entry(acct, *, expert=True, side=OrderDirection.BUY, txn_status=TransactionStatus.WAITING):
    expert_id = create_expert_instance(account_id=acct.id).id if expert else None
    txn = create_transaction(symbol="AAPL", side=side, status=txn_status, expert_id=expert_id)
    order = TradingOrder(account_id=acct.id, symbol="AAPL", quantity=2.0, side=side,
                         order_type=OrderType.MARKET, status=OrderStatus.PENDING,
                         transaction_id=txn.id)
    return txn, order


def test_a_closed_market_parks_an_expert_entry_without_sending_it():
    acct = _GateAccount(create_account_definition().id, market_open=False)
    _txn, order = _expert_entry(acct)

    result = AccountInterface.submit_order(acct, order)

    assert acct.impl_calls == []                                   # nothing reached the broker
    assert result is not None and result.status == OrderStatus.WAITING_MARKET_OPEN
    stored = get_instance(TradingOrder, result.id)
    assert stored.status == OrderStatus.WAITING_MARKET_OPEN
    assert stored.broker_order_id is None


def test_the_tp_sl_legs_are_still_staged_behind_a_waiting_entry():
    """Unlike WASHTRADE_LOCKED the gate does not return early: the initial_setup TP/SL block runs,
    so the exit legs exist (DB-only, WAITING_TRIGGER on the entry's fill) before the open."""
    acct = _GateAccount(create_account_definition().id, market_open=False)
    _txn, order = _expert_entry(acct)

    AccountInterface.submit_order(acct, order, tp_price=180.0, sl_price=140.0)

    assert acct.adjust_calls == [("tp_sl", 180.0, 140.0, "initial_setup")]
    assert acct.impl_calls == []


def test_an_open_market_sends_the_entry_at_once():
    acct = _GateAccount(create_account_definition().id, market_open=True)
    _txn, order = _expert_entry(acct)

    result = AccountInterface.submit_order(acct, order)

    assert acct.impl_calls == [result.id]
    assert result.status == OrderStatus.FILLED


def test_a_broker_that_queues_out_of_hours_orders_is_untouched():
    """Alpaca / IBKR / the backtest keep the flag False: the gate never even asks for the market
    status, so their behaviour is byte-identical."""
    class _Queueing(_GateAccount):
        waits_for_market_open_before_opening_market_orders = False

    acct = _Queueing(create_account_definition().id, market_open=False)
    _txn, order = _expert_entry(acct)

    result = AccountInterface.submit_order(acct, order)

    assert acct.market_checks == 0
    assert acct.impl_calls == [result.id]


def test_the_default_on_the_interface_is_off():
    assert AccountInterface.waits_for_market_open_before_opening_market_orders is False


def test_a_manual_entry_is_not_parked():
    acct = _GateAccount(create_account_definition().id, market_open=False)
    _txn, order = _expert_entry(acct, expert=False)

    result = AccountInterface.submit_order(acct, order)

    assert acct.impl_calls == [result.id]


def test_a_closing_order_is_not_parked():
    acct = _GateAccount(create_account_definition().id, market_open=False)
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY,
                             status=TransactionStatus.OPENED,
                             expert_id=create_expert_instance(account_id=acct.id).id)
    close = TradingOrder(account_id=acct.id, symbol="AAPL", quantity=2.0, side=OrderDirection.SELL,
                         order_type=OrderType.MARKET, status=OrderStatus.PENDING,
                         transaction_id=txn.id, comment="closing")

    AccountInterface.submit_order(acct, close, is_closing_order=True)

    assert len(acct.impl_calls) == 1


def test_an_add_to_an_opened_position_is_not_parked():
    acct = _GateAccount(create_account_definition().id, market_open=False)
    _txn, order = _expert_entry(acct, txn_status=TransactionStatus.OPENED)

    AccountInterface.submit_order(acct, order)

    assert len(acct.impl_calls) == 1


# =============================================================================== the release step

class _SweepAccount(MockAccount):
    """Records submit_order / refresh_orders; the market status is a class switch."""
    waits_for_market_open_before_opening_market_orders = True
    market_open = True
    submitted = []
    refreshed = []
    raise_on_submit = None
    result_status = OrderStatus.FILLED

    def is_market_open(self, *, now=None):
        return type(self).market_open

    def submit_order(self, order, tp_price=None, sl_price=None, is_closing_order=False):
        cls = type(self)
        stored = get_instance(TradingOrder, order.id)
        cls.submitted.append((order.id, stored.status, tp_price, sl_price, is_closing_order))
        if cls.raise_on_submit is not None:
            raise cls.raise_on_submit
        if cls.result_status is None:
            return None
        order.status = cls.result_status
        order.broker_order_id = f"B{order.id}"
        update_instance(order)
        return order

    def refresh_orders(self, **kwargs):
        type(self).refreshed.append(self.id)
        return True


NOW = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)          # Thu 10:00 ET, session open


@pytest.fixture
def sweep(monkeypatch):
    _SweepAccount.submitted = []
    _SweepAccount.refreshed = []
    _SweepAccount.market_open = True
    _SweepAccount.raise_on_submit = None
    _SweepAccount.result_status = OrderStatus.FILLED
    monkeypatch.setattr(accounts_mod, "get_account_class", lambda provider: _SweepAccount)
    trigger_runs = []
    monkeypatch.setattr(TradeManager, "_check_all_waiting_trigger_orders",
                        lambda self: trigger_runs.append(1))
    acct_def = create_account_definition()
    return acct_def, trigger_runs


def _waiting(acct_def, created_at, *, with_leg=True):
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY,
                             status=TransactionStatus.WAITING,
                             expert_id=create_expert_instance(account_id=acct_def.id).id)
    entry = create_trading_order(account_id=acct_def.id, symbol="AAPL", quantity=3.0,
                                 side=OrderDirection.BUY, order_type=OrderType.MARKET,
                                 status=OrderStatus.WAITING_MARKET_OPEN, transaction_id=txn.id,
                                 created_at=created_at)
    leg = None
    if with_leg:
        leg = create_trading_order(account_id=acct_def.id, symbol="AAPL", quantity=3.0,
                                   side=OrderDirection.SELL, order_type=OrderType.OCO,
                                   status=OrderStatus.WAITING_TRIGGER, transaction_id=txn.id,
                                   limit_price=180.0, stop_price=140.0,
                                   depends_on_order=entry.id,
                                   depends_order_status_trigger=OrderStatus.FILLED,
                                   created_at=created_at)
    return txn, entry, leg


def test_an_open_market_releases_the_entry_through_submit_order(sweep):
    acct_def, trigger_runs = sweep
    _txn, entry, leg = _waiting(acct_def, NOW - timedelta(hours=14))   # decided the evening before

    TradeManager()._check_all_market_open_waits(now=NOW)

    # re-submitted as a plain PENDING opening order: the legs already exist, so no tp/sl again
    assert _SweepAccount.submitted == [(entry.id, OrderStatus.PENDING, None, None, False)]
    assert get_instance(TradingOrder, entry.id).status == OrderStatus.FILLED
    assert get_instance(TradingOrder, leg.id).status == OrderStatus.WAITING_TRIGGER  # untouched here
    # the fill is read back and the exit sweep runs in the same pass
    assert _SweepAccount.refreshed == [acct_def.id]
    assert trigger_runs == [1]


def test_a_closed_market_leaves_the_entry_waiting(sweep):
    acct_def, trigger_runs = sweep
    _SweepAccount.market_open = False
    _txn, entry, _leg = _waiting(acct_def, NOW - timedelta(hours=14))

    TradeManager()._check_all_market_open_waits(now=NOW)

    assert _SweepAccount.submitted == []
    assert get_instance(TradingOrder, entry.id).status == OrderStatus.WAITING_MARKET_OPEN
    assert trigger_runs == []


@pytest.mark.parametrize("market_open", [True, False])
def test_a_wait_that_missed_its_session_is_given_up_loudly(sweep, market_open):
    """Decided 2026-11-02 for the 11-02 session; it is 11-12 now. Alpaca would have filled it on
    11-02 and the backtest on its next bar: sending it days late would be a different trade."""
    acct_def, _ = sweep
    _SweepAccount.market_open = market_open
    txn, entry, leg = _waiting(acct_def, datetime(2026, 11, 2, 1, 0, tzinfo=timezone.utc))

    TradeManager()._check_all_market_open_waits(now=NOW)

    assert _SweepAccount.submitted == []
    assert get_instance(TradingOrder, entry.id).status == OrderStatus.CANCELED
    assert get_instance(TradingOrder, leg.id).status == OrderStatus.CANCELED
    assert get_instance(Transaction, txn.id).status == TransactionStatus.FAILED


def test_a_submit_that_raises_is_compensated(sweep):
    """Validation at the open (balances/exposure as of the open) refused it: never left PENDING
    with a WAITING transaction blocking the symbol."""
    acct_def, _ = sweep
    _SweepAccount.raise_on_submit = ValueError("Order validation failed: exposure ceiling")
    txn, entry, leg = _waiting(acct_def, NOW - timedelta(hours=14))

    TradeManager()._check_all_market_open_waits(now=NOW)

    stored = get_instance(TradingOrder, entry.id)
    assert stored.status == OrderStatus.CANCELED
    assert get_instance(TradingOrder, leg.id).status == OrderStatus.CANCELED
    assert get_instance(Transaction, txn.id).status == TransactionStatus.FAILED


def test_a_market_that_closed_between_check_and_submit_re_parks(sweep):
    acct_def, trigger_runs = sweep
    _SweepAccount.result_status = OrderStatus.WAITING_MARKET_OPEN
    txn, entry, _leg = _waiting(acct_def, NOW - timedelta(hours=14))

    TradeManager()._check_all_market_open_waits(now=NOW)

    assert get_instance(TradingOrder, entry.id).status == OrderStatus.WAITING_MARKET_OPEN
    assert get_instance(Transaction, txn.id).status == TransactionStatus.WAITING


def test_waits_are_released_oldest_first(sweep):
    acct_def, _ = sweep
    _t1, newer, _ = _waiting(acct_def, NOW - timedelta(hours=10), with_leg=False)
    _t2, older, _ = _waiting(acct_def, NOW - timedelta(hours=16), with_leg=False)

    TradeManager()._check_all_market_open_waits(now=NOW)

    assert [s[0] for s in _SweepAccount.submitted] == [older.id, newer.id]


def test_the_refresh_runs_the_release_step():
    import inspect
    source = inspect.getsource(TradeManager.refresh_accounts)
    assert "self._check_all_market_open_waits()" in source
    # after the broker re-sync and the wash-trade step, before the stranded-entry sweep
    assert (source.index("self._check_all_washtrade_locked_orders()")
            < source.index("self._check_all_market_open_waits()")
            < source.index("self._check_stranded_waiting_transactions()"))

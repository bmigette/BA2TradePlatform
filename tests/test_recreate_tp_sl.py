"""The "Recreate TP/SL" button of both transaction tables: ``services.trades.recreate_tp_sl``."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ba2_common.core.protective_legs import exit_levels_set_at
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import trades as svc
from tests.api_write_fakes import RecordingAccount, install_account
from tests.factories import create_account_definition, create_trading_order, create_transaction
from tests.test_split_guard import calendar  # noqa: F401 -- a fixture

pytestmark = pytest.mark.api_db


@pytest.fixture
def acct(monkeypatch, calendar):  # noqa: F811
    account = RecordingAccount(price=90.0)
    account.book = [SimpleNamespace(symbol="AAPL", qty=10.0, avg_entry_price=100.0)]
    account.get_positions = lambda: account.book
    install_account(monkeypatch, account)
    return account


def _position(acct, *, stop_loss=80.0, take_profit=None, status=TransactionStatus.OPENED):
    a = create_account_definition()
    acct.id = a.id
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY, quantity=10.0, open_price=100.0, stop_loss=stop_loss,
                             take_profit=take_profit, status=status)
    txn.open_date = datetime.now(timezone.utc) - timedelta(days=20)
    update_instance(txn)
    buy = create_trading_order(a.id, transaction_id=txn.id, symbol="AAPL", side=OrderDirection.BUY, quantity=10.0,
                         order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=10.0, broker_order_id="b-buy")
    old = create_trading_order(a.id, transaction_id=txn.id, symbol="AAPL", side=OrderDirection.SELL, quantity=10.0,
                               order_type=OrderType.SELL_STOP, status=OrderStatus.NEW, stop_price=stop_loss, broker_order_id="b-sl",
                               depends_on_order=buy.id,
                               comment=f"20261101000000-SL-[ACC:1/TR:{txn.id}/PORD:1]")
    return txn, old


@pytest.mark.parametrize("levels,call", [
    (dict(stop_loss=80.0), ("adjust_sl", 80.0)), (dict(stop_loss=None, take_profit=130.0), ("adjust_tp", 130.0)),
    (dict(stop_loss=80.0, take_profit=130.0), ("adjust_tp_sl", 130.0, 80.0))])
def test_the_stored_levels_are_sent_again_and_not_dated(acct, levels, call):
    txn, old = _position(acct, **levels)
    done, message = svc.recreate_tp_sl(txn.id)
    assert done and "recreated" in message
    assert acct.calls == [("cancel_order", old.id), (call[0], txn.id, *call[1:], "manual")]
    assert exit_levels_set_at(get_instance(Transaction, txn.id)) == {}


def test_a_position_held_for_a_split_is_refused_and_keeps_what_it_has(acct, calendar):  # noqa: F811
    txn, _ = _position(acct)
    calendar.split(0, 8.0)
    done, message = svc.recreate_tp_sl(txn.id)
    assert not done and acct.calls == []
    assert "stock split" in message and "TP/SL" in message and "save" in message


@pytest.mark.parametrize("case", ["closed", "no-levels", "refused", "error"])
def test_what_cannot_be_recreated_says_so(acct, case):
    txn, _ = _position(acct, status=TransactionStatus.CLOSED if case == "closed" else TransactionStatus.OPENED,
                       stop_loss=None if case == "no-levels" else 80.0)
    if case == "refused":
        acct.returns["adjust_sl"] = False
    if case == "error":
        acct.raises["adjust_sl"] = RuntimeError("boom")
    done, message = svc.recreate_tp_sl(txn.id)
    assert done is False and message


def test_a_busy_transaction_is_a_message_not_an_exception(acct, monkeypatch):
    from ba2_trade_platform.services import _locks
    monkeypatch.setattr(_locks, "LOCK_WAIT_S", 0.05)
    txn, _ = _position(acct)
    with _locks.transaction_lock(txn.id):
        done, message = svc.recreate_tp_sl(txn.id)
    assert done is False and "being changed" in message and acct.calls == []


@pytest.mark.parametrize("module", ["live_trades", "overview"])
def test_both_pages_use_it(module):
    import inspect
    page = __import__(f"ba2_trade_platform.ui.pages.{module}", fromlist=["x"])
    cls = next(c for _, c in inspect.getmembers(page, inspect.isclass)
               if c.__module__ == page.__name__ and "_recreate_tpsl_orders" in vars(c))
    body = inspect.getsource(cls._recreate_tpsl_orders)
    assert "recreate_tp_sl(" in body and "adjust_" not in body


def test_the_dialog_ends_the_hold_the_named_api_side_only_dates_itself(acct):
    txn, _ = _position(acct, take_profit=130.0)
    svc.set_tp_sl(txn.id, take_profit=None, stop_loss=80.0, lock=True, dry_run=False)
    assert set(exit_levels_set_at(get_instance(Transaction, txn.id))) == {"sl"}
    svc.apply_tp_sl(acct, get_instance(Transaction, txn.id), 130.0, 80.0, source="manual")
    assert set(exit_levels_set_at(get_instance(Transaction, txn.id))) == {"sl", "tp"}


def test_a_batch_take_profit_is_no_typed_level(acct):
    txn, _ = _position(acct)
    assert svc.batch_adjust_tp(txn.id, 5.0)[0] is True
    assert exit_levels_set_at(get_instance(Transaction, txn.id)) == {}

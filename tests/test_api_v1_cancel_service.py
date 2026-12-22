"""services.trades.cancel_order."""
import pytest

from ba2_common.core.protective_legs import exit_cancelled_by_owner, exit_levels_set_at
from ba2_trade_platform.core.db import get_instance
from ba2_trade_platform.core.models import Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import trades as svc
from ba2_trade_platform.services.errors import BrokerRefused, BrokerUnreachable, Conflict, NotFound
from tests.api_write_fakes import RecordingAccount, install_account
from tests.factories import create_account_definition, create_trading_order, create_transaction

pytestmark = pytest.mark.api_db


@pytest.fixture
def acct(monkeypatch):
    account = RecordingAccount()
    install_account(monkeypatch, account)
    return account


def _order(status=OrderStatus.OPEN, broker_order_id="b-1"):
    a = create_account_definition()
    return create_trading_order(a.id, order_type=OrderType.BUY_LIMIT, status=status, broker_order_id=broker_order_id)


def test_cancel_calls_the_account_with_the_platform_order_id(acct):
    o = _order()
    out = svc.cancel_order(o.id, dry_run=False)
    assert acct.calls == [("cancel_order", o.id)]
    assert out["cancel_requested"] is True and out["broker_order_id"] == "b-1"


@pytest.mark.parametrize("status", [OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED,
                                    OrderStatus.EXPIRED, OrderStatus.ERROR, OrderStatus.PENDING_CANCEL])
def test_terminal_or_filled_order_is_409(acct, status):
    o = _order(status=status)
    with pytest.raises(Conflict):
        svc.cancel_order(o.id, dry_run=False)
    with pytest.raises(Conflict):
        svc.cancel_order(o.id, dry_run=True)
    assert acct.calls == []


def test_an_order_the_broker_never_saw_is_409(acct):
    o = _order(status=OrderStatus.WAITING_TRIGGER, broker_order_id=None)
    with pytest.raises(Conflict, match="not been sent"):
        svc.cancel_order(o.id, dry_run=False)
    assert acct.calls == []


def test_unknown_order_is_404(acct):
    with pytest.raises(NotFound):
        svc.cancel_order(9999, dry_run=False)


def test_dry_run_calls_nothing(acct):
    o = _order()
    out = svc.cancel_order(o.id, dry_run=True)
    assert out["would_cancel"]["id"] == o.id and acct.calls == []


def test_broker_refusals_are_typed(acct):
    o = _order()
    acct.returns["cancel_order"] = False
    with pytest.raises(BrokerRefused):
        svc.cancel_order(o.id, dry_run=False)
    acct.returns.clear()
    acct.raises["cancel_order"] = ConnectionError("down")
    with pytest.raises(BrokerUnreachable):
        svc.cancel_order(o.id, dry_run=False)


def _exit_leg(*, stop_loss=70.0, side=OrderDirection.SELL, txn_status=TransactionStatus.OPENED):
    a = create_account_definition()
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY, quantity=10.0, stop_loss=stop_loss, status=txn_status)
    order = create_trading_order(a.id, transaction_id=txn.id, side=side, order_type=OrderType.SELL_STOP,
                                 status=OrderStatus.NEW, broker_order_id="b-1", stop_price=70.0)
    return txn, order


def _owner_cancel(txn):
    return exit_cancelled_by_owner(get_instance(Transaction, txn.id))


def test_cancelling_the_stop_is_remembered_on_the_transaction(acct):
    """The stored level stays, so the refresh would otherwise put the order back."""
    txn, order = _exit_leg()
    svc.cancel_order(order.id, dry_run=False)
    assert _owner_cancel(txn)["order_id"] == order.id


@pytest.mark.parametrize("case", ["refused", "dry-run", "entry", "closing", "no-level"])
def test_no_mark_when_no_protection_was_cancelled(acct, case):
    kw = {"entry": dict(side=OrderDirection.BUY), "closing": dict(txn_status=TransactionStatus.CLOSING),
          "no-level": dict(stop_loss=None)}.get(case, {})
    txn, order = _exit_leg(**kw)
    if case == "refused":
        acct.returns["cancel_order"] = False
        with pytest.raises(BrokerRefused):
            svc.cancel_order(order.id, dry_run=False)
    else:
        svc.cancel_order(order.id, dry_run=case == "dry-run")
    assert _owner_cancel(txn) is None


def test_saving_the_same_stop_after_the_cancel_sends_it_again(acct):
    txn, order = _exit_leg()
    assert svc.plan_tp_sl(get_instance(Transaction, txn.id), None, 70.0) is None
    svc.cancel_order(order.id, dry_run=False)
    assert svc.plan_tp_sl(get_instance(Transaction, txn.id), None, 70.0).method == "adjust_sl"


def test_saving_an_unchanged_stop_confirms_its_price(acct):
    txn, _ = _exit_leg()
    assert svc.apply_tp_sl(acct, get_instance(Transaction, txn.id), None, 70.0, source="manual").step is None
    assert set(exit_levels_set_at(get_instance(Transaction, txn.id))) == {"sl"}
    assert acct.calls == []

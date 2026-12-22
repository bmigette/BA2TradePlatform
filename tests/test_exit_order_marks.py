"""What an adjustment of TP/SL records and what it must not mistake for a working exit (Alpaca and the shared mixin)."""
import pytest

from ba2_common.core.protective_legs import (
    date_stated_levels, exit_cancelled_by_owner, exit_levels_set_at, mark_exit_cancelled_by_owner)
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType
from tests.factories import create_account_definition
from tests.test_alpaca_exit_legs_leave_working_orders import _account, _held_long, _order, _sl_comment

pytestmark = pytest.mark.usefixtures("reset_test_db")


@pytest.fixture(params=["alpaca", "mixin"])
def w(request, monkeypatch):
    definition = create_account_definition(provider="AlpacaAccount")
    acct, cancels, submits = _account(monkeypatch, definition)
    if request.param == "mixin":
        from ba2_common.core.protective_legs import ProtectiveLegsMixin

        class _Mixin(ProtectiveLegsMixin):
            id = definition.id
            cancel_order = staticmethod(acct.cancel_order)
            submit_order = staticmethod(acct.submit_order)
            get_instrument_current_price = staticmethod(lambda *a, **k: 80.0)
        acct = _Mixin()
    txn, entry = _held_long(definition)

    def stop(status, price=78.16):
        return _order(definition, txn, 1, side=OrderDirection.SELL, quantity=10.0, order_type=OrderType.SELL_STOP,
                      status=status, stop_price=price, broker_order_id="b-old", comment=_sl_comment(definition, txn, entry.id))
    return acct, txn, stop, cancels, submits


def _txn(txn):
    return get_instance(Transaction, txn.id)


@pytest.mark.parametrize("status", [OrderStatus.REPLACED, OrderStatus.STOPPED, OrderStatus.CLOSED])
def test_an_exit_that_ended_is_not_a_working_one(w, status):
    acct, txn, stop, _, submits = w
    stop(status)
    assert acct.adjust_sl(_txn(txn), 78.16, source="ruleset") is True
    assert len(submits) == 1, "reported success with nothing at the broker"


def test_recreating_an_exit_whose_cancel_was_just_sent_stages_the_new_one(w):
    """The Live Trades "recreate TP/SL" button cancels the order and asks for the same price again."""
    from ba2_common.core.trade_store import orders_where
    acct, txn, stop, _, _ = w
    old = stop(OrderStatus.PENDING_CANCEL)
    assert acct.adjust_sl(_txn(txn), 78.16, source="manual") is True
    assert [(o.stop_price, o.depends_on_order) for o in orders_where(transaction_id=txn.id)
            if o.status == OrderStatus.WAITING_TRIGGER] == [(78.16, old.id)]


def test_a_working_exit_at_the_right_level_is_still_left_alone(w):
    acct, txn, stop, cancels, submits = w
    stop(OrderStatus.NEW)
    assert acct.adjust_sl(_txn(txn), 78.16, source="ruleset") is True
    assert (cancels, submits) == ([], [])


def test_setting_the_exit_ends_the_owners_cancel(w):
    acct, txn, stop, _, _ = w
    row = _txn(txn)
    mark_exit_cancelled_by_owner(row, 5)
    update_instance(row)
    assert exit_cancelled_by_owner(_txn(txn))

    assert acct.adjust_sl(_txn(txn), 75.0, source="ruleset") is True

    assert exit_cancelled_by_owner(_txn(txn)) is None


@pytest.mark.parametrize("source", ["ruleset", "manual"])
def test_placing_an_exit_never_dates_its_level(w, source):
    """"Recreate" sends the STORED level as "manual": dated today, a stop from before a stock split would pass for a new one."""
    acct, txn, stop, _, _ = w
    acct.adjust_sl(_txn(txn), 78.16, source=source)
    acct.adjust_sl(_txn(txn), 75.0, source=source)
    assert exit_levels_set_at(_txn(txn)) == {}


@pytest.mark.parametrize("saved,dated", [((130.0, 75.0), {"sl"}), ((131.0, 78.16), {"tp"}), ((130.0, 78.16), {"tp", "sl"}),
                                         ((None, 78.16), {"sl"}), ((None, 75.0), {"sl"}), ((None, None), set())])
def test_saving_the_dialog_dates_what_was_typed_or_everything_when_nothing_was(saved, dated):
    txn = Transaction(symbol="AAPL", quantity=1.0, take_profit=130.0, stop_loss=78.16)
    date_stated_levels(txn, *saved)
    assert set(exit_levels_set_at(txn)) == dated

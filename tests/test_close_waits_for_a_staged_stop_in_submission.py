"""A close pressed while a replacement stop is on its way to the broker.

``close_transaction`` marked the staged row CLOSED while the submitter, past its own check, sent it and wrote it back:
the live stop then held the shares, the close was refused, and the stuck-close sweep retried it up to 30 minutes later.
The close now takes the submitter's claim first, and judges the row as it is once it has it.
"""
import sys

import pytest

from ba2_trade_platform.core import TradeManager as tm
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import _locks
from ba2_trade_platform.services import trades as trades_svc
from ba2_trade_platform.ui.pages import live_trades
from tests.api_write_fakes import RecordingAccount
from tests.conftest import MockAccount
from tests.factories import create_account_definition, create_trading_order, create_transaction

iface = sys.modules["ba2_common.core.interfaces.AccountInterface"]      # the package re-exports the CLASS by that name


class _Account(MockAccount):
    def __init__(self, account_id):
        super().__init__(account_id)
        self._positions = [{"symbol": "AAPL", "qty": 10.0}]
        self.cancelled, self.closes = [], []

    def cancel_order(self, order):
        self.cancelled.append(order)
        return True

    def submit_order(self, order, is_closing_order=False):
        self.closes.append(order)
        return super().submit_order(order, is_closing_order=is_closing_order)


@pytest.fixture
def world(reset_test_db):
    previous = iface.set_staged_order_claim(tm.claim_staged_for_withdrawal, tm._release_dependent_submit)
    account = create_account_definition().id
    txn = create_transaction(symbol="AAPL", quantity=10.0, status=TransactionStatus.OPENED, open_price=150.0).id
    create_trading_order(account_id=account, symbol="AAPL", quantity=10.0, status=OrderStatus.FILLED,
                         filled_qty=10.0, transaction_id=txn, open_price=150.0)
    stop = create_trading_order(account_id=account, symbol="AAPL", quantity=10.0, side=OrderDirection.SELL,
                                order_type=OrderType.SELL_STOP, status=OrderStatus.WAITING_TRIGGER,
                                transaction_id=txn, stop_price=140.0).id
    yield _Account(account), txn, stop
    iface.set_staged_order_claim(*previous)
    tm._release_dependent_submit(stop)


def test_a_stop_being_sent_is_cancelled_as_the_live_order_it_became(world, monkeypatch):
    """The submitter holds the claim when the close arrives; while the close waits (``claim_staged_for_withdrawal``'s
    own polling), the broker accepts the stop and the submitter writes it back. One thread: the test database is
    private to it, so the submitter's end runs inside the wait."""
    account, txn, stop = world
    assert tm._claim_dependent_submit(stop)

    def submitter_finishes(_seconds):
        row = get_instance(TradingOrder, stop)
        row.status, row.broker_order_id = OrderStatus.NEW, "brk-stop"
        update_instance(row)
        tm._release_dependent_submit(stop)
    monkeypatch.setattr(tm.time, "sleep", submitter_finishes)
    result = account.close_transaction(txn)
    assert account.cancelled == ["brk-stop"], result
    row = get_instance(TradingOrder, stop)
    assert row.broker_order_id == "brk-stop" and row.status != OrderStatus.CLOSED
    assert result["canceled_count"] == 1 and result["deleted_count"] == 0


def test_an_idle_staged_stop_is_withdrawn_as_before_and_its_claim_released(world):
    account, txn, stop = world
    result = account.close_transaction(txn)
    assert get_instance(TradingOrder, stop).status == OrderStatus.CLOSED
    assert result["success"] and result["deleted_count"] == 1 and len(account.closes) == 1
    assert tm._claim_dependent_submit(stop), "the claim was released"


def test_a_staged_close_is_not_claimed(world):
    """It is left alone, so waiting for its submission (20 s) would be for nothing."""
    account, txn, stop = world
    close = create_trading_order(account_id=account.id, symbol="AAPL", quantity=10.0, side=OrderDirection.SELL,
                                 order_type=OrderType.MARKET, status=OrderStatus.WAITING_TRIGGER, transaction_id=txn,
                                 comment=f"Closing position for transaction {txn}").id
    claimed = []
    iface.set_staged_order_claim(lambda order_id: claimed.append(order_id) or True, lambda _id: None)
    result = account.close_transaction(txn)
    assert claimed == [stop] and account.closes == []
    assert result["success"] and get_instance(TradingOrder, close).status == OrderStatus.WAITING_TRIGGER


@pytest.mark.parametrize("claim", ["stuck", "broken"])
def test_a_claim_that_never_comes_does_not_stop_the_close(world, claim):
    account, txn, stop = world

    def broken(_order_id):
        raise RuntimeError("claim registry broken")
    iface.set_staged_order_claim((lambda _id: False) if claim == "stuck" else broken, tm._release_dependent_submit)
    result = account.close_transaction(txn)
    assert result["success"] and len(account.closes) == 1
    assert get_instance(Transaction, txn).status == TransactionStatus.CLOSING


def test_nothing_is_claimed_without_a_seam_or_in_a_backtest(world):
    account, txn, stop = world
    iface.set_staged_order_claim(None, None)
    assert account.close_transaction(txn)["success"]


def test_the_live_app_wires_the_claim():
    import inspect
    from ba2_trade_platform.core import seam_wiring
    assert "set_staged_order_claim(_claim_staged_order, _release_staged_order)" in \
        inspect.getsource(seam_wiring.wire_all_seams)
    assert seam_wiring._claim_staged_order(987654) and not tm._claim_dependent_submit(987654)
    seam_wiring._release_staged_order(987654)
    assert tm._claim_dependent_submit(987654)
    tm._release_dependent_submit(987654)


# --- the "Recreate TP/SL" button ------------------------------------------------------------------------------

@pytest.fixture
def page(monkeypatch):
    from nicegui import ui
    tab = live_trades.LiveTradesTab.__new__(live_trades.LiveTradesTab)
    tab._refresh_transactions, tab.said = lambda: None, []
    monkeypatch.setattr(ui, "notify", lambda message, **kw: tab.said.append((str(message), kw.get("type"))))
    monkeypatch.setattr(_locks, "LOCK_WAIT_S", 0.05)
    return tab


def _open_with_tpsl():
    account = create_account_definition()
    txn = create_transaction(symbol="AAPL", status=TransactionStatus.OPENED, open_price=100.0, take_profit=120.0,
                             stop_loss=90.0, quantity=10.0)
    create_trading_order(account.id, symbol="AAPL", transaction_id=txn.id, status=OrderStatus.FILLED)
    return txn.id


def test_recreate_tpsl_holds_the_transaction_lock(reset_test_db, page, monkeypatch):
    txn, held = _open_with_tpsl(), []
    account = RecordingAccount()
    account.adjust_tp_sl = lambda *a, **k: held.append(_locks.transaction_lock(txn).locked()) or True
    monkeypatch.setattr(trades_svc, "get_account_class", lambda provider: (lambda account_id: account))
    page._recreate_tpsl_orders(txn)
    assert held == [True] and not _locks.transaction_lock(txn).locked()
    assert page.said[-1][1] == "positive"


def test_recreate_tpsl_does_nothing_while_the_transaction_is_being_changed(reset_test_db, page, monkeypatch):
    txn = _open_with_tpsl()
    monkeypatch.setattr(trades_svc, "get_account_class",
                        lambda provider: pytest.fail("reached the account without the lock"))
    with _locks.transaction_lock(txn):
        page._recreate_tpsl_orders(txn)
    assert page.said and page.said[0][1] == "negative" and "being changed" in page.said[0][0]

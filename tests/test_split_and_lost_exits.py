"""The re-protect pass (an exit the broker ended is put back) and the split handling, both on the same refresh.

The first must not undo the second: no stop goes back on a symbol whose split nobody settled, nor at a price from before one. The real
``AlpacaAccount`` order refresh (listed and unlisted orders), exit code and ``submit_order`` run; the broker is a fake."""
from datetime import datetime, timedelta, timezone

import pytest

from ba2_common.core import stock_splits
from ba2_common.core.trade_store import orders_where
from ba2_trade_platform.core import split_day, split_guard
from ba2_trade_platform.core.allocator_split_basis import trading_day
from ba2_trade_platform.core.db import get_db, get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import APPLIED, HELD, NOT_TAKEN, PULLED, RESTORED, WATCHING, PositionSplit
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from tests.test_alpaca_unlisted_orders import FakeAlpaca, LISTED, log, raw  # noqa: F401 -- log is a fixture
from tests.test_lost_protection_replaced import SENT, _new, _sweep, w  # noqa: F401 -- w is a fixture
from tests.test_lost_protection_replaced import _position as _position_opened_today
from tests.test_split_guard import calendar  # noqa: F401 -- a fixture

pytestmark = pytest.mark.usefixtures("reset_test_db")
TODAY = trading_day(datetime.now(timezone.utc))


def _position(w, **kw):  # noqa: F811
    """Held since its stop was sent, 88 days ago."""
    txn, leg = _position_opened_today(w, **kw)
    txn = get_instance(Transaction, txn.id)
    txn.open_date = SENT
    update_instance(txn)
    return txn, leg


def split(w, state, ratio=8.0, days_ago=0):  # noqa: F811
    with get_db() as s:
        s.add(PositionSplit(account_id=w.acct.id, symbol="AAPL", split_day=(TODAY - timedelta(days=days_ago)).isoformat(),
                            ratio=ratio, state=state, note="x"))
        s.commit()


def real_submit(w, monkeypatch):  # noqa: F811
    """``AccountInterface.submit_order`` itself, with the hook the live app sets."""
    monkeypatch.delattr(w.acct, "submit_order")
    monkeypatch.setattr(w.acct, "_validate_trading_order", lambda *a, **k: {"is_valid": True, "errors": []})
    monkeypatch.setattr(w.acct, "_find_opposing_working_order", lambda *a, **k: None)

    def to_broker(order, **kw):
        order.status, order.broker_order_id = OrderStatus.NEW, f"brk-{order.id}"
        update_instance(order)
        w.submits.append(order.id)
        return order
    monkeypatch.setattr(w.acct, "_submit_order_impl", to_broker)
    stock_splits.set_live_split_state(question=split_day.open_question, refusal=split_day.order_refusal)


@pytest.fixture(autouse=True)
def no_hook_left():
    yield
    stock_splits.set_live_split_state(question=None, refusal=None)


@pytest.mark.parametrize("state", [WATCHING, PULLED, HELD])
def test_a_lost_stop_does_not_go_back_while_the_split_is_undecided(w, state):  # noqa: F811
    """Pulled at 09:00, the stop is CANCELED with nothing in its place: exactly what the re-protect pass looks for. The per-symbol
    calendar does not list the split; only the market-wide one did."""
    txn, leg = _position(w)
    split(w, state)
    _sweep(w)
    assert w.submits == [] and _new(txn, leg) == []
    assert any("split" in m for m in w.tm.logger.at("error"))


def test_even_a_sweep_that_does_not_ask_cannot_send_it(w, monkeypatch):  # noqa: F811
    txn, leg = _position(w)
    split(w, PULLED)
    real_submit(w, monkeypatch)
    monkeypatch.setattr(split_guard, "hold_reason", lambda *a, **k: None)
    _sweep(w)
    assert w.submits == [] and all(o.status == OrderStatus.ERROR for o in _new(txn, leg))


@pytest.mark.parametrize("state", [RESTORED, NOT_TAKEN])
def test_it_goes_back_when_there_was_no_split(w, monkeypatch, state):  # noqa: F811
    txn, leg = _position(w)
    split(w, state)
    w.calendar.split(0, 8.0)
    real_submit(w, monkeypatch)
    _sweep(w)
    (stop,) = _new(txn, leg)
    assert (stop.quantity, stop.stop_price, stop.status) == (14.0, 78.16, OrderStatus.NEW)


def test_after_the_rescale_it_goes_back_on_the_new_shares(w, monkeypatch):  # noqa: F811
    """The broker ends the NEW stop weeks after the split."""
    txn, leg = _position(w)
    day = TODAY - timedelta(days=30)
    then = datetime.now(timezone.utc) - timedelta(days=30)
    entry = next(o for o in orders_where(transaction_id=txn.id) if o.side == OrderDirection.BUY)
    assert split_day.rescale_lot(txn.id, day=day, ratio=2.0, plan=split_day.LotPlan(14.0, 0.0, [entry.id]), price=None, opens=then, now=then)
    split(w, APPLIED, ratio=2.0, days_ago=30)
    w.calendar.split(30, 2.0)
    w.price, w.available = 45.0, 28.0
    real_submit(w, monkeypatch)
    _sweep(w)
    stop = max(orders_where(transaction_id=txn.id), key=lambda o: o.id)
    assert (stop.order_type, stop.quantity, stop.stop_price, stop.status) == (OrderType.SELL_STOP, 28.0, 39.08, OrderStatus.NEW)
    assert get_instance(Transaction, txn.id).get_current_open_qty() == 28.0


def test_the_old_stop_that_fired_is_found_among_the_unlisted_orders_and_the_rest_keeps_a_stop(w, monkeypatch):  # noqa: F811
    """The whole refresh in its order: orders (the fired stop is a leg nobody lists), split, transactions, re-protect. SNDK's numbers."""
    from ba2_trade_platform.services import split_announcements
    txn, leg = _position(w, qty=1.0, stop=OrderStatus.NEW, stop_loss=632.98)
    entry = next(o for o in orders_where(transaction_id=txn.id) if o.side == OrderDirection.BUY)
    entry.open_price = 1119.99
    update_instance(entry)
    got = get_instance(Transaction, txn.id)
    got.open_price = 1119.99
    update_instance(got)
    fired = raw("b-stop", "filled")
    fired.filled_qty, fired.filled_avg_price = "1", "89.67"
    w.acct.client = FakeAlpaca([LISTED], [fired])
    monkeypatch.setattr(split_announcements, "events", lambda symbols: {"AAPL": {TODAY - timedelta(days=1): 8.0}})
    monkeypatch.setattr(split_announcements, "refresh_if_due", lambda *a: None)
    w.calendar.split(1, 8.0)
    w.price, w.available = 90.0, 7.0
    w.book = [type("P", (), dict(symbol="AAPL", qty=7.0, side="long", avg_entry_price=1119.99 / 8))()]
    monkeypatch.setattr(w.acct, "refresh_positions", lambda: True, raising=False)
    monkeypatch.setattr(w.acct, "reconcile_externally_closed_transactions", lambda: 0, raising=False)
    monkeypatch.setattr(w.acct, "reconcile_externally_closed_option_transactions", lambda: 0, raising=False)
    real_submit(w, monkeypatch)

    w.tm.refresh_accounts()

    got = get_instance(Transaction, txn.id)
    assert get_instance(TradingOrder, leg.id).status == OrderStatus.FILLED
    assert (got.status, got.quantity) == (TransactionStatus.OPENED, 7.0)
    working = [o for o in orders_where(transaction_id=txn.id) if o.status == OrderStatus.NEW]
    assert [(o.quantity, o.stop_price) for o in working] == [(7.0, pytest.approx(79.1225, abs=1e-3))]
    assert w.submits == [working[0].id]                       # one stop, not one from each pass

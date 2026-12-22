"""A replaced stop goes live as soon as the broker confirms the cancel, not at the next 5-minute refresh.

Prod 8081, 2026-12-04..15: 13 cancel-and-replace exits left their position without a resting stop for 25 to 297 s (median 112 s),
8 of them at 15:35 Paris, five minutes after the open. The refresh sweep stays the fallback; the same sweep code does the submitting,
restricted to the one order. A replacement the broker refuses must be put back, or said UNPROTECTED out loud."""
import types

import pytest

from ba2_trade_platform.core import prompt_replacement as pr
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.TradeManager import TradeManager
from ba2_trade_platform.core.types import OrderStatus, OrderType, TransactionStatus
from tests.factories import create_account_definition
from tests.test_alpaca_exit_legs_leave_working_orders import _account, _held_long, _order, _sl_comment
from ba2_trade_platform.core.types import OrderDirection


@pytest.fixture
def world(monkeypatch):
    import ba2_trade_platform.modules.accounts as accounts_mod
    definition = create_account_definition(provider="AlpacaAccount")
    acct, cancels, submits = _account(monkeypatch, definition)
    txn, entry = _held_long(definition)
    old = _order(definition, txn, 1, side=OrderDirection.SELL, quantity=10.0, order_type=OrderType.SELL_STOP,
                 status=OrderStatus.NEW, stop_price=78.16, broker_order_id="b-old",
                 comment=_sl_comment(definition, txn, entry.id))
    broker = {"b-old": OrderStatus.PENDING_CANCEL}
    monkeypatch.setattr(acct, "_get_broker_order_or_absent",
                        lambda bid: (types.SimpleNamespace(status=broker[bid], filled_qty=0, open_price=None), False),
                        raising=False)
    monkeypatch.setattr(acct, "get_available_position_quantity",
                        lambda s: 10.0 if broker["b-old"] == OrderStatus.CANCELED else 0.0, raising=False)
    monkeypatch.setattr(accounts_mod, "get_account_class", lambda provider: (lambda _id: acct))
    started = []
    monkeypatch.setattr(pr, "start", lambda account, order_id, parents: started.append((account, order_id, list(parents))))
    return types.SimpleNamespace(acct=acct, txn=txn, old=old, broker=broker, submits=submits, started=started,
                                 cancels=cancels)


def _replace(w, sl=75.0):
    assert w.acct.adjust_sl(get_instance(Transaction, w.txn.id), sl, source="ruleset") is True
    (account, order_id, parents), = w.started
    assert account is w.acct and parents == [w.old.id]
    return order_id


def _run(w, order_id, on_sleep=lambda n: None, seconds=30.0):
    t = [0.0]

    def sleep(s):
        t[0] += s
        on_sleep(t[0])
    return pr.run(w.acct, order_id, [w.old.id], manager=TradeManager(), sleep=sleep, clock=lambda: t[0], seconds=seconds), t[0]


def test_the_replacement_is_sent_as_soon_as_the_cancel_is_confirmed(world):
    order_id = _replace(world)
    assert get_instance(TradingOrder, order_id).status == OrderStatus.WAITING_TRIGGER

    def confirm_after_two_seconds(t):
        if t >= 2:
            world.broker["b-old"] = OrderStatus.CANCELED
    sent, waited = _run(world, order_id, confirm_after_two_seconds)
    assert sent is True and waited <= 4
    assert world.submits == [order_id]
    assert get_instance(TradingOrder, order_id).stop_price == 75.0


def test_an_unconfirmed_cancel_is_left_to_the_refresh_sweep(world):
    order_id = _replace(world)
    sent, _ = _run(world, order_id)
    assert sent is False and world.submits == []
    assert get_instance(TradingOrder, order_id).status == OrderStatus.WAITING_TRIGGER      # the sweep still owns it


def test_the_old_stop_that_filled_during_the_cancel_sends_nothing(world):
    order_id = _replace(world)
    world.broker["b-old"] = OrderStatus.FILLED
    world.acct._get_broker_order_or_absent = lambda bid: (
        types.SimpleNamespace(status=OrderStatus.FILLED, filled_qty=10.0, open_price=78.1), False)
    _run(world, order_id)
    assert world.submits == []


def test_a_broker_error_while_asking_is_not_fatal(world):
    order_id = _replace(world)
    asked = []

    def flaky(bid):
        asked.append(bid)
        if len(asked) == 1:
            raise RuntimeError("timeout")
        world.broker["b-old"] = OrderStatus.CANCELED
        return types.SimpleNamespace(status=OrderStatus.CANCELED, filled_qty=0, open_price=None), False
    world.acct._get_broker_order_or_absent = flaky
    sent, _ = _run(world, order_id)
    assert sent is True and world.submits == [order_id]


def test_the_prompt_pass_touches_only_its_own_order(world):
    order_id = _replace(world)
    other = _order(types.SimpleNamespace(id=world.acct.id), world.txn, 5, side=OrderDirection.SELL, quantity=10.0,
                   order_type=OrderType.SELL_STOP, status=OrderStatus.WAITING_TRIGGER, stop_price=70.0,
                   depends_on_order=world.old.id, depends_order_status_trigger=OrderStatus.CANCELED)
    world.broker["b-old"] = OrderStatus.CANCELED
    _run(world, order_id)
    assert world.submits == [order_id]
    assert get_instance(TradingOrder, other.id).status == OrderStatus.WAITING_TRIGGER


def test_a_refused_replacement_is_put_back_at_the_transactions_own_level(world):
    """Nothing re-armed it before: the row went ERROR and the position waited for the next rule pass with no stop."""
    order_id = _replace(world)
    world.broker["b-old"] = OrderStatus.CANCELED
    good = world.acct.submit_order

    def refuse_once(order, **kw):
        if order.id == order_id:
            o = get_instance(TradingOrder, order.id)
            o.status = OrderStatus.ERROR
            update_instance(o)
            return None
        return good(order, **kw)
    world.acct.submit_order = refuse_once
    _run(world, order_id)
    assert len(world.submits) == 1 and world.submits[0] != order_id
    again = get_instance(TradingOrder, world.submits[0])
    assert (again.stop_price, again.quantity, again.status) == (75.0, 10.0, OrderStatus.NEW)


def test_a_replacement_refused_twice_is_reported_unprotected_and_not_looped(world, monkeypatch):
    order_id = _replace(world)
    world.broker["b-old"] = OrderStatus.CANCELED
    tries, errors = [], []

    def refuse(order, **kw):
        tries.append(order.id)
        o = get_instance(TradingOrder, order.id)
        o.status = OrderStatus.ERROR
        update_instance(o)
        return None
    world.acct.submit_order = refuse
    manager = TradeManager()
    monkeypatch.setattr(manager.logger, "error", lambda m, *a, **k: errors.append(str(m)))
    t = [0.0]
    pr.run(world.acct, order_id, [world.old.id], manager=manager, sleep=lambda s: t.__setitem__(0, t[0] + s),
           clock=lambda: t[0], seconds=30.0)
    assert len(tries) == 2
    assert any("UNPROTECTED" in m for m in errors)


def test_start_runs_one_worker_per_order(monkeypatch):
    import threading
    gate, ran = threading.Event(), []
    monkeypatch.setattr(pr, "ENABLED", True)
    monkeypatch.setattr(pr, "run", lambda account, order_id, parents, **kw: (ran.append(order_id), gate.wait(5)))
    pr.start(None, 7, [1])
    pr.start(None, 7, [1])
    gate.set()
    pr.join(5)
    assert ran == [7]

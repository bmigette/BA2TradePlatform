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
def world(tmp_path, patch_db_engine, monkeypatch):
    # a file-backed DB: the in-memory one is private to each thread
    import ba2_common.core.db as pkg_db
    from sqlmodel import SQLModel, create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 't.sqlite'}", connect_args={"check_same_thread": False, "timeout": 30})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pkg_db, "_engine", engine)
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


def test_a_second_change_while_the_first_replacement_is_being_sent_waits_for_it(world):
    """A rule pass moves the TP, then the SL: the second change used to mark the first replacement CANCELED while the watcher
    was already submitting it, so the OLD level went live and held the shares the new one needed."""
    import threading
    first = _replace(world)
    world.broker["b-old"] = OrderStatus.CANCELED
    done, seen = threading.Event(), {}

    def second_change():
        seen["ok"] = world.acct.adjust_sl(get_instance(Transaction, world.txn.id), 80.0, source="ruleset")
        done.set()
    real = world.acct.get_available_position_quantity
    thread = threading.Thread(target=second_change)

    def while_submitting(symbol):               # after the submitter's own re-read, before the order is sent
        if not thread.ident:
            thread.start()
            seen["blocked"] = not done.wait(0.5)
        return real(symbol)
    world.acct.get_available_position_quantity = while_submitting
    _run(world, first)
    thread.join(10)

    assert seen == {"blocked": True, "ok": True}
    assert world.submits == [first]                                          # it was already on its way: sent once
    assert get_instance(TradingOrder, first).status == OrderStatus.PENDING_CANCEL     # ... and then replaced like any live stop
    second = world.started[-1][1]
    row = get_instance(TradingOrder, second)
    assert (second != first, row.stop_price, row.status, row.depends_on_order) == (True, 80.0, OrderStatus.WAITING_TRIGGER, first)


def test_a_replacement_withdrawn_before_the_send_is_not_sent(world):
    order_id = _replace(world)
    world.broker["b-old"] = OrderStatus.CANCELED

    def withdrawn_meanwhile(symbol):            # any other path (a close) that cancels the staged row
        row = get_instance(TradingOrder, order_id)
        row.status = OrderStatus.CANCELED
        update_instance(row)
        return 10.0
    world.acct.get_available_position_quantity = withdrawn_meanwhile
    _run(world, order_id)
    assert world.submits == []


def test_two_quick_changes_send_only_the_last_level(world):
    first = _replace(world)
    assert world.acct.adjust_sl(get_instance(Transaction, world.txn.id), 80.0, source="ruleset") is True
    second = world.started[-1][1]
    world.broker["b-old"] = OrderStatus.CANCELED
    _run(world, second)
    assert world.submits == [second] and get_instance(TradingOrder, second).stop_price == 80.0
    assert get_instance(TradingOrder, first).status == OrderStatus.CANCELED


def test_the_broker_is_asked_less_and_less_often(world):
    order_id = _replace(world)
    asked = []
    real = world.acct._get_broker_order_or_absent
    world.acct._get_broker_order_or_absent = lambda bid: (asked.append(bid), real(bid))[1]
    _run(world, order_id)
    assert len(asked) <= 11                     # was 31: twenty stops moved at once hit Alpaca's 200 requests a minute


def test_an_order_the_broker_does_not_know_is_left_to_the_refresh_at_once(world):
    order_id = _replace(world)
    asked = []
    world.acct._get_broker_order_or_absent = lambda bid: (asked.append(bid), (None, True))[1]
    sent, waited = _run(world, order_id)
    assert sent is False and len(asked) == 1 and waited == 0
    assert get_instance(TradingOrder, order_id).status == OrderStatus.WAITING_TRIGGER


def test_a_stop_that_sold_shares_during_its_cancel_is_left_to_the_refresh(world):
    """The refresh reconciles a partial fill into the transaction; two threads doing it could count it twice."""
    order_id = _replace(world)
    world.acct._get_broker_order_or_absent = lambda bid: (
        types.SimpleNamespace(status=OrderStatus.CANCELED, filled_qty=3.0, open_price=78.1), False)
    sent, waited = _run(world, order_id)
    assert sent is False and waited == 0 and world.submits == []
    assert get_instance(TradingOrder, world.old.id).status == OrderStatus.PENDING_CANCEL


def test_only_a_few_watchers_talk_to_the_broker_at_once(monkeypatch):
    import threading
    monkeypatch.setattr(pr, "ENABLED", True)
    running, peak, gate, guard = [0], [0], threading.Event(), threading.Lock()

    def slow(account, order_id, parents, **kw):
        with guard:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        gate.wait(0.05)
        with guard:
            running[0] -= 1
    monkeypatch.setattr(pr, "run", slow)
    for i in range(12):
        pr.start(None, 100 + i, [1])
    pr.join(10)
    assert peak[0] <= pr.MAX_WATCHERS

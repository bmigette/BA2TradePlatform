"""Buttons that can send a wrong order: stale dialogs, double clicks, the wrong account, no lock."""
import asyncio
import inspect

import pytest

from ba2_trade_platform.core.db import get_all_instances, get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.types import OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import _locks, trades as svc
from ba2_trade_platform.ui.pages import live_trades, marketanalysis as ma_page, overview
from ba2_trade_platform.ui.utils.submit_once import SubmitOnce
from tests.api_write_fakes import RecordingAccount, install_account
from tests.factories import (create_account_definition, create_expert_instance, create_recommendation,
                             create_trading_order, create_transaction)

pytestmark = pytest.mark.api_db


class _Dialog:
    closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def notes(monkeypatch):
    from nicegui import ui
    sent = []
    monkeypatch.setattr(ui, "notify", lambda message, **kw: sent.append((str(message), kw.get("type"))))
    return sent


@pytest.fixture(autouse=True)
def short_lock_wait(monkeypatch):
    monkeypatch.setattr(_locks, "LOCK_WAIT_S", 0.05)


@pytest.fixture
def account(monkeypatch):
    acct = RecordingAccount()
    install_account(monkeypatch, acct)
    return acct


@pytest.fixture
def adjusted(monkeypatch):
    """The quantity changes that would have been sent."""
    calls = []

    def fake(*, account, transaction, qty_change, tp_price=None, sl_price=None, expert_id=None):
        locked = _locks.transaction_lock(transaction.id).locked()
        calls.append((transaction.id, qty_change, tp_price, sl_price, locked))
        return {"success": True, "message": "ok", "orders_created": [1], "orders_canceled": []}
    monkeypatch.setattr(svc.TransactionHelper, "adjust_quantity_with_tpsl", staticmethod(fake))
    return calls


@pytest.fixture
def page(notes):
    tab = live_trades.LiveTradesTab.__new__(live_trades.LiveTradesTab)
    tab._refresh_transactions = lambda: None
    return tab


def _txn(quantity=10.0, status=TransactionStatus.OPENED, **kw):
    a = create_account_definition()
    t = create_transaction(symbol="AAPL", status=status, open_price=100.0, take_profit=120.0, stop_loss=90.0,
                           quantity=quantity, **kw)
    create_trading_order(a.id, symbol="AAPL", transaction_id=t.id, status=OrderStatus.FILLED)
    return t


def _set(model, row_id, **values):
    row = get_instance(model, row_id)
    for name, value in values.items():
        setattr(row, name, value)
    update_instance(row)


class TestAdjustPosition:
    def test_a_tp_sl_edit_never_trades_when_the_position_grew_meanwhile(self, page, account, adjusted, notes):
        """The confirmed case: dialog built at 10, position now 15, only the TP/SL edited: it sold 5."""
        t = _txn()
        opened = svc.position_snapshot(get_instance(Transaction, t.id))
        _set(Transaction, t.id, quantity=15.0)
        page._update_position(t.id, 10.0, 130.0, 80.0, _Dialog(), opened)
        assert adjusted == [] and account.calls == []
        assert notes[-1][1] == "negative" and "quantity 10 -> 15" in notes[-1][0]

    @pytest.mark.parametrize("change", [dict(status=TransactionStatus.CLOSED), dict(status=TransactionStatus.CLOSING),
                                        dict(stop_loss=95.0)])
    @pytest.mark.parametrize("quantity", [10.0, 12.0])
    def test_a_position_that_moved_or_closed_is_refused(self, page, account, adjusted, notes, change, quantity):
        t = _txn()
        opened = svc.position_snapshot(get_instance(Transaction, t.id))
        _set(Transaction, t.id, **change)
        page._update_position(t.id, quantity, 130.0, 80.0, _Dialog(), opened)
        assert adjusted == [] and account.calls == [] and notes[-1][1] == "negative"

    def test_a_quantity_edited_by_the_user_trades_the_difference_under_the_lock(self, page, account, adjusted, notes):
        t = _txn()
        page._update_position(t.id, 12.0, 120.0, 90.0, _Dialog(), svc.position_snapshot(t))
        assert adjusted == [(t.id, 2.0, 120.0, 90.0, True)]
        assert notes[-1] == ("Position adjusted from 10.00 to 12.00 with TP/SL", "positive")

    def test_a_quantity_shown_rounded_is_not_an_edit(self, page, account, adjusted):
        """The field shows two decimals; its rounded value coming back is not a user edit."""
        t = _txn(quantity=12.345678)
        page._update_position(t.id, 12.35, 130.0, 90.0, _Dialog(), svc.position_snapshot(t))
        assert adjusted == [] and [c[0] for c in account.calls] == ["adjust_tp"]

    @pytest.mark.parametrize("quantity", [None, 0, -1.0])
    def test_an_empty_or_non_positive_quantity_is_refused(self, page, account, adjusted, notes, quantity):
        t = _txn()
        assert page._update_position(t.id, quantity, 130.0, 90.0, _Dialog(), svc.position_snapshot(t)) is True
        assert adjusted == [] and account.calls == [] and "greater than 0" in notes[-1][0]

    @pytest.mark.parametrize("quantity", [10.0, 12.0])
    def test_a_busy_transaction_is_refused(self, page, account, adjusted, notes, quantity):
        t = _txn()
        with _locks.transaction_write_lock(t.id):
            page._update_position(t.id, quantity, 130.0, 80.0, _Dialog(), svc.position_snapshot(t))
        assert adjusted == [] and account.calls == [] and "being changed" in notes[-1][0]


class TestSubmitOnce:
    def test_only_the_first_press_acts_unless_nothing_was_sent(self):
        guard, calls = SubmitOnce(), []
        guard(lambda: calls.append("refused") or True)
        guard(lambda: calls.append("sent"))
        guard(lambda: calls.append("again"))
        assert calls == ["refused", "sent"]

    def test_an_exception_keeps_it_shut(self):
        guard, calls = SubmitOnce(), []

        def boom():
            raise RuntimeError("timeout after the broker took it")
        with pytest.raises(RuntimeError):
            guard(boom)
        guard(lambda: calls.append("again"))
        assert calls == []


class _Broker:
    def __init__(self, account_id, price=101.5, result=True):
        self.id, self.price, self.result, self.sent = account_id, price, result, []

    def get_instrument_current_price(self, symbol):
        if isinstance(self.price, Exception):
            raise self.price
        return self.price

    def submit_order(self, order, tp_price=None, sl_price=None):
        self.sent.append((order.id, order.account_id, order.order_type, order.limit_price, order.quantity))
        if not self.result:
            return None
        _set(TradingOrder, order.id, broker_order_id=f"b-{order.id}", status=OrderStatus.OPEN)
        return order


@pytest.fixture
def brokers(monkeypatch):
    made = {}

    def get(account_id):
        return made.setdefault(account_id, _Broker(account_id))
    monkeypatch.setattr(ma_page, "get_account_instance_from_id", get)
    monkeypatch.setattr(overview, "get_account_instance_from_id", get)
    monkeypatch.setattr(ma_page, "get_selected_account_id", lambda: None)
    return made


def _recs():
    tab = ma_page.OrderRecommendationsTab.__new__(ma_page.OrderRecommendationsTab)
    tab.refresh_data = lambda: None
    return tab


def _place(**kw):
    args = dict(symbol="WSC", side="BUY", quantity=2.0, order_type="market", limit_price=None,
                dialog=_Dialog(), sl_price=19.0, tp_price=None)
    return _recs()._place_order(**{**args, **kw})


class TestPlaceOrder:
    def test_an_ambiguous_account_is_asked_for_never_guessed(self, brokers, notes):
        create_account_definition(name="first")
        create_account_definition(name="second")
        assert _recs()._resolve_order_account_id(None) is None
        assert _place() is True                              # refused: may be pressed again
        assert brokers == {} and get_all_instances(TradingOrder) == []
        assert "account" in notes[-1][0].lower() and notes[-1][1] == "negative"

    def test_the_only_account_the_filter_and_the_recommendation_resolve(self, brokers, monkeypatch):
        one = create_account_definition()
        assert _recs()._resolve_order_account_id(None) == one.id
        two = create_account_definition()
        monkeypatch.setattr(ma_page, "get_selected_account_id", lambda: two.id)
        assert _recs()._resolve_order_account_id(None) == two.id
        rec = create_recommendation(create_expert_instance(one.id).id, symbol="WSC")
        assert _recs()._resolve_order_account_id(rec.id) == one.id

    def test_the_chosen_account_gets_the_order(self, brokers, notes):
        create_account_definition()
        chosen = create_account_definition()
        assert _place(account_id=chosen.id) is not True
        assert [s[1] for s in brokers[chosen.id].sent] == [chosen.id] and list(brokers) == [chosen.id]

    def test_a_recommendation_cannot_be_sent_to_another_account(self, brokers, notes):
        """The order is linked to the recommendation's expert, which trades its own account."""
        own, other = create_account_definition(), create_account_definition()
        rec = create_recommendation(create_expert_instance(own.id).id, symbol="WSC")
        assert _place(account_id=other.id, recommendation_id=rec.id) is True
        assert brokers == {} and notes[-1][1] == "negative"

    @pytest.mark.parametrize("side,expected", [("BUY", OrderType.BUY_LIMIT), ("SELL", OrderType.SELL_LIMIT)])
    def test_a_limit_order_is_stored_and_sent_as_one(self, brokers, notes, side, expected):
        a = create_account_definition()
        _place(account_id=a.id, order_type="limit", limit_price=20.5, side=side, sl_price=19.0)
        assert brokers[a.id].sent[0][2:4] == (expected, 20.5)

    @pytest.mark.parametrize("limit", [None, 0])
    def test_a_limit_order_without_a_price_is_refused(self, brokers, notes, limit):
        a = create_account_definition()
        assert _place(account_id=a.id, order_type="limit", limit_price=limit) is True
        assert get_all_instances(TradingOrder) == [] and "limit price" in notes[-1][0].lower()

    def test_a_second_order_for_the_same_recommendation_is_refused(self, brokers, notes):
        """A double click, or the same dialog open in two tabs."""
        a = create_account_definition()
        rec = create_recommendation(create_expert_instance(a.id).id, symbol="WSC")
        for _ in range(2):
            _place(account_id=a.id, recommendation_id=rec.id, known_order_ids=frozenset())
        assert len(brokers[a.id].sent) == 1 and len(get_all_instances(TradingOrder)) == 1
        assert "since this dialog was opened" in notes[-1][0]

    def test_a_failed_submission_is_not_announced_as_placed(self, brokers, notes):
        a = create_account_definition()
        brokers[a.id] = _Broker(a.id, result=False)
        assert _place(account_id=a.id) is not True            # the row exists: pressing again would add another
        assert not [n for n in notes if n[1] == "positive"]

    @pytest.mark.parametrize("price,expected", [(101.5, 101.5), (None, None), (0, None),
                                                (float("nan"), None), (ValueError("x"), None)])
    def test_the_price_is_the_accounts_or_nothing(self, brokers, price, expected):
        """Never ``price_at_date`` of an old recommendation."""
        a = create_account_definition()
        create_recommendation(create_expert_instance(a.id).id, symbol="WSC", price_at_date=55.0)
        brokers[a.id] = _Broker(a.id, price=price)
        assert _recs()._account_price(a.id, "WSC") == expected

    @pytest.mark.parametrize("price", [None, 101.5])
    def test_the_dialog_names_the_account_and_prefills_only_its_price(self, brokers, price):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page as nicegui_page
        a = create_account_definition(name="Paper one")
        create_recommendation(create_expert_instance(a.id).id, symbol="WSC", price_at_date=55.0)
        brokers[a.id] = _Broker(a.id, price=price)
        client = Client(nicegui_page("/test-place-order"), request=None)
        with client:
            _recs()._show_place_order_dialog("WSC")
        elements = list(client.elements.values())
        texts = [e.text for e in elements if isinstance(e, ui.label)]
        limit = next(e for e in elements if isinstance(e, ui.number) and "Limit" in e.props["label"])
        account = next(e for e in elements if isinstance(e, ui.select) and e.props["label"] == "Account")
        client.remove_elements(client.elements.values())
        assert account.value == a.id and "Paper one" in account.options[a.id]
        assert limit.value == price
        assert any(("$101.50" if price else "not available") in t for t in texts)
        assert not any("55" in t for t in texts)


class TestUpdateAndSubmit:
    def _order(self):
        a = create_account_definition(provider="Alpaca")
        t = create_transaction(symbol="WSC", quantity=0.0, status=TransactionStatus.WAITING, stop_loss=19.0)
        return create_trading_order(a.id, symbol="WSC", quantity=0.0, transaction_id=t.id, stop_price=19.0), t

    def _press(self, order, quantity=5):
        tab = overview.AccountOverviewTab.__new__(overview.AccountOverviewTab)
        tab.render = lambda: None
        tab._update_quantity_and_submit(order, quantity, _Dialog())

    def test_it_sends_the_new_quantity_once(self, brokers, notes):
        order, t = self._order()
        for _ in range(2):                                  # double click, or a second tab
            self._press(order)
        assert [s[4] for s in brokers[order.account_id].sent] == [5]
        assert get_instance(Transaction, t.id).quantity == 5
        assert notes[-1][1] == "negative"

    @pytest.mark.parametrize("change", [dict(broker_order_id="b-9", status=OrderStatus.OPEN),
                                        dict(status=OrderStatus.CANCELED), dict(quantity=3.0)])
    def test_an_order_sent_or_changed_meanwhile_is_left_alone(self, brokers, notes, change):
        order, t = self._order()
        _set(TradingOrder, order.id, **change)
        self._press(order)
        assert brokers == {} and notes[-1][1] == "negative"
        after = get_instance(TradingOrder, order.id)
        assert {k: getattr(after, k) for k in change} == change
        assert get_instance(Transaction, t.id).quantity == 0

    def test_a_busy_transaction_is_refused(self, brokers, notes):
        order, t = self._order()
        with _locks.transaction_write_lock(t.id):
            self._press(order)
        assert brokers == {} and "being changed" in notes[-1][0]


class TestBatch:
    def test_close_uses_the_service_guards_lock_and_the_orders_account(self, account):
        """No expert on the row (an allocator / manual trade): it used to be reported as failed."""
        t = _txn()
        assert asyncio.run(svc.batch_close(t.id)) == (True, "Close order submitted")
        assert account.calls == [("close_transaction_async", t.id)]
        assert not _locks.transaction_lock(t.id).locked()

    @pytest.mark.parametrize("status", [TransactionStatus.CLOSED, TransactionStatus.CLOSING])
    def test_a_row_no_longer_open_is_skipped(self, account, status):
        t = _txn(status=status)
        for ok, reason in (asyncio.run(svc.batch_close(t.id)), svc.batch_adjust_tp(t.id, 5.0)):
            assert ok is False and "clos" in reason.lower()
        assert account.calls == []

    def test_a_busy_row_is_skipped(self, account):
        t = _txn()
        with _locks.transaction_write_lock(t.id):
            assert asyncio.run(svc.batch_close(t.id))[0] is False
            assert svc.batch_adjust_tp(t.id, 5.0)[0] is False
        assert account.calls == []

    def test_a_failing_row_reports_and_releases_its_lock(self, account):
        t = _txn()
        account.raises["close_transaction_async"] = RuntimeError("broker down")
        ok, reason = asyncio.run(svc.batch_close(t.id))
        assert ok is False and "broker down" in reason
        assert not _locks.transaction_lock(t.id).locked()

    def test_tp_is_applied_like_the_dialog(self, account):
        t = _txn()
        ok, text = svc.batch_adjust_tp(t.id, 5.0)
        assert ok is True, text
        assert account.calls == [("adjust_tp", t.id, 105.0, "manual")]
        assert get_instance(Transaction, t.id).take_profit == 105.0

    def test_tp_skips_a_waiting_row(self, account):
        t = _txn(status=TransactionStatus.WAITING)
        assert svc.batch_adjust_tp(t.id, 5.0)[0] is False and account.calls == []

    def test_the_page_goes_through_the_service(self):
        close = inspect.getsource(live_trades.LiveTradesTab._execute_batch_close)
        tp = inspect.getsource(live_trades.LiveTradesTab._execute_batch_adjust_tp)
        assert "await batch_close(" in close and "batch_adjust_tp" in tp
        assert "ExpertInstance" not in close + tp           # the account is the ORDERS' account


def test_closing_the_page_during_a_batch_close_gives_the_lock_back(monkeypatch):
    """The guards run in a thread that takes the row's lock; a cancelled page used to leave it held until a restart."""
    import asyncio
    import threading
    from ba2_trade_platform.services import trades as svc
    entered, go, released = threading.Event(), threading.Event(), threading.Event()

    class Lock:
        def release(self):
            released.set()

    def slow_prepare(transaction_id, **kw):
        entered.set()
        go.wait(5)
        return svc.PreparedClose(transaction_id, None, None, Lock())
    monkeypatch.setattr(svc, "prepare_close", slow_prepare)

    async def scenario():
        task = asyncio.ensure_future(svc.batch_close(1))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        go.set()
        await asyncio.to_thread(released.wait, 5)
    asyncio.run(scenario())
    assert released.is_set()

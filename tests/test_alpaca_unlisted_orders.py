"""An order Alpaca's listing no longer returns is still followed.

``refresh_orders`` lists the newest ~500 rows (orders + nested legs); everything older is outside. Dev 8080, 2026-12-22: the
stop leg of SYRE (order 814, transaction 253) was CANCELED at the broker on 2026-11-09 and HELD here for six weeks, so the
market close staged behind it was never sent; BAC's stop leg (order 255) was cancelled by the broker on 2026-12-18 and NEW here.
Both rows are LEGS (``parent_order_id``): the old "missing from the listing" step exempted every leg.

No live call: ``FakeAlpaca`` answers ``get_orders`` / ``get_order_by_id`` from a dict and counts the requests.
"""
import importlib
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from tests.factories import create_account_definition, create_trading_order, create_transaction
from tests.test_alpaca_refresh_orders_step4 import _RecordingLogger, _api_error

alpaca_mod = importlib.import_module("ba2_trade_platform.modules.accounts.AlpacaAccount")
AlpacaAccount = alpaca_mod.AlpacaAccount

_OPEN = {"new", "held", "accepted", "partially_filled", "pending_new"}


def raw(broker_id, status, *, client_order_id=None, legs=None, order_class=None, filled_qty="0", price=None, qty="10",
        type_="stop"):
    return SimpleNamespace(
        id=broker_id, client_order_id=client_order_id, symbol="AAPL", qty=qty, side="sell", type=type_, order_class=order_class,
        status=status, filled_qty=filled_qty, filled_avg_price=price, limit_price=None, stop_price=70.0,
        time_in_force="gtc", created_at=datetime(2026, 9, 21, 13, 39, tzinfo=timezone.utc), legs=legs)


class FakeAlpaca:
    """``window``: the top-level orders the ALL listing returns. ``orders``: every order the broker knows, by id."""

    def __init__(self, window, orders=()):
        self.window = list(window)
        self.orders = {o.id: o for o in [*orders, *window]}
        for o in list(self.orders.values()):
            for leg in o.legs or []:
                self.orders[leg.id] = leg
        self.listings, self.asked = [], []
        self.open_listing_error = None
        self.errors = {}

    def get_orders(self, request):
        status = getattr(request.status, "value", request.status)
        self.listings.append(status)
        if status == "all":
            return list(self.window)
        assert status == "open" and request.nested is True
        if self.open_listing_error:
            raise self.open_listing_error
        legs = {leg.id for o in self.orders.values() for leg in o.legs or []}
        return [o for o in self.orders.values() if o.id not in legs and o.status in _OPEN]

    def get_order_by_id(self, broker_id):
        self.asked.append(broker_id)
        if broker_id in self.errors:
            raise self.errors[broker_id]
        if broker_id not in self.orders:
            raise _api_error(404, '{"code":40410000,"message":"order not found"}')
        return self.orders[broker_id]


@pytest.fixture
def log(monkeypatch):
    rec = _RecordingLogger()
    monkeypatch.setattr(alpaca_mod, "logger", rec)
    monkeypatch.setattr(alpaca_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(alpaca_mod, "_UNLISTED_LAST_CHECK", {}, raising=False)     # row ids start again in every test
    return rec


@pytest.fixture
def account_def():
    return create_account_definition(provider="AlpacaAccount")


def make_account(definition, client):
    acct = object.__new__(AlpacaAccount)
    acct.id = definition.id
    acct.client = client
    acct._check_authentication = lambda: True
    return acct


def row(definition, broker_id, *, days_old=80.0, status=OrderStatus.NEW, **kw):
    kw.setdefault("order_type", OrderType.SELL_STOP)
    kw.setdefault("side", OrderDirection.SELL)
    return create_trading_order(account_id=definition.id, symbol="AAPL", status=status, broker_order_id=broker_id,
                                created_at=datetime.now(timezone.utc) - timedelta(days=days_old), **kw)


def status_of(order):
    return get_instance(TradingOrder, order.id).status


LISTED = raw("b-listed", "filled", filled_qty="10", price="50")


def test_a_leg_outside_the_listing_that_ended_at_the_broker_is_updated(account_def, log):
    """SYRE order 814: HELD here, CANCELED at Alpaca, its OCO parent long gone from the listing."""
    parent = row(account_def, "b-oco", status=OrderStatus.CANCELED, order_type=OrderType.OCO)
    leg = row(account_def, "b-leg", status=OrderStatus.HELD, parent_order_id=parent.id)
    client = FakeAlpaca([LISTED], [raw("b-leg", "canceled")])

    assert make_account(account_def, client).refresh_orders() is True

    assert status_of(leg) == OrderStatus.CANCELED
    assert client.asked == ["b-leg"]
    assert any(f"Order {leg.id} " in m and "canceled" in m.lower() for m in log.at(logging.WARNING))


def test_a_fill_outside_the_listing_is_recorded_whole(account_def, log):
    parent = row(account_def, "b-buy", status=OrderStatus.FILLED, side=OrderDirection.BUY, order_type=OrderType.MARKET)
    leg = row(account_def, "b-leg", parent_order_id=parent.id)
    client = FakeAlpaca([LISTED], [raw("b-leg", "filled", filled_qty="10", price="69.5")])

    make_account(account_def, client).refresh_orders()

    got = get_instance(TradingOrder, leg.id)
    assert (got.status, float(got.filled_qty), float(got.open_price)) == (OrderStatus.FILLED, 10.0, 69.5)


def test_a_cancel_after_a_partial_fill_reduces_the_transaction_like_a_listed_order(account_def, log):
    txn = create_transaction(symbol="AAPL", side=OrderDirection.BUY, quantity=10.0, status=TransactionStatus.OPENED)
    leg = row(account_def, "b-leg", transaction_id=txn.id, quantity=10.0)
    client = FakeAlpaca([LISTED], [raw("b-leg", "canceled", filled_qty="4", price="69.5")])

    make_account(account_def, client).refresh_orders()

    from ba2_trade_platform.core.models import Transaction
    assert get_instance(Transaction, txn.id).quantity == 6.0


def test_a_healthy_account_costs_one_request(account_def, log):
    order = row(account_def, "b-1", days_old=1)
    client = FakeAlpaca([LISTED, raw("b-1", "new")])

    make_account(account_def, client).refresh_orders()

    assert (client.listings, client.asked) == (["all"], [])
    assert status_of(order) == OrderStatus.NEW


def test_old_orders_still_working_are_answered_by_one_open_listing(account_def, log):
    """Thirty long-held stops: one more request, not thirty. Their legs come nested in it."""
    orders = [row(account_def, f"b-{i}", status=OrderStatus.ACCEPTED) for i in range(30)]
    oco = row(account_def, "b-oco", order_type=OrderType.OCO)
    leg = row(account_def, "b-oco-leg", parent_order_id=oco.id, status=OrderStatus.NEW)
    client = FakeAlpaca([LISTED], [raw(f"b-{i}", "new") for i in range(30)]
                        + [raw("b-oco", "partially_filled", order_class="oco", filled_qty="3", price="90",
                               legs=[raw("b-oco-leg", "held")])])

    make_account(account_def, client).refresh_orders()

    assert (client.listings, client.asked) == (["all", "open"], [])
    assert {status_of(o) for o in orders} == {OrderStatus.NEW}
    assert (status_of(oco), status_of(leg)) == (OrderStatus.PARTIALLY_FILLED, OrderStatus.HELD)
    assert float(get_instance(TradingOrder, oco.id).filled_qty) == 3.0


def test_the_leg_of_a_listed_entry_is_updated_from_the_listing_itself(account_def, log):
    """An OTO entry's stop leg is nested under a parent that is not an OCO: nothing used to read it."""
    entry = row(account_def, "b-buy", days_old=1, status=OrderStatus.FILLED, side=OrderDirection.BUY,
                order_type=OrderType.MARKET)
    leg = row(account_def, "b-leg", days_old=1, status=OrderStatus.HELD, parent_order_id=entry.id)
    client = FakeAlpaca([raw("b-buy", "filled", order_class="oto", type_="market", filled_qty="10", price="80",
                             legs=[raw("b-leg", "new")])])

    make_account(account_def, client).refresh_orders()

    assert status_of(leg) == OrderStatus.NEW
    assert (client.listings, client.asked) == (["all"], [])


def test_an_old_open_order_is_matched_by_its_broker_id_only(account_def, log):
    """SQLite reuses row ids after a wipe: an old broker order may carry the id of another order as client_order_id."""
    other = row(account_def, "b-other", status=OrderStatus.CANCELED)
    mine = row(account_def, "b-mine")
    client = FakeAlpaca([LISTED], [raw("b-mine", "new", client_order_id=str(mine.id)),
                                   raw("b-ghost", "new", client_order_id=str(other.id))])

    make_account(account_def, client).refresh_orders()

    assert (status_of(other), status_of(mine)) == (OrderStatus.CANCELED, OrderStatus.NEW)


def test_without_the_open_listing_the_reads_are_capped_and_every_order_gets_its_turn(account_def, log, monkeypatch):
    monkeypatch.setattr(alpaca_mod, "_UNLISTED_LOOKUP_BUDGET", 4)
    orders = [row(account_def, f"b-{i}") for i in range(10)]
    client = FakeAlpaca([LISTED], [raw(f"b-{i}", "new") for i in range(10)])
    client.open_listing_error = requests.exceptions.ConnectionError("reset")

    for n in range(3):
        make_account(account_def, client).refresh_orders()      # a new account object each time, as TradeManager builds
        assert len(client.asked) == 4 * (n + 1)

    assert client.asked[:10] == [f"b-{i}" for i in range(10)]   # never asked first, oldest first
    assert client.asked[10:] == ["b-0", "b-1"]                  # then the oldest check
    assert {status_of(o) for o in orders} == {OrderStatus.NEW}
    assert any("6" in m and "next refresh" in m for m in log.at(logging.WARNING))


@pytest.mark.parametrize("failure", [_api_error(429, '{"code":42910000,"message":"too many requests"}'),
                                     requests.exceptions.Timeout("timed out")], ids=["http429", "timeout"])
def test_a_failed_read_changes_no_row_and_ends_the_pass(account_def, log, failure):
    orders = [row(account_def, f"b-{i}", status=OrderStatus.HELD) for i in range(3)]
    client = FakeAlpaca([LISTED], [raw(f"b-{i}", "canceled") for i in range(3)])
    client.errors["b-0"] = failure

    assert make_account(account_def, client).refresh_orders() is True
    assert {status_of(o) for o in orders} == {OrderStatus.HELD}
    assert set(client.asked) == {"b-0"}, "a broker that does not answer is not asked again in the same pass"

    make_account(account_def, client).refresh_orders()          # the others go first, whatever b-0 does
    assert [status_of(o) for o in orders] == [OrderStatus.HELD, OrderStatus.CANCELED, OrderStatus.CANCELED]


def test_an_old_order_the_broker_does_not_know_is_loud_and_ends_after_a_day(account_def, log):
    order = row(account_def, "b-gone", status=OrderStatus.HELD)
    client = FakeAlpaca([LISTED])

    make_account(account_def, client).refresh_orders()
    assert status_of(order) == OrderStatus.HELD
    assert any("b-gone" in m and "does NOT KNOW" in m for m in log.at(logging.ERROR))

    fresh = get_instance(TradingOrder, order.id)
    since = datetime.fromisoformat(fresh.data["broker_absent_since"])
    fresh.data = {**fresh.data, "broker_absent_since": (since - timedelta(hours=25)).isoformat()}
    update_instance(fresh)
    make_account(account_def, client).refresh_orders()
    assert status_of(order) == OrderStatus.CANCELED


def test_an_order_the_broker_knows_again_forgets_the_absence(account_def, log):
    order = row(account_def, "b-1", data={"broker_absent_since": "2026-01-01T00:00:00+00:00", "keep": 1})
    client = FakeAlpaca([LISTED], [raw("b-1", "new")])

    make_account(account_def, client).refresh_orders()

    assert get_instance(TradingOrder, order.id).data == {"keep": 1}


def test_a_leg_already_final_here_and_in_the_listing_is_not_read_by_id(account_def, log):
    """Prod: 132 of the 135 requests of one refresh re-read legs of OCOs that ended weeks ago."""
    dead = row(account_def, "b-dead", days_old=9, status=OrderStatus.CANCELED, order_type=OrderType.OCO)
    dead_leg = row(account_def, "b-dead-leg", days_old=9, status=OrderStatus.CANCELED, parent_order_id=dead.id)
    live = row(account_def, "b-live", days_old=1, order_type=OrderType.OCO)
    live_leg = row(account_def, "b-live-leg", days_old=1, status=OrderStatus.HELD, parent_order_id=live.id)
    wrong = row(account_def, "b-wrong", days_old=9, status=OrderStatus.CANCELED, order_type=OrderType.OCO)
    wrong_leg = row(account_def, "b-wrong-leg", days_old=9, status=OrderStatus.CANCELED, parent_order_id=wrong.id)
    client = FakeAlpaca([
        raw("b-dead", "canceled", order_class="oco", legs=[raw("b-dead-leg", "canceled")]),
        raw("b-live", "new", order_class="oco", legs=[raw("b-live-leg", "held")]),
        raw("b-wrong", "canceled", order_class="oco", legs=[raw("b-wrong-leg", "filled", filled_qty="10", price="70")])])

    make_account(account_def, client).refresh_orders()

    assert client.asked == ["b-live-leg", "b-wrong-leg"]
    assert (status_of(dead_leg), status_of(live_leg), status_of(wrong_leg)) == (
        OrderStatus.CANCELED, OrderStatus.HELD, OrderStatus.FILLED)


def test_the_leg_of_a_listed_oco_we_have_no_row_for_is_still_followed(account_def, log):
    leg = row(account_def, "b-leg", status=OrderStatus.HELD, parent_order_id=99999)
    client = FakeAlpaca([raw("b-oco", "canceled", order_class="oco", legs=[raw("b-leg", "canceled")])])

    make_account(account_def, client).refresh_orders()

    assert (status_of(leg), client.asked) == (OrderStatus.CANCELED, [])


def test_one_unreadable_order_costs_neither_the_others_nor_the_rest_of_the_refresh(account_def, log):
    """The SDK raises whatever pydantic raises on an answer it cannot parse; that order is there again every refresh."""
    orders = [row(account_def, f"b-{i}", status=OrderStatus.HELD) for i in range(3)]
    client = FakeAlpaca([LISTED], [raw(f"b-{i}", "canceled") for i in range(3)])
    client.errors["b-0"] = ValueError("1 validation error for Order")
    client.errors["b-1"] = _api_error(422, '{"code":42210000,"message":"invalid order id"}')
    acct = make_account(account_def, client)
    ran = []
    acct._reconcile_pending_cancel_orders = lambda **k: ran.append("pending cancels")
    acct._check_and_submit_dependent_orders = lambda: ran.append("dependents") or 0

    assert acct.refresh_orders() is True

    assert [status_of(o) for o in orders] == [OrderStatus.HELD, OrderStatus.HELD, OrderStatus.CANCELED]
    assert ran == ["pending cancels", "dependents"]
    assert {b for b in ("b-0", "b-1") if any(b in m for m in log.at(logging.ERROR))} == {"b-0", "b-1"}


def test_a_row_the_update_cannot_handle_is_skipped_wherever_its_answer_came_from(account_def, log, monkeypatch):
    listed = [row(account_def, f"b-l{i}", days_old=1) for i in range(2)]
    nested = row(account_def, "b-n", days_old=1, status=OrderStatus.HELD)
    old = [row(account_def, f"b-o{i}") for i in range(2)]
    client = FakeAlpaca([raw("b-l0", "canceled"), raw("b-l1", "canceled"),
                         raw("b-buy", "filled", legs=[raw("b-n", "new")])],
                        [raw("b-o0", "accepted"), raw("b-o1", "accepted")])
    acct = make_account(account_def, client)
    good = acct._apply_broker_order

    def fragile(db_order, raw_order):
        if raw_order.id in ("b-l0", "b-n", "b-o0"):
            raise KeyError("boom")
        return good(db_order, raw_order)
    monkeypatch.setattr(acct, "_apply_broker_order", fragile)
    acct._check_and_submit_dependent_orders = lambda: ran.append(1) or 0
    ran = []

    assert acct.refresh_orders() is True

    assert ran == [1]
    assert [status_of(o) for o in listed + [nested] + old] == [
        OrderStatus.NEW, OrderStatus.CANCELED, OrderStatus.HELD, OrderStatus.NEW, OrderStatus.ACCEPTED]


def test_a_listing_that_cannot_be_read_leaves_the_old_orders_followed(account_def, log):
    """One order the SDK cannot parse empties the whole history page, every time."""
    gone, works = row(account_def, "b-gone"), row(account_def, "b-works")
    client = FakeAlpaca([], [raw("b-gone", "canceled"), raw("b-works", "held")])

    assert make_account(account_def, client).refresh_orders() is True

    assert (status_of(gone), status_of(works)) == (OrderStatus.CANCELED, OrderStatus.HELD)


def test_a_filled_leg_without_its_price_is_read_again(account_def, log):
    oco = row(account_def, "b-oco", days_old=9, status=OrderStatus.CANCELED, order_type=OrderType.OCO)
    leg = row(account_def, "b-leg", days_old=9, status=OrderStatus.FILLED, filled_qty=10.0, parent_order_id=oco.id)
    client = FakeAlpaca([raw("b-oco", "canceled", order_class="oco",
                             legs=[raw("b-leg", "filled", filled_qty="10", price="70.5")])])
    acct = make_account(account_def, client)

    acct.refresh_orders()
    acct.refresh_orders()

    assert get_instance(TradingOrder, leg.id).open_price == 70.5
    assert client.asked == ["b-leg"]


@pytest.mark.parametrize("status", [OrderStatus.STOPPED, OrderStatus.CLOSED, OrderStatus.ERROR])
def test_a_row_that_ended_here_is_asked_about_once_a_day_not_every_refresh(account_def, log, monkeypatch, status):
    order = row(account_def, "b-1", status=status)
    client = FakeAlpaca([LISTED], [raw("b-1", "stopped")])
    client.orders["b-1"].status = "done_for_day" if status != OrderStatus.STOPPED else "stopped"
    monkeypatch.setattr(AlpacaAccount, "_apply_broker_order", lambda self, o, r: False)    # the answer settles nothing

    for _ in range(3):
        make_account(account_def, client).refresh_orders()

    assert (client.asked, client.listings) == (["b-1"], ["all", "open", "all", "all"])
    assert status_of(order) == status

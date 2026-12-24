"""Share classes on an Alpaca account: the app says ``BRK-B``, Alpaca ``BRK.B``.

Dev orders 3453 and 3461 (2026-12-14/15) were refused: ``asset "BRK-B" not found``. The broker double below knows Alpaca's
spelling only, so a symbol that crosses the adapter untranslated fails the way it does live.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ba2_trade_platform.core.alpaca_symbols import WrongShareClassSpelling, from_alpaca_symbol, to_alpaca_symbol
from ba2_trade_platform.core.db import get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount
from tests.factories import create_account_definition, create_trading_order, create_transaction


@pytest.mark.parametrize("app, alpaca", [("BRK-B", "BRK.B"), ("BF-B", "BF.B"), ("AAPL", "AAPL")])
def test_the_two_spellings(app, alpaca):
    assert to_alpaca_symbol(app) == alpaca and from_alpaca_symbol(alpaca) == app


@pytest.mark.parametrize("symbol", ["AAPL270115C00380000", "BTC/USD", "BAC.PRL", "BAC-PL", "ACHR.WS", "SPY"])
def test_everything_that_is_not_a_share_class_is_left_alone(symbol):
    assert to_alpaca_symbol(symbol) == symbol and from_alpaca_symbol(symbol) == symbol


def test_alpacas_own_spelling_is_refused_from_the_app_and_none_survives_the_way_back():
    with pytest.raises(WrongShareClassSpelling, match="BRK-B"):
        to_alpaca_symbol("BRK.B")
    assert from_alpaca_symbol(None) is None


def _raw_position(symbol="BRK.B", qty="3"):
    fields = dict.fromkeys(("avg_entry_price", "avg_entry_swap_rate", "current_price", "lastday_price", "change_today",
                            "unrealized_pl", "unrealized_plpc", "unrealized_intraday_pl", "unrealized_intraday_plpc",
                            "market_value", "cost_basis"))
    return SimpleNamespace(symbol=symbol, qty=qty, qty_available=qty, side="long", exchange=None, asset_class=None,
                           swap_rate=None, **fields)


def _raw_order(**kw):
    base = dict(id="0b1c-uuid", symbol="BRK.B", qty="1", side="buy", type="market", order_class="", time_in_force="gtc",
                limit_price=None, stop_price=None, status="accepted", filled_qty="0", filled_avg_price=None, created_at=None,
                filled_at=None, legs=None)
    return SimpleNamespace(**{**base, **kw})


class _Alpaca(MagicMock):
    """Knows ``BRK.B`` and nothing else."""

    @staticmethod
    def _known(symbol):
        if symbol != "BRK.B":
            raise Exception(f'asset "{symbol}" not found')

    def submit_order(self, request):
        self._known(request.symbol)
        self.requests.append(request)
        return _raw_order(side=request.side.value, client_order_id=request.client_order_id)

    def get_all_positions(self):
        return [_raw_position()]

    def get_open_position(self, symbol):
        self._known(symbol)
        return _raw_position()

    def get_asset(self, symbol):
        self._known(symbol)
        return SimpleNamespace(symbol="BRK.B", tradable=True, fractionable=True, shortable=True, easy_to_borrow=True,
                               status="active")


@pytest.fixture
def account(reset_test_db):
    acct = object.__new__(AlpacaAccount)
    acct.id = create_account_definition().id
    acct.client = _Alpaca()
    acct.client.requests = []
    acct._asset_cache, acct._margin_info_cache = {}, {}
    acct._check_authentication = lambda: True
    acct.invalidate_balance_cache = lambda: None
    return acct


@pytest.mark.parametrize("order_type, prices", [
    (OrderType.MARKET, {}), (OrderType.SELL_LIMIT, {"limit_price": 600.0}), (OrderType.SELL_STOP, {"stop_price": 450.0}),
    (OrderType.SELL_STOP_LIMIT, {"stop_price": 450.0, "limit_price": 448.0}),
    (OrderType.OCO, {"stop_price": 450.0, "limit_price": 600.0})])
def test_every_order_type_is_sent_in_alpacas_spelling_and_stored_in_ours(account, order_type, prices):
    txn = create_transaction(symbol="BRK-B", quantity=1.0, status=TransactionStatus.OPENED)
    side = OrderDirection.BUY if order_type == OrderType.MARKET else OrderDirection.SELL
    order = create_trading_order(account_id=account.id, symbol="BRK-B", quantity=1.0, side=side, order_type=order_type,
                                 status=OrderStatus.PENDING, transaction_id=txn.id, **prices)
    account._submit_order_impl(order)
    assert [r.symbol for r in account.client.requests] == ["BRK.B"]
    row = get_instance(TradingOrder, order.id)
    assert (row.symbol, row.status) == ("BRK-B", OrderStatus.ACCEPTED)


def test_a_dotted_order_is_refused_before_the_broker_and_says_how_to_write_it(account):
    txn = create_transaction(symbol="BRK.B", quantity=1.0, status=TransactionStatus.OPENED)
    order = create_trading_order(account_id=account.id, symbol="BRK.B", quantity=1.0, status=OrderStatus.PENDING,
                                 transaction_id=txn.id)
    assert account._submit_order_impl(order) is None
    row = get_instance(TradingOrder, order.id)
    assert account.client.requests == [] and row.status == OrderStatus.ERROR and "BRK-B" in row.comment


def test_a_short_entry_against_a_held_long_is_still_seen(account):
    """The position conflict check compares the broker's symbol with the order's."""
    txn = create_transaction(symbol="BRK-B", side=OrderDirection.SELL, quantity=1.0, status=TransactionStatus.WAITING)
    order = create_trading_order(account_id=account.id, symbol="BRK-B", quantity=1.0, side=OrderDirection.SELL,
                                 status=OrderStatus.PENDING, transaction_id=txn.id)
    account._submit_order_impl(order)
    assert account.client.requests == []
    assert "Existing LONG position" in get_instance(TradingOrder, order.id).comment


def test_positions_and_orders_come_back_in_the_apps_spelling(account):
    assert [p.symbol for p in account.get_positions()] == ["BRK-B"]
    assert account.get_signed_position_quantity("BRK-B") == 3.0
    assert account.alpaca_order_to_tradingorder(_raw_order()).symbol == "BRK-B"


def test_a_stranger_order_is_found_under_the_transactions_symbol(account):
    """The re-protect sweep looks it up by ``txn.symbol``: missed, a second stop is sent beside it."""
    leg = _raw_order(id="leg", side="sell", type="stop", stop_price="450", status="held")
    account._fetch_raw_alpaca_orders = lambda *a, **k: [_raw_order(id="oco", side="sell", legs=[leg])]
    assert {s: [o.id for o in orders] for s, orders in account.open_orders_by_symbol().items()} == {"BRK-B": ["oco", "leg"]}


def test_a_held_share_class_is_not_read_as_closed_at_the_broker(account):
    """The one that would cost most: BRK-B in the books, BRK.B at the broker."""
    txn = create_transaction(symbol="BRK-B", quantity=3.0, status=TransactionStatus.OPENED, open_price=560.0)
    txn.open_date = datetime.now(timezone.utc) - timedelta(hours=2)
    update_instance(txn)
    create_trading_order(account_id=account.id, symbol="BRK-B", quantity=3.0, status=OrderStatus.FILLED, filled_qty=3.0,
                         transaction_id=txn.id)
    assert account.reconcile_externally_closed_transactions() == 0
    assert get_instance(Transaction, txn.id).status == TransactionStatus.OPENED
    account.client.get_all_positions = lambda: []         # and the check does run
    assert account.reconcile_externally_closed_transactions() == 1


def test_the_targeted_position_reads(account):
    assert account.get_available_position_quantity("BRK-B") == 3.0
    assert account._broker_available_shares("BRK-B") == 3.0


@pytest.mark.parametrize("asked", ["BRK-B", "BRK.B"])
@pytest.mark.parametrize("bulk", [False, True])
def test_asset_facts_are_keyed_by_the_symbol_asked(account, bulk, asked):
    if bulk:
        account._BULK_ASSET_FETCH_THRESHOLD = 1
        asset = account.client.get_asset("BRK.B")
        account._fetch_all_assets = lambda: [asset]
        account.client.get_asset = None                   # the bulk answer is enough
    assert account.get_fractionability([asked]) == {asked: True}
    account._require_shortable(asked)


def test_the_tradeable_check_takes_the_apps_spelling_only(account):
    assert account.symbols_exist(["BRK-B", "BRK.B"]) == {"BRK-B": True, "BRK.B": False}


def test_the_closing_fill_and_the_dividends_are_found(account):
    fill = {"id": "1", "symbol": "BRK.B", "side": "sell", "qty": "1", "price": "560", "transaction_time": "2026-12-15T15:00:00Z"}
    dividend = {"id": "2", "symbol": "BRK.B", "date": "2026-12-15", "net_amount": "10"}
    account.client.get = lambda path, params=None: [fill] if path.endswith("FILL") else [dividend]
    price, _when = account.get_closing_fill("BRK-B", OrderDirection.SELL, 1.0, None)
    assert price == 560.0
    assert [d["symbol"] for d in account.get_dividends(symbol="BRK-B")] == ["BRK-B"]
    assert [d["symbol"] for d in account.get_dividends_strict(symbol="BRK-B")] == ["BRK-B"]


def test_a_cash_merger_of_a_share_class_is_found(account):
    account.client.get = lambda path, params=None: [] if path.endswith("FILL") else [
        {"id": "1", "symbol": "BRK.B", "qty": "-4", "date": "2026-12-02", "description": "Cash Merger"},
        {"id": "2", "symbol": "BRK.B", "net_amount": "140", "date": "2026-12-02", "description": "Cash Merger"}]
    price, _when = account.get_closing_fill("BRK-B", OrderDirection.SELL, 4.0, None)
    assert price == 35.0


def test_filled_trades_use_the_apps_spelling(account):
    account._fetch_raw_alpaca_orders = lambda *a, **k: [_raw_order(status="filled", filled_qty="1", filled_avg_price="560")]
    assert [t["symbol"] for t in account.get_filled_trades(symbol="BRK-B")] == ["BRK-B"]


@pytest.mark.parametrize("asked", ["BRK-B", "BRK.B", ["BRK-B", "AAPL"], ["BRK.B", "AAPL"]])
def test_an_alpaca_price_feed_prices_either_spelling(account, monkeypatch, asked):
    import alpaca.data.historical as historical
    seen = []

    class _Data:
        def __init__(self, **_kw):
            pass

        def get_stock_latest_trade(self, request):
            seen.append(request.symbol_or_symbols)
            return {"BRK.B": SimpleNamespace(price=561.0), "AAPL": SimpleNamespace(price=200.0)}

        def get_stock_latest_quote(self, _request):
            return {}
    monkeypatch.setattr(historical, "StockHistoricalDataClient", _Data)
    monkeypatch.setattr(AlpacaAccount, "settings", {"data_feed": "iex", "api_key": "k", "api_secret": "s"})
    price = account._get_instrument_current_price_impl(asked)
    assert price == (561.0 if isinstance(asked, str) else {asked[0]: 561.0, "AAPL": 200.0})
    assert "BRK.B" in seen[0] and "BRK-B" not in seen[0]

"""AlpacaAccount.get_closing_fill: the broker FILL activities that closed a position."""
from datetime import datetime, timezone

import pytest

from ba2_trade_platform.core.types import OrderDirection
from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount

SINCE = datetime(2026, 6, 26, 13, 30, tzinfo=timezone.utc)


def _fill(i, symbol, side, qty, price, t):
    return {"id": f"a{i}", "activity_type": "FILL", "symbol": symbol, "side": side,
            "qty": str(qty), "price": str(price), "transaction_time": t}


class _Client:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.pages.pop(0) if self.pages else []


def _account(pages, page_size=100):
    acct = object.__new__(AlpacaAccount)
    acct.id = 1
    acct.client = _Client(pages)
    return acct


def test_partial_fills_are_averaged_and_the_last_fill_time_kept():
    acct = _account([[
        _fill(1, "AMPX", "buy", 2, 12.11, "2026-06-26T13:30:00Z"),
        _fill(2, "OTHER", "sell", 5, 1.0, "2026-06-29T18:15:00Z"),
        _fill(3, "AMPX", "sell", 1, 13.60, "2026-06-29T18:16:01Z"),
        _fill(4, "AMPX", "sell", 1, 13.70, "2026-06-29T18:16:02Z"),
    ]])
    price, when = acct.get_closing_fill("AMPX", OrderDirection.SELL, 2.0, SINCE)
    assert price == pytest.approx(13.65)
    assert when == datetime(2026, 6, 29, 18, 16, 2, tzinfo=timezone.utc)
    path, params = acct.client.calls[0]
    assert path == "/account/activities/FILL"
    assert params["after"] == SINCE.isoformat() and params["direction"] == "asc"


def test_a_short_is_closed_by_buys():
    acct = _account([[_fill(1, "XYZ", "sell_short", 3, 10.0, "2026-06-26T14:00:00Z"),
                      _fill(2, "XYZ", "buy", 3, 9.0, "2026-06-27T14:00:00Z")]])
    assert acct.get_closing_fill("XYZ", OrderDirection.BUY, 3.0, SINCE)[0] == pytest.approx(9.0)


def test_fills_that_never_cover_the_quantity_are_not_a_price():
    acct = _account([[_fill(1, "AMPX", "sell", 1, 13.6, "2026-06-29T18:16:01Z")]])
    assert acct.get_closing_fill("AMPX", OrderDirection.SELL, 2.0, SINCE) is None


def test_the_search_follows_page_tokens():
    first = [_fill(i, "OTHER", "buy", 1, 1.0, "2026-06-27T14:00:00Z") for i in range(100)]
    acct = _account([first, [_fill(200, "AMPX", "sell", 2, 13.0, "2026-06-29T18:16:01Z")]])
    assert acct.get_closing_fill("AMPX", OrderDirection.SELL, 2.0, SINCE)[0] == pytest.approx(13.0)
    assert acct.client.calls[1][1]["page_token"] == "a99"


class _PathClient:
    """Answers per endpoint: FILL pages and MA (merger/acquisition) pages apart."""
    def __init__(self, by_path):
        self.by_path = {k: list(v) for k, v in by_path.items()}
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        pages = self.by_path.get(path, [])
        return pages.pop(0) if pages else []


def _ma(i, symbol, date, *, qty=None, price=None, net="0", desc="Cash Merger $35 per share"):
    a = {"id": f"m{i}", "activity_type": "MA", "date": date, "symbol": symbol,
         "net_amount": str(net), "description": desc, "status": "executed"}
    if qty is not None:
        a["qty"] = str(qty)
    if price is not None:
        a["price"] = str(price)
    return a


def _merger_account(ma_rows, fills=()):
    acct = object.__new__(AlpacaAccount)
    acct.id = 1
    acct.client = _PathClient({"/account/activities/FILL": [list(fills)],
                               "/account/activities/MA": [list(ma_rows)]})
    return acct


DSGR_SINCE = datetime(2026, 11, 6, 14, 52, tzinfo=timezone.utc)


def test_a_cash_buyout_is_priced_from_the_cash_paid_not_the_cost_basis():
    """Prod transaction 312 (DSGR, taken private for $35 cash, 2026-12-02). Alpaca books it as
    two MA activities: the shares leaving (its "price" 34.96 is the COST BASIS) and the cash."""
    acct = _merger_account([
        _ma(1, "DSGR", "2026-12-02", qty=-4, price=34.96, net="0"),
        _ma(2, "DSGR", "2026-12-02", net="140"),
    ], fills=[_fill(1, "DSGR", "buy", 4, 34.955, "2026-11-06T14:52:28Z")])

    price, when = acct.get_closing_fill("DSGR", OrderDirection.SELL, 4.0, DSGR_SINCE)

    assert price == pytest.approx(35.0)
    assert when == datetime(2026, 12, 2, tzinfo=timezone.utc)
    ma_call = [p for path, p in acct.client.calls if path == "/account/activities/MA"][0]
    assert ma_call["after"] == DSGR_SINCE.isoformat()


def test_a_stock_for_stock_merger_is_not_a_price():
    """New shares instead of cash: what the position was worth is not in the activity."""
    acct = _merger_account([
        _ma(1, "OLD", "2026-12-02", qty=-4, price=10.0, desc="Stock Merger 0.5 NEW per OLD"),
        _ma(2, "NEW", "2026-12-02", qty=2, desc="Stock Merger 0.5 NEW per OLD"),
    ])
    assert acct.get_closing_fill("OLD", OrderDirection.SELL, 4.0, SINCE) is None


def test_a_cash_and_stock_merger_is_not_priced_on_the_cash_alone():
    acct = _merger_account([
        _ma(1, "OLD", "2026-12-02", qty=-4, price=10.0, desc="Cash and Stock Merger"),
        _ma(2, "OLD", "2026-12-02", net="20", desc="Cash and Stock Merger"),
        _ma(3, "NEW", "2026-12-02", qty=1, desc="Cash and Stock Merger"),
    ])
    assert acct.get_closing_fill("OLD", OrderDirection.SELL, 4.0, SINCE) is None


def test_a_buyout_of_fewer_shares_than_the_position_is_not_a_price():
    acct = _merger_account([
        _ma(1, "DSGR", "2026-12-02", qty=-2, price=34.96),
        _ma(2, "DSGR", "2026-12-02", net="70"),
    ])
    assert acct.get_closing_fill("DSGR", OrderDirection.SELL, 4.0, DSGR_SINCE) is None


def test_a_real_sale_still_wins_over_the_merger_lookup():
    acct = _merger_account([], fills=[_fill(1, "AMPX", "sell", 2, 13.0, "2026-06-29T18:16:01Z")])
    assert acct.get_closing_fill("AMPX", OrderDirection.SELL, 2.0, SINCE)[0] == pytest.approx(13.0)
    assert all(path != "/account/activities/MA" for path, _ in acct.client.calls)


def test_an_unreadable_history_is_none_not_a_guess():
    acct = _account([])

    def boom(*a, **k):
        raise RuntimeError("API down")
    acct.client.get = boom
    assert acct.get_closing_fill("AMPX", OrderDirection.SELL, 2.0, SINCE) is None

"""The live close books a transaction from ALL its fills (``ba2_common.core.closed_prices``); the
backtest must not, or the days_since_last_losing_close rules and every stored result would move."""
from types import SimpleNamespace

from ba2_common.core.interfaces.ReadOnlyAccountInterface import ReadOnlyAccountInterface

from app.services.backtest.backtest_account import BacktestAccount


def test_the_backtest_account_does_not_rebook_closed_rows():
    txn = SimpleNamespace(open_price=13.2, close_price=12.25, quantity=109.0)
    account = object.__new__(BacktestAccount)
    assert account._book_closed_fills(txn, orders=None) is False      # never even reads the orders
    assert (txn.open_price, txn.close_price, txn.quantity) == (13.2, 12.25, 109.0)
    assert ReadOnlyAccountInterface.BOOKS_CLOSED_FILLS is True

"""What the rest of the app computes from the orders of a position that went through a stock split (``ba2_common.core.stock_splits``).

SNDK, dev transaction 465: 1 share bought at 1,119.99, 8-for-1, 1 of the 8 shares sold at 89.67 by the old stop. The fills stay in
the orders table as they were; the split adds a factor to the older ones and one row for the 7 new shares."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ba2_common.core import stock_splits
from ba2_common.core.closed_prices import book_closed_fills, closed_fills
from ba2_common.core.TransactionHelper import TransactionHelper
from ba2_trade_platform.core.db import get_instance
from ba2_trade_platform.core.models import Transaction
from ba2_trade_platform.core.types import OrderDirection, OrderOpenType, OrderStatus, OrderType, TransactionStatus
from tests.factories import create_account_definition, create_trading_order, create_transaction

pytestmark = pytest.mark.usefixtures("reset_test_db")
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
BUY, SELL = OrderDirection.BUY, OrderDirection.SELL


def fill(account, txn, day, side, qty, price, factor=None, **kw):
    data = {"split_factor": factor} if factor else None
    return create_trading_order(account.id, "SNDK", qty, side, OrderType.MARKET, OrderStatus.FILLED, txn.id, filled_qty=qty,
                                open_price=price, broker_order_id=f"b{day}", created_at=T0 + timedelta(days=day), data=data, **kw)


def split_row(account, txn, day, side, qty, *, fraction=0.0, fraction_price=None, exit_side="SELL"):
    return create_trading_order(account.id, "SNDK", qty, side, OrderType.MARKET, OrderStatus.FILLED, txn.id, filled_qty=qty,
                                open_type=OrderOpenType.EXTERNAL, created_at=T0 + timedelta(days=day),
                                data={"stock_split": {"day": "2026-11-20", "ratio": 8.0, "exit_side": exit_side,
                                                      "fraction": fraction, "fraction_price": fraction_price}})


def orders(txn):
    from ba2_common.core.trade_store import orders_where
    return orders_where(transaction_id=txn.id)


@pytest.fixture
def sndk():
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=8.0, open_price=1119.99 / 8, stop_loss=79.1229)
    fill(account, txn, 0, BUY, 1.0, 1119.99, factor=8.0)
    split_row(account, txn, 18, BUY, 7.0)
    return account, txn


def test_the_orders_sum_to_the_new_share_count(sndk):
    _account, txn = sndk
    assert txn.get_current_open_qty() == 8.0
    assert TransactionHelper.post_fill_position_quantity(txn, BUY, orders(txn)) == 8.0


def test_the_result_is_measured_on_the_new_basis(sndk):
    account, txn = sndk
    fill(account, txn, 18, SELL, 8.0, 89.67)
    fills, why = closed_fills(txn, orders(txn))
    assert why is None and fills.quantity == 8.0 and fills.open_price == pytest.approx(139.99875)
    assert fills.pnl == pytest.approx(8 * 89.67 - 1119.99)            # -402.63, not the -1,030.32 the app booked


def test_the_share_the_old_stop_sold_and_the_seven_left(sndk):
    account, txn = sndk
    fill(account, txn, 18, SELL, 1.0, 89.67)
    assert txn.get_current_open_qty() == 7.0
    assert closed_fills(txn, orders(txn)) == (None, "the fills do not balance")
    fill(account, txn, 25, SELL, 7.0, 95.0)
    fills, _ = closed_fills(txn, orders(txn))
    assert fills.pnl == pytest.approx(89.67 + 7 * 95.0 - 1119.99)


def test_a_partial_sale_before_the_split_counts_on_the_new_basis():
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=4.0, open_price=500.0)
    fill(account, txn, 0, BUY, 3.0, 1000.0, factor=2.0)
    fill(account, txn, 1, SELL, 1.0, 1200.0, factor=2.0)
    split_row(account, txn, 5, BUY, 2.0)
    fill(account, txn, 9, SELL, 4.0, 650.0)
    fills, _ = closed_fills(txn, orders(txn))
    assert (fills.quantity, fills.open_price) == (6.0, 500.0)
    assert fills.pnl == pytest.approx(1200.0 + 4 * 650.0 - 3000.0)


def test_a_reverse_split_with_a_fraction_paid_in_cash():
    """15 shares at 1.00, 1-for-10: 1 share kept, half a share paid out at 11.00."""
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=1.0, open_price=10.0)
    fill(account, txn, 0, BUY, 15.0, 1.0, factor=0.1)
    split_row(account, txn, 5, SELL, 14.0, fraction=0.5, fraction_price=11.0)
    assert txn.get_current_open_qty() == 1.0
    fill(account, txn, 9, SELL, 1.0, 12.0)
    fills, _ = closed_fills(txn, orders(txn))
    assert fills.quantity == pytest.approx(1.5) and fills.pnl == pytest.approx(12.0 + 5.5 - 15.0)


def test_a_short_through_a_split():
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", side=SELL, quantity=20.0, open_price=50.0)
    fill(account, txn, 0, SELL, 10.0, 100.0, factor=2.0)
    split_row(account, txn, 5, SELL, 10.0, exit_side="BUY")
    assert txn.get_current_open_qty() == -20.0
    fill(account, txn, 9, BUY, 20.0, 40.0)
    fills, _ = closed_fills(txn, orders(txn))
    assert fills.pnl == pytest.approx(200.0)


def test_two_splits_multiply():
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=60.0, open_price=10.0)
    fill(account, txn, 0, BUY, 10.0, 60.0, factor=6.0)
    row = split_row(account, txn, 5, BUY, 10.0)
    row.data = {**row.data, "split_factor": 3.0}
    split_row(account, txn, 9, BUY, 40.0)
    assert txn.get_current_open_qty() == 60.0
    fill(account, txn, 12, SELL, 60.0, 11.0)
    assert closed_fills(txn, orders(txn))[0].pnl == pytest.approx(60.0)


def test_the_stored_prices_of_the_metadata():
    meta = {"tpsl_anchor": {"stop": 1119.99, "tp": 1100.0}, "max_loss_stop": 600.0, "strategy": "x",
            "TradeConditionsData": {"current_target_price": 1400.0}}
    out = stock_splits.rescale_meta(meta, 8.0)
    assert out == {"tpsl_anchor": {"stop": 1119.99 / 8, "tp": 137.5}, "max_loss_stop": 75.0, "strategy": "x",
                   "TradeConditionsData": {"current_target_price": 175.0}}
    assert meta["max_loss_stop"] == 600.0 and stock_splits.rescale_meta(None, 8.0) is None


@pytest.fixture
def refresher(sndk):
    """``refresh_transactions`` as every account runs it."""
    from ba2_trade_platform.core.interfaces.AccountInterface import AccountInterface
    account, txn = sndk

    def run():
        AccountInterface.refresh_transactions(SimpleNamespace(
            id=account.id, _book_closed_fills=lambda t, o, extra=None: book_closed_fills(t, o, extra)))
        return get_instance(Transaction, txn.id)
    return account, txn, run


def test_the_refresh_keeps_the_rescaled_entry_price(refresher):
    """It re-derives the entry price from the oldest fill: 1,119.99 came back at the next refresh."""
    _account, _txn, run = refresher
    got = run()
    assert (got.quantity, got.open_price, got.status) == (8.0, 1119.99 / 8, TransactionStatus.OPENED)


def test_the_refresh_closes_it_with_the_true_result(refresher):
    account, txn, run = refresher
    fill(account, txn, 30, SELL, 8.0, 150.0)
    got = run()
    assert got.status == TransactionStatus.CLOSED
    assert (got.close_price - got.open_price) * got.quantity == pytest.approx(8 * 150.0 - 1119.99)


def test_the_price_a_rule_measures_from_is_the_rescaled_one(sndk):
    """"Stop at -x % of the order open price" reads the ENTRY ORDER, not the transaction."""
    from ba2_common.core.TradeActions import AdjustStopLossAction
    _account, txn = sndk
    entry = next(o for o in orders(txn) if not stock_splits.is_split_row(o))
    action = AdjustStopLossAction("SNDK", SimpleNamespace(id=1, get_instrument_current_price=lambda *a, **k: 200.0), None,
                                  existing_order=entry, reference_value="order_open_price", percent=-10.0)
    assert action.compute_price(entry) == pytest.approx(1119.99 / 8 * 0.9)
    entry.limit_price = 1200.0                                         # a limit entry: the rules read the limit first
    assert action.compute_price(entry) == pytest.approx(150.0 * 0.9)


def test_the_floating_result_of_the_overview(sndk):
    from ba2_trade_platform.core.db import get_db
    from ba2_trade_platform.services.floating_pl import FloatingPLCalculator
    _account, txn = sndk
    with get_db() as session:
        got = FloatingPLCalculator._transaction_pl(None, session.get(Transaction, txn.id), {"SNDK": 150.0}, session)
    assert got == pytest.approx(8 * 150.0 - 1119.99)

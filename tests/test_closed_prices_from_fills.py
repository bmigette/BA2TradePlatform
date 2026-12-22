"""The stored result of a closed transaction equals the money its fills made.

Every close used to stamp ``close_price`` from ONE order row (the last one, or the first filled
dependent) and kept whatever ``quantity`` the row happened to hold. The rows below are the real
ones that came out wrong (options DB 57 / 66; dev DB 357, 798, 541, 258, 72).
"""
import pytest

from ba2_common.core.closed_prices import closed_fills
from ba2_common.core.utils import calculate_transaction_pnl
from tests.conftest import MockAccount
from tests.factories import create_account_definition, create_transaction, create_trading_order
from ba2_trade_platform.core.db import get_instance
from ba2_trade_platform.core.models import Transaction, TradingOrder
from ba2_trade_platform.core.option_pnl_display import option_closed_pnl
from ba2_trade_platform.core.types import (
    AssetClass, OrderDirection, OrderOpenType, OrderStatus, OrderType, TransactionStatus,
)

BUY, SELL = OrderDirection.BUY, OrderDirection.SELL


def _fill(acct, txn, side, qty, price, *, order_type=OrderType.MARKET, status=OrderStatus.FILLED,
          order_qty=None, **kw):
    return create_trading_order(
        account_id=acct.id, symbol=txn.symbol, quantity=order_qty or qty, filled_qty=qty, side=side,
        order_type=order_type, status=status, open_price=price, transaction_id=txn.id, **kw)


def _combo(acct, txn, side, structures, net, legs, strategy="bull_put_spread"):
    """A multi-leg order as Alpaca records it: net-only parent + one child per leg."""
    parent = _fill(acct, txn, side, structures, net, asset_class=AssetClass.OPTION,
                   option_strategy=strategy, multiplier=100)
    for leg_side, contract, ratio, price in legs:
        _fill(acct, txn, leg_side, structures * ratio, price, asset_class=AssetClass.OPTION,
              contract_symbol=contract, parent_order_id=parent.id, multiplier=100)
    return parent


def _closed(acct, txn):
    assert MockAccount(acct.id).refresh_transactions() is True
    fresh = get_instance(Transaction, txn.id)
    assert fresh.status == TransactionStatus.CLOSED
    return fresh


def _option_txn(symbol, qty, side, open_price, strategy="bull_put_spread"):
    return create_transaction(symbol=symbol, quantity=qty, side=side, open_price=open_price,
                              option_strategy=strategy, multiplier=100)


class TestCombos:
    @pytest.mark.parametrize("symbol,qty,open_net,open_legs,close_net,close_legs,expected", [
        ("ADI", 4.0, -21.2, (37.2, 16.0), 19.4, (26.9, 7.5), 720.0),
        ("DELL", 6.0, -2.2, (10.35, 8.15), 3.25, (7.55, 4.3), -630.0),
    ])
    def test_credit_spread_bought_back(self, symbol, qty, open_net, open_legs, close_net,
                                       close_legs, expected):
        acct = create_account_definition()
        txn = _option_txn(symbol, qty, SELL, open_net)
        short, long_ = f"{symbol}261218P00350000", f"{symbol}261218P00310000"
        _combo(acct, txn, SELL, qty, open_net, [(SELL, short, 1, open_legs[0]), (BUY, long_, 1, open_legs[1])])
        _combo(acct, txn, BUY, qty, close_net, [(BUY, short, 1, close_legs[0]), (SELL, long_, 1, close_legs[1])],
               strategy="close")

        fresh = _closed(acct, txn)

        assert fresh.close_reason == "position_balanced"
        assert fresh.open_price == pytest.approx(-open_net)      # the credit received, positive
        assert fresh.close_price == pytest.approx(close_net)     # the debit paid to close
        assert calculate_transaction_pnl(fresh) == pytest.approx(expected)
        shown = option_closed_pnl(fresh)
        assert shown.amount == pytest.approx(expected)
        assert shown.percent == pytest.approx(expected / (-open_net * qty * 100) * 100)

    def test_debit_spread_sold(self):
        """Closing a debit spread is a net CREDIT, which the broker reports as a negative price."""
        acct = create_account_definition()
        txn = _option_txn("RTX", 2.0, BUY, 6.7, "bull_call_spread")
        _combo(acct, txn, BUY, 2.0, 6.7, [(BUY, "RTXA", 1, 9.7), (SELL, "RTXB", 1, 3.0)])
        _combo(acct, txn, SELL, 2.0, -8.0, [(SELL, "RTXA", 1, 12.0), (BUY, "RTXB", 1, 4.0)], "close")
        fresh = _closed(acct, txn)
        assert (fresh.open_price, fresh.close_price) == (pytest.approx(6.7), pytest.approx(8.0))
        assert calculate_transaction_pnl(fresh) == pytest.approx(260.0)

    def test_debit_structure_filled_at_a_small_credit(self):
        """Options txn 34: a BUY call backspread filled at -0.10 (it was PAID to open)."""
        acct = create_account_definition()
        txn = _option_txn("AAPL", 1.0, BUY, -0.1, "call_backspread")
        _combo(acct, txn, BUY, 1.0, -0.1, [(SELL, "A", 1, 4.1), (BUY, "B", 2, 2.0)])
        _combo(acct, txn, SELL, 1.0, -1.0, [(BUY, "A", 1, 5.0), (SELL, "B", 2, 3.0)], "close")
        fresh = _closed(acct, txn)
        assert calculate_transaction_pnl(fresh) == pytest.approx(110.0)

    def test_legs_without_prices_use_the_parent_net(self):
        acct = create_account_definition()
        txn = _option_txn("ADI", 4.0, SELL, -21.2)
        _combo(acct, txn, SELL, 4.0, -21.2, [(SELL, "S", 1, None), (BUY, "L", 1, None)])
        _combo(acct, txn, BUY, 4.0, 19.4, [(BUY, "S", 1, None), (SELL, "L", 1, None)], "close")
        assert calculate_transaction_pnl(_closed(acct, txn)) == pytest.approx(720.0)

    def test_unpriced_combo_is_unknown_not_a_leg_price(self):
        acct = create_account_definition()
        txn = _option_txn("ADI", 4.0, SELL, -21.2)
        _combo(acct, txn, SELL, 4.0, -21.2, [(SELL, "S", 1, 37.2), (BUY, "L", 1, 16.0)])
        _combo(acct, txn, BUY, 4.0, None, [(BUY, "S", 1, None), (SELL, "L", 1, 7.5)], "close")
        fresh = _closed(acct, txn)
        assert fresh.close_price is None
        assert calculate_transaction_pnl(fresh) is None

    def test_credit_spread_that_expired_worthless_keeps_its_credit(self):
        """The settlement door's rows: one EXTERNAL order per leg at 0.00."""
        acct = create_account_definition()
        txn = _option_txn("META", 1.0, SELL, -21.45)
        entry = _combo(acct, txn, SELL, 1.0, -21.45, [(SELL, "S", 1, 40.0), (BUY, "L", 1, 18.55)])
        for side, contract in ((BUY, "S"), (SELL, "L")):
            _fill(acct, txn, side, 1.0, 0.0, asset_class=AssetClass.OPTION, contract_symbol=contract,
                  depends_on_order=entry.id, open_type=OrderOpenType.EXTERNAL,
                  data={"exit_record": {"trigger": "expired_otm"}})
        fresh = _closed(acct, txn)
        assert calculate_transaction_pnl(fresh) == pytest.approx(2145.0)

    def test_single_leg_short_put_in_two_buybacks(self):
        acct = create_account_definition()
        txn = _option_txn("BAC", 3.0, SELL, 2.06, "cash_secured_put")
        kw = dict(asset_class=AssetClass.OPTION, contract_symbol="BACP", multiplier=100)
        _fill(acct, txn, SELL, 3.0, 2.06, **kw)
        _fill(acct, txn, BUY, 1.0, 1.0, **kw)
        _fill(acct, txn, BUY, 2.0, 2.5, **kw)
        fresh = _closed(acct, txn)
        assert fresh.quantity == 3.0
        assert calculate_transaction_pnl(fresh) == pytest.approx(((2.06 - 1.0) + 2 * (2.06 - 2.5)) * 100)

    def test_a_delivered_leg_leaves_the_price_unknown(self):
        """Assignment moves the value to the share row: a premium-only result is not the result."""
        acct = create_account_definition()
        txn = _option_txn("RTX", 1.0, BUY, 6.7, "bull_call_spread")
        entry = _combo(acct, txn, BUY, 1.0, 6.7, [(BUY, "A", 1, 9.7), (SELL, "B", 1, 3.0)])
        _fill(acct, txn, SELL, 1.0, 0.0, asset_class=AssetClass.OPTION, contract_symbol="A",
              depends_on_order=entry.id, data={"exit_record": {"trigger": "exercised"}})
        _fill(acct, txn, BUY, 1.0, 0.0, asset_class=AssetClass.OPTION, contract_symbol="B",
              depends_on_order=entry.id, data={"exit_record": {"trigger": "expired_otm"}})
        assert _closed(acct, txn).close_price is None


class TestEquity:
    def test_clf_357_three_sells(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="CLF", quantity=109.0, open_price=13.2)
        _fill(acct, txn, BUY, 109.0, 13.2)
        for qty, price in ((3.0, 14.07), (72.0, 14.79), (34.0, 12.25)):
            _fill(acct, txn, SELL, qty, price)
        fresh = _closed(acct, txn)
        assert fresh.quantity == 109.0
        assert calculate_transaction_pnl(fresh) == pytest.approx(84.79)

    @pytest.mark.parametrize("symbol,entered,left,open_price,stop,expected", [
        ("DY", 10.0, 1.0, 193.39, 169.713, -236.77),
        ("TTMI", 23.0, 6.0, 63.15913, 54.047392, -209.57),
    ])
    def test_one_stop_seen_while_partly_filled(self, symbol, entered, left, open_price, stop, expected):
        """Dev 798 / 541: the refresh saw the stop part-filled and stored the REMAINDER as the
        quantity; the close then kept it, so 9 of 10 shares' loss vanished."""
        acct = create_account_definition()
        txn = create_transaction(symbol=symbol, quantity=entered, open_price=open_price)
        entry = _fill(acct, txn, BUY, entered, open_price)
        leg = _fill(acct, txn, SELL, entered - left, stop, order_qty=entered,
                    order_type=OrderType.SELL_STOP, status=OrderStatus.PARTIALLY_FILLED)
        account = MockAccount(acct.id)
        account.refresh_transactions()
        assert get_instance(Transaction, txn.id).quantity == left    # still open: what is left

        from ba2_trade_platform.core.db import update_instance
        row = get_instance(TradingOrder, leg.id)
        row.filled_qty, row.status = entered, OrderStatus.FILLED
        update_instance(row)
        fresh = _closed(acct, txn)
        assert fresh.quantity == entered
        assert calculate_transaction_pnl(fresh) == pytest.approx(expected, abs=0.01)

    def test_prg_258_partial_stop_then_close(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="PRG", quantity=1.0, open_price=30.94)
        _fill(acct, txn, BUY, 15.0, 30.94)
        _fill(acct, txn, SELL, 14.0, 25.5, order_qty=15.0, order_type=OrderType.SELL_STOP,
              status=OrderStatus.CANCELED)
        _fill(acct, txn, SELL, 1.0, 37.26)
        assert calculate_transaction_pnl(_closed(acct, txn)) == pytest.approx(-69.84)

    def test_adds_are_averaged_and_shorts_mirror(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="X", quantity=30.0, side=SELL, open_price=20.0)
        _fill(acct, txn, SELL, 10.0, 20.0)
        _fill(acct, txn, SELL, 20.0, 23.0)
        _fill(acct, txn, BUY, 5.5, 21.0)
        _fill(acct, txn, BUY, 24.5, 25.0)
        fresh = _closed(acct, txn)
        assert fresh.open_price == pytest.approx(22.0)
        assert calculate_transaction_pnl(fresh) == pytest.approx(660.0 - 5.5 * 21 - 24.5 * 25)

    def test_an_open_row_keeps_its_first_entry_price(self):
        """Exits and stops read the open row: only the CLOSE rewrites it."""
        acct = create_account_definition()
        txn = create_transaction(symbol="X", quantity=30.0, open_price=20.0)
        _fill(acct, txn, BUY, 10.0, 20.0)
        _fill(acct, txn, BUY, 20.0, 23.0)
        _fill(acct, txn, SELL, 5.0, 25.0)
        MockAccount(acct.id).refresh_transactions()
        fresh = get_instance(Transaction, txn.id)
        assert (fresh.status, fresh.open_price, fresh.quantity) == (TransactionStatus.OPENED, 20.0, 25.0)

    def test_a_single_fractional_round_trip_is_stored_exactly(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="X", quantity=0.123456, open_price=13.2)
        _fill(acct, txn, BUY, 0.123456, 13.2)
        _fill(acct, txn, SELL, 0.123456, 14.07)
        fresh = _closed(acct, txn)
        assert (fresh.open_price, fresh.close_price, fresh.quantity) == (13.2, 14.07, 0.123456)

    def test_an_unpriced_fill_is_not_invented(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="X", quantity=10.0, open_price=10.0)
        _fill(acct, txn, BUY, 10.0, 10.0)
        _fill(acct, txn, SELL, 4.0, None)
        _fill(acct, txn, SELL, 6.0, 12.0)
        orders = _orders(txn)
        assert closed_fills(get_instance(Transaction, txn.id), orders)[0] is None

    def test_a_manual_quantity_reconciliation_counts_only_priced_shares(self):
        """``reconcile_transaction_quantity`` records shares gone at an unknown price."""
        acct = create_account_definition()
        txn = create_transaction(symbol="O", quantity=7.0, open_price=50.0)
        _fill(acct, txn, BUY, 10.0, 50.0)
        _fill(acct, txn, SELL, 3.0, None, open_type=OrderOpenType.EXTERNAL,
              data={"quantity_reconciliation": {"quantity_before": 10.0, "quantity_after": 7.0}})
        _fill(acct, txn, SELL, 7.0, 55.0)
        fresh = _closed(acct, txn)
        assert fresh.quantity == 7.0
        assert calculate_transaction_pnl(fresh) == pytest.approx(35.0)

    def test_celh_72_fills_are_measured(self):
        acct = create_account_definition()
        txn = create_transaction(symbol="CELH", quantity=0.0, open_price=28.35)
        _fill(acct, txn, BUY, 52.0, 28.35)
        _fill(acct, txn, SELL, 29.0, 32.737931, order_qty=52.0, status=OrderStatus.CANCELED)
        _fill(acct, txn, SELL, 23.0, 32.12)
        fills, reason = closed_fills(get_instance(Transaction, txn.id), _orders(txn))
        assert reason is None
        assert fills.pnl == pytest.approx(213.96, abs=0.01)


class TestOtherClosingDoors:
    def test_a_cancelled_partial_that_consumes_the_rest(self):
        from ba2_trade_platform.core.TransactionHelper import TransactionHelper
        acct = create_account_definition()
        txn = create_transaction(symbol="CELH", quantity=23.0, open_price=28.35)
        _fill(acct, txn, BUY, 52.0, 28.35)
        _fill(acct, txn, SELL, 29.0, 32.737931, order_qty=52.0)
        last = _fill(acct, txn, SELL, 23.0, 32.12, order_qty=30.0, status=OrderStatus.CANCELED)
        assert TransactionHelper.reconcile_canceled_partial_fill(last) is True
        fresh = get_instance(Transaction, txn.id)
        assert fresh.quantity == 52.0
        assert calculate_transaction_pnl(fresh) == pytest.approx(213.96, abs=0.01)

    def test_external_close_after_a_partial_sale(self, monkeypatch):
        """60 of 100 sold here, the last 40 sold at the broker: both parts count."""
        from datetime import datetime, timedelta, timezone
        acct = create_account_definition()
        account = MockAccount(acct.id)
        account._positions = []
        txn = create_transaction(symbol="AMPX", quantity=40.0, open_price=10.0)
        row = get_instance(Transaction, txn.id)
        row.open_date = datetime.now(timezone.utc) - timedelta(days=1)
        from ba2_trade_platform.core.db import update_instance
        update_instance(row)
        _fill(acct, txn, BUY, 100.0, 10.0)
        _fill(acct, txn, SELL, 60.0, 12.0)
        monkeypatch.setattr(account, "get_closing_fill",
                            lambda *a: (9.0, datetime.now(timezone.utc)))
        assert account.reconcile_externally_closed_transactions() == 1
        fresh = get_instance(Transaction, txn.id)
        assert fresh.quantity == 100.0
        assert calculate_transaction_pnl(fresh) == pytest.approx(60 * 2 - 40 * 1)


def _orders(txn):
    from ba2_common.core.trade_store import orders_where
    return orders_where(transaction_id=txn.id)


def test_a_hand_made_reduction_does_not_hide_the_fill_that_closed_the_rest():
    """Buy 10, the owner corrects the quantity to 7 by hand (a SELL of 3 without a price), the 7-share stop fills at 90 and the
    position is gone: 90 is the closing price."""
    from ba2_common.core.trade_store import orders_where
    from ba2_trade_platform.core.db import get_instance
    from ba2_trade_platform.core.models import Transaction
    from ba2_trade_platform.core.types import OrderDirection, OrderOpenType, OrderStatus, OrderType
    from tests.conftest import MockAccount
    from tests.factories import create_account_definition, create_trading_order, create_transaction
    acct = create_account_definition()
    txn = create_transaction(symbol="Z", quantity=7.0, open_price=100.0)

    def fill(side, qty, price, **kw):
        create_trading_order(account_id=acct.id, symbol="Z", quantity=qty, filled_qty=qty, side=side, status=OrderStatus.FILLED,
                             order_type=kw.pop("order_type", OrderType.MARKET), open_price=price, transaction_id=txn.id, **kw)
    fill(OrderDirection.BUY, 10.0, 100.0)
    fill(OrderDirection.SELL, 3.0, None, open_type=OrderOpenType.EXTERNAL,
         data={"quantity_reconciliation": {"quantity_before": 10, "quantity_after": 7}})
    fill(OrderDirection.SELL, 7.0, 90.0, order_type=OrderType.SELL_STOP)
    got = MockAccount(acct.id)._external_close_fill(get_instance(Transaction, txn.id), orders_where(transaction_id=txn.id))
    assert got is not None and got[0] == 90.0

"""The REAL readers behind a stock-entry member's share, on the backtest's in-memory store.

``OptionRiskManagement.member_stock_lots`` / ``assigned_stock_lots`` / ``transaction_entry_tag`` read
through ``trade_store`` (the in-mem store in a backtest, SQLite live); the unit tests in
``tests/test_member_share_cap_sizing.py`` stub them, this one does not.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ba2_common.core import OptionRiskManagement as orm
from ba2_common.core.db import add_instance
from ba2_common.core.models import TradingOrder, Transaction
from ba2_common.core.types import (AssetClass, OrderDirection, OrderStatus, OrderType,
                                   TransactionStatus, TXN_ORIGIN_CSP_ASSIGNMENT)

EID = 881
CC, WHEEL = 15, 14


def _lot(symbol, price, qty, tag, *, origin=None, status=TransactionStatus.OPENED):
    txn_id = add_instance(Transaction(
        symbol=symbol, quantity=qty, side=OrderDirection.BUY, open_price=price,
        status=status, asset_class=AssetClass.EQUITY, expert_id=EID,
        meta_data={"origin": origin} if origin else None))
    add_instance(TradingOrder(
        account_id=EID, symbol=symbol, quantity=qty, side=OrderDirection.BUY,
        order_type=OrderType.MARKET, status=OrderStatus.FILLED, transaction_id=txn_id,
        data={"entry_tag": tag} if tag else None))
    return txn_id


@pytest.fixture
def book(monkeypatch):
    from app.services.backtest.backtest_db import backtest_trading_db

    orm.reset_state()
    monkeypatch.setattr(orm, "sleeve_structures", lambda eid: ([], []))
    monkeypatch.setattr(orm, "_live_transactions", lambda eid: None)
    monkeypatch.setattr(orm, "sleeve_equity", lambda account, eid: 100_000.0)
    with backtest_trading_db("stock-member-share"):
        yield
    orm.reset_state()


def _headroom(tag, pct=40.0, granted=0.0):
    snap = orm.member_share_snapshot(SimpleNamespace(), EID)
    return orm.member_headroom(snap, tag, pct, granted)


def test_the_members_own_stock_counts_at_cost_and_wheel_assigned_stock_does_not(book):
    _lot("AAPL", 100.0, 100, CC)
    _lot("MSFT", 50.0, 200, CC, status=TransactionStatus.CLOSING)     # still holds capital
    _lot("NVDA", 80.0, 100, WHEEL, origin=TXN_ORIGIN_CSP_ASSIGNMENT)   # the wheel's assigned lot
    cc, wheel = _headroom(CC), _headroom(WHEEL)
    assert cc.committed == 20_000.0 and cc.room == pytest.approx(20_000.0) and not cc.unmeasurable
    assert wheel.committed == 8_000.0                  # unchanged: assigned stock still counts for the wheel


def test_a_closed_lot_and_an_untagged_lot_count_for_nobody(book):
    _lot("AAPL", 100.0, 100, CC, status=TransactionStatus.CLOSED)
    _lot("MSFT", 50.0, 200, None)
    assert _headroom(CC).committed == 0.0


def test_an_unfilled_lot_without_any_price_is_unmeasurable_never_zero(book):
    _lot("AAPL", None, 100, CC, status=TransactionStatus.WAITING)
    h = _headroom(CC)
    assert h.room is None and h.unmeasurable

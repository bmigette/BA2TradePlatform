"""A bracket whose NET fill sign contradicts its transaction's DECLARED side is loud (multi-expert plan, Task 4b).

``_apply_bracket_exits`` picks the close side and stop type from the net filled quantity of the transaction's
orders. A LONG transaction that was over-sold (net < 0) therefore got a BUY_STOP that quietly bought the oversell
back, which masked the FactorRanker shared-ledger bug in Task 3. Now:
- shared book (``shared_by_experts``): the pass raises ``BracketSideMismatch`` naming txn, expert, symbol, side, net;
- single-expert run: behaviour is UNCHANGED (GA results must not move), plus one ERROR log line per transaction;
- a deliberate short (declared SELL, net < 0) is the normal case: its cover stop fires, nothing is logged.
"""
from __future__ import annotations

import logging
from datetime import datetime

import pytest

from ba2_common.core.types import OrderDirection, OrderStatus, OrderType

CFG = {"starting_cash": 200_000.0, "commission_per_trade": 0.0, "slippage_bps": 0.0,
       "fill_model": "next_bar_open"}
_BARS = [
    {"Date": datetime(2024, 3, 5), "Open": 100, "High": 101, "Low": 99, "Close": 100, "Volume": 1000},
    {"Date": datetime(2024, 3, 6), "Open": 100, "High": 101, "Low": 99, "Close": 100, "Volume": 1000},
    {"Date": datetime(2024, 3, 8), "Open": 100, "High": 101, "Low": 99, "Close": 100, "Volume": 1000},
]
_LOGGER = "app.services.backtest.backtest_account"
EXPERT_ID = 7


def _account(tag, *, shared):
    from app.services.backtest.backtest_account import BacktestAccount
    from app.services.backtest.backtest_db import backtest_trading_db, seed_account_definition
    from app.services.backtest.price_source import AsOfPriceSource
    from app.services.backtest.seam_wiring import wire_backtest_seams

    ps = AsOfPriceSource(ohlcv_provider=None)
    ps.load_bars("SYN", _BARS)
    ps.set_clock(datetime(2024, 3, 5))
    wire_backtest_seams()
    ctx = backtest_trading_db(tag)
    ctx.__enter__()
    seed_account_definition(1, CFG)
    acct = BacktestAccount(1, ps, CFG)
    wire_backtest_seams().register_account(1, acct)
    if shared:
        acct.enable_shared_book()
    return acct, ps, ctx


def _open(acct, *, is_long, qty=100.0, tp=None, sl=None):
    """An OPENED equity transaction of EXPERT_ID with one FILLED entry order, carrying the given TP/SL."""
    from ba2_common.core.db import update_instance
    from ba2_common.core.trade_store import transactions_where

    acct._open_assigned_stock_transaction("SYN", qty, is_long=is_long, price=100.0, expert_id=EXPERT_ID)
    (txn,) = transactions_where(expert_id=EXPERT_ID, symbol="SYN")
    txn.take_profit, txn.stop_loss = tp, sl
    update_instance(txn)
    return txn.id


def _extra_fill(acct, txn_id, side, qty):
    """A FILLED order on ``txn_id`` beyond its entry (the ledger bug's shape: another member's shares sold on it)."""
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import TradingOrder

    entry = min((o for o in acct._orders_filtered(transaction_id=txn_id)), key=lambda o: o.id)
    add_instance(TradingOrder(
        account_id=acct.id, symbol="SYN", quantity=qty, filled_qty=qty, side=side, order_type=OrderType.MARKET,
        status=OrderStatus.FILLED, open_price=100.0, transaction_id=txn_id, depends_on_order=entry.id,
        broker_order_id=acct._next_broker_id(), created_at=datetime(2024, 3, 5, 12)))
    acct.invalidate_order_cache()


def _bracket_orders(acct, txn_id):
    return [o for o in acct._orders_filtered(transaction_id=txn_id) if "-OCO-" in (o.comment or "")]


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR and r.name == _LOGGER]


def test_shared_book_refuses_an_oversold_long_bracket():
    from app.services.backtest.backtest_account import BracketSideMismatch

    acct, ps, ctx = _account("bdg-shared-long", shared=True)
    try:
        txn_id = _open(acct, is_long=True, tp=150.0, sl=50.0)
        _extra_fill(acct, txn_id, OrderDirection.SELL, 150.0)          # net -50 on a LONG transaction
        ps.set_clock(datetime(2024, 3, 6))
        with pytest.raises(BracketSideMismatch) as ei:
            acct._apply_bracket_exits(datetime(2024, 3, 6))
        msg = str(ei.value)
        for part in (f"transaction {txn_id}", f"expert {EXPERT_ID}", "SYN", "BUY", "-50"):
            assert part in msg, (part, msg)
        assert _bracket_orders(acct, txn_id) == []                     # nothing was synthesised
    finally:
        ctx.__exit__(None, None, None)


def test_shared_book_refuses_an_overcovered_short_bracket():
    from app.services.backtest.backtest_account import BracketSideMismatch

    acct, ps, ctx = _account("bdg-shared-short", shared=True)
    try:
        txn_id = _open(acct, is_long=False, tp=50.0, sl=150.0)
        _extra_fill(acct, txn_id, OrderDirection.BUY, 150.0)           # net +50 on a SHORT transaction
        ps.set_clock(datetime(2024, 3, 6))
        with pytest.raises(BracketSideMismatch, match=f"transaction {txn_id}"):
            acct._apply_bracket_exits(datetime(2024, 3, 6))
    finally:
        ctx.__exit__(None, None, None)


def test_single_expert_keeps_todays_cover_and_logs_one_error(caplog):
    acct, ps, ctx = _account("bdg-single-long", shared=False)
    try:
        txn_id = _open(acct, is_long=True, tp=150.0, sl=50.0)
        _extra_fill(acct, txn_id, OrderDirection.SELL, 150.0)
        ps.set_clock(datetime(2024, 3, 6))
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            assert acct._apply_bracket_exits(datetime(2024, 3, 6)) is True
        # Today's behaviour, unchanged: the net-short read gives a BUY_STOP covering the 50 oversold shares.
        (close,) = _bracket_orders(acct, txn_id)
        assert close.side == OrderDirection.BUY
        assert close.order_type == OrderType.BUY_STOP
        assert close.stop_price == pytest.approx(50.0)
        assert close.status == OrderStatus.FILLED
        assert close.filled_qty == pytest.approx(50.0)
        (err,) = _errors(caplog)
        for part in (f"transaction {txn_id}", f"expert {EXPERT_ID}", "SYN", "BUY", "-50"):
            assert part in err.getMessage(), (part, err.getMessage())
    finally:
        ctx.__exit__(None, None, None)


def test_single_expert_logs_the_mismatch_once_per_transaction(caplog):
    acct, ps, ctx = _account("bdg-single-once", shared=False)
    try:
        # SL 150 on the (mis-read) short side is a BUY_STOP above the bar: never crosses, so the mismatch persists.
        txn_id = _open(acct, is_long=True, sl=150.0)
        _extra_fill(acct, txn_id, OrderDirection.SELL, 150.0)
        ps.set_clock(datetime(2024, 3, 6))
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            for _ in range(3):
                assert acct._apply_bracket_exits(datetime(2024, 3, 6)) is False
        assert len(_errors(caplog)) == 1
        assert _bracket_orders(acct, txn_id) == []
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("shared", [False, True])
def test_a_deliberate_short_covers_normally_without_an_error(caplog, shared):
    acct, ps, ctx = _account(f"bdg-short-{shared}", shared=shared)
    try:
        txn_id = _open(acct, is_long=False, tp=50.0, sl=100.5)         # 03-08 high 101 crosses the stop
        ps.set_clock(datetime(2024, 3, 6))
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            assert acct._apply_bracket_exits(datetime(2024, 3, 6)) is True
        (close,) = _bracket_orders(acct, txn_id)
        assert close.side == OrderDirection.BUY
        assert close.order_type == OrderType.BUY_STOP
        assert close.status == OrderStatus.FILLED
        assert close.filled_qty == pytest.approx(100.0)
        assert _errors(caplog) == []
    finally:
        ctx.__exit__(None, None, None)

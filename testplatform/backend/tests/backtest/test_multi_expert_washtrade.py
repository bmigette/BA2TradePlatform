"""Wash-trade gate, the shared retry, the complex-order exemption and buying power on a SHARED book (multi-expert plan
2026-12-10, Task 13). Two members on SYN through the real engine; one expert sells the symbol while the other has a
buy working, exactly the live situation docs/WASHTRADE-LOCK.md describes. A single-expert book keeps the gate off and
buying power = cash (test 4's ``shared_book=False`` arm, and the classic tests in test_multi_expert_shared_symbol)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import (OrderDirection, OrderRecommendation, OrderStatus, OrderType, Recommendation,
                                   TransactionStatus)
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 12)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
FLAT = [100.0] * len(DAYS)
A_ID, B_ID = 401, 402


class _Stub(MarketExpertInterface):
    """BUY SYN on the first bar when ``buys``; HOLD everything else."""
    def __init__(self, id, ps, buys):
        super().__init__(id)
        self._ps, self._buys = ps, buys

    @classmethod
    def description(cls):
        return "washtrade stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = getattr(self, "_gather_symbol", None)
        close = self._ps.close_at(sym, as_of) if sym else None
        buy = self._buys and sym == "SYN" and as_of.date() == DAYS[0] and close
        return Recommendation(signal=OrderRecommendation.BUY if buy else OrderRecommendation.HOLD, confidence=80.0,
                              current_price=float(close or 0.0), details="stub", expected_profit_percent=5.0)


def _members(b_buys=True):
    def m(iid, label, buys):
        return {"instance_id": iid, "label": label, "symbols": ["SYN"], "pct": 50.0, "reserve": 0.0, "priority": 1,
                "factory": lambda i, ps, _b=buys: _Stub(i, ps, _b),
                "settings": {"max_virtual_equity_per_instrument_percent": (100.0, "float")}}
    return [m(A_ID, "A", False), m(B_ID, "B", b_buys)]


def _utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _build(shared_book=True, last_day=2):
    """Run the engine through DAYS[last_day]: B bought SYN on day 0 (filled day 1) and holds it; A holds nothing."""
    end = datetime(DAYS[last_day].year, DAYS[last_day].month, DAYS[last_day].day)
    engine, account, ps, ctx = H.build(_members(), {"SYN": H.bar_rows(DAYS, FLAT)}, start=START, end=end,
                                       account_id=A_ID, shared_book=shared_book, multi_block=shared_book)
    engine.run()
    return engine, account, ps, ctx


def _at(engine, ps, d: date) -> datetime:
    as_of = _utc(d)
    ps.set_clock(as_of)
    engine._bust_price_cache()
    return as_of


def _a_txn(qty):
    from ba2_common.core.db import add_instance, get_instance
    from ba2_common.core.models import Transaction
    tid = add_instance(Transaction(symbol="SYN", quantity=qty, side=OrderDirection.BUY, open_price=100.0,
                                   status=TransactionStatus.WAITING, expert_id=A_ID,
                                   created_at=datetime.now(timezone.utc)))
    return get_instance(Transaction, tid)


def _order(txn, side, qty, order_type=OrderType.MARKET, **kw):
    from ba2_common.core.models import TradingOrder
    return TradingOrder(account_id=A_ID, symbol="SYN", quantity=qty, side=side, order_type=order_type,
                        status=OrderStatus.NEW, transaction_id=txn.id, comment="washtrade-test", **kw)


def _b_txn():
    from ba2_common.core.trade_store import transactions_where
    rows = [t for t in transactions_where(expert_id=B_ID, symbol="SYN") if t.status == TransactionStatus.OPENED]
    assert len(rows) == 1, rows
    return rows[0]


def _close_order(account, txn_id):
    from ba2_common.core.trade_store import orders_where
    rows = [o for o in orders_where(account_id=account.id, transaction_id=txn_id) if o.side == OrderDirection.SELL]
    assert len(rows) == 1, rows
    return rows[0]


def _kinds(engine, member_id):
    return [c["kind"] for c in engine.conflicts if c["instance_id"] == member_id]


def test_a_close_behind_another_members_buy_locks_then_is_resubmitted_by_the_shared_retry():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        b_qty = b.get_current_open_qty()
        _at(engine, ps, DAYS[2])
        a = _a_txn(10)
        account.submit_order(_order(a, OrderDirection.BUY, 10))
        res = account.close_transaction(b.id)
        assert res["success"], res
        close = _close_order(account, b.id)
        assert close.status == OrderStatus.WASHTRADE_LOCKED      # A's MARKET BUY is working: live's gate

        # The fill pass of this bar: A's BUY fills (next bar's open); the LOCKED close never fills; then the shared
        # retry finds the symbol clear and re-submits B's close.
        engine._fills_and_settlements(_at(engine, ps, DAYS[2]))
        assert get_instance(Transaction, a.id).status == TransactionStatus.OPENED
        assert account._positions["SYN"].qty == pytest.approx(b_qty + 10)   # B's shares not sold yet
        close = _close_order(account, b.id)
        assert close.status == OrderStatus.ACCEPTED and close.broker_order_id
        assert _kinds(engine, B_ID) == ["washtrade_locked", "washtrade_resubmitted"]
        assert engine.conflicts[0]["member"] == "B" and engine.conflicts[0]["symbol"] == "SYN"

        # One bar later B's close fills; A's position is untouched.
        engine._fills_and_settlements(_at(engine, ps, DAYS[3]))
        assert get_instance(Transaction, b.id).status == TransactionStatus.CLOSED
        assert get_instance(Transaction, a.id).status == TransactionStatus.OPENED
        assert account._positions["SYN"].qty == pytest.approx(10)
    finally:
        ctx.__exit__(None, None, None)


def test_an_entry_with_a_stop_behind_a_working_sell_goes_through_as_a_complex_order():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    from ba2_common.core.washtrade import WASHTRADE_COMPLEX_SUBMIT_KEY as COMPLEX_SUBMIT_KEY
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        _at(engine, ps, DAYS[2])
        account.close_transaction(b.id)
        assert _close_order(account, b.id).status == OrderStatus.ACCEPTED   # nothing opposing: B's SELL is working
        a = _a_txn(10)
        entry = _order(a, OrderDirection.BUY, 10)
        account.submit_order(entry, sl_price=90.0)
        assert entry.status == OrderStatus.ACCEPTED                        # not locked
        assert COMPLEX_SUBMIT_KEY in (entry.data or {})
        assert get_instance(Transaction, a.id).stop_loss == pytest.approx(90.0)   # the simulated broker built the leg
    finally:
        ctx.__exit__(None, None, None)


def test_a_lock_behind_a_blocker_that_never_clears_expires_after_24_simulated_hours():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        _at(engine, ps, DAYS[2])
        # B's far protective stop: a working SELL_STOP that never triggers, and a wash-trade blocker.
        account.submit_order(_order(b, OrderDirection.SELL, b.get_current_open_qty(), OrderType.SELL_STOP,
                                    stop_price=10.0))
        a = _a_txn(10)
        entry = _order(a, OrderDirection.BUY, 10)
        account.submit_order(entry)
        assert entry.status == OrderStatus.WASHTRADE_LOCKED

        engine._fills_and_settlements(_at(engine, ps, DAYS[2]))      # first seen: age 0
        assert entry.status == OrderStatus.WASHTRADE_LOCKED
        assert _kinds(engine, A_ID) == ["washtrade_locked"]
        engine._fills_and_settlements(_at(engine, ps, DAYS[3]))      # 24 simulated hours later
        from ba2_common.core.trade_store import orders_where
        stored = [o for o in orders_where(account_id=account.id, transaction_id=a.id)]
        assert [o.status for o in stored] == [OrderStatus.CANCELED]
        assert get_instance(Transaction, a.id).status == TransactionStatus.FAILED
        assert _kinds(engine, A_ID) == ["washtrade_locked", "washtrade_expired"]
        assert account._positions["SYN"].qty == pytest.approx(b.get_current_open_qty())
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("shared_book, expected", [(True, 60_000.0), (False, 100_000.0)])
def test_buying_power_on_a_shared_book_is_cash_net_of_working_buys(shared_book, expected):
    members = _members(b_buys=False) if shared_book else _members()[:1]      # nobody buys
    engine, account, ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, FLAT)}, start=START, end=START,
                                       account_id=A_ID, shared_book=shared_book, multi_block=shared_book)
    try:
        engine.run()                                                 # cash 100k, no order
        _at(engine, ps, DAYS[0])
        assert account.get_account_info().buying_power == pytest.approx(100_000.0)
        account.submit_order(_order(_a_txn(400), OrderDirection.BUY, 400))   # $40k at 100, not filled yet
        assert account.get_account_info().cash == pytest.approx(100_000.0)
        assert account.get_account_info().buying_power == pytest.approx(expected)
    finally:
        ctx.__exit__(None, None, None)

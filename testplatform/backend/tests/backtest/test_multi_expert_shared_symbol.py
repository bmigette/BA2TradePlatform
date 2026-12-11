"""Two experts holding ONE symbol on ONE BacktestAccount: one expert's exit (bracket TP/SL, a ruleset close, a
FactorRanker rebalance sell) never sells the other's shares, and each expert's TP/SL covers only its own quantity.
Design 2026-12-10, "Shared symbols": the FIRST implementation task. The two classic tests also run on a SHARED book
(wash-trade gate on, buying power net of working buys, the engine's per-bar lock retry): the same outcome."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import OrderDirection, OrderRecommendation, Recommendation, TransactionStatus
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 12)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
END = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day)
RISING = [100.0, 100.0, 104.0, 106.0, 108.0, 110.0, 111.0, 112.0, 113.0, 114.0, 115.0, 116.0]


class _BuyOnce(MarketExpertInterface):
    """BUY ``symbol`` on the first bar only; HOLD everything else."""
    def __init__(self, id, ps, symbol):
        super().__init__(id)
        self._ps, self._symbol = ps, symbol

    @classmethod
    def description(cls):
        return "buy-once stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = getattr(self, "_gather_symbol", None)
        close = self._ps.close_at(sym, as_of) if sym else None
        first = as_of.date() == DAYS[0]
        sig = OrderRecommendation.BUY if (sym == self._symbol and first and close) else OrderRecommendation.HOLD
        return Recommendation(signal=sig, confidence=80.0, current_price=float(close or 0.0),
                              details="stub", expected_profit_percent=5.0)


def _txn(expert_id, symbol):
    from ba2_common.core.trade_store import transactions_where
    rows = [t for t in transactions_where(expert_id=expert_id, symbol=symbol)
            if t.status in (TransactionStatus.OPENED, TransactionStatus.CLOSED, TransactionStatus.CLOSING)]
    assert len(rows) == 1, rows
    return rows[0]


def _sells_on(txn_id, account):
    from ba2_common.core.trade_store import orders_where
    return [o for o in orders_where(account_id=account.id, transaction_id=txn_id)
            if o.side == OrderDirection.SELL and o.filled_qty]


def _assert_never_oversold(expert_id, symbol, account):
    """Across ALL of ``expert_id``'s ``symbol`` transactions, the filled orders in creation (id) order never take the
    expert's own running position below zero: it only ever sold shares it had bought itself. Ordering by order id
    assumes no SELL is created before a BUY that fills earlier (true for these stubs: each SELL is created after the
    BUY it reduces has filled)."""
    from ba2_common.core.trade_store import orders_where, transactions_where
    txn_ids = {t.id for t in transactions_where(expert_id=expert_id, symbol=symbol)}
    orders = sorted((o for o in orders_where(account_id=account.id) if o.transaction_id in txn_ids and o.filled_qty),
                    key=lambda o: o.id)
    net = 0.0
    for o in orders:
        net += o.filled_qty if o.side == OrderDirection.BUY else -o.filled_qty
        assert net >= -1e-9, f"expert {expert_id} oversold {symbol}: net {net} after order {o.id} ({o.side}, {o.filled_qty})"


def _bracket(tp):
    return [{"id": "tp", "action_type": "adjust_take_profit", "reference_value": "order_open_price", "action_value": tp},
            {"id": "sl", "action_type": "adjust_stop_loss", "reference_value": "order_open_price", "action_value": -50.0}]


def _member(iid, label, entry_actions=None, exit_rules=None):
    return {"instance_id": iid, "label": label, "symbols": ["SYN"], "pct": 50.0, "reserve": 0.0, "priority": 1,
            "factory": lambda i, ps: _BuyOnce(i, ps, "SYN"), "entry_actions": entry_actions,
            "exit_rules": exit_rules}


def _assert_b_untouched(account, a_id, b_id):
    a, b = _txn(a_id, "SYN"), _txn(b_id, "SYN")
    assert a.status == TransactionStatus.CLOSED
    assert b.status == TransactionStatus.OPENED
    b_qty = b.get_current_open_qty()
    assert b_qty > 0
    assert account._positions["SYN"].qty == pytest.approx(b_qty)     # the ledger holds exactly B's shares
    assert _sells_on(b.id, account) == []                             # nothing was sold out of B's transaction
    sold_a = sum(o.filled_qty for o in _sells_on(a.id, account))
    bought_a = a.get_current_open_qty() + sold_a
    assert sold_a == pytest.approx(bought_a)                          # A's exit sold exactly A's quantity
    _assert_never_oversold(a_id, "SYN", account)                      # ... and never more along the way
    _assert_never_oversold(b_id, "SYN", account)


@pytest.mark.parametrize("shared_book", [False, True], ids=["one-book-flags-off", "shared-book"])
def test_a_bracket_take_profit_sells_only_its_own_transaction(shared_book):
    members = [_member(301, "A", entry_actions=_bracket(3.0)),      # +3%: crossed on day 2
               _member(302, "B", entry_actions=_bracket(50.0))]     # +50%: never crossed
    engine, account, _ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, RISING)}, start=START, end=END,
                                        account_id=301, shared_book=shared_book, multi_block=shared_book)
    try:
        engine.run()
        _assert_b_untouched(account, 301, 302)
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("shared_book", [False, True], ids=["one-book-flags-off", "shared-book"])
def test_a_ruleset_close_sells_only_its_own_transaction(shared_book):
    close_a = [{"id": "c", "action_type": "close", "conditions": {"type": "AND", "conditions": [
        {"id": "p", "field": "profit_loss_percent", "op": ">", "value": 2}]}}]
    members = [_member(311, "A", exit_rules=close_a), _member(312, "B")]
    engine, account, _ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, RISING)}, start=START, end=END,
                                        account_id=311, shared_book=shared_book, multi_block=shared_book)
    try:
        engine.run()
        _assert_b_untouched(account, 311, 312)
    finally:
        ctx.__exit__(None, None, None)


class _RotateBypass(MarketExpertInterface):
    """FactorRanker-style bypass stub: 30% AAPL on days 0-1, then 30% MSFT (so AAPL is sold on day 2)."""
    bypasses_classic_rm = True

    def __init__(self, id, ps):
        super().__init__(id)

    @classmethod
    def description(cls):
        return "rotate bypass stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = "AAPL" if as_of.date() <= DAYS[1] else "MSFT"
        return Recommendation(signal=OrderRecommendation.OVERWEIGHT, confidence=0.0, current_price=None,
                              details="stub", raw_outputs={"targets": {sym: 0.30}, "book": {"universe_size": 2}})


def test_a_factorranker_rebalance_sell_never_sells_another_members_shares():
    # Proves the engine's BYPASS-manager path (FactorPortfolioManager on a stub expert), not the real FactorRanker
    # handler wiring (the enabled_instruments/decision settings daily_backtest_handler saves for bypass experts).
    flat = [100.0] * len(DAYS)
    members = [
        {"instance_id": 321, "label": "FR", "symbols": ["AAPL", "MSFT"], "pct": 50.0, "reserve": 0.0, "priority": 1,
         "factory": lambda i, ps: _RotateBypass(i, ps), "bypass": True,
         "settings": {"max_virtual_equity_per_instrument_percent": (50.0, "float")}},
        {"instance_id": 322, "label": "B", "symbols": ["AAPL"], "pct": 50.0, "reserve": 0.0, "priority": 1,
         "factory": lambda i, ps: _BuyOnce(i, ps, "AAPL")},
    ]
    engine, account, _ps, ctx = H.build(members, {"AAPL": H.bar_rows(DAYS, flat), "MSFT": H.bar_rows(DAYS, flat)},
                                        start=START, end=END, account_id=321, shared_book=True, multi_block=False)
    try:
        engine.run()
        b = _txn(322, "AAPL")
        assert b.status == TransactionStatus.OPENED
        assert account._positions["AAPL"].qty == pytest.approx(b.get_current_open_qty())
        assert _sells_on(b.id, account) == []
        # The end-state checks above can be satisfied BY ACCIDENT: when FR oversells (sells B's shares too, attached
        # to FR's own transaction), that transaction goes net short and its own SL leg then fires as a short-cover
        # BUY_STOP (``_apply_bracket_exits`` reads the net sign), buying the shares back. Observed on the unfixed code
        # (2026-12-11): FR bought 150, sold 50 + 150, then a BUY_STOP covered 50, so the final ledger again equalled
        # B's 50. The direct check: FR never sold more AAPL than it had bought (running net never below zero).
        _assert_never_oversold(321, "AAPL", account)
    finally:
        ctx.__exit__(None, None, None)

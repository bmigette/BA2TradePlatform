"""Conflict log, capital samples and per-member attribution on a SHARED book (multi-expert plan 2026-12-10, Task 14).

Design "Output": every entry shrunk or refused by the shared cash, buying power or another member's reserve is logged
with its reason and member; each member's P&L, trades, average and peak capital in use. The reasons are read from the
LIVE sizing functions (``_available_balance_breakdown``, ``overalloc_reserved_by_others``) by the engine, once per
member entry pass, on a >1-member run only. Orderings and records are asserted, not dollar figures (RM sizing), except
the reserve ceiling."""
from __future__ import annotations

import copy
from datetime import date, datetime

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import OrderRecommendation, Recommendation, TransactionStatus
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 8)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
END = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day)
FLAT = [100.0] * len(DAYS)
A_ID, B_ID = 601, 602
ENTRY_KINDS = ("entry_clamped", "entry_refused")


class _BuyOwn(MarketExpertInterface):
    """BUY its own symbol on the first bar; HOLD everything else."""
    def __init__(self, id, ps, symbol):
        super().__init__(id)
        self._ps, self._symbol = ps, symbol

    @classmethod
    def description(cls):
        return "conflict stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = getattr(self, "_gather_symbol", None)
        close = self._ps.close_at(sym, as_of) if sym else None
        buy = sym == self._symbol and as_of.date() == DAYS[0] and close
        return Recommendation(signal=OrderRecommendation.BUY if buy else OrderRecommendation.HOLD, confidence=80.0,
                              current_price=float(close or 0.0), details="stub", expected_profit_percent=5.0)


def _member(iid, label, symbol, pct, priority, reserve=0.0):
    return {"instance_id": iid, "label": label, "symbols": [symbol], "pct": pct, "reserve": reserve,
            "priority": priority, "factory": lambda i, ps, _s=symbol: _BuyOwn(i, ps, _s),
            "settings": {"max_virtual_equity_per_instrument_percent": (100.0, "float")}}


def _build(members, account_id, multi=True):
    bars = {"SYNA": H.bar_rows(DAYS, FLAT), "SYNB": H.bar_rows(DAYS, FLAT)}
    return H.build(members, bars, start=START, end=END, account_id=account_id, shared_book=multi,
                   multi_block=multi, sort_by_priority=True)


def _notional(expert_id, symbol):
    from ba2_common.core.trade_store import transactions_where
    rows = [t for t in transactions_where(expert_id=expert_id, symbol=symbol)
            if t.status in (TransactionStatus.OPENED, TransactionStatus.CLOSED, TransactionStatus.CLOSING)]
    return sum(float(t.open_price) * float(t.quantity) for t in rows)


def _entry_records(engine, label):
    return [c for c in engine.conflicts if c["kind"] in ENTRY_KINDS and c["member"] == label]


def _expert(engine, iid):
    return next(e for e, eid, _s, _r in engine.experts if eid == iid)


def test_each_member_gets_its_slice():
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 30.0, 1), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        611)
    try:
        assert _expert(engine, A_ID).get_virtual_balance() == pytest.approx(0.3 * H.STARTING_CASH)
        assert _expert(engine, B_ID).get_virtual_balance() == pytest.approx(0.5 * H.STARTING_CASH)
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("a_first", [True, False], ids=["A-priority", "B-priority"])
def test_the_higher_priority_member_uses_the_cash_first(a_first):
    hi, lo = (2, 1) if a_first else (1, 2)
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 80.0, hi), _member(B_ID, "B", "SYNB", 80.0, lo)],
                                        621 if a_first else 622)
    try:
        engine.run()
        a, b = _notional(A_ID, "SYNA"), _notional(B_ID, "SYNB")
        first, second = ("A", "B") if a_first else ("B", "A")
        assert (a > b) if a_first else (b > a)
        assert min(a, b) > 0                                        # the second member is shrunk, not refused
        assert _entry_records(engine, first) == []
        recs = _entry_records(engine, second)
        assert recs and all(r["reason"] == "shared cash / buying power" for r in recs)
        assert recs[0]["symbol"] == ("SYNB" if a_first else "SYNA")
        assert recs[0]["kind"] == "entry_clamped"
    finally:
        ctx.__exit__(None, None, None)


def test_another_members_unspent_reserve_is_held_back():
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 80.0, 2),
                                         _member(B_ID, "B", "SYNB", 80.0, 1, reserve=50.0)], 631)
    try:
        engine.run()
        assert 0 < _notional(A_ID, "SYNA") <= 50_000.0 + 100.0       # B's unspent reserve, plus one share
        recs = _entry_records(engine, "A")
        assert recs and recs[0]["reason"] == "other members' reserve"
        assert recs[0]["reserved_by_others"] == pytest.approx(50_000.0)
    finally:
        ctx.__exit__(None, None, None)


def test_a_refused_entry_is_logged():
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 100.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        641)
    try:
        engine.run()
        assert _notional(B_ID, "SYNB") == 0
        recs = [r for r in engine.conflicts if r["kind"] == "entry_refused" and r["member"] == "B"]
        assert recs, engine.conflicts
        assert recs[0]["symbol"] == "SYNB" and recs[0]["instance_id"] == B_ID
        assert recs[0]["reason"].startswith("shared cash / buying power")
    finally:
        ctx.__exit__(None, None, None)


def test_capital_samples_one_per_session():
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 30.0, 2), _member(B_ID, "B", "SYNB", 30.0, 1)],
                                        651)
    try:
        engine.run()
        samples = engine.capital_samples[A_ID]
        assert len(samples) == len(DAYS)
        assert all(s > 0 for s in samples[1:])                       # held from the day-1 fill on
        assert len(engine.capital_samples[B_ID]) == len(DAYS)
    finally:
        ctx.__exit__(None, None, None)


def test_a_single_expert_engine_records_nothing():
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 100.0, 1)], 661, multi=False)
    try:
        engine.run()
        assert engine.conflicts == [] and engine.capital_samples == {}
        assert engine._current_clamp is None
    finally:
        ctx.__exit__(None, None, None)


# --- the run's results (unit) ----------------------------------------------------------------------------------------

class _Txn:
    def __init__(self, id, expert_id, symbol, open_date, close_date):
        self.id, self.expert_id, self.symbol, self.open_date, self.close_date = (id, expert_id, symbol, open_date,
                                                                                 close_date)


def test_shared_symbols_names_the_overlapping_pairs_with_the_first_overlap():
    from app.services.backtest.multi_expert import shared_symbols
    d = lambda n: datetime(2024, 1, n)                              # noqa: E731
    txns = [_Txn(1, 1, "X", d(2), d(5)), _Txn(2, 2, "X", d(4), None), _Txn(3, 2, "X", d(1), d(3)),
            _Txn(4, 1, "Y", d(2), d(3)), _Txn(5, 2, "Y", d(4), d(6)),        # Y: no overlap
            _Txn(6, 1, "Z", None, None), _Txn(7, 2, "Z", d(2), None)]        # Z: 6 never opened
    out = shared_symbols(txns, {1: "A", 2: "B"}, run_end=d(10))
    assert out == [{"symbol": "X", "members": ["A", "B"], "instance_ids": [1, 2], "first_overlap": "2024-01-02"}]


# --- through the handler -----------------------------------------------------------------------------------------------

@pytest.fixture
def _seams():
    from app.services.backtest.seam_wiring import wire_backtest_seams
    wire_backtest_seams()


def test_member_attribution_through_the_handler(_seams):
    """ED (priority 1, 40 %) + InsiderCluster (priority 2, 70 %): one row per member, extending the resolver rows;
    the members' P&L adds up to the run's."""
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from app.services.backtest.multi_expert import member_results
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    from tests.backtest.test_multi_expert_handler import _ed_config, _ic_config, _spec_for
    ed, ic = _ed_config(), _ic_config()
    ic["backtest_id"] = ed["backtest_id"]
    cfg = _spec_for([ed, ic], [(40.0, 0, 1), (70.0, 0, 2)])
    with hermetic_providers():
        results = run_daily_backtest(copy.deepcopy(cfg))
    me = results["multi_expert"]
    rows = me["members"]
    assert [r["instance_id"] for r in rows] == [1, 2]
    for base, row in zip(member_results(cfg)["members"], rows):
        assert {k: row[k] for k in base} == base                    # the Task 11c row, notes included
        for k in ("pnl", "trades", "avg_capital_in_use", "peak_capital_in_use"):
            assert k in row
        assert row["peak_capital_in_use"] >= row["avg_capital_in_use"] >= 0
    assert results["total_trades"] > 0
    assert sum(r["trades"] for r in rows) == len(results["trades"])
    assert sum(r["pnl"] for r in rows) == pytest.approx(sum(t["pnl"] for t in results["trades"]))
    assert isinstance(me["conflicts"], list)
    assert isinstance(me["shared_symbols"], list)
    assert isinstance(me["margin_events"], list)

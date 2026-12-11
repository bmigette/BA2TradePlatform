"""Conflict log, capital samples and per-member attribution on a SHARED book (multi-expert plan 2026-12-10, Task 14).

Design "Output": every entry shrunk or refused by the shared cash, buying power or another member's reserve is logged
with its reason and member; each member's P&L, trades, average and peak capital in use. The reasons are read from the
LIVE sizing functions (``_available_balance_breakdown``, ``overalloc_reserved_by_others``) by the engine at each
decision point, on a >1-member run only. An entry is logged only when the account gave it LESS than the member's own
room would have (the same RM sizing re-run with the account's clamps lifted); a bypass rebalance only when the shared
cash cut one of its adds at the fill. Orderings and records are asserted, not dollar figures (RM sizing), except the
reserve ceiling."""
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


def _member(iid, label, symbol, pct, priority, reserve=0.0, per_instrument=100.0):
    return {"instance_id": iid, "label": label, "symbols": [symbol], "pct": pct, "reserve": reserve,
            "priority": priority, "factory": lambda i, ps, _s=symbol: _BuyOwn(i, ps, _s),
            "settings": {"max_virtual_equity_per_instrument_percent": (per_instrument, "float")}}


def _build(members, account_id, multi=True, closes=FLAT):
    bars = {"SYNA": H.bar_rows(DAYS, closes), "SYNB": H.bar_rows(DAYS, closes)}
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
    finally:
        ctx.__exit__(None, None, None)


def test_a_fully_funded_entry_under_a_clamp_is_not_logged():
    """B's room is cut by A's spending (a clamp is in force), but B's own per-instrument cap (10 % of 80k) wants less
    than the account still gives it: B gets everything it wanted, so nothing is logged."""
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 80.0, 2),
                                         _member(B_ID, "B", "SYNB", 80.0, 1, per_instrument=10.0)], 671)
    try:
        engine.run()
        assert 0 < _notional(B_ID, "SYNB") <= 8_000.0 + 100.0
        assert engine._capital_clamp(_expert(engine, B_ID), B_ID)["reason"].startswith("shared cash")   # in force
        assert _entry_records(engine, "B") == [], engine.conflicts
        assert _entry_records(engine, "A") == []
    finally:
        ctx.__exit__(None, None, None)


def test_a_refusal_by_the_members_own_rules_is_not_a_conflict():
    """B (5 %, per-instrument cap 1 %: $50, less than one $100 share) is refused by its OWN sizing whatever the account
    says, while A has spent the shared cash: never logged as a conflict."""
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 99.0, 2),
                                         _member(B_ID, "B", "SYNB", 5.0, 1, per_instrument=1.0)], 672)
    try:
        engine.run()
        assert _notional(B_ID, "SYNB") == 0
        assert engine._capital_clamp(_expert(engine, B_ID), B_ID) is not None       # the account did clamp B
        assert _entry_records(engine, "B") == [], engine.conflicts
    finally:
        ctx.__exit__(None, None, None)


def test_an_unreadable_balance_is_recorded_and_never_aborts_the_run():
    """Live sizing treats an unreadable balance as a refusal of that entry and carries on; the observer must too."""
    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        673)
    try:
        b = _expert(engine, B_ID)
        b._available_balance_breakdown = lambda *a, **k: None          # unreadable, as a failed read returns
        assert engine._capital_clamp(b, B_ID)["reason"] == "unreadable"
        engine.run()                                                   # no RuntimeError
        recs = [c for c in engine.conflicts if c["kind"] == "clamp_unreadable"]
        assert recs and recs[0]["member"] == "B" and recs[0]["reason"] == "unreadable"
        assert recs[0]["stage"] == "equity_gate"                     # the gate refused B's entry, as live
        assert _notional(A_ID, "SYNA") > 0 and _notional(B_ID, "SYNB") == 0
    finally:
        ctx.__exit__(None, None, None)


def test_an_unmeasurable_reserve_is_unreadable_not_raised(monkeypatch):
    import importlib
    MEI = importlib.import_module("ba2_common.core.interfaces.MarketExpertInterface")   # the module, not the class

    class _Clamped:
        def _available_balance_breakdown(self, **_k):
            return MEI.ExpertBalance(virtual=100.0, used=0.0, available=10.0)

        def _get_actual_available_balance(self, *_a, **_k):
            return 10.0

    def _boom(*_a, **_k):
        raise MEI.CapitalUnmeasurable(["txn 9 (no open price)"])

    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        674)
    try:
        monkeypatch.setattr(MEI, "overalloc_reserved_by_others", _boom)
        clamp = engine._capital_clamp(_Clamped(), B_ID)
        assert clamp["reason"] == "unreadable" and "txn 9" in clamp["detail"]
    finally:
        ctx.__exit__(None, None, None)


def test_an_unreadable_actual_balance_is_unreadable_not_raised():
    """``_get_actual_available_balance`` lets a non-OSError propagate (its exception policy); the observer must turn
    it into ``clamp_unreadable``, never an abort."""
    import importlib
    MEI = importlib.import_module("ba2_common.core.interfaces.MarketExpertInterface")

    class _Clamped:
        def _available_balance_breakdown(self, **_k):
            return MEI.ExpertBalance(virtual=100.0, used=0.0, available=10.0)

        def _get_actual_available_balance(self, *_a, **_k):
            raise RuntimeError("adapter SDK error")

    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        679)
    try:
        clamp = engine._capital_clamp(_Clamped(), B_ID)
        assert clamp["reason"] == "unreadable" and "adapter SDK error" in clamp["detail"]
    finally:
        ctx.__exit__(None, None, None)



def test_a_run_ending_refusal_from_the_actual_balance_still_ends_the_run():
    """The observer's broad handler turns a READ error into ``clamp_unreadable`` but, like every broad handler in the
    engine, re-raises the run-ending refusals (``_reraise_option_basis_refusal``: StaleAnchorPrice, split basis)."""
    import importlib
    from ba2_common.core.knowability import StaleAnchorPrice
    MEI = importlib.import_module("ba2_common.core.interfaces.MarketExpertInterface")

    class _Clamped:
        def _available_balance_breakdown(self, **_k):
            return MEI.ExpertBalance(virtual=100.0, used=0.0, available=10.0)

        def _get_actual_available_balance(self, *_a, **_k):
            raise StaleAnchorPrice("anchor 1.0 is not the decision price")

    engine, _account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                        689)
    try:
        with pytest.raises(StaleAnchorPrice):
            engine._capital_clamp(_Clamped(), B_ID)
    finally:
        ctx.__exit__(None, None, None)

def test_a_fill_cut_left_after_the_last_bar_is_still_drained():
    """The bar loop drains the cuts at step 5; a cut queued after that (any later exit path: the last bar, a break)
    is drained once more when the loop ends, never lost."""
    engine, account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                       680)
    try:
        real_cb = engine.progress_cb

        def late_cut(pct, msg):
            if pct >= 100.0:                         # the last bar, after its in-loop drain
                account.fill_cuts.append({"order_id": 999, "transaction_id": None, "symbol": "SYNA",
                                          "wanted": 5.0, "got": 1.0, "unit": "shares"})
            real_cb(pct, msg)
        engine.progress_cb = late_cut
        engine.run()
        assert account.fill_cuts == []
        assert [c["order_id"] for c in engine.conflicts if c["kind"] == "fill_clamped"] == [999]
    finally:
        ctx.__exit__(None, None, None)


def test_an_unattributable_fill_cut_is_labelled_explicitly():
    engine, account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 50.0, 2), _member(B_ID, "B", "SYNB", 50.0, 1)],
                                       681)
    try:
        account.fill_cuts.append({"order_id": 7, "transaction_id": None, "symbol": "SYNA", "wanted": 5.0, "got": 0.0,
                                  "unit": "shares"})
        engine._drain_fill_cuts(START)
        (rec,) = engine.conflicts
        assert rec["instance_id"] is None and rec["member"] == "(unattributed)"
        assert rec["unattributed"] == "order 7 has no transaction"
    finally:
        ctx.__exit__(None, None, None)


class _BypassOne(MarketExpertInterface):
    """FactorRanker-style bypass stub: 90 % of its slice in SYNB on every bar."""
    bypasses_classic_rm = True

    def __init__(self, id, ps):
        super().__init__(id)

    @classmethod
    def description(cls):
        return "bypass stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        return Recommendation(signal=OrderRecommendation.OVERWEIGHT, confidence=0.0, current_price=None,
                              details="stub", raw_outputs={"targets": {"SYNB": 0.90}, "book": {"universe_size": 1}})


def _bypass_member(iid, label, pct, priority):
    return {"instance_id": iid, "label": label, "symbols": ["SYNB"], "pct": pct, "reserve": 0.0, "priority": priority,
            "factory": lambda i, ps: _BypassOne(i, ps), "bypass": True,
            "settings": {"max_virtual_equity_per_instrument_percent": (100.0, "float")}}


@pytest.mark.parametrize("a_pct, cut", [(80.0, True), (10.0, False)], ids=["cash-spent", "cash-left"])
def test_a_bypass_rebalance_is_logged_only_when_the_shared_cash_cuts_an_add(a_pct, cut):
    """FR sizes its rebalance off its slice of EQUITY (never the spendable balance), so the shared cash binds at the
    FILL: A (priority 2) fills first and leaves too little for FR's 450 shares -> ``rebalance_under_clamp`` with what
    FR wanted and got. With cash to spare, no record (the old code logged every bypass rebalance under a clamp)."""
    engine, account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", a_pct, 2), _bypass_member(B_ID, "FR", 50.0, 1)],
                                       675 if cut else 676)
    try:
        engine.run()
        recs = [c for c in engine.conflicts if c["kind"] == "rebalance_under_clamp"]
        assert [c for c in engine.conflicts if c["kind"] == "fill_clamped"] == []
        if not cut:
            assert recs == [], engine.conflicts
            return
        assert recs, engine.conflicts
        first = recs[0]
        assert first["member"] == "FR" and first["symbol"] == "SYNB" and first["unit"] == "shares"
        assert 0 <= first["got"] < first["wanted"]
        assert first["reason"] == "shared cash at the fill"
        assert account.fill_cuts == []                                 # drained into the log
    finally:
        ctx.__exit__(None, None, None)


def test_a_margin_call_is_a_run_level_event(monkeypatch):
    from app.services.backtest.multi_expert import member_attribution
    engine, account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 30.0, 2), _member(B_ID, "B", "SYNB", 30.0, 1)],
                                       677)
    try:
        calls = iter([False, False, True])
        monkeypatch.setattr(account, "maybe_margin_call_liquidation", lambda: next(calls, False))
        engine.run()
        recs = [c for c in engine.conflicts if c["kind"] == "margin_call_liquidation"]
        assert len(recs) == 1 and recs[0]["instance_id"] is None and recs[0]["member"] is None
        out = member_attribution(engine, account, _attribution_config())
        assert out["margin_events"] == recs
    finally:
        ctx.__exit__(None, None, None)


def _attribution_config():
    return {"end_date": END, "initial_capital": H.STARTING_CASH, "multi_expert": {"members": [
        {"instance_id": iid, "label": label, "class": "stub", "source": {"backtest": {"id": iid}}, "notes": []}
        for iid, label in ((A_ID, "A"), (B_ID, "B"))]}}


def test_member_pnl_plus_the_residual_is_the_account_pnl():
    """Rising prices, both members hold to the end: their P&L plus the (here ~0: long-only, no commission, no borrow)
    residual is the account's P&L."""
    rising = [100.0 + 2.0 * i for i in range(len(DAYS))]
    engine, account, _ps, ctx = _build([_member(A_ID, "A", "SYNA", 40.0, 2), _member(B_ID, "B", "SYNB", 40.0, 1)],
                                       678, closes=rising)
    try:
        engine.run()
        out = member_attribution_of(engine, account)
        assert out["account_pnl"] == pytest.approx(account.get_balance_history()[-1]["net_liquidating_value"]
                                                   - H.STARTING_CASH)
        assert out["account_pnl"] > 0 and all(m["pnl"] > 0 for m in out["members"])
        assert out["sum_member_pnl"] == pytest.approx(sum(m["pnl"] for m in out["members"]))
        assert out["sum_member_pnl"] + out["unattributed_pnl_residual"] == pytest.approx(out["account_pnl"])
        assert out["unattributed_pnl_residual"] == pytest.approx(0.0, abs=1e-6)
        assert out["residual_components"] == {"short_borrow_cost": 0.0, "unattributed_trades_pnl": 0.0}
        assert "margin interest" in out["residual_note"]
    finally:
        ctx.__exit__(None, None, None)


def member_attribution_of(engine, account):
    from app.services.backtest.multi_expert import member_attribution
    return member_attribution(engine, account, _attribution_config())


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
    assert me["account_pnl"] == pytest.approx(results["final_equity"] - cfg["initial_capital"], abs=0.01)
    assert me["sum_member_pnl"] + me["unattributed_pnl_residual"] == pytest.approx(me["account_pnl"])
    assert isinstance(me["conflicts"], list)
    assert isinstance(me["shared_symbols"], list)
    assert isinstance(me["margin_events"], list)

"""DON'T SELL AT A LOSS (``core/allocator_keep_losers.py``): the loss test, the fixed point over the engine's freeze
seam, what the plan and the dry run say, the stored run, the submit boundary, and option OFF == today."""
import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from ba2_trade_platform.core import allocator_freeze as afz
from ba2_trade_platform.core import allocator_keep_losers as klo
from ba2_trade_platform.core import portfolio_allocation_service as svc
from ba2_trade_platform.core.db import get_db
from ba2_trade_platform.core.models import PortfolioAllocationRun
from ba2_trade_platform.core.portfolio_allocation import (
    ALLOCATION_MODE_INVEST_LABEL, ALLOCATION_MODE_REBALANCE, ALLOCATION_MODE_REBALANCE_LABEL,
    REASON_FROZEN, VALUATION_MODE_COST, VALUATION_MODE_MARKET, WARNING_FROZEN_EXCEEDS_FMT,
    WARNING_FROZEN_NOTE_FMT, AllocationPlan, LabelTarget, PositionState, SymbolTarget,
    compute_allocation, compute_label_rebalance, dry_run_rows, filter_plan_rows,
)
from ba2_trade_platform.core.portfolio_allocation_store import set_managed_label, set_symbol_weight
from ba2_trade_platform.core.types import OrderDirection
from ba2_trade_platform.core.utils import add_label_to_instruments
from ba2_trade_platform.services import growth_snapshot
from ba2_trade_platform.services import portfolio as portfolio_svc
from ba2_trade_platform.ui.pages import portfolio_allocation as page
from tests.test_portfolio_allocation_page import (  # noqa: F401 -- fixtures + doubles reused
    _AllocAccount, _held, _use_account, account_id, run_to_thread_inline,
)
from tests.test_portfolio_allocation_submit import FakeAccount, make_base, make_row

#: The real one, captured before ``run_to_thread_inline`` swaps it: the in-flight tests need a real thread.
_REAL_TO_THREAD = asyncio.to_thread


@pytest.fixture(autouse=True)
def _silence_activity(monkeypatch):
    monkeypatch.setattr(svc, "log_activity", lambda *a, **k: None)


# ============================================================================ helpers

def _labels(weights, label="L"):
    return [LabelTarget(label=label, target_pct=100.0,
                        symbols=[SymbolTarget(symbol=s, weight_pct=w) for s, w in weights.items()])]


def _ps(symbol, qty, cost, price=100.0):
    return PositionState(symbol=symbol, quantity=float(qty), cost_basis=float(cost), price=price)


def _divs(by_symbol=None, available=True):
    if not available:
        return klo.DividendFacts.unavailable("test: no data")
    return klo.DividendFacts(available=True, by_symbol=dict(by_symbol or {}), source="broker",
                             as_of=datetime.now(timezone.utc) - timedelta(minutes=3))


def _solver(labels, current, *, bp=0.0, mode=VALUATION_MODE_MARKET, reserve=0.0, calls=None):
    from ba2_trade_platform.core.portfolio_allocation import current_value
    base = bp + sum(current_value(s, mode) for s in current.values())

    def solve(frozen):
        if calls is not None:
            calls.append(set(frozen))
        return compute_allocation(base, bp, labels, current, {}, allow_fractional=False,
                                  default_bp_factor=1.0, valuation_mode=mode, unallocated_pct=reserve,
                                  frozen_symbols=frozen)
    return solve


def _rows(plan):
    return {r.symbol: r for r in plan.rows}


def _keep(labels, current, dividends=None, *, frozen=(), mode=VALUATION_MODE_MARKET, **kw):
    return klo.solve_keeping_losers(_solver(labels, current, mode=mode, **kw), current,
                                    dividends if dividends is not None else _divs(),
                                    operator_frozen=set(frozen), valuation_mode=mode)


# ============================================================================ the loss test (pure)

def test_total_result_is_price_pnl_plus_dividends():
    r = klo.total_result(_ps("A", 40, 6000.0), _divs({"A": 100.0}))
    assert r.price_result == pytest.approx(-2000.0) and r.dividends == pytest.approx(100.0)
    assert r.total == pytest.approx(-1900.0) and r.total_pct == pytest.approx(-1900.0 / 6000.0 * 100)
    assert r.price_result_pct == pytest.approx(-2000.0 / 6000.0 * 100)
    assert r.measurable and r.keep


def test_dividends_can_turn_a_price_loss_into_a_sale():
    r = klo.total_result(_ps("A", 40, 4100.0), _divs({"A": 150.0}))
    assert r.price_result == pytest.approx(-100.0) and r.total == pytest.approx(50.0) and not r.keep


def test_break_even_may_be_sold_and_a_profit_too():
    assert not klo.total_result(_ps("A", 40, 4000.0), _divs()).keep
    assert not klo.total_result(_ps("A", 40, 3000.0), _divs()).keep


def test_without_dividend_data_the_price_result_alone_decides():
    r = klo.total_result(_ps("A", 40, 4100.0), _divs(available=False))
    assert r.dividends is None and r.total == pytest.approx(-100.0) and r.keep


@pytest.mark.parametrize("state, why", [
    (_ps("A", 40, 0.0), klo.WHY_NO_COST_BASIS),
    (_ps("A", 40, 4000.0, price=None), klo.WHY_NO_PRICE),
    (None, klo.WHY_NO_POSITION),
])
def test_an_unmeasurable_result_is_kept_never_read_as_a_profit(state, why):
    r = klo.total_result(state, _divs())
    assert not r.measurable and r.why == why and r.keep and r.total is None


# ============================================================================ the fixed point over the engine

def test_the_owners_case_a_cut_weight_does_not_force_a_sale_at_minus_33_percent():
    """A cut from 40% to 22% of its label: OFF it sells A at -33%; ON A is kept and nothing else has to move."""
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    off = _rows(_solver(labels, current)(set()))
    assert off["A"].side == OrderDirection.SELL
    plan = _keep(labels, current)
    rows = _rows(plan)
    assert rows["A"].frozen and rows["A"].side is None and rows["A"].delta_quantity == 0.0
    assert rows["B"].delta_quantity == 0.0 and rows["C"].delta_quantity == 0.0   # 6000 shared 39/39 = held
    assert [k["symbol"] for k in plan.keep_losers["kept"]] == ["A"]
    kept = plan.keep_losers["kept"][0]
    assert kept["total_result"] == pytest.approx(-2000.0) and kept["total_result_pct"] == pytest.approx(-33.333, 1e-3)
    assert kept["value"] == pytest.approx(4000.0) and kept["would_sell_quantity"] == pytest.approx(18.0)


def test_keeping_a_loser_can_make_another_loser_a_seller_and_that_one_is_kept_too():
    labels = _labels({"A": 22.0, "B": 31.0, "C": 47.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 4000.0), "C": _ps("C", 30, 2000.0)}
    assert _rows(_solver(labels, current)(set()))["B"].side == OrderDirection.BUY   # B BUYS in round 1
    calls = []
    plan = klo.solve_keeping_losers(_solver(labels, current, calls=calls), current, _divs(),
                                    operator_frozen=set(), valuation_mode=VALUATION_MODE_MARKET)
    assert calls == [set(), {"A"}, {"A", "B"}]                    # the kept set only grows
    assert plan.keep_losers["rounds"] == 3
    assert {k["symbol"] for k in plan.keep_losers["kept"]} == {"A", "B"}
    assert not any(r.is_sell for r in plan.rows)


def test_a_profitable_seller_is_still_sold_and_a_losing_buyer_is_untouched():
    labels = _labels({"L": 20.0, "W": 20.0, "X": 60.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 40, 2000.0), "X": _ps("X", 20, 3000.0)}
    plan = _keep(labels, current)
    rows = _rows(plan)
    assert rows["L"].frozen and rows["L"].side is None
    assert rows["W"].side == OrderDirection.SELL and rows["W"].delta_quantity == pytest.approx(-25.0)
    assert rows["X"].side == OrderDirection.BUY                    # a loser, but a BUY: not the option's business
    assert {k["symbol"] for k in plan.keep_losers["kept"]} == {"L"}


def test_dividends_that_make_the_total_positive_let_the_sale_happen():
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 4100.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    sold = _keep(labels, current, _divs({"A": 150.0}))
    assert _rows(sold)["A"].side == OrderDirection.SELL and sold.keep_losers["kept"] == []
    assert klo.KEEP_NOTHING_KEPT in sold.warnings
    kept = _keep(labels, current, _divs(available=False))
    assert _rows(kept)["A"].frozen and kept.keep_losers["kept"][0]["dividends"] is None
    assert any("NOT available" in w and "price result alone" in w for w in kept.warnings)
    assert kept.keep_losers["dividends"]["available"] is False


def test_an_unmeasurable_would_be_seller_is_kept_and_flagged():
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 0.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    plan = _keep(labels, current)
    kept = plan.keep_losers["kept"][0]
    assert kept["symbol"] == "A" and kept["measurable"] is False and kept["why"] == klo.WHY_NO_COST_BASIS
    assert any(w.startswith("Don't sell at a loss: 1 position(s) kept because their result could not be measured")
               for w in plan.warnings)
    assert _rows(plan)["A"].reasons[0] == "kept - result not measurable (no cost basis), so not sold"


def test_union_with_operator_freezes_and_the_markers_are_distinct():
    labels = _labels({"L": 10.0, "W": 30.0, "X": 60.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 40, 2000.0), "X": _ps("X", 20, 1000.0)}
    plan = _keep(labels, current, frozen={"x"})
    rows = _rows(plan)
    assert rows["X"].frozen and REASON_FROZEN in rows["X"].reasons          # the operator's freeze, as today
    assert rows["L"].frozen and REASON_FROZEN not in rows["L"].reasons
    assert rows["L"].reasons[0].startswith("kept - not sold at a loss: total result -2,000.00 (-33.33%)")
    # the frozen note names the OPERATOR's freeze only, at its own value; the kept one has its own summary
    assert WARNING_FROZEN_NOTE_FMT.format(symbols="X", frozen=2000.0) in plan.warnings
    assert [w for w in plan.warnings if w.startswith("frozen, no orders")] == [
        WARNING_FROZEN_NOTE_FMT.format(symbols="X", frozen=2000.0)]          # exactly one note, X only
    assert not any(w.startswith("kept positions are shown as frozen") for w in plan.warnings)
    assert klo.keep_summary_line(plan.keep_losers) in plan.warnings
    assert plan.keep_losers["operator_frozen"] == ["X"]


def test_only_kept_symbols_no_operator_freeze_leaves_no_frozen_note():
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    plan = _keep(labels, current)
    assert not any(w.startswith("frozen, no orders") for w in plan.warnings)
    summary = klo.keep_summary_line(plan.keep_losers)
    assert summary == ("Don't sell at a loss: 1 position(s) kept as they are, worth 4,000.00 (market value); their "
                       "planned sales (1,800.00) are not made, and that money is NOT redistributed - the other "
                       "symbols share what remains.")


def test_kept_value_above_the_money_rewrites_the_exceeds_warning():
    labels = _labels({"L": 10.0, "W": 90.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 60, 3000.0)}
    plan = _keep(labels, current, reserve=70.0)                     # investable 3,000 < L's 4,000
    rows = _rows(plan)
    assert rows["L"].frozen and rows["W"].side == OrderDirection.SELL and rows["W"].target_quantity == 0.0
    assert WARNING_FROZEN_EXCEEDS_FMT.format(frozen=4000.0, investable=3000.0) not in plan.warnings
    assert klo.KEEP_FROZEN_EXCEEDS_FMT.format(frozen=4000.0, investable=3000.0) in plan.warnings


def test_cost_valuation_keeps_the_cost_basis_as_the_fixed_money():
    labels = _labels({"L": 20.0, "W": 80.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 40, 2000.0)}
    off = _rows(_solver(labels, current, mode=VALUATION_MODE_COST)(set()))
    assert off["L"].side == OrderDirection.SELL
    plan = _keep(labels, current, mode=VALUATION_MODE_COST)
    assert plan.frozen_notional == pytest.approx(6000.0) and plan.keep_losers["kept_value"] == pytest.approx(6000.0)
    assert "(cost basis)" in klo.keep_summary_line(plan.keep_losers)
    assert _rows(plan)["W"].delta_quantity == 0.0


def test_a_label_rebalance_keeps_the_loser_inside_the_label_money():
    label = _labels({"A": 22.0, "B": 78.0})[0]
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0)}

    def solve(frozen):
        return compute_label_rebalance(label, current, {}, available_buying_power=0.0, allow_fractional=False,
                                       default_bp_factor=1.0, valuation_mode=VALUATION_MODE_MARKET,
                                       frozen_symbols=frozen)
    assert _rows(solve(set()))["A"].side == OrderDirection.SELL
    plan = klo.solve_keeping_losers(solve, current, _divs(), operator_frozen=set(),
                                    valuation_mode=VALUATION_MODE_MARKET)
    rows = _rows(plan)
    assert rows["A"].frozen and rows["B"].delta_quantity == 0.0     # B gets the 3,000 that is left: what it holds
    assert plan.base_notional == pytest.approx(7000.0)


# ============================================================================ re-measuring (filter_plan_rows)

def test_a_kept_row_is_never_tickable_and_filtering_keeps_the_record():
    labels = _labels({"L": 20.0, "W": 20.0, "X": 60.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 40, 2000.0), "X": _ps("X", 20, 3000.0)}
    plan = _keep(labels, current)
    assert [k["symbol"] for k in plan.keep_losers["kept"]] == ["L"]
    shown = {r["symbol"] for r in dry_run_rows(plan)}
    assert "L" not in shown                                        # no order -> nothing to tick
    for selection in (sorted(shown), ["W"], [], ["L", "W", "X"]):
        filtered = filter_plan_rows(plan, selection)
        assert filtered.keep_losers == plan.keep_losers
        assert not any(r.symbol == "L" and r.is_sell for r in filtered.rows)
    assert "keep_losers" in filter_plan_rows(plan, sorted(shown)).to_dict()


def test_a_plan_without_the_option_writes_exactly_todays_keys():
    plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    assert plan.keep_losers is None and "keep_losers" not in plan.to_dict()
    assert "keep_losers" not in filter_plan_rows(plan, ["A", "B"]).to_dict()


# ============================================================================ the page solve (_solve_plan)

def _setup_label(account_id, weights):
    set_managed_label(account_id, "L", target_pct=100.0)
    add_label_to_instruments(list(weights), "L")
    for sym, w in weights.items():
        set_symbol_weight(account_id, "L", sym, weight_pct=w)


class _DividendAccount(_AllocAccount):
    def __init__(self, *a, dividends=None, dividends_raise=None, **kw):
        super().__init__(*a, **kw)
        self._dividend_rows = list(dividends or [])
        self._dividends_raise = dividends_raise
        self.strict_calls = 0

    def get_dividends_strict(self, symbol=None, start_date=None, end_date=None):
        self.strict_calls += 1
        if self._dividends_raise is not None:
            raise self._dividends_raise
        return [dict(r) for r in self._dividend_rows]


def _account(account_id, monkeypatch, cls=_AllocAccount, **kw):
    # A 40 sh @100 (cost 6000, -33%); B, C flat. Buying power 2,000 -> base 6,000.
    account = cls(account_id, {"manual_trading_enabled": True}, buying_power=2_000.0,
                  positions=[_held("A", 40, 6000.0, 4000.0)],
                  prices={"A": 100.0, "B": 100.0, "C": 100.0}, **kw)
    _use_account(monkeypatch, account)
    return account


def _solve(account_id, **kw):
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)
    return page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE, labels=labels, scope_label=None,
                            amount=0.0, allow_fractional=True, valuation_mode=VALUATION_MODE_MARKET, **kw)


def test_option_off_is_exactly_todays_plan(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _b, default, current, _h = _solve(account_id)
    _b, off, _c, _h = _solve(account_id, keep_losers=False)
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)
    today = compute_allocation(_b.base_notional, _b.available_buying_power, labels, current, {},
                               allow_fractional=True, default_bp_factor=_b.default_bp_factor,
                               valuation_mode=VALUATION_MODE_MARKET, unallocated_pct=0.0, frozen_symbols=set())
    assert default.to_dict() == off.to_dict() == today.to_dict()
    assert "keep_losers" not in off.to_dict() and _rows(off)["A"].side == OrderDirection.SELL


def test_option_on_keeps_the_loser_and_says_dividends_are_missing(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)              # MockAccount: lenient get_dividends() -> [] and no strict read
    _b, plan, _c, _h = _solve(account_id, keep_losers=True)
    rows = _rows(plan)
    assert rows["A"].frozen and rows["A"].side is None
    assert rows["B"].side == OrderDirection.BUY and rows["C"].side == OrderDirection.BUY
    assert rows["B"].target_notional == pytest.approx(2000.0 * 50 / 78)        # 6,000 - A's 4,000, shared 50/28
    assert plan.keep_losers["dividends"]["available"] is False
    assert any("NOT available" in w for w in plan.warnings)
    assert afz.get_frozen(account_id) == {}                                   # nothing stored


def test_option_on_reads_the_strict_dividend_history(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    account = _account(account_id, monkeypatch, cls=_DividendAccount,
                       dividends=[{"symbol": "A", "amount": 2500.0, "drip_quantity": None},
                                  {"symbol": "A", "amount": 999.0, "drip_quantity": 3.0}])   # DRIP never counts
    _b, plan, _c, _h = _solve(account_id, keep_losers=True)
    assert account.strict_calls == 1
    assert _rows(plan)["A"].side == OrderDirection.SELL                       # -2,000 + 2,500 cash = +500
    assert plan.keep_losers["kept"] == [] and plan.keep_losers["dividends"]["source"] == "broker"


def test_a_label_run_takes_the_option_too(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)
    _b, plan, _c, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE_LABEL, labels=labels,
                                         scope_label="L", amount=0.0, allow_fractional=True,
                                         valuation_mode=VALUATION_MODE_MARKET, keep_losers=True)
    assert _rows(plan)["A"].frozen and [k["symbol"] for k in plan.keep_losers["kept"]] == ["A"]
    assert plan.base_notional == pytest.approx(4000.0)                         # the label's own money


def test_an_invest_run_refuses_the_option(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)
    with pytest.raises(ValueError, match="never sells"):
        page._solve_plan(account_id, mode=ALLOCATION_MODE_INVEST_LABEL, labels=labels, scope_label="L",
                         amount=500.0, allow_fractional=True, valuation_mode=VALUATION_MODE_MARKET,
                         keep_losers=True)


# ============================================================================ dividends source

def test_dividends_use_the_pages_stored_copy_when_it_is_usable(account_id):
    fetched = datetime.now(timezone.utc) - timedelta(minutes=20)
    growth_snapshot.save_dividends(account_id, [{"symbol": "a", "amount": 12.5, "drip_quantity": None}], fetched)
    account = _DividendAccount(account_id, dividends_raise=RuntimeError("must not be asked"))
    facts = portfolio_svc.dividends_for_loss_test(account_id, account)
    assert facts.available and facts.source == "stored" and facts.for_symbol("A") == pytest.approx(12.5)
    assert account.strict_calls == 0 and "stored copy" in facts.note() and "20 min old" in facts.note()


def test_a_failed_strict_read_is_unavailable_not_zero(account_id):
    facts = portfolio_svc.dividends_for_loss_test(
        account_id, _DividendAccount(account_id, dividends_raise=ConnectionError("down")))
    assert not facts.available and facts.for_symbol("A") is None and "ConnectionError" in facts.note()


def test_an_empty_strict_read_means_no_dividends_but_a_lenient_one_proves_nothing(account_id):
    strict = portfolio_svc.dividends_for_loss_test(account_id, _DividendAccount(account_id))
    assert strict.available and strict.for_symbol("A") == 0.0
    lenient = portfolio_svc.dividends_for_loss_test(account_id, _AllocAccount(account_id))
    assert not lenient.available and "cannot" in lenient.note()


# ============================================================================ the submit path + the stored run

def test_submit_sends_no_sell_for_the_kept_loser_and_the_run_records_the_option(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    account = _account(account_id, monkeypatch)
    base, plan, current, _h = _solve(account_id, keep_losers=True)
    selected = filter_plan_rows(plan, sorted(r["symbol"] for r in dry_run_rows(plan)
                                             if not r["skipped"] and not r["suppressed"]))
    result = page._submit_plan(account_id, selected, current, base, mode=ALLOCATION_MODE_REBALANCE,
                               scope_label=None)
    assert not result["blocked"]
    assert {s for s, *_ in account.submitted} == {"B", "C"}
    assert all(side == OrderDirection.BUY for _s, side, _q in account.submitted)
    with get_db() as session:
        run = session.exec(select(PortfolioAllocationRun)).one()
    record = run.plan_json["keep_losers"]
    assert record["enabled"] is True and [k["symbol"] for k in record["kept"]] == ["A"]
    assert record["kept"][0]["total_result"] == pytest.approx(-2000.0)
    assert klo.keep_summary_line(record) in run.plan_json["warnings"]


def _plan_with_record(rows, kept=("VST",)):
    plan = AllocationPlan(rows=rows, available_buying_power=10_000.0)
    plan.keep_losers = {"enabled": True, "valuation_mode": VALUATION_MODE_MARKET, "dividends": _divs().to_dict(),
                        "kept": [{"symbol": s, "why": klo.WHY_TOTAL_NEGATIVE} for s in kept],
                        "kept_count": len(kept), "kept_value": 0.0, "would_sell_value": 0.0}
    return plan


def _row(symbol, delta, price=100.0):
    row = make_row(symbol, OrderDirection.SELL if delta < 0 else OrderDirection.BUY, delta,
                   abs(delta) * price, 0.0 if delta < 0 else abs(delta) * price, price=price)
    row.target_quantity = 50.0 + delta
    return row


def test_the_boundary_refuses_a_sell_of_a_kept_loser_from_any_path():
    account = FakeAccount(account_id=81)
    account.positions = []
    result = svc.run_allocation(account, _plan_with_record([_row("VST", -5.0), _row("AAPL", 2.0, 160.0)]), {},
                                make_base(), mode=ALLOCATION_MODE_REBALANCE, scope_label=None)
    assert [s[0] for s in account.submitted] == ["AAPL"] and account.closed == []
    outcome = {o.symbol: o for o in result["outcomes"]}["VST"]
    assert outcome.status == svc.OUTCOME_SKIPPED and "Don't sell at a loss" in outcome.message


def test_the_boundary_is_a_no_op_without_the_record():
    account = FakeAccount(account_id=82)
    account.positions = []
    plan = AllocationPlan(rows=[_row("AAPL", 2.0, 160.0)], available_buying_power=10_000.0)
    stripped, outcomes = svc._strip_kept_losers(account, plan)
    assert stripped is plan and outcomes == []


# ============================================================================ the dry run (wizard)

@pytest.fixture
def nicegui_client():
    from nicegui.client import Client
    from nicegui.page import page as nicegui_page
    client = Client(nicegui_page("/test-pf-keep-losers"), request=None)
    yield client
    client.remove_elements(client.elements.values())


def _marked(root, marker):
    return [d for d in root.descendants() if marker in getattr(d, "_markers", [])]


def _market():
    from ba2_trade_platform.ui.utils.portfolio_allocation_view import MARKET_GATE_OPEN, MarketGateResult
    return MarketGateResult(allowed=True, reason_code=MARKET_GATE_OPEN, message="")


def _base():
    from ba2_trade_platform.core.portfolio_allocation import BaseSnapshot
    return BaseSnapshot(available_buying_power=10_000.0, managed_value=0.0, base_notional=10_000.0,
                        default_bp_factor=1.0, valuation_mode=VALUATION_MODE_MARKET, cash=10_000.0,
                        supports_fractional=True)


def _kept_plan():
    labels = _labels({"L": 20.0, "W": 20.0, "X": 60.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 40, 2000.0), "X": _ps("X", 20, 3000.0)}
    return _keep(labels, current, _divs({"L": 100.0}))


def _wizard(client, plan, *, keep_losers, on_refresh=None):
    from ba2_trade_platform.ui.pages import portfolio_allocation_wizard as wiz
    with client:
        wizard = wiz.AllocationWizard(_base(), plan, market=_market(),
                                      on_refresh=on_refresh or (lambda *a, **k: (plan, _market())),
                                      on_submit=lambda p: None, keep_losers=keep_losers)
        wizard.open()
    return wiz, wizard


def _run(client, coro):
    async def _in():
        with client:
            return await coro
    return asyncio.run(_in())


async def _settle():
    """Await every NiceGUI background task (the checkbox handler's re-solve) until none is left."""
    from nicegui import background_tasks
    for _ in range(50):
        tasks = [t for t in background_tasks.running_tasks if not t.done()]
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


def _toggle(client, wizard, value, monkeypatch):
    """Tick / untick the box the way a click does: through its REAL on_change, then let the re-solve finish."""
    from nicegui import core

    async def _in():
        with client:
            monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
            wizard._keep_losers_box.value = value
            await _settle()
    asyncio.run(_in())


def test_not_offered_draws_no_checkbox_and_no_section(nicegui_client):
    wiz, _w = _wizard(nicegui_client, _kept_plan(), keep_losers=None)
    assert _marked(nicegui_client.layout, wiz.MARKER_KEEP_LOSERS) == []
    assert _marked(nicegui_client.layout, wiz.MARKER_KEPT_SECTION) == []


def test_offered_and_off_draws_an_unticked_checkbox_and_no_section(nicegui_client):
    plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    wiz, _w = _wizard(nicegui_client, plan, keep_losers=False)
    box, = _marked(nicegui_client.layout, wiz.MARKER_KEEP_LOSERS)
    assert box.value is False and box.text == "Don't sell at a loss"
    assert _marked(nicegui_client.layout, wiz.MARKER_KEPT_SECTION) == []


def test_the_kept_section_marks_each_kept_loser_with_its_result(nicegui_client):
    plan = _kept_plan()
    wiz, _w = _wizard(nicegui_client, plan, keep_losers=True)
    section, = _marked(nicegui_client.layout, wiz.MARKER_KEPT_SECTION)
    assert section._props["label"] == klo.keep_summary_line(plan.keep_losers)
    assert "NOT redistributed" in section._props["label"]
    row, = _marked(nicegui_client.layout, wiz.MARKER_KEPT_ROW)
    texts = [d.text for d in row.descendants() if getattr(d, "text", None)]
    assert texts[0] == "L"
    assert "-2,000.00 (-33.33%)" in texts                      # price part
    assert "+100.00" in texts                                   # dividends part
    assert "-1,900.00 (-31.67%)" in texts                       # total
    dividends, = _marked(nicegui_client.layout, wiz.MARKER_KEPT_DIVIDENDS)
    assert klo.DIVIDENDS_DEFINITION in dividends.text and "3 min ago" in dividends.text
    # the kept row is not in the order table, and it is not ticked
    assert "L" not in _w.selected


def test_toggling_the_checkbox_re_solves_with_the_option(nicegui_client, monkeypatch):
    off_plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    on_plan = _kept_plan()
    calls = []

    def refresh(allow_fractional, **kw):
        calls.append(kw)
        return (on_plan if kw.get("keep_losers") else off_plan), _market()
    wiz, wizard = _wizard(nicegui_client, off_plan, keep_losers=False, on_refresh=refresh)
    _toggle(nicegui_client, wizard, True, monkeypatch)
    assert calls == [{"keep_losers": True}] and wizard.plan is on_plan and wizard.keep_losers is True
    assert len(_marked(nicegui_client.layout, wiz.MARKER_KEPT_SECTION)) == 1
    _run(nicegui_client, wizard._refresh(wizard.allow_fractional))        # Refresh keeps the choice
    assert calls[-1] == {"keep_losers": True}
    _toggle(nicegui_client, wizard, False, monkeypatch)
    assert wizard.plan is off_plan and _marked(nicegui_client.layout, wiz.MARKER_KEPT_SECTION) == []


def test_a_failed_re_solve_puts_the_checkbox_back(nicegui_client, monkeypatch):
    from nicegui import ui
    monkeypatch.setattr(ui, "notify", lambda *a, **k: None)
    plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())

    def boom(*a, **k):
        raise RuntimeError("broker down")
    wiz, wizard = _wizard(nicegui_client, plan, keep_losers=False, on_refresh=boom)
    monkeypatch.setattr(wiz.logger, "error", lambda *a, **k: None)
    _toggle(nicegui_client, wizard, True, monkeypatch)
    box, = _marked(nicegui_client.layout, wiz.MARKER_KEEP_LOSERS)
    assert wizard.keep_losers is False and box.value is False and wizard.plan is plan


def test_submit_is_off_while_the_checkbox_and_the_plan_on_screen_disagree(nicegui_client, monkeypatch):
    """Ticking the box starts a re-solve; until it lands the plan on screen is the one that SELLS the loser."""
    from nicegui import ui
    notes = []
    monkeypatch.setattr(ui, "notify", lambda message, **k: notes.append(str(message)))
    off_plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    sent = []
    from ba2_trade_platform.ui.pages import portfolio_allocation_wizard as wiz
    with nicegui_client:
        wizard = wiz.AllocationWizard(_base(), off_plan, market=_market(),
                                      on_refresh=lambda *a, **k: (off_plan, _market()),
                                      on_submit=sent.append, keep_losers=False)
        wizard.open()
        assert wizard._keep_losers_block() is None and wizard._submit_button.enabled
        wizard.keep_losers = True                      # the box is ticked, the re-solve has not returned
        wizard._sync_submit_button()
        assert not wizard._submit_button.enabled
        wizard._submit()
    assert sent == [] and notes == [wiz.KEEP_LOSERS_RESOLVING] and wizard._submitted is False


def test_after_the_re_solve_lands_submit_sends_the_kept_plan(nicegui_client, monkeypatch):
    off_plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    on_plan = _kept_plan()
    sent = []
    from ba2_trade_platform.ui.pages import portfolio_allocation_wizard as wiz
    with nicegui_client:
        wizard = wiz.AllocationWizard(
            _base(), off_plan, market=_market(), on_submit=sent.append, keep_losers=False,
            on_refresh=lambda f, **k: ((on_plan if k.get("keep_losers") else off_plan), _market()))
        wizard.open()
    _toggle(nicegui_client, wizard, True, monkeypatch)
    assert wizard._submit_button.enabled
    with nicegui_client:
        wizard._submit()
    assert len(sent) == 1 and sent[0].keep_losers == on_plan.keep_losers
    assert not any(r.symbol == "L" and r.is_sell for r in sent[0].rows)


def test_a_wizard_without_the_option_calls_on_refresh_as_it_always_did(nicegui_client):
    plan = _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())
    seen = []
    wiz, wizard = _wizard(nicegui_client, plan, keep_losers=None,
                          on_refresh=lambda frac: seen.append(frac) or (plan, _market()))
    _run(nicegui_client, wizard._refresh(True))
    assert seen == [True]


# ============================================================================ review round 1

# --- item 2: the checkbox handler ------------------------------------------------------------------------------

def _gated_wizard(client, plans, gates, calls):
    """A wizard whose re-solve for ``keep_losers=v`` blocks on ``gates[v]`` and returns ``plans[v]``."""
    def refresh(allow_fractional, **kw):
        calls.append(kw["keep_losers"])
        assert gates[kw["keep_losers"]].wait(5), "test gate never released"
        return plans[kw["keep_losers"]], _market()
    return _wizard(client, plans[False], keep_losers=False, on_refresh=refresh)


def _off_plan():
    return _solver(_labels({"A": 50.0, "B": 50.0}), {"A": _ps("A", 10, 900.0)}, bp=1000.0)(set())


def _real_threads(monkeypatch):
    from nicegui import ui
    monkeypatch.setattr(ui, "notify", lambda *a, **k: None)
    monkeypatch.setattr(asyncio, "to_thread", _REAL_TO_THREAD)


async def _until(predicate):
    for _ in range(300):
        await asyncio.sleep(0.01)
        if predicate():
            return
    raise AssertionError("condition never became true")


def test_the_real_handler_locks_submit_before_the_re_solve_task_has_run(nicegui_client, monkeypatch):
    from nicegui import core
    _real_threads(monkeypatch)
    plans = {False: _off_plan(), True: _kept_plan()}
    gates, calls = {True: threading.Event(), False: threading.Event()}, []
    wiz, wizard = _gated_wizard(nicegui_client, plans, gates, calls)
    sent = []
    wizard.on_submit = sent.append

    async def scenario():
        with nicegui_client:
            monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
            assert wizard._submit_button.enabled
            wizard._keep_losers_box.value = True          # the click: on_change runs here, synchronously
            # nothing has been awaited yet, so the re-solve task has not even started
            assert calls == [] and wizard.keep_losers is True and not wizard._submit_button.enabled
            wizard._submit()                              # a Submit processed right behind the click
            assert sent == []
            gates[True].set()
            await _settle()
    asyncio.run(scenario())
    assert wizard.plan is plans[True] and wizard._submit_button.enabled and calls == [True]


def test_a_re_solve_held_in_flight_keeps_submit_locked_and_refresh_off(nicegui_client, monkeypatch):
    from nicegui import core
    _real_threads(monkeypatch)
    plans = {False: _off_plan(), True: _kept_plan()}
    gates, calls = {True: threading.Event(), False: threading.Event()}, []
    wiz, wizard = _gated_wizard(nicegui_client, plans, gates, calls)

    async def scenario():
        with nicegui_client:
            monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
            wizard._keep_losers_box.value = True
            await _until(lambda: calls)                   # the task started and blocks in its thread
            assert calls == [True] and wizard._keep_resolving
            assert not wizard._submit_button.enabled and not wizard._refresh_button.enabled
            assert not wizard._fractional_switch.enabled
            assert wizard.plan is plans[False]            # still the selling plan, and Submit cannot send it
            gates[True].set()
            await _settle()
    asyncio.run(scenario())
    assert wizard.plan is plans[True] and not wizard._keep_resolving
    assert wizard._submit_button.enabled and wizard._refresh_button.enabled


def test_tick_then_untick_the_last_toggle_wins_and_the_superseded_solve_is_discarded(nicegui_client, monkeypatch):
    """Re-solves are SERIALISED: the untick starts nothing while the tick's solve runs; when that (older) solve
    lands it no longer matches the box, so it is discarded and the box's value is solved. An older solve can
    therefore never be applied over a newer choice -- 'the older one lands last' cannot arise."""
    from nicegui import core
    _real_threads(monkeypatch)
    plans = {False: _off_plan(), True: _kept_plan()}
    first_off = plans[False]
    plans[False] = _off_plan()                            # what the second (newer) solve returns
    gates, calls = {True: threading.Event(), False: threading.Event()}, []
    wiz, wizard = _gated_wizard(nicegui_client, plans, gates, calls)
    assert wizard.plan is plans[False]
    wizard.plan = first_off

    async def scenario():
        with nicegui_client:
            monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
            wizard._keep_losers_box.value = True
            await _until(lambda: calls)
            wizard._keep_losers_box.value = False         # untick while the tick's solve is in flight
            assert wizard.keep_losers is False and calls == [True]
            gates[False].set()
            gates[True].set()                             # the older solve lands ...
            await _until(lambda: not wizard._keep_resolving)
            await _settle()
    asyncio.run(scenario())
    assert calls == [True, False]                         # ... is discarded, and the box's value is solved
    assert wizard.plan is plans[False] and wizard.plan.keep_losers is None
    assert wizard.keep_losers is False and wizard._keep_losers_box.value is False
    assert wizard._submit_button.enabled


def test_a_retry_re_solves_with_the_value_the_box_shows(monkeypatch, nicegui_client, account_id):
    from tests.test_portfolio_allocation_page import _capture_notifications, _run_in_client

    async def _noop_refresh():
        return None
    account = _AllocAccount(account_id, {'manual_trading_enabled': True}, positions=[], prices={'AAPL': 100.0})
    _use_account(monkeypatch, account)
    _capture_notifications(monkeypatch)
    set_managed_label(account_id, 'ARK26', target_pct=100.0)
    add_label_to_instruments(['AAPL'], 'ARK26')
    set_symbol_weight(account_id, 'ARK26', 'AAPL', weight_pct=100.0)

    class _Wizard:
        finished = None
        keep_losers = False

        def set_row_outcome(self, outcome):
            pass

        def finish_submit(self, summary, **kwargs):
            self.finished = (summary, kwargs)

        def retry_progress(self, done, total):
            pass

        def close_for_retry(self):
            pass

        def retry_failed(self):
            pass

    wizard, opened, pending = _Wizard(), [], []
    monkeypatch.setattr(page, 'open_allocation_wizard',
                        lambda *a, **kw: opened.append(dict(kw, plan=a[1])) or wizard)
    monkeypatch.setattr(page.ui, 'timer', lambda _d, callback, once=False: pending.append(callback)
                        or type('T', (), {'deactivate': lambda self: None})())
    solved = []
    real_solve = page._solve_plan

    def _spy(*a, **kw):
        solved.append(kw['keep_losers'])
        return real_solve(*a, **kw)
    monkeypatch.setattr(page, '_solve_plan', _spy)
    _run_in_client(nicegui_client, lambda: page._open_allocation_flow(account_id, VALUATION_MODE_MARKET,
                                                                       _noop_refresh))
    assert opened[0]['keep_losers'] is False and solved == [False]
    opened[0]['on_submit'](opened[0]['plan'])
    _run_in_client(nicegui_client, pending.pop(0))
    del pending[:]                                        # the submit's row painter
    wizard.keep_losers = True                             # the box shows "on" when Retry is pressed
    wizard.finished[1]['on_retry'](['AAPL'])
    _run_in_client(nicegui_client, pending.pop(0))
    assert solved[-1] is True and opened[-1]['keep_losers'] is True
    assert opened[-1]['plan'].keep_losers is not None


# --- item 1: re-check at Submit -----------------------------------------------------------------------------------

def _winner_account(account_id, monkeypatch):
    # W 40 sh @100, cost 3,900 (+100, a winner) is over-weight; B, C flat; buying power 2,000.
    account = _AllocAccount(account_id, {"manual_trading_enabled": True}, buying_power=2_000.0,
                            positions=[_held("W", 40, 3900.0, 4000.0)],
                            prices={"W": 100.0, "B": 100.0, "C": 100.0})
    _use_account(monkeypatch, account)
    return account


def _submit_default(account_id, base, plan, current):
    selected = filter_plan_rows(plan, sorted(r["symbol"] for r in dry_run_rows(plan)
                                             if not r["skipped"] and not r["suppressed"]))
    return page._submit_plan(account_id, selected, current, base, mode=ALLOCATION_MODE_REBALANCE,
                             scope_label=None)


def _runs():
    with get_db() as session:
        return session.exec(select(PortfolioAllocationRun)).all()


def test_a_winner_that_is_a_loser_at_submit_blocks_the_run(monkeypatch, account_id):
    _setup_label(account_id, {"W": 22.0, "B": 50.0, "C": 28.0})
    account = _winner_account(account_id, monkeypatch)
    base, plan, current, _h = _solve(account_id, keep_losers=True)
    assert _rows(plan)["W"].side == OrderDirection.SELL and plan.keep_losers["kept"] == []
    account._prices["W"] = 95.0                           # 3,800 - 3,900 = -100 by the time Submit is pressed
    result = _submit_default(account_id, base, plan, current)
    assert result["blocked"] and result["run_id"] is None
    reason = result["blocked_reason"]
    assert "re-measured at Submit" in reason and "W (total -100.00" in reason
    assert "refresh the dry run" in reason and "Nothing was submitted" in reason
    assert account.submitted == [] and _runs() == []


def test_a_winner_still_a_winner_at_submit_is_sold_as_before(monkeypatch, account_id):
    _setup_label(account_id, {"W": 22.0, "B": 50.0, "C": 28.0})
    account = _winner_account(account_id, monkeypatch)
    base, plan, current, _h = _solve(account_id, keep_losers=True)
    account._prices["W"] = 99.0                           # +60: still not a loss
    result = _submit_default(account_id, base, plan, current)
    assert not result["blocked"]
    assert ("W", OrderDirection.SELL) in {(s, side) for s, side, _q in account.submitted}
    assert len(_runs()) == 1


def test_option_off_has_no_re_check_at_submit(monkeypatch, account_id):
    _setup_label(account_id, {"W": 22.0, "B": 50.0, "C": 28.0})
    account = _winner_account(account_id, monkeypatch)
    base, plan, current, _h = _solve(account_id)
    account._prices["W"] = 95.0                           # a loss now -- and nobody asked to keep losers
    called = []
    monkeypatch.setattr(klo, "recheck_planned_sells", lambda *a, **k: called.append(a) or "must not run")
    result = _submit_default(account_id, base, plan, current)
    assert not result["blocked"] and called == []
    assert ("W", OrderDirection.SELL) in {(s, side) for s, side, _q in account.submitted}


def test_the_re_check_uses_the_dividends_captured_at_solve_time():
    plan = AllocationPlan(rows=[_row("W", -5.0)], available_buying_power=10_000.0)
    plan.keep_losers = {"dividends": _divs({"W": 150.0}).to_dict(), "kept": []}
    fresh = {"W": _ps("W", 40, 4100.0, price=100.0)}      # price -100, dividends +150 -> +50: may be sold
    assert klo.recheck_planned_sells(plan, fresh) is None
    plan.keep_losers["dividends"] = _divs({"W": 50.0}).to_dict()   # -50: blocked
    assert "W (total -50.00" in klo.recheck_planned_sells(plan, fresh)
    assert "not measurable" in klo.recheck_planned_sells(plan, {"W": _ps("W", 40, 0.0)})


# --- item 3: one dividend figure, and what it is -----------------------------------------------------------------

def test_a_negative_dividend_sum_counts_as_zero_in_the_test_and_the_display():
    r = klo.total_result(_ps("A", 40, 4100.0), _divs({"A": -50.0}))
    assert r.dividends == 0.0 and r.total == pytest.approx(-100.0)        # the page's "w/ div" figure: max(0, .)
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 4100.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    kept = _keep(labels, current, _divs({"A": -50.0})).keep_losers["kept"][0]
    assert kept["dividends"] == 0.0 and kept["total_result"] == pytest.approx(-100.0)
    assert klo.kept_display_rows({"kept": [kept]})[0]["dividends"] == "+0.00"


def test_the_definition_is_in_the_tooltip_the_section_and_the_record():
    assert "all cash dividends ever received for the symbol on this account" in klo.DIVIDENDS_DEFINITION
    assert "all cash dividends ever received for the symbol on this account" in klo.KEEP_LOSERS_TOOLTIP
    assert "Measured when the plan is computed and checked again at Submit." in klo.KEEP_LOSERS_TOOLTIP
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    record = _keep(labels, current, _divs({"A": 7.5})).keep_losers
    assert record["dividends"]["definition"] == klo.DIVIDENDS_DEFINITION
    assert record["dividends"]["by_symbol"] == {"A": 7.5}
    assert klo.DIVIDENDS_DEFINITION in record["dividends"]["note"] and klo.DIVIDENDS_DEFINITION in record["rule"]


# --- item 4: excluded symbols --------------------------------------------------------------------------------------

def test_an_excluded_loser_is_left_to_the_exclusion_handling(monkeypatch, account_id):
    from ba2_trade_platform.core import allocator_exclusion as aex
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)   # A still in these labels
    aex.exclude_symbol(account_id, "A", note="TP/SL fill")
    _b, plan, _c, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE, labels=labels,
                                         scope_label=None, amount=0.0, allow_fractional=True,
                                         valuation_mode=VALUATION_MODE_MARKET, keep_losers=True)
    assert plan.keep_losers["kept"] == [] and plan.keep_losers["kept_value"] == 0.0
    assert plan.keep_losers["would_sell_value"] == 0.0
    row = _rows(plan)["A"]
    assert row.skipped and not row.frozen and any("excluded" in r for r in row.reasons)


def test_the_loss_test_skips_excluded_symbols():
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    plan = klo.solve_keeping_losers(_solver(labels, current), current, _divs(), operator_frozen=set(),
                                    valuation_mode=VALUATION_MODE_MARKET, excluded={"a"})
    assert plan.keep_losers["kept"] == [] and _rows(plan)["A"].side == OrderDirection.SELL


# --- item 5: the consequence inside the kept section ---------------------------------------------------------------

def _exceeds_plan():
    labels = _labels({"L": 10.0, "W": 90.0})
    current = {"L": _ps("L", 40, 6000.0), "W": _ps("W", 60, 3000.0)}
    return _keep(labels, current, reserve=70.0)


def test_kept_losers_pushing_the_money_over_say_so_in_the_kept_section(nicegui_client):
    plan = _exceeds_plan()
    assert plan.keep_losers["kept_exceeds_money"] is True
    line = klo.kept_exceeds_line(plan.keep_losers)
    assert "SELLS the other positions in full" in line and "4,000.00" in line and "3,000.00" in line
    wiz, _w = _wizard(nicegui_client, plan, keep_losers=True)
    shown, = _marked(nicegui_client.layout, wiz.MARKER_KEPT_EXCEEDS)
    assert shown.text == line


def test_no_consequence_line_when_the_money_is_not_exceeded(nicegui_client):
    plan = _kept_plan()
    assert plan.keep_losers["kept_exceeds_money"] is False and klo.kept_exceeds_line(plan.keep_losers) is None
    wiz, _w = _wizard(nicegui_client, plan, keep_losers=True)
    assert _marked(nicegui_client.layout, wiz.MARKER_KEPT_EXCEEDS) == []


def test_operator_freezes_that_already_exceed_the_money_are_not_blamed_on_the_option():
    labels = _labels({"L": 10.0, "X": 10.0, "W": 80.0})
    current = {"L": _ps("L", 10, 1500.0), "X": _ps("X", 40, 4000.0), "W": _ps("W", 50, 2500.0)}
    plan = _keep(labels, current, frozen={"X"}, reserve=70.0)   # investable 3,000 < X's 4,000 already
    assert plan.keep_losers["kept_exceeds_money"] is False


# --- item 6: loudness ----------------------------------------------------------------------------------------------

def test_a_frozen_note_that_cannot_be_rewritten_is_a_visible_notice(monkeypatch):
    errors = []
    monkeypatch.setattr(klo.logger, "error", lambda msg, *a, **k: errors.append(str(msg)))
    monkeypatch.setattr(klo, "WARNING_FROZEN_NOTE_FMT", "drifted {symbols} {frozen}")
    labels = _labels({"A": 22.0, "B": 39.0, "C": 39.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 30, 3000.0), "C": _ps("C", 30, 3000.0)}
    plan = _keep(labels, current)
    assert klo.KEEP_REWRITE_MISSED_FMT.format(symbols="A") in plan.warnings
    assert errors and "frozen note" in errors[0]


def test_an_exceeds_warning_that_cannot_be_rewritten_is_a_visible_notice(monkeypatch):
    monkeypatch.setattr(klo.logger, "error", lambda *a, **k: None)
    monkeypatch.setattr(klo, "WARNING_FROZEN_EXCEEDS_FMT", "drifted {frozen} {investable}")
    plan = _exceeds_plan()
    assert klo.KEEP_REWRITE_MISSED_FMT.format(symbols="L") in plan.warnings


def test_the_boundary_drop_is_an_error_and_the_run_a_warning(monkeypatch):
    from ba2_trade_platform.core.types import ActivityLogSeverity, OrderStatus
    calls, errors = [], []
    monkeypatch.setattr(svc, "log_activity", lambda severity, *a, **k: calls.append(severity))
    monkeypatch.setattr(svc.logger, "error", lambda msg, *a, **k: errors.append(str(msg)))
    account = FakeAccount(account_id=83)
    account.positions = []
    account.fills = {"AAPL": (OrderStatus.FILLED, 2.0, 160.0)}
    result = svc.run_allocation(account, _plan_with_record([_row("VST", -5.0), _row("AAPL", 2.0, 160.0)]), {},
                                make_base(), mode=ALLOCATION_MODE_REBALANCE, scope_label=None)
    assert any("ORDERS symbols that \"Don't sell at a loss\" kept" in e for e in errors)
    outcomes = {o.symbol: o.status for o in result["outcomes"]}
    assert outcomes["VST"] == svc.OUTCOME_SKIPPED and outcomes["AAPL"] == svc.OUTCOME_SUBMITTED
    assert calls == [ActivityLogSeverity.WARNING]


# --- item 7: one dividend read per dialog, bounded -----------------------------------------------------------------

def test_a_re_solve_reuses_the_dividends_of_the_dialog(monkeypatch, account_id):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    account = _account(account_id, monkeypatch, cls=_DividendAccount,
                       dividends=[{"symbol": "A", "amount": 10.0, "drip_quantity": None}])
    cache = {}
    _b, first, _c, _h = _solve(account_id, keep_losers=True, dividend_cache=cache)
    _b, second, _c, _h = _solve(account_id, keep_losers=True, dividend_cache=cache)
    assert account.strict_calls == 1 and cache["facts"].source == "broker"
    assert "once for this dry run" in second.keep_losers["dividends"]["note"]
    assert second.keep_losers["kept"][0]["dividends"] == pytest.approx(10.0)


def test_a_dividend_read_that_does_not_answer_is_unavailable_not_a_hang(account_id):
    release = threading.Event()

    class _Slow(_DividendAccount):
        def get_dividends_strict(self, *a, **k):
            release.wait(5)
            return []
    try:
        facts = portfolio_svc.dividends_for_loss_test(account_id, _Slow(account_id), timeout_s=0.2)
    finally:
        release.set()
    assert not facts.available and "did not answer within" in facts.note()
    assert "price result alone" in facts.note()


# --- item 8: the missing coverage ----------------------------------------------------------------------------------

def test_option_off_is_todays_plan_for_a_label_run_and_an_invest_run(monkeypatch, account_id):
    from ba2_trade_platform.core.portfolio_allocation import compute_label_investment
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _base, labels, *_ = page._load_flow_inputs(account_id, VALUATION_MODE_MARKET)
    common = dict(labels=labels, scope_label="L", allow_fractional=True, valuation_mode=VALUATION_MODE_MARKET)
    b, label_off, current, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE_LABEL, amount=0.0,
                                                  keep_losers=False, **common)
    today = compute_label_rebalance(labels[0], current, {}, available_buying_power=b.available_buying_power,
                                    allow_fractional=True, default_bp_factor=b.default_bp_factor,
                                    valuation_mode=VALUATION_MODE_MARKET, frozen_symbols=set())
    assert label_off.to_dict() == today.to_dict() and "keep_losers" not in label_off.to_dict()
    b, invest_off, current, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_INVEST_LABEL, amount=500.0,
                                                   **common)
    today = compute_label_investment(labels[0], 500.0, current, {}, available_buying_power=b.available_buying_power,
                                     allow_fractional=True, default_bp_factor=b.default_bp_factor,
                                     valuation_mode=VALUATION_MODE_MARKET, frozen_symbols=set())
    assert invest_off.to_dict() == today.to_dict() and "keep_losers" not in invest_off.to_dict()


def test_a_symbol_in_two_managed_labels_is_kept_as_one_no_op_row():
    labels = [LabelTarget(label="L1", target_pct=50.0, symbols=[SymbolTarget("A", 50.0), SymbolTarget("B", 50.0)]),
              LabelTarget(label="L2", target_pct=50.0, symbols=[SymbolTarget("A", 50.0), SymbolTarget("C", 50.0)])]
    current = {"A": _ps("A", 80, 12000.0), "B": _ps("B", 10, 1000.0), "C": _ps("C", 10, 1000.0)}
    plan = klo.solve_keeping_losers(_solver(labels, current), current, _divs(), operator_frozen=set(),
                                    valuation_mode=VALUATION_MODE_MARKET)
    row = _rows(plan)["A"]
    assert row.frozen and row.side is None and row.delta_quantity == 0.0 and sorted(row.labels) == ["L1", "L2"]
    assert row.reasons[0].startswith("kept - not sold at a loss")
    assert any("L1" in r and "L2" in r for r in row.reasons)
    assert [k["symbol"] for k in plan.keep_losers["kept"]] == ["A"]


def test_buying_power_scaling_never_touches_a_kept_row():
    labels = _labels({"A": 10.0, "B": 50.0, "C": 40.0})
    current = {"A": _ps("A", 40, 6000.0), "B": _ps("B", 0, 0.0), "C": _ps("C", 0, 0.0)}

    def solve(frozen):                                    # a base far above the 500 of buying power -> scaled buys
        return compute_allocation(20_000.0, 500.0, labels, current, {}, allow_fractional=False,
                                  default_bp_factor=1.0, valuation_mode=VALUATION_MODE_MARKET,
                                  frozen_symbols=frozen)
    plan = klo.solve_keeping_losers(solve, current, _divs(), operator_frozen=set(),
                                    valuation_mode=VALUATION_MODE_MARKET)
    assert plan.scale_factor < 1.0 and [k["symbol"] for k in plan.keep_losers["kept"]] == ["A"]
    row = _rows(plan)["A"]
    assert row.frozen and row.side is None and row.delta_quantity == 0.0
    assert row.estimated_value == 0.0 and row.bp_cost == 0.0 and row.bp_released == 0.0


@pytest.mark.parametrize("mode, fixed", [(VALUATION_MODE_MARKET, 4000.0), (VALUATION_MODE_COST, 6000.0)])
def test_both_valuation_modes_through_the_page_solve(monkeypatch, account_id, mode, fixed):
    _setup_label(account_id, {"A": 22.0, "B": 50.0, "C": 28.0})
    _account(account_id, monkeypatch)
    _base, labels, *_ = page._load_flow_inputs(account_id, mode)
    b, off, _c, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE, labels=labels, scope_label=None,
                                       amount=0.0, allow_fractional=True, valuation_mode=mode)
    assert _rows(off)["A"].side == OrderDirection.SELL
    b, plan, _c, _h = page._solve_plan(account_id, mode=ALLOCATION_MODE_REBALANCE, labels=labels,
                                        scope_label=None, amount=0.0, allow_fractional=True,
                                        valuation_mode=mode, keep_losers=True)
    assert _rows(plan)["A"].frozen and plan.frozen_notional == pytest.approx(fixed)
    assert plan.keep_losers["kept_value"] == pytest.approx(fixed) and plan.keep_losers["valuation_mode"] == mode
    assert _rows(plan)["B"].target_notional == pytest.approx((b.base_notional - fixed) * 50 / 78)

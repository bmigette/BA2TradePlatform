"""``AllocationPlan.keep_losers``: a pure carrier for the live "Don't sell at a loss" record.

No solver reads it. ``to_dict`` writes it only when set (an option-off plan stores exactly today's keys), and the two
functions that build a NEW plan from an old one -- ``filter_plan_rows`` (what Submit sends) and
``apply_order_impacts`` (the broker precheck re-solve) -- carry it."""
import ba2_common.core.portfolio_allocation as pa
from ba2_common.core.types import OrderDirection

RECORD = {"enabled": True, "kept": [{"symbol": "A", "why": "total result negative"}], "kept_count": 1}


def _plan(record=None):
    buy = pa.AllocationRow(symbol="B", price=100.0, delta_quantity=5.0, side=OrderDirection.BUY,
                           estimated_value=500.0, bp_cost=500.0, bp_factor=1.0)
    kept = pa.AllocationRow(symbol="A", price=100.0, current_quantity=40.0, frozen=True)
    plan = pa.AllocationPlan(rows=[buy, kept], available_buying_power=1_000.0)
    plan.keep_losers = record
    return plan


def test_unset_by_default_and_absent_from_the_stored_dict():
    plan = _plan()
    assert pa.AllocationPlan().keep_losers is None
    assert "keep_losers" not in plan.to_dict()


def test_set_it_is_written_as_a_copy():
    plan = _plan(dict(RECORD))
    out = plan.to_dict()
    assert out["keep_losers"] == RECORD
    out["keep_losers"]["kept"].append("tampered")
    assert plan.keep_losers["kept"] == RECORD["kept"]


def test_filter_plan_rows_carries_it_whatever_is_ticked():
    plan = _plan(dict(RECORD))
    assert pa.filter_plan_rows(plan, ["B"]).keep_losers == RECORD
    assert pa.filter_plan_rows(plan, []).keep_losers == RECORD
    assert pa.filter_plan_rows(_plan(), ["B"]).keep_losers is None


def test_apply_order_impacts_carries_it():
    impacts = {"B": pa.OrderImpact(symbol="B", change_in_buying_power=-600.0)}
    out = pa.apply_order_impacts(_plan(dict(RECORD)), impacts, available_buying_power=1_000.0)
    assert out.keep_losers == RECORD
    assert pa.apply_order_impacts(_plan(), impacts, available_buying_power=1_000.0).keep_losers is None

"""A rule condition the data vendor did not answer for (earnings date): what the rules around it do (2026-12-22).

* ENTRY: the recommendation stays blocked, as on b51eacdc: the failure leaves the evaluator.
* EXIT, a GUARD rule (STOP_PROCESSING, or ``continue_processing=False`` on anything but an exit): it holds. Whoever wrote
  "stop here when earnings are near" did not mean "unless we cannot tell".
* EXIT, a plain exit rule (close / sell / reduce): not met, and the rules after it run. Its position keeps its stop.
* A condition that is measurably false decides the rule whatever the unreadable one would have said.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import ba2_common.core.TradeConditions as TC
from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator
from ba2_providers import fmp_common as fc
from ba2_trade_platform.core.types import OrderRecommendation, OrderStatus, TransactionStatus
from tests.factories import (
    create_account_definition, create_event_action, create_expert_instance, create_recommendation, create_ruleset,
    create_trading_order, create_transaction, link_rule_to_ruleset)

NEAR = {"event_type": "days_to_earnings", "operator": "<=", "value": 5}
TRUE = {"event_type": "days_opened", "operator": ">=", "value": -1}
FALSE = {"event_type": "days_opened", "operator": ">=", "value": 9999}
CLOSE = {"a": {"action_type": "close"}}
STOP = {"a": {"action_type": "stop_processing"}}
RAISE_TP = {"a": {"action_type": "adjust_take_profit", "value": 5, "reference_value": "current_price"}}


class _Account:
    id = 1

    def get_instrument_current_price(self, symbol, price_type="bid"):
        return 100.0


@pytest.fixture(params=[fc.FMPNoAnswer("dead"), fc.FMPError("still rate limited")], ids=["dead", "rate-limited"])
def unreadable(request, monkeypatch):
    class Details:
        def get_past_earnings(self, *a, **k):
            raise request.param
    monkeypatch.setattr(TC, "_provider_resolver", lambda *a, **k: Details(), raising=False)


@pytest.fixture
def evaluate():
    account = create_account_definition()
    inst = create_expert_instance(account_id=account.id)
    rec = create_recommendation(instance_id=inst.id, symbol="AAA", recommended_action=OrderRecommendation.SELL)
    txn = create_transaction(symbol="AAA", status=TransactionStatus.OPENED, expert_id=inst.id)
    order = create_trading_order(account_id=account.id, symbol="AAA", status=OrderStatus.FILLED, transaction_id=txn.id)

    def run(*rules, entry=False):
        rs = create_ruleset(name="r")
        for i, (name, triggers, actions, cont) in enumerate(rules):
            ea = create_event_action(name=name, triggers={f"t{k}": t for k, t in enumerate(triggers)}, actions=actions,
                                     continue_processing=cont)
            link_rule_to_ruleset(rs.id, ea.id, i)
        ev = TradeActionEvaluator(account=_Account(), instrument_name="AAA",
                                  existing_transactions=None if entry else [txn])
        ev.evaluate("AAA", rec, rs.id, existing_order=None if entry else order)
        return ev, [r["rule_name"] for r in ev.rule_evaluations if r.get("executed")]
    return run


LATER = ("later close", [TRUE], CLOSE, False)


def test_an_entry_stays_blocked(evaluate, unreadable):
    with pytest.raises(fc.FMPError):
        evaluate(("no entry near earnings", [NEAR], STOP, False), ("buy", [], {"a": {"action_type": "buy"}}, False),
                 entry=True)


@pytest.mark.parametrize("actions,cont", [(STOP, False), (STOP, True), (RAISE_TP, False)])
def test_a_guard_rule_holds(evaluate, unreadable, actions, cont):
    ev, fired = evaluate(("guard", [NEAR], actions, cont), LATER)
    assert fired == [] and ev.trade_actions == []
    held = ev.rule_evaluations[-1]
    assert held["rule_name"] == "guard" and held["unreadable"] and "did not answer" in held["conditions"][0]["error"]


@pytest.mark.parametrize("action", ["close", "sell", "close_option", "decrease_instrument_share"])
def test_a_plain_exit_rule_is_not_met_and_the_later_rules_run(evaluate, unreadable, action):
    _ev, fired = evaluate(("close before earnings", [NEAR], {"a": {"action_type": action}}, False), LATER)
    assert fired == ["later close"]


def test_a_rule_that_lets_the_later_ones_run_anyway_holds_nothing(evaluate, unreadable):
    _ev, fired = evaluate(("raise the target", [NEAR], RAISE_TP, True), LATER)
    assert fired == ["later close"]


def test_what_earlier_rules_decided_stands_when_a_guard_holds(evaluate, unreadable):
    ev, fired = evaluate(("earlier close", [TRUE], CLOSE, True), ("guard", [NEAR], STOP, False), LATER)
    assert fired == ["earlier close"] and len(ev.trade_actions) == 1


@pytest.mark.parametrize("order", [[NEAR, FALSE], [FALSE, NEAR]])
def test_a_measurably_false_condition_decides_a_guard(evaluate, unreadable, order):
    _ev, fired = evaluate(("guard", order, STOP, False), LATER)
    assert fired == ["later close"]


def test_a_readable_date_changes_nothing(evaluate, monkeypatch):
    class Details:
        def get_past_earnings(self, *a, **k):
            return {"earnings": []}
    monkeypatch.setattr(TC, "_provider_resolver", lambda *a, **k: Details(), raising=False)
    ev, fired = evaluate(("guard", [NEAR], STOP, False), LATER)
    assert fired == ["later close"] and all("unreadable" not in r for r in ev.rule_evaluations)


@pytest.mark.parametrize("exc", [fc.FMPHistoryCacheMiss("x"), fc.FMPHermeticViolation("x"), KeyError("defect")])
def test_what_a_hermetic_backtest_raises_still_leaves_the_evaluator(evaluate, monkeypatch, exc):
    class Details:
        def get_past_earnings(self, *a, **k):
            raise exc
    monkeypatch.setattr(TC, "_provider_resolver", lambda *a, **k: Details(), raising=False)
    with pytest.raises(type(exc)):
        evaluate(("close before earnings", [NEAR], CLOSE, False), LATER)

"""A flag leaf that says ``is_false`` keeps meaning FALSE, from the builder to the live evaluator.

Found 2026-12-21 (review 4b): ``{"field": "has_position", "comparison": "is_false"}`` was turned into
``has_position`` IS TRUE when a rule was normalised, and into a bare ``has_position`` trigger when it
was converted for the backtest or for live. The rule then fired on the opposite population.

A live trigger cannot negate a flag: a flag condition is also False when its input is UNKNOWN, so
``not condition`` would act on missing data. What can be represented is a flag that has an exact
opposite with its own unknown-is-False handling (held / not held, for the expert and for the
account). ``is_false`` on those converts to the opposite flag. On every other flag it is REFUSED,
everywhere, by name.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ba2_common.core import rule_builders as RB
from ba2_common.core import rules_convert as RC
from ba2_common.core.rule_models import normalize_trade_rules, normalize_tree
from ba2_common.core.types import ExpertEventType, OrderRecommendation

PAIRS = [("has_position", "has_no_position"), ("has_no_position", "has_position"),
         ("has_position_account", "has_no_position_account"),
         ("has_no_position_account", "has_position_account")]
NO_OPPOSITE = sorted(set(RB.FLAG_FIELD_EVENT) - {p[0] for p in PAIRS})


def _leaf(field, value="is_false", key="comparison"):
    return {"id": "x", "field": field, key: value}


def _rule(*leaves, action="close"):
    return {"id": "r", "name": "r", "actions": [{"action_type": action}],
            "conditions": {"operator": "AND", "type": "AND", "conditions": list(leaves)}}


# ------------------------------------------------------------------------------ normalise
@pytest.mark.parametrize("field", sorted(RB.FLAG_FIELD_EVENT))
@pytest.mark.parametrize("key", ["comparison", "op", "operator"])
def test_normalising_keeps_is_false_in_both_spellings_the_readers_use(field, key):
    out = normalize_tree({"operator": "AND", "conditions": [_leaf(field, key=key)]})["conditions"][0]
    assert (out["comparison"], out["op"], out["fieldType"]) == ("is_false", "is_false", "flag")
    assert normalize_tree(out) == out


@pytest.mark.parametrize("spelled", [None, "is_true", ">=", ">", "=="])
def test_every_other_comparison_on_a_flag_is_still_is_true(spelled):
    """142 stored flag leaves carry a stray ``>=``: they must keep reading as they always did."""
    out = normalize_tree({"operator": "AND", "conditions": [_leaf("bullish", spelled)]})["conditions"][0]
    assert out["comparison"] == out["op"] == "is_true"
    assert RB.triggers_from_condition_tree(_leaf("bullish", spelled)) == {
        "cond_0": {"event_type": "bullish"}}


# -------------------------------------------------------------- convert: backtest and live export
@pytest.mark.parametrize("field,opposite", PAIRS)
def test_is_false_converts_to_the_exact_opposite_flag(field, opposite):
    assert RB.triggers_from_condition_tree(_leaf(field)) == {"cond_0": {"event_type": opposite}}
    normalised = normalize_trade_rules([_rule(_leaf(field))])
    for rules in ([_rule(_leaf(field))], normalised):
        # one function converts for the backtest seeder and for the live export
        assert RB.rule_trigger_sets_from_tree(rules[0]["conditions"], "r") == [
            {"cond_0": {"event_type": opposite}}]
        export = RC.trade_rules_to_live_export([], rules)
        assert export["rulesets"][0]["rules"][0]["triggers"] == {"cond_0": {"event_type": opposite}}
        # ... and the imported copy of that export says the same thing again
        back = RC.live_export_to_trade_rules(export)["exit_rules"]
        assert RC.trade_rules_to_live_export([], back)["rulesets"][0]["rules"][0]["triggers"] == {
            "cond_0": {"event_type": opposite}}


@pytest.mark.parametrize("field", NO_OPPOSITE)
def test_is_false_on_a_flag_without_an_exact_opposite_is_refused_by_name(field):
    for convert in (lambda: RB.triggers_from_condition_tree(_leaf(field)),
                    lambda: RC.trade_rules_to_live_export([], [_rule(_leaf(field))]),
                    lambda: RC.trade_rules_to_live_export([_rule(_leaf(field), action="buy")], [])):
        with pytest.raises(ValueError, match=field) as e:
            convert()
        assert "is_false" in str(e.value)


def test_the_opposites_are_real_and_symmetric():
    assert {(a.value, b.value) for a, b in RB.FLAG_OPPOSITE.items()} == set(PAIRS)
    assert all(RB.FLAG_OPPOSITE[b] is a for a, b in RB.FLAG_OPPOSITE.items())


def test_a_leaf_that_says_both_is_refused():
    with pytest.raises(ValueError, match="disagree"):
        RB.triggers_from_condition_tree(
            {"id": "x", "field": "has_position", "comparison": "is_false", "op": "is_true"})


# ----------------------------------------------------------------------------- the live side
def _condition(event_type, operator, held):
    from ba2_common.core.TradeConditions import create_condition
    rec = SimpleNamespace(created_at=datetime(2026, 12, 22, tzinfo=timezone.utc), instance_id=1,
                          symbol="AAPL", data={}, recommended_action=OrderRecommendation.BUY)
    cond = create_condition(event_type, SimpleNamespace(id=1), "AAPL", rec, operator_str=operator)
    cond.has_expert_position = lambda: held
    return cond.evaluate()


@pytest.mark.parametrize("held", [True, False])
def test_the_evaluator_gives_the_authored_leaf_and_its_export_the_same_answer(held):
    """The leaf says "not held". The exported trigger, and a trigger stored with ``is_false``
    itself, both evaluate to exactly that."""
    (exported,) = RB.triggers_from_condition_tree(_leaf("has_position")).values()
    assert _condition(ExpertEventType(exported["event_type"]), exported.get("operator"), held) is (not held)
    assert _condition(ExpertEventType.F_HAS_POSITION, "is_false", held) is (not held)
    assert _condition(ExpertEventType.F_HAS_POSITION, None, held) is held
    assert _condition(ExpertEventType.F_HAS_POSITION, "is_true", held) is held


@pytest.mark.parametrize("event", [ExpertEventType.F_BULLISH, ExpertEventType.F_RATING_UPGRADED,
                                   ExpertEventType.F_RATING_NEGATIVE_TO_NEUTRAL])
def test_the_evaluator_refuses_a_stored_is_false_it_cannot_represent(event):
    """Refused = no condition is built, which FAILS the rule (it does not fire)."""
    with pytest.raises(ValueError, match=event.value):
        _condition(event, "is_false", True)


# ------------------------------------------------------------- a live rules file that says is_false
def _export(event, key="operator"):
    return {"export_version": "1.0", "export_type": "rulesets", "rulesets": [{
        "name": "rs", "description": None, "type": "trading_recommendation_rule",
        "subtype": "open_positions", "rules": [{
            "name": "ex", "type": "trading_recommendation_rule", "subtype": "open_positions",
            "triggers": {"t": {"event_type": event, key: "is_false"}},
            "actions": {"a": {"action_type": "close"}}, "extra_parameters": {},
            "continue_processing": False, "order_index": 0}]}]}


@pytest.mark.parametrize("key", ["operator", "op"])
def test_a_live_file_with_is_false_imports_into_the_backtest_as_not_held(key):
    rule, = RC.live_export_to_trade_rules(_export("has_position", key))["exit_rules"]
    assert rule["conditions"]["conditions"][0]["comparison"] == "is_false"
    assert RB.triggers_from_condition_tree(rule["conditions"]) == {
        "cond_0": {"event_type": "has_no_position"}}


@pytest.mark.parametrize("convert", [RC.live_export_to_trade_rules, RC.live_export_to_strategy])
def test_a_live_file_whose_is_false_cannot_be_represented_is_refused(convert):
    with pytest.raises(ValueError, match="bearish"):
        convert(_export("bearish"))


def _stored_rule_names():
    from sqlmodel import select

    from ba2_common.core.db import get_db
    from ba2_common.core.models import EventAction, Ruleset
    with get_db() as session:
        return [r.name for m in (EventAction, Ruleset) for r in session.exec(select(m)).all()]


@pytest.mark.parametrize("door", ["import_multiple_rulesets", "import_rulesets_reusing_by_name",
                                  "import_ruleset", "import_rule"])
def test_the_live_importers_refuse_it_before_writing(door):
    from ba2_common.core.rules_export_import import RulesImporter

    payload = _export("bearish")
    if door == "import_ruleset":
        payload = {"ruleset": payload["rulesets"][0]}
    elif door == "import_rule":
        payload = {"rule": payload["rulesets"][0]["rules"][0]}
    before = _stored_rule_names()
    with pytest.raises(ValueError, match="bearish"):
        getattr(RulesImporter, door)(payload)
    assert _stored_rule_names() == before


def test_the_live_importer_stores_the_opposite_flag_not_the_negation():
    """The rule editor rebuilds a flag trigger from its type alone, so a stored ``is_false`` would be
    lost -- the rule inverted -- the first time somebody saves the rule."""
    from ba2_common.core.db import ruleset_event_actions
    from ba2_common.core.rules_export_import import RulesImporter

    (rs,), _ = RulesImporter.import_multiple_rulesets(_export("has_position"))
    (rule,) = ruleset_event_actions(rs)
    assert rule.triggers == {"t": {"event_type": "has_no_position"}}

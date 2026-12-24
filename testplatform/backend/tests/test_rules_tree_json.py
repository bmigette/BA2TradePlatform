from app.services.rules_tree_json import ruleset_json_to_tree, tree_to_ruleset_json

# v1.1 ruleset JSON (one EventAction: bullish AND confidence>0.7 with an optimize range)
RULESET_JSON = {
    "export_version": "1.1", "export_type": "ruleset",
    "ruleset": {"name": "enter", "type": "trading_recommendation_rule",
                "subtype": "enter_market", "rules": [{
        "triggers": {
            "bullish": {"event_type": "bullish", "enabled": True},
            "gate_0": {"event_type": "confidence", "operator": ">", "value": 0.7,
                       "enabled": True, "optimize": {"min": 0.5, "max": 0.9, "step": 0.05}},
        },
        "actions": {"buy": {"action_type": "buy"}},
        "continue_processing": False, "order_index": 0}]}}


def test_import_builds_tree_with_value_and_optimize():
    tree = ruleset_json_to_tree(RULESET_JSON, which="enter")
    # OR of rules -> AND of triggers; find the confidence leaf
    leaves = _all_leaves(tree)
    conf = next(l for l in leaves if l.get("field") == "confidence")
    assert conf["op"] == ">" and conf["value"] == 0.7
    assert conf["optimize"] is True
    assert (conf["value_min"], conf["value_max"], conf["value_step"]) == (0.5, 0.9, 0.05)
    # flag trigger preserved as a flag node
    assert any(l.get("field") == "bullish" for l in leaves)


def test_export_roundtrips_back_to_triggers():
    tree = ruleset_json_to_tree(RULESET_JSON, which="enter")
    out = tree_to_ruleset_json(tree, which="enter", name="enter")
    trig = out["ruleset"]["rules"][0]["triggers"]
    gate = next(v for v in trig.values() if v["event_type"] == "confidence")
    assert gate["value"] == 0.7 and gate["optimize"] == {"min": 0.5, "max": 0.9, "step": 0.05}
    assert out["export_version"] == "1.1"


def test_unknown_event_type_is_reported_not_silently_dropped():
    bad = {"export_version": "1.1", "export_type": "ruleset", "ruleset": {"rules": [{
        "triggers": {"x": {"event_type": "totally_unknown", "value": 1}},
        "actions": {"buy": {"action_type": "buy"}}}]}}
    import pytest
    with pytest.raises(ValueError, match="unknown event_type"):
        ruleset_json_to_tree(bad, which="enter")


def _all_leaves(node, acc=None):
    acc = acc if acc is not None else []
    if isinstance(node, dict):
        kids = node.get("conditions")
        if kids:
            for k in kids:
                _all_leaves(k, acc)
        elif node.get("field"):
            acc.append(node)
    return acc


# --------------------------------------------------------------- a flag that says is_false (2026-12-22)
def test_a_negated_flag_survives_this_converter_too():
    tree = {"operator": "AND", "conditions": [
        {"id": "h", "field": "has_position", "comparison": "is_false"}]}
    out = tree_to_ruleset_json(tree, "enter", "n")
    trig, = out["ruleset"]["rules"][0]["triggers"].values()
    assert trig["event_type"] == "has_no_position"
    stored = {"ruleset": {"rules": [{"triggers": {
        "t": {"event_type": "has_position", "operator": "is_false"}}}]}}
    leaf, = ruleset_json_to_tree(stored, "enter")["conditions"][0]["conditions"]
    assert (leaf["field"], leaf["comparison"]) == ("has_position", "is_false")


def test_a_negated_flag_with_no_opposite_is_refused_by_this_converter():
    import pytest
    with pytest.raises(ValueError, match="bullish"):
        tree_to_ruleset_json({"id": "b", "field": "bullish", "comparison": "is_false"}, "enter", "n")


def test_the_backtest_seeds_the_triggers_the_live_export_writes():
    """A ruleset saying "not held": the rows the ENGINE runs and the rows a deploy writes."""
    import pytest
    from sqlmodel import SQLModel
    from ba2_common.core import db as ba2db
    from ba2_common.core.rules_convert import trade_rules_to_live_export
    from ba2_common.core.types import AnalysisUseCase
    from app.services.backtest.default_rulesets import seed_ruleset_from_rules

    def rules(field):
        return [{"id": "r", "name": "r", "actions": [{"action_type": "close"}], "conditions": {
            "type": "AND", "conditions": [{"id": "h", "field": field, "op": "is_false"}]}}]

    ba2db.configure_db_threadlocal(":memory:")
    try:
        SQLModel.metadata.create_all(ba2db.get_engine())
        seeded = seed_ruleset_from_rules(rules("has_position"), AnalysisUseCase.OPEN_POSITIONS)
        (rule,) = ba2db.ruleset_event_actions(seeded)
        live = trade_rules_to_live_export([], rules("has_position"))["rulesets"][0]["rules"][0]
        assert rule.triggers == live["triggers"] == {"cond_0": {"event_type": "has_no_position"}}
        with pytest.raises(ValueError, match="bearish"):
            seed_ruleset_from_rules(rules("bearish"), AnalysisUseCase.OPEN_POSITIONS)
    finally:
        ba2db.clear_threadlocal_db()


def test_the_html_report_does_not_print_a_negated_flag_as_the_flag():
    from app.services.backtest.html_export import _fmt_condition_leaf
    assert _fmt_condition_leaf({"field": "has_position", "comparison": "is_false"}) == "NOT has_position"
    assert _fmt_condition_leaf({"field": "has_position", "comparison": "is_true"}) == "has_position"

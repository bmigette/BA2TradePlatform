"""The share cap travels from the rule's structure_share leaf to the sizing candidate.

rule leaf (``structure_share < X``) -> ``TradeActionEvaluator._create_trade_action`` ->
``BuyAction.share_cap_pct`` -> ``trade_cycle.fired_entry_share_cap`` -> ``build_entry_candidate`` ->
``candidate.data["member_share_cap"]`` -> ``TradeRiskManagement._calculate_order_quantities``.
Both runtimes (TradeManager, daily_engine, decision_pass) call the last two shared functions.
"""
from types import SimpleNamespace

import pytest

from ba2_trade_platform.core.TradeActionEvaluator import TradeActionEvaluator
from ba2_trade_platform.core.TradeActions import BuyAction
from ba2_trade_platform.core.types import ExpertActionType, OrderRecommendation
from ba2_common.core.entry_tag import MEMBER_SHARE_CAP_KEY, member_share_cap_of
from ba2_common.core.trade_cycle import build_entry_candidate, fired_entry_share_cap


def _event_action(*triggers):
    return SimpleNamespace(
        name="r", id=1,
        triggers={f"t{i}": t for i, t in enumerate(triggers)}, actions={})


def _buy(ev, rec, event_action, **cfg):
    return ev._create_trade_action(
        ExpertActionType.BUY, {"action_type": "buy", "entry_tag": 15, **cfg}, "AAPL",
        OrderRecommendation.BUY, None, rec, event_action=event_action)


def test_the_rules_share_leaf_reaches_the_buy_action(mock_account, sample_recommendation):
    ev = TradeActionEvaluator(account=mock_account)
    ea = _event_action({"event_type": "bullish"},
                       {"event_type": "structure_share", "operator": "<", "value": 40.0})
    action = _buy(ev, sample_recommendation, ea)
    assert isinstance(action, BuyAction) and action.entry_tag == 15 and action.share_cap_pct == 40.0


def test_a_rule_without_the_leaf_builds_the_buy_exactly_as_before(mock_account, sample_recommendation):
    ev = TradeActionEvaluator(account=mock_account)
    for ea in (None, _event_action({"event_type": "bullish"})):
        action = _buy(ev, sample_recommendation, ea)
        assert action.share_cap_pct is None
    untagged = ev._create_trade_action(ExpertActionType.BUY, {"action_type": "buy"}, "AAPL",
                                       OrderRecommendation.BUY, None, sample_recommendation,
                                       event_action=_event_action({"event_type": "bullish"}))
    assert untagged.share_cap_pct is None and untagged.entry_tag is None


def test_a_leaf_that_is_not_an_upper_bound_is_refused(mock_account, sample_recommendation):
    """``structure_share > 40`` cannot be kept as a cap: it raises ValueError (never read as another cap).
    Under BA2_ERROR_MODE=enforce the evaluator lets it propagate to the engine's per-symbol handler,
    which logs it and stages no candidate; otherwise it becomes an error summary and the rule does not fire."""
    ev = TradeActionEvaluator(account=mock_account)
    ea = _event_action({"event_type": "structure_share", "operator": ">", "value": 40.0})
    with pytest.raises(ValueError, match="upper bound"):
        _buy(ev, sample_recommendation, ea)
    assert not ev.trade_actions


def test_a_cap_needs_a_member_tag(mock_account, sample_recommendation):
    with pytest.raises(ValueError, match="entry_tag"):
        BuyAction("AAPL", mock_account, OrderRecommendation.BUY, None, sample_recommendation,
                  share_cap_pct=40.0)


@pytest.mark.parametrize("bad", [0, -5, 101, float("nan"), True, "40"])
def test_a_bad_cap_is_refused(mock_account, sample_recommendation, bad):
    with pytest.raises(ValueError, match="share cap"):
        BuyAction("AAPL", mock_account, OrderRecommendation.BUY, None, sample_recommendation,
                  entry_tag=15, share_cap_pct=bad)


def test_fired_entry_share_cap_and_the_candidate(mock_account, sample_recommendation):
    capped = BuyAction("AAPL", mock_account, OrderRecommendation.BUY, None, sample_recommendation,
                       lot_size=100, entry_tag=15, share_cap_pct=40.0)
    plain = BuyAction("AAPL", mock_account, OrderRecommendation.BUY, None, sample_recommendation)
    assert fired_entry_share_cap(SimpleNamespace(trade_actions=[capped])) == (15, 40.0)
    assert fired_entry_share_cap(SimpleNamespace(trade_actions=[plain])) is None
    assert fired_entry_share_cap(SimpleNamespace(trade_actions=[])) is None
    cand = build_entry_candidate(sample_recommendation, 1, lot_size=100, share_cap=(15, 40.0))
    assert member_share_cap_of(cand) == (15, 40.0) and cand.data["lot_size"] == 100
    assert cand.data[MEMBER_SHARE_CAP_KEY] == {"entry_tag": 15, "pct": 40.0}


def test_a_candidate_without_a_cap_is_built_exactly_as_before(sample_recommendation):
    before = build_entry_candidate(sample_recommendation, 1, lot_size=100)
    assert member_share_cap_of(before) is None
    assert MEMBER_SHARE_CAP_KEY not in (before.data or {})
    assert build_entry_candidate(sample_recommendation, 1, share_cap=None).data == \
        build_entry_candidate(sample_recommendation, 1).data


def test_a_corrupt_cap_on_a_candidate_raises_never_reads_as_no_cap():
    bad = SimpleNamespace(data={MEMBER_SHARE_CAP_KEY: {"entry_tag": 15}})
    with pytest.raises(ValueError):
        member_share_cap_of(bad)

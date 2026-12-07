"""LIVE: the stock member's share cap holds through the real enter loop (TradeManager).

Same harness as ``tests/test_funded_entry_lot_size.py`` (file-backed DB, the real
``AccountInterface.submit_order``, only the broker call doubled), three same-cycle covered-call-style
candidates. The rule-time ``structure_share`` condition is forced True (it needs the option risk manager
and cannot see same-cycle stock candidates anyway -- that is the point), and the share book is stubbed
empty; what is under test is the live path: leaf -> BuyAction -> candidate -> the shared sizing loop.
"""
from __future__ import annotations

import pytest

from ba2_common.core import OptionRiskManagement as orm
from ba2_common.core.TradeConditions import StructureShareCondition
from ba2_common.core.types import (AnalysisUseCase, ExpertActionType, OrderRecommendation,
                                   OrderType)

from tests import factories
from tests.test_funded_entry_loop import (  # noqa: F401  (file_db is a fixture)
    FROZEN_NOW, _EnterExpert, _FundedEntryAccount, _orders, _run_enter, file_db)

CC = 15


def _scenario(cap_pct):
    acct_def = factories.create_account_definition(provider="MockAccount")
    rs = factories.create_ruleset(name="enter-cc", subtype=AnalysisUseCase.ENTER_MARKET)
    triggers = {"trigger_0": {"event_type": "bullish"}}
    if cap_pct is not None:
        triggers["trigger_1"] = {"event_type": "structure_share", "operator": "<", "value": cap_pct}
    ea = factories.create_event_action(
        name="buy-cc", subtype=AnalysisUseCase.ENTER_MARKET, triggers=triggers,
        actions={"action_0": {"action_type": ExpertActionType.BUY.value, "lot_size": 100,
                              "entry_tag": CC}})
    factories.link_rule_to_ruleset(rs.id, ea.id, 0)
    inst = factories.create_expert_instance(
        account_id=acct_def.id, expert="_EnterExpert", virtual_equity_pct=100.0,
        enter_market_ruleset_id=rs.id)
    expert = _EnterExpert(inst.id)
    expert.save_settings({
        "allow_automated_trade_opening": (True, "bool"), "enable_buy": (True, "bool"),
        "enable_sell": (False, "bool"),
        "max_virtual_equity_per_instrument_percent": (20.0, "float")})
    for sym, profit in (("AAPL", 30.0), ("MSFT", 20.0), ("GOOGL", 10.0)):
        factories.create_recommendation(
            instance_id=inst.id, symbol=sym, recommended_action=OrderRecommendation.BUY,
            expected_profit_percent=profit, price_at_date=100.0, confidence=90.0,
            created_at=FROZEN_NOW)
    return acct_def, inst, expert


def _run(file_db, monkeypatch, cap_pct):
    monkeypatch.setattr(StructureShareCondition, "evaluate", lambda self: True)
    monkeypatch.setattr(orm, "sleeve_structures", lambda eid: ([], []), raising=False)
    monkeypatch.setattr(orm, "sleeve_equity", lambda account, eid: 100_000.0, raising=False)
    monkeypatch.setattr(orm, "_live_transactions", lambda eid: None, raising=False)
    monkeypatch.setattr(orm, "assigned_stock_lots", lambda eid: [], raising=False)
    monkeypatch.setattr(orm, "member_stock_lots", lambda eid: [], raising=False)
    acct, inst, expert = _scenario(cap_pct)
    account = _FundedEntryAccount(acct.id, probe=file_db)
    _run_enter(expert, account, inst.id)
    return {s["symbol"]: s["quantity"] for s in account.submits}


def test_three_same_cycle_candidates_stop_at_the_members_cap(file_db, monkeypatch):
    """Each could take 20% ($20k = 200 shares at $100); a 30% cap funds the best fully, the next at
    the $10k left (100 shares, one lot), and refuses the third."""
    submits = _run(file_db, monkeypatch, cap_pct=30.0)
    assert submits == {"AAPL": 200, "MSFT": 100}, submits


def test_a_rule_without_the_leaf_is_sized_exactly_as_before(file_db, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the share book was read for a rule without a structure_share leaf")
    monkeypatch.setattr(orm, "member_share_snapshot", boom, raising=False)
    submits = _run(file_db, monkeypatch, cap_pct=None)
    assert submits == {"AAPL": 200, "MSFT": 200, "GOOGL": 200}, submits

"""The two engine hooks tools/live_vs_backtest.py uses: a live ruleset seeded VERBATIM, and entries restricted per
session to the symbols the live instance analysed (open positions still managed)."""
from datetime import datetime

from app.services.backtest.daily_engine import DailyBacktestEngine


def _engine(config, universe, monkeypatch):
    import app.services.backtest.daily_engine as de
    monkeypatch.setattr(de, "resolve_universe", lambda as_of, cfg, price: list(universe))
    e = DailyBacktestEngine.__new__(DailyBacktestEngine)
    e.config, e._screener_runtime, e._suspension_noted = config, None, set()
    e.price = type("P", (), {"is_intraday": False})()
    return e


def test_entries_are_limited_to_the_symbols_live_analysed_that_session(monkeypatch):
    e = _engine({"entry_symbols_by_date": {"2026-09-09": ["ANAB", "NX"]}}, ["ANAB", "NX", "AAPL"], monkeypatch)
    uni, entry = e._bar_universes(datetime(2026, 9, 9, 13, 50))
    assert uni == ["ANAB", "NX", "AAPL"] and entry == ["ANAB", "NX"]
    uni, entry = e._bar_universes(datetime(2026, 9, 10, 13, 50))      # live analysed nothing that session
    assert uni == ["ANAB", "NX", "AAPL"] and entry == []


def test_without_the_key_the_entry_universe_is_unchanged(monkeypatch):
    e = _engine({}, ["ANAB", "AAPL"], monkeypatch)
    assert e._bar_universes(datetime(2026, 9, 9))[1] == ["ANAB", "AAPL"]


def test_a_live_ruleset_is_seeded_verbatim_in_link_order():
    from ba2_common.core.db import get_db
    from ba2_common.core.models import EventAction, Ruleset, RulesetEventActionLink
    from ba2_common.core.types import AnalysisUseCase
    from sqlmodel import Session, select

    from app.services.backtest.backtest_db import backtest_trading_db
    from app.services.backtest.default_rulesets import seed_ruleset_verbatim

    spec = {"name": "live-enter", "description": "from prod", "event_actions": [
        {"name": "tier-1", "triggers": {"has_position": {"type": "has_position", "value": False}},
         "actions": {"buy": {"action_type": "buy"}}, "extra_parameters": {}, "continue_processing": False},
        {"name": "tier-2", "triggers": '{"confidence": {"type": "confidence", "operator": ">=", "value": 60}}',
         "actions": '{"buy": {"action_type": "buy"}}', "extra_parameters": None, "continue_processing": True},
    ]}
    with backtest_trading_db("live-verbatim-test"):
        rid = seed_ruleset_verbatim(spec, AnalysisUseCase.ENTER_MARKET)
        with Session(get_db().bind) as s:
            rs = s.get(Ruleset, rid)
            links = s.exec(select(RulesetEventActionLink).where(RulesetEventActionLink.ruleset_id == rid)
                           .order_by(RulesetEventActionLink.order_index)).all()
            eas = [s.get(EventAction, l.eventaction_id) for l in links]
            assert rs.name == "live-enter" and [ea.name for ea in eas] == ["tier-1", "tier-2"]
            assert eas[0].triggers == spec["event_actions"][0]["triggers"]
            assert eas[1].triggers == {"confidence": {"type": "confidence", "operator": ">=", "value": 60}}
            assert eas[1].continue_processing is True and eas[1].extra_parameters == {}
            assert all(ea.subtype == AnalysisUseCase.ENTER_MARKET for ea in eas)

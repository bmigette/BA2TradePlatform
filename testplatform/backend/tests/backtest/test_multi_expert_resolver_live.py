"""Multi-expert member resolver: a LIVE instance read read-only from its trade DB (plan Task 8).

Every test builds its own tiny "live" trade DB under ``tmp_path``; no test opens a real trade DB."""
import hashlib
import os
import stat

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

from ba2_common.core.models import (AccountDefinition, EventAction, ExpertInstance, ExpertSetting, Ruleset,
                                    RulesetEventActionLink)
from ba2_common.core.types import AnalysisUseCase, ExpertEventRuleType

from tests.backtest.test_multi_expert_spec import _spec


def _live_db(tmp_path, *, with_ruleset=True, cls="FMPRating", extra_settings=(), enabled=True,
             enter_actions=None, open_actions=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "live.sqlite"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        s.add(AccountDefinition(id=1, name="acct", provider="alpaca", description=None))
        rid = open_rid = None
        if with_ruleset:
            rs = Ruleset(name="live-enter", subtype=AnalysisUseCase.ENTER_MARKET)
            s.add(rs)
            s.flush()
            rid = rs.id
            for order_index, name in ((1, "second"), (0, "first")):
                ea = EventAction(type=ExpertEventRuleType.TRADING_RECOMMENDATION_RULE,
                                 subtype=AnalysisUseCase.ENTER_MARKET, name=name,
                                 triggers={"b": {"event_type": "bullish"}},
                                 actions=enter_actions or {"a": {"action_type": "buy"}})
                s.add(ea)
                s.flush()
                s.add(RulesetEventActionLink(ruleset_id=rid, eventaction_id=ea.id, order_index=order_index))
        if open_actions is not None:
            ors = Ruleset(name="live-open", subtype=AnalysisUseCase.OPEN_POSITIONS)
            s.add(ors)
            s.flush()
            open_rid = ors.id
            ea = EventAction(type=ExpertEventRuleType.TRADING_RECOMMENDATION_RULE,
                             subtype=AnalysisUseCase.OPEN_POSITIONS, name="exit",
                             triggers={"b": {"event_type": "bearish"}}, actions=open_actions)
            s.add(ea)
            s.flush()
            s.add(RulesetEventActionLink(ruleset_id=open_rid, eventaction_id=ea.id, order_index=0))
        s.add(ExpertInstance(id=5, account_id=1, expert=cls, enabled=enabled, priority=4, virtual_equity_pct=30.0,
                             enter_market_ruleset_id=rid, open_positions_ruleset_id=open_rid))
        s.add(ExpertSetting(instance_id=5, key="enabled_instruments", value_json={"MSFT": {}, "AAPL": {}},
                            value_str=None, value_float=None))
        s.add(ExpertSetting(instance_id=5, key="max_virtual_equity_per_instrument_percent", value_float=12.5,
                            value_str=None))
        for row in extra_settings:
            s.add(ExpertSetting(instance_id=5, **{"value_str": None, "value_float": None, **row}))
        s.commit()
    eng.dispose()
    return str(path)


def _digest(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def test_a_live_instance_is_read_with_its_rows_and_ordered_rules(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, extra_settings=[{"key": "use_atr_stop", "value_json": "1"}])
    before = _digest(db)
    os.chmod(db, stat.S_IREAD)                      # the read must never need write access
    try:
        rec = read_live_instance(db, 5)
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert _digest(db) == before                    # not one byte written
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live.sqlite"]     # no journal / wal / shm left
    assert rec["class_name"] == "FMPRating" and rec["live_priority"] == 4
    assert rec["live_virtual_equity_pct"] == 30.0 and rec["live_enabled"] is True
    assert [r["name"] for r in rec["enter_ruleset"]["rules"]] == ["first", "second"]
    assert [r["order_index"] for r in rec["enter_ruleset"]["rules"]] == [0, 1]
    assert rec["open_positions_ruleset"] is None
    assert {r["key"] for r in rec["setting_rows"]} == {"enabled_instruments", "use_atr_stop",
                                                       "max_virtual_equity_per_instrument_percent"}
    # the legacy bool spelling "1" travels verbatim and reads True through the shared reader (coerce_bool)
    assert rec["decoded"]["use_atr_stop"] is True
    assert [r for r in rec["setting_rows"] if r["key"] == "use_atr_stop"][0]["value_json"] == "1"


def test_the_record_is_a_snapshot_not_a_view_of_the_db(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    rec = read_live_instance(_live_db(tmp_path), 5)
    row = [r for r in rec["setting_rows"] if r["key"] == "enabled_instruments"][0]
    row["value_json"]["NVDA"] = {}
    assert "NVDA" not in rec["decoded"]["enabled_instruments"]          # rows and decoded do not alias


def test_a_missing_db_file_refuses_and_is_not_created(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="no such trade DB"):
        read_live_instance(str(tmp_path / "nope.sqlite"), 5)
    assert not (tmp_path / "nope.sqlite").exists()


def test_a_missing_instance_or_ruleset_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="instance 6"):
        read_live_instance(_live_db(tmp_path), 6)
    with pytest.raises(MultiExpertRefused, match="enter"):
        read_live_instance(_live_db(tmp_path / "b", with_ruleset=False), 5)


def test_an_unknown_class_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="TradingAgents"):
        read_live_instance(_live_db(tmp_path, cls="TradingAgents"), 5)


def test_an_unreadable_bool_setting_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, extra_settings=[{"key": "use_atr_stop", "value_json": "maybe"}])
    with pytest.raises(MultiExpertRefused, match="use_atr_stop"):
        read_live_instance(db, 5)


def test_a_live_screener_factorranker_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker",
                  extra_settings=[{"key": "universe_source", "value_str": "screener"}])
    with pytest.raises(MultiExpertRefused, match="screener"):
        read_live_instance(db, 5)


def test_a_factorranker_switched_to_screener_by_selection_method_refuses(tmp_path):
    """FactorRanker's own precedence: an explicit instrument_selection_method static/screener beats universe_source."""
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker",
                  extra_settings=[{"key": "universe_source", "value_str": "static"},
                                  {"key": "instrument_selection_method", "value_str": "screener"}])
    with pytest.raises(MultiExpertRefused, match="screener"):
        read_live_instance(db, 5)


def test_a_static_factorranker_without_an_enter_ruleset_is_read(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker", with_ruleset=False,
                  extra_settings=[{"key": "universe_source", "value_str": "static"},
                                  {"key": "instrument_selection_method", "value_str": "expert"}])
    rec = read_live_instance(db, 5)
    assert rec["enter_ruleset"] is None and rec["class_name"] == "FactorRanker"


@pytest.mark.parametrize("method", ["screener", "dynamic"])
def test_a_classic_member_whose_live_universe_is_not_its_static_list_refuses(tmp_path, method):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, extra_settings=[{"key": "instrument_selection_method", "value_str": method}])
    with pytest.raises(MultiExpertRefused, match=f"instrument_selection_method.*{method}"):
        read_live_instance(db, 5)


def _live_spec(db, **run_over):
    from app.services.backtest.multi_expert import parse_spec
    raw = _spec()
    raw["members"][1]["source"] = {"live": {"db": db, "instance_id": 5}}
    raw["run"].update(run_over)
    return parse_spec(raw)


def test_resolve_live_member_builds_a_single_expert_config_on_the_spec_window(tmp_path):
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path, enabled=False)
    spec = _live_spec(db)
    m = resolve_live_member(spec, spec.members[1])
    assert m.class_name == "FMPRating" and m.symbols == ("AAPL", "MSFT") and m.uses_options is False
    cfg = m.config
    assert (cfg["start_date"], cfg["end_date"]) == ("2025-01-02", "2025-06-30")
    assert cfg["enabled_instruments"] == ["AAPL", "MSFT"]
    assert cfg["experts"] == [{"class": "FMPRating", "settings": {}}]
    assert cfg["execution_interval"] == "5min" and cfg["seed"] == 42
    assert cfg["ohlcv_history_source"] == "alpaca" and cfg["estimates_source"] == "fmp"
    assert cfg["account_settings"] == spec.run["account_settings"]
    assert cfg["account_settings"] is not spec.run["account_settings"]
    assert isinstance(cfg["warmup_days"], int) and cfg["warmup_days"] > 0
    assert m.live["instance_id"] == 5 and m.live["enter_ruleset"]["rules"][0]["name"] == "first"
    notes = " | ".join(m.notes)
    assert "TODAY's settings" in notes and "DISABLED" in notes and "priority" in notes


def test_an_option_member_without_option_data_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, resolve_live_member
    db = _live_db(tmp_path, enter_actions={"a": {"action_type": "sell_cash_secured_put"}})
    spec = _live_spec(db)
    with pytest.raises(MultiExpertRefused, match="option data"):
        resolve_live_member(spec, spec.members[1])


def test_an_option_exit_rule_marks_the_member_as_options_and_carries_the_run_option_keys(tmp_path):
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path, open_actions={"c": {"type": "sell_covered_call"}})
    spec = _live_spec(db, options_cache_db="C:/opt/cache.sqlite")
    m = resolve_live_member(spec, spec.members[1])
    assert m.uses_options is True and m.config["options_cache_db"] == "C:/opt/cache.sqlite"


def test_an_empty_live_universe_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, resolve_live_member
    db = _live_db(tmp_path / "e")
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        c.exec_driver_sql("UPDATE expertsetting SET value_json='{}' WHERE key='enabled_instruments'")
    eng.dispose()
    spec = _live_spec(db)
    with pytest.raises(MultiExpertRefused, match="empty"):
        resolve_live_member(spec, spec.members[1])


def test_a_backtest_source_is_not_a_live_member(tmp_path):
    from app.services.backtest.multi_expert import resolve_live_member
    spec = _live_spec(_live_db(tmp_path))
    with pytest.raises(ValueError, match="live"):
        resolve_live_member(spec, spec.members[0])


def test_the_resolver_engine_cannot_write(tmp_path):
    from pathlib import Path

    from sqlalchemy.exc import OperationalError

    from app.services.backtest.multi_expert import _read_only_engine
    db = _live_db(tmp_path)
    before = _digest(db)
    eng = _read_only_engine(Path(db))
    try:
        with pytest.raises(OperationalError, match="readonly|read-only|query_only"):
            with eng.begin() as c:
                c.exec_driver_sql("UPDATE expertinstance SET priority = 9 WHERE id = 5")
        with pytest.raises(OperationalError):
            with eng.begin() as c:
                c.exec_driver_sql("CREATE TABLE x (a INTEGER)")
    finally:
        eng.dispose()
    assert _digest(db) == before

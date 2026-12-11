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


def test_a_live_screener_factorranker_is_read_as_a_screener_member(tmp_path):
    """Plan Task 11b: a screener-universe FactorRanker is replayed (its universe is rebuilt from the metric store by
    ``resolve_live_member``); the record says which universe method it has."""
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker",
                  extra_settings=[{"key": "universe_source", "value_str": "screener"}])
    assert read_live_instance(db, 5)["universe_method"] == "screener"


def test_a_factorranker_switched_to_screener_by_selection_method_is_a_screener_member(tmp_path):
    """FactorRanker's own precedence: an explicit instrument_selection_method static/screener beats universe_source."""
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker",
                  extra_settings=[{"key": "universe_source", "value_str": "static"},
                                  {"key": "instrument_selection_method", "value_str": "screener"}])
    assert read_live_instance(db, 5)["universe_method"] == "screener"


def test_a_static_factorranker_without_an_enter_ruleset_is_read(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker", with_ruleset=False,
                  extra_settings=[{"key": "universe_source", "value_str": "static"},
                                  {"key": "instrument_selection_method", "value_str": "expert"}])
    rec = read_live_instance(db, 5)
    assert rec["enter_ruleset"] is None and rec["class_name"] == "FactorRanker"


def test_a_classic_screener_member_is_read_as_a_screener_member(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path, extra_settings=[{"key": "instrument_selection_method", "value_str": "screener"}])
    assert read_live_instance(db, 5)["universe_method"] == "screener"
    assert read_live_instance(_live_db(tmp_path / "s"), 5)["universe_method"] == "static"


@pytest.mark.parametrize("cls,method,why", [("FMPRating", "dynamic", "AI"),
                                            ("FMPSenateTraderCopy", "expert", "PRELOADED universe")])
def test_a_classic_member_whose_live_universe_cannot_be_replayed_refuses(tmp_path, cls, method, why):
    """``dynamic`` (an LLM picks the symbols) and ``expert`` (the class surfaces its own names from its feed) have no
    point-in-time reproduction: refused, saying why."""
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, cls=cls, extra_settings=[{"key": "instrument_selection_method", "value_str": method}])
    with pytest.raises(MultiExpertRefused, match=f"instrument_selection_method is '{method}'.*{why}"):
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


@pytest.mark.parametrize("rows,noted", [((), True),
                                        (({"key": "allow_automated_trade_opening", "value_json": False},), True),
                                        (({"key": "allow_automated_trade_opening", "value_json": True},), False)])
def test_a_live_member_without_automated_entries_says_it_only_manages(tmp_path, rows, noted):
    """Live: a classic instance whose allow_automated_trade_opening is off (absent = the interface default, False)
    places no entries. The replay matches that, and says so in the member's notes (never silently)."""
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path, extra_settings=rows)
    spec = _live_spec(db)
    notes = " | ".join(resolve_live_member(spec, spec.members[1]).notes)
    assert ("entries disabled on the live instance" in notes) is noted
    if noted:
        assert "only manage positions" in notes and "allow_automated_trade_opening" in notes


def test_a_bypass_live_member_gets_no_entries_disabled_note(tmp_path):
    """A bypass expert (FactorRanker) never reads allow_automated_trade_opening (live or backtest): no note."""
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path, cls="FactorRanker", with_ruleset=False,
                  extra_settings=[{"key": "universe_source", "value_str": "static"},
                                  {"key": "instrument_selection_method", "value_str": "expert"}])
    spec = _live_spec(db)
    notes = " | ".join(resolve_live_member(spec, spec.members[1]).notes)
    assert "entries disabled" not in notes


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


# ---------------------------------------------------------------------------------------------------------------------
# Task 8b: the read goes through a temp SNAPSHOT (live DBs run in WAL mode and are open), and credentials never travel.
# ---------------------------------------------------------------------------------------------------------------------

def _listing(directory):
    """Names + sizes of every file, plus the main file's mtime: what the read must never change."""
    out = sorted((p.name, p.stat().st_size) for p in directory.iterdir())
    return out, (directory / "live.sqlite").stat().st_mtime_ns


@pytest.fixture
def snapshot_tmp(tmp_path, monkeypatch):
    """Route tempfile.mkdtemp into a watched dir so a test can prove the snapshot dir is removed afterwards."""
    import tempfile
    root = tmp_path / "snapshots"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def test_an_open_wal_db_is_read_from_a_snapshot_of_its_committed_state(tmp_path, snapshot_tmp):
    import sqlite3

    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path / "live")
    writer = sqlite3.connect(db)                    # the running app: WAL mode, frames never checkpointed
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE expertinstance SET priority = 7 WHERE id = 5")
        writer.commit()                             # committed, but only in the -wal file
        writer.execute("UPDATE expertinstance SET priority = 9 WHERE id = 5")   # open, uncommitted transaction
        assert (tmp_path / "live" / "live.sqlite-wal").stat().st_size > 0
        assert (tmp_path / "live" / "live.sqlite-shm").exists()          # the online-backup path, not the raw copy
        before = _listing(tmp_path / "live")
        rec = read_live_instance(db, 5)
        assert _listing(tmp_path / "live") == before                      # no file gained, lost or grown
    finally:
        writer.rollback()
        writer.close()
    assert rec["live_priority"] == 7                # the committed WAL frame, never the open transaction
    assert list(snapshot_tmp.iterdir()) == []       # the snapshot dir is gone


def test_a_closed_wal_db_gains_no_wal_or_shm_files(tmp_path, snapshot_tmp):
    """A cleanly closed WAL DB has no -wal/-shm; a mode=ro open would CREATE both next to it (SQLite 3.49)."""
    import sqlite3

    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path / "live")
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    con.execute("UPDATE expertinstance SET priority = 6 WHERE id = 5")
    con.commit()
    con.close()
    before = _listing(tmp_path / "live")
    assert [name for name, _ in before[0]] == ["live.sqlite"]
    rec = read_live_instance(db, 5)
    assert _listing(tmp_path / "live") == before
    assert rec["live_priority"] == 6
    assert list(snapshot_tmp.iterdir()) == []


def test_a_refusal_inside_the_read_still_removes_the_snapshot(tmp_path, snapshot_tmp):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="instance 6"):
        read_live_instance(_live_db(tmp_path / "live"), 6)
    assert list(snapshot_tmp.iterdir()) == []


def test_a_missing_db_is_refused_before_any_snapshot(tmp_path, snapshot_tmp):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="no such trade DB"):
        read_live_instance(str(tmp_path / "nope.sqlite"), 5)
    assert list(snapshot_tmp.iterdir()) == []
    assert not (tmp_path / "nope.sqlite").exists()


def test_credential_like_settings_never_travel(tmp_path):
    from app.services.backtest.multi_expert import resolve_live_member
    secret = "sk-DO-NOT-LEAK-4242"
    db = _live_db(tmp_path, extra_settings=[{"key": "some_api_key", "value_str": secret},
                                            {"key": "Broker_Password", "value_str": secret},
                                            {"key": "oauth_TOKEN", "value_json": {"t": secret}}])
    spec = _live_spec(db)
    rm = resolve_live_member(spec, spec.members[1])
    keys = {r["key"] for r in rm.live["setting_rows"]}
    assert keys == {"enabled_instruments", "max_virtual_equity_per_instrument_percent"}
    assert not {"some_api_key", "Broker_Password", "oauth_TOKEN"} & set(rm.live["decoded"])
    assert secret not in repr(rm.live) and secret not in repr(rm.config) and secret not in repr(rm.notes)
    dropped = [n for n in rm.notes if "credential-like" in n]
    assert len(dropped) == 1 and "dropped 3 credential-like setting(s)" in dropped[0]
    assert all(k in dropped[0] for k in ("some_api_key", "Broker_Password", "oauth_TOKEN"))


def test_a_db_that_keeps_changing_under_the_raw_copy_is_refused(tmp_path, snapshot_tmp, monkeypatch):
    import itertools

    from app.services.backtest import multi_expert as M
    db = _live_db(tmp_path / "live")
    before = _listing(tmp_path / "live")
    real = M._files_state
    tick = itertools.count()
    monkeypatch.setattr(M, "_files_state", lambda src: real(src) + (next(tick),))   # every look sees a change
    with pytest.raises(M.MultiExpertRefused, match="kept changing"):
        M.read_live_instance(db, 5)
    assert _listing(tmp_path / "live") == before
    assert list(snapshot_tmp.iterdir()) == []


@pytest.mark.parametrize("key,dropped", [
    ("token_budget", False), ("max_tokens", False), ("tokenizer", False), ("secret_sauce_weight", False),
    ("stocktwits_oauth_token", True), ("token", True), ("finnhub_api_key", True), ("APIKEY", True),
    ("client_secret", True), ("broker_passwd", True), ("credentials", True), ("credential", True)])
def test_the_credential_match_is_the_key_ending_not_a_substring(key, dropped):
    from app.services.backtest.multi_expert import _CREDENTIAL_KEY
    assert bool(_CREDENTIAL_KEY.search(key)) is dropped


def test_a_setting_that_merely_mentions_token_travels(tmp_path):
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path, extra_settings=[{"key": "token_budget", "value_float": 4000.0},
                                            {"key": "stocktwits_oauth_token", "value_str": "sk-NOPE"}])
    spec = _live_spec(db)
    rm = resolve_live_member(spec, spec.members[1])
    keys = {r["key"] for r in rm.live["setting_rows"]}
    assert "token_budget" in keys and "stocktwits_oauth_token" not in keys
    assert "sk-NOPE" not in repr(rm.live)


def test_a_locked_db_file_refuses_naming_the_path(tmp_path, snapshot_tmp, monkeypatch):
    """Windows: the app's lock makes the raw copy raise PermissionError; that is a refusal, never a raw exception."""
    import shutil

    from app.services.backtest import multi_expert as M
    db = _live_db(tmp_path / "live")

    def locked(src, dst, *a, **k):
        raise PermissionError(13, "The process cannot access the file", str(src))
    monkeypatch.setattr(shutil, "copyfile", locked)
    with pytest.raises(M.MultiExpertRefused, match="cannot copy .*live.sqlite.*PermissionError"):
        M.read_live_instance(db, 5)
    assert list(snapshot_tmp.iterdir()) == []

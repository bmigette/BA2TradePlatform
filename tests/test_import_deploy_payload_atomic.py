"""``tools/import_deploy_payload.py``: a row is deployed completely, or not at all.

Found 2026-12-21 (review 5-grid): the tool created the new rulesets and pointed the live instance at
them, each step committing on its own, and only then ran a check that can refuse (a genome that ran
with the ATR stop, deployed without ``--use-atr``). The instance was left trading the NEW rules with
the OLD schedule, sizing and exits until somebody re-ran the tool.

Two properties, both against a real SQLite file:

* every row of the file is checked before the first write of the first row;
* whatever fails after the first write of a row -- at any step, a killed process included -- the whole
  database is what it was, and the tool says so.

Runs in the TRADE venv: the tool resolves the expert class through the live registry.
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TOOL = os.path.join(_ROOT, "tools", "import_deploy_payload.py")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@contextlib.contextmanager
def loaded_tool(db_path):
    """The tool module bound to a throwaway SQLite file with the live schema. Restores the process
    globals the tool changes at import (engine, environment, ``sys.path``)."""
    import ba2_common.core.db as ba2db
    import ba2_trade_platform.modules.experts  # noqa: F401 -- slow import, before the DB is switched
    from sqlmodel import SQLModel

    saved_file, saved_engine, saved_path = ba2db._db_file, ba2db._engine, list(sys.path)
    saved_env = {k: os.environ.get(k) for k in ("BA2_LIVE_DB", "BA2_REPO")}
    os.environ["BA2_LIVE_DB"], os.environ["BA2_REPO"] = db_path, _ROOT
    try:
        spec = importlib.util.spec_from_file_location("import_deploy_payload_atomic", _TOOL)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        SQLModel.metadata.create_all(ba2db.get_engine())
        yield module
    finally:
        sys.modules.pop("import_deploy_payload_atomic", None)
        with contextlib.suppress(Exception):
            ba2db.get_engine().dispose()
        for k, v in saved_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        ba2db._db_file, ba2db._engine = saved_file, saved_engine
        sys.path[:] = saved_path


@pytest.fixture
def tool(tmp_path):
    with loaded_tool(str(tmp_path / "live.sqlite")) as module:
        yield module


def dump(tool):
    """Every row of every table, read on a separate connection (what another process would see)."""
    con = sqlite3.connect(f"file:{tool.LIVE_DB}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {t: con.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall() for t in tables}
    finally:
        con.close()


def row(label, target, *, day="monday", time="10:00", atr=False, regime=False, confidence=70.0,
        **params):
    """One payload entry shaped like ``export_deploy_payload.py`` writes it."""
    return {
        "backtest_id": 7, "target_instance_id": target, "account_id": 1,
        "virtual_equity_pct": 10.0, "expert_name": "FMPRating", "label": label,
        "ruleset": {
            "entry_rules": [{
                "id": "in", "name": f"{label}-enter", "continue_processing": False,
                "conditions": {"operator": "AND", "type": "AND", "conditions": [
                    {"id": "b", "field": "bullish", "comparison": "is_true"},
                    {"id": "f", "field": "has_no_position", "comparison": "is_true"},
                    {"id": "c", "field": "confidence", "comparison": ">=", "value": confidence}]},
                "actions": [{"action_type": "buy"},
                            {"action_type": "adjust_stop_loss", "reference_value": "order_open_price",
                             "action_value": -8.0}]}],
            "exit_rules": [{
                "id": "out", "name": f"{label}-exit", "continue_processing": False,
                "conditions": {"operator": "AND", "type": "AND", "conditions": [
                    {"id": "d", "field": "days_opened", "comparison": ">", "value": 20.0}]},
                "actions": [{"action_type": "close"}]}]},
        "settings": {
            "settings": {"expert_params": {
                "use_atr_stop": atr, "regime_overlay_enabled": regime, "atr_multiplier": 3.5,
                "atr_period": 14, "risk_per_trade_pct": 2.5, "enable_buy": True,
                "enable_sell": False, "allow_automated_trade_opening": True,
                "allow_automated_trade_modification": True, "hold_assigned_stock": False,
                **params}},
            "universe": None, "execution_interval": "5min",
            "execution": {"run_schedule_override": {
                "days": {d: d == day for d in _DAYS}, "times": [time]}}},
    }


def run(tool, tmp_path, monkeypatch, rows, *flags):
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["import_deploy_payload.py", str(path), *flags])
    return tool.main()


def seed(tool, tmp_path, monkeypatch, capsys, label="old"):
    """An instance that already trades a deployed strategy: rulesets, settings, schedule, alias."""
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertInstance

    inst_id = add_instance(ExpertInstance(account_id=1, expert="FMPRating", alias="before",
                                          enabled=True, virtual_equity_pct=12.0, priority=4))
    assert run(tool, tmp_path, monkeypatch, [row(label, inst_id)]) == 0, capsys.readouterr().out
    capsys.readouterr()
    return inst_id


def instance(inst_id):
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import ExpertInstance
    return get_instance(ExpertInstance, inst_id)


# ================================================================ the refusal comes before the write
def test_a_row_that_needs_the_atr_flag_is_refused_with_nothing_written(
        tool, tmp_path, monkeypatch, capsys):
    """THE REPORTED DEFECT."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, atr=True, day="friday")]) == 1
    out = capsys.readouterr().out
    assert "FATAL: new:" in out and "--use-atr" in out and "NOTHING was written" in out
    assert dump(tool) == before


@pytest.mark.parametrize("break_it", [
    lambda r: r["settings"]["settings"]["expert_params"].update(regime_overlay_enabled=True),
    lambda r: r.update(target_instance_id=999),
    lambda r: r.update(expert_name="FMPEarningsDrift"),
    lambda r: r.update(target_instance_id=None, account_id=None),
    lambda r: r.update(priority="high"),
    lambda r: r["settings"].update(execution_interval=None),
    lambda r: r["settings"].update(universe={"mode": "screener", "screener_settings": {}}),
    lambda r: r["ruleset"]["exit_rules"][0]["conditions"].update(operator="NOT", type="NOT"),
], ids=["regime-flag", "no-such-instance", "other-expert", "new-without-account", "bad-priority",
        "no-clock", "incomplete-screener", "NOT-group"])
def test_a_bad_second_row_stops_the_file_before_the_first_row_is_written(
        tool, tmp_path, monkeypatch, capsys, break_it):
    a = seed(tool, tmp_path, monkeypatch, capsys, "old-a")
    b = seed(tool, tmp_path, monkeypatch, capsys, "old-b")
    before = dump(tool)
    bad = row("bad", b)
    break_it(bad)
    assert run(tool, tmp_path, monkeypatch, [row("good", a, day="friday"), bad]) == 1
    out = capsys.readouterr().out
    assert "FATAL: bad:" in out and "NOTHING was written" in out
    assert dump(tool) == before


def test_two_rows_onto_one_instance_are_refused(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("one", inst_id), row("two", inst_id)]) == 1
    assert "also the target of 'one'" in capsys.readouterr().out
    assert dump(tool) == before


# ======================================================================= a failure at every step
def _fail_after(monkeypatch, owner, name, exc=None):
    """``owner.name`` does its whole job, THEN raises: its own commit has already been asked for."""
    real = getattr(owner, name)

    def wrapped(*a, **kw):
        real(*a, **kw)
        raise exc if exc is not None else RuntimeError(f"injected after {name}")
    monkeypatch.setattr(owner, name, staticmethod(wrapped) if isinstance(owner, type) else wrapped)


def _fail_at_setting(monkeypatch, n, exc=None):
    """The ``n``-th setting written raises; the ones before it were each "committed"."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface as E

    real, seen = E._save_single_setting, []

    def wrapped(self, session, key, value, setting_type=None):
        seen.append(key)
        if len(seen) == n:
            raise exc if exc is not None else RuntimeError(f"injected at setting {n}")
        return real(self, session, key, value, setting_type)
    monkeypatch.setattr(E, "_save_single_setting", wrapped)


def _fail_at_commit(tool):
    from sqlalchemy import event

    def refuse(conn):
        raise RuntimeError("injected at commit")
    event.listen(tool._ba2_db.get_engine(), "commit", refuse)


STEPS = {
    "rulesets-imported": lambda t, mp: _fail_after(mp, t.RulesImporter, "import_multiple_rulesets"),
    "instance-repointed": lambda t, mp: _fail_after(mp, t, "update_instance"),
    "first-setting": lambda t, mp: _fail_at_setting(mp, 1),
    "mid-settings": lambda t, mp: _fail_at_setting(mp, 6),
    "commit": lambda t, mp: _fail_at_commit(t),
}


@pytest.mark.parametrize("step", STEPS)
def test_a_failure_at_any_step_leaves_an_existing_instance_exactly_as_it_was(
        tool, tmp_path, monkeypatch, capsys, step):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    STEPS[step](tool, monkeypatch)
    rc = run(tool, tmp_path, monkeypatch,
             [row("new", inst_id, day="friday", time="15:30", confidence=80.0)])
    out = capsys.readouterr().out
    assert dump(tool) == before
    assert rc == 1 and "FATAL: new:" in out and "injected" in out
    assert "ROLLED BACK" in out and "exactly its previous state" in out
    assert "deploy complete" not in out


@pytest.mark.parametrize("step", ["instance-created", *STEPS])
def test_a_failure_at_any_step_leaves_no_trace_of_a_new_instance(
        tool, tmp_path, monkeypatch, capsys, step):
    before = dump(tool)
    if step == "instance-created":
        _fail_after(monkeypatch, tool, "add_instance")
    else:
        STEPS[step](tool, monkeypatch)
    assert run(tool, tmp_path, monkeypatch, [row("new", None)]) == 1
    assert dump(tool) == before
    assert "no instance was created" in capsys.readouterr().out


def test_an_interrupted_write_is_rolled_back_and_still_interrupts(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    _fail_at_setting(monkeypatch, 4, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run(tool, tmp_path, monkeypatch, [row("new", inst_id, day="friday")])
    assert dump(tool) == before
    assert "ROLLED BACK" in capsys.readouterr().out


def test_the_first_row_stays_deployed_when_the_second_one_fails(tool, tmp_path, monkeypatch, capsys):
    """One transaction per ROW: the tool names what was deployed, rolled back and not attempted."""
    a, b, c = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "abc")
    real, calls = tool.update_instance, []

    def second_fails(inst):
        real(inst)
        calls.append(inst.id)
        if len(calls) == 2:
            raise RuntimeError("injected")
    monkeypatch.setattr(tool, "update_instance", second_fails)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row(n, i, day="friday") for n, i in
                                             (("new-a", a), ("new-b", b), ("new-c", c))]) == 1
    out = capsys.readouterr().out
    assert "rows deployed: ['new-a']; rolled back: 'new-b'; not attempted: ['new-c']" in out
    assert [instance(i).alias for i in (a, b, c)] == ["new-a", "old-b", "old-c"]
    after = dump(tool)
    for i in (b, c):
        assert ([r for r in after["expertsetting"] if r[1] == i]
                == [r for r in before["expertsetting"] if r[1] == i])


def test_a_killed_process_leaves_the_previous_state(tool, tmp_path, monkeypatch, capsys):
    """No handler runs when the process dies: only a real transaction survives this."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    payload = tmp_path / "kill.json"
    payload.write_text(json.dumps([row("new", inst_id, day="friday")]), encoding="utf-8")
    script = tmp_path / "kill.py"
    script.write_text(
        "import os, runpy, sys\n"
        "from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface as E\n"
        "real, seen = E._save_single_setting, []\n"
        "def die(self, session, key, value, setting_type=None):\n"
        "    real(self, session, key, value, setting_type)\n"
        "    seen.append(key)\n"
        "    if len(seen) == 5:\n"
        "        sys.stdout.flush(); os._exit(77)\n"
        "E._save_single_setting = die\n"
        f"sys.argv = ['import_deploy_payload.py', {str(payload)!r}]\n"
        f"runpy.run_path({_TOOL!r}, run_name='__main__')\n", encoding="utf-8")
    env = dict(os.environ, BA2_LIVE_DB=tool.LIVE_DB, BA2_REPO=_ROOT, PYTHONPATH=os.pathsep.join(
        [_ROOT] + [os.path.join(_ROOT, "packages", p) for p in ("common", "providers", "experts")]))
    proc = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True,
                          timeout=300, cwd=str(tmp_path))
    assert proc.returncode == 77, proc.stdout + proc.stderr
    assert "rulesets repointed" in proc.stdout
    assert dump(tool) == before


# ================================================= the ATR / regime flags are read per row
def _toggles(tool, inst_id):
    settings = tool._expert_class("FMPRating")(inst_id).settings
    return settings["use_atr_stop"], settings["regime_overlay_enabled"]


def test_the_flags_reach_only_the_rows_whose_backtest_used_the_feature(
        tool, tmp_path, monkeypatch, capsys):
    a, b, c = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "abc")
    rows = [row("atr", a, atr=True), row("plain", b), row("both", c, atr=True, regime=True)]
    assert run(tool, tmp_path, monkeypatch, rows, "--use-atr", "--use-regime-overlay") == 0
    assert [_toggles(tool, i) for i in (a, b, c)] == [(True, False), (False, False), (True, True)]
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "risk toggles" in ln]
    assert len(lines) == 3
    assert "of atr:" in lines[0] and "use_atr_stop ON" in lines[0]
    assert "of plain:" in lines[1] and "use_atr_stop off" in lines[1]


def test_a_mixed_file_without_the_flag_is_refused_naming_each_row_that_needs_it(
        tool, tmp_path, monkeypatch, capsys):
    a, b, c = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "abc")
    before = dump(tool)
    rows = [row("atr", a, atr=True), row("plain", b), row("regime", c, regime=True)]
    assert run(tool, tmp_path, monkeypatch, rows) == 1
    out = capsys.readouterr().out
    assert "FATAL: atr:" in out and "FATAL: regime:" in out and "FATAL: plain:" not in out
    assert "--use-regime-overlay" in out
    assert dump(tool) == before


def test_a_flag_no_row_needs_says_it_did_nothing(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert run(tool, tmp_path, monkeypatch, [row("plain", inst_id)], "--use-atr") == 0
    assert "--use-atr changed nothing" in capsys.readouterr().out
    assert _toggles(tool, inst_id) == (False, False)


# ==================================================================================== success
def test_nobody_else_sees_a_half_written_instance(tool, tmp_path, monkeypatch, capsys):
    """The live platform is another process reading the same file while the tool writes."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface as E

    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before, seen = dump(tool), []
    real = E._save_single_setting

    def spying(self, *a, **kw):
        real(self, *a, **kw)
        seen.append(dump(tool) == before)
    monkeypatch.setattr(E, "_save_single_setting", spying)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, day="friday")]) == 0
    assert seen and all(seen)
    assert dump(tool) != before


def test_a_deploy_that_works_writes_rules_settings_schedule_alias_and_keeps_the_rest(
        tool, tmp_path, monkeypatch, capsys):
    from ba2_common.core.db import ruleset_event_actions

    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    old = copy.copy(instance(inst_id).model_dump())
    rc = run(tool, tmp_path, monkeypatch,
             [row("new", inst_id, day="friday", time="15:30", confidence=80.0)])
    out = capsys.readouterr().out
    assert rc == 0, out
    inst = instance(inst_id)
    assert inst.alias == "new" and inst.priority == 4 and inst.virtual_equity_pct == 12.0
    assert inst.enter_market_ruleset_id != old["enter_market_ruleset_id"]
    enter, = ruleset_event_actions(inst.enter_market_ruleset_id)
    assert enter.triggers["cond_2"] == {"event_type": "confidence", "operator": ">=", "value": 80.0}
    # the old rulesets are left in place, so a deploy stays reversible by hand
    assert len(ruleset_event_actions(old["enter_market_ruleset_id"])) == 1
    settings = tool._expert_class("FMPRating")(inst_id).settings
    assert settings["execution_schedule_enter_market"]["times"] == ["15:30"]
    assert settings["execution_schedule_enter_market"]["days"]["friday"] is True
    assert settings["execution_schedule_enter_market"]["days"]["monday"] is False


def test_the_engine_is_the_ordinary_one_again_afterwards(tool, tmp_path, monkeypatch, capsys):
    engine = tool._ba2_db.get_engine()
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert tool._ba2_db.get_engine() is engine
    _fail_at_setting(monkeypatch, 2)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 1
    assert tool._ba2_db.get_engine() is engine

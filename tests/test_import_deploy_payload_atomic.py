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


def _app_writes(tool, monkeypatch, *statements):
    """The running platform commits something right after the rollback, before the tool re-reads."""
    real, calls = tool._state, []

    def wrapped(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            con = sqlite3.connect(tool.LIVE_DB)
            for sql in statements:
                con.execute(sql)
            con.commit()
            con.close()
        return real(*a, **kw)
    monkeypatch.setattr(tool, "_state", wrapped)


@pytest.mark.parametrize("new", [False, True])
def test_what_the_running_app_writes_meanwhile_is_not_blamed_on_the_rollback(
        tool, tmp_path, monkeypatch, capsys, new):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    _app_writes(tool, monkeypatch,
                f"INSERT INTO expertsetting (instance_id, key, value_str) VALUES ({inst_id}, 'breaker_state', 'x')",
                f"UPDATE expertinstance SET enabled=0, virtual_equity_pct=5 WHERE id={inst_id}",
                "INSERT INTO ruleset (name, type) VALUES ('somebody else''s', 'TRADING_RECOMMENDATION_RULE')",
                "INSERT INTO expertinstance (account_id, expert, enabled, priority, virtual_equity_pct) "
                "VALUES (1, 'FMPRating', 1, 1, 10)")
    _fail_at_setting(monkeypatch, 6)
    assert run(tool, tmp_path, monkeypatch, [row("new", None if new else inst_id, day="friday")]) == 1
    out = capsys.readouterr().out
    assert "ROLLED BACK:" in out and "BY HAND" not in out


@pytest.mark.parametrize("change", [
    "UPDATE expertsetting SET value_float=9 WHERE key='risk_per_trade_pct'",
    "UPDATE expertinstance SET alias='edited'",
    "UPDATE expertinstance SET enter_market_ruleset_id=NULL",
    "DELETE FROM ruleset_eventaction_link"])
def test_a_change_to_what_this_tool_writes_is_still_reported(
        tool, tmp_path, monkeypatch, capsys, change):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    _app_writes(tool, monkeypatch, change)
    _fail_at_setting(monkeypatch, 6)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, day="friday")]) == 1
    assert "BY HAND" in capsys.readouterr().out


def test_a_database_that_cannot_be_locked_is_nothing_written(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)

    @contextlib.contextmanager
    def locked(*_a):
        raise RuntimeError("database is locked")
        yield
    monkeypatch.setattr(tool, "one_transaction", locked)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 1
    out = capsys.readouterr().out
    assert "database is locked" in out and "nothing was written" in out and "BY HAND" not in out
    assert dump(tool) == before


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
    proc = _killed_at_setting(tool, tmp_path, [row("new", inst_id, day="friday")], 5)
    assert "rulesets repointed" in proc.stdout
    assert dump(tool) == before


def test_a_killed_run_has_already_said_what_is_live(tool, tmp_path, monkeypatch, capsys):
    """Output to a pipe or a file is buffered: without a flush the line would die with the process."""
    a, b = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "ab")
    first = row("new-a", a)
    proc = _killed_at_setting(tool, tmp_path, [first, row("new-b", b)], 26, flush=False)
    assert [instance(i).alias for i in (a, b)] == ["new-a", "old-b"], "the kill missed the second row"
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("deployed so far")]
    assert line == [f"deployed so far: 1 of 2 row(s): new-a (instance {a})"]


def _killed_at_setting(tool, tmp_path, rows, n, flush=True):
    """Run the tool in its own process and end it (no handler, no flush) after the n-th setting."""
    payload = tmp_path / "kill.json"
    payload.write_text(json.dumps(rows), encoding="utf-8")
    script = tmp_path / "kill.py"
    script.write_text(
        "import os, runpy, sys\n"
        "from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface as E\n"
        "real, seen = E._save_single_setting, []\n"
        "def die(self, session, key, value, setting_type=None):\n"
        "    real(self, session, key, value, setting_type)\n"
        "    seen.append(key)\n"
        f"    if len(seen) == {n}:\n"
        f"        {'sys.stdout.flush(); ' if flush else ''}os._exit(77)\n"
        "E._save_single_setting = die\n"
        f"sys.argv = ['import_deploy_payload.py', {str(payload)!r}]\n"
        f"runpy.run_path({_TOOL!r}, run_name='__main__')\n", encoding="utf-8")
    env = dict(os.environ, BA2_LIVE_DB=tool.LIVE_DB, BA2_REPO=_ROOT, PYTHONPATH=os.pathsep.join(
        [_ROOT] + [os.path.join(_ROOT, "packages", p) for p in ("common", "providers", "experts")]))
    proc = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True,
                          timeout=300, cwd=str(tmp_path))
    assert proc.returncode == 77, proc.stdout + proc.stderr
    return proc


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


@pytest.mark.parametrize("flag,other", [("--use-atr", dict(regime=True)),
                                        ("--use-regime-overlay", dict(atr=True))])
def test_a_flag_no_row_needs_is_refused(tool, tmp_path, monkeypatch, capsys, flag, other):
    """Exit 0 here would leave the operator believing the feature is on."""
    a, b = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "ab")
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("plain", a)], flag) == 1
    out = capsys.readouterr().out
    assert f"FATAL: {flag}" in out and "no row" in out and "NOTHING was written" in out
    # a row that needs the OTHER feature does not excuse this one
    assert run(tool, tmp_path, monkeypatch, [row("plain", a), row("other", b, **other)],
               "--use-atr", "--use-regime-overlay") == 1
    assert f"FATAL: {flag}" in capsys.readouterr().out
    assert dump(tool) == before


@pytest.mark.parametrize("extra", [["--use-art"], ["second.json"], ["--reset-leftover"], ["-h"]])
def test_an_argument_the_tool_does_not_know_is_refused(tool, tmp_path, monkeypatch, capsys, extra):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    with pytest.raises(SystemExit) as e:
        run(tool, tmp_path, monkeypatch, [row("new", inst_id)], *extra)
    assert extra[0] in str(e.value) and "usage:" in str(e.value)
    monkeypatch.setattr(sys, "argv", ["import_deploy_payload.py", *extra, str(tmp_path / "payload.json")])
    with pytest.raises(SystemExit) as e:
        tool.main()
    assert "usage:" in str(e.value)
    assert dump(tool) == before


# ========================================================== the round trip, before the commit
def _alter_setting(monkeypatch, key, change):
    """A storage layer that silently stores something else (what a bool written as "1" once was)."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface as E

    real = E._save_single_setting

    def wrapped(self, session, k, value, setting_type=None):
        return change(real, self, session, k, value) if k == key else real(self, session, k, value)
    monkeypatch.setattr(E, "_save_single_setting", wrapped)


def _edit_db(sql):
    """Change the rows of the instance being written, inside its transaction, after ``update_instance``."""
    def arrange(tool, monkeypatch, inst_id):
        real = tool.update_instance

        def wrapped(inst):
            real(inst)
            from sqlalchemy import text
            from sqlmodel import Session
            with Session(tool._ba2_db.get_engine()) as s:
                s.execute(text(sql), {"i": inst.id})
                s.commit()
        monkeypatch.setattr(tool, "update_instance", wrapped)
    return arrange


_RULE_OF = ("(SELECT eventaction_id FROM ruleset_eventaction_link WHERE ruleset_id="
            "(SELECT {} FROM expertinstance WHERE id=:i))")
MISMATCHES = {
    "setting-changed": ("risk_per_trade_pct", lambda t, mp, i: _alter_setting(
        mp, "risk_per_trade_pct", lambda real, e, s, k, v: real(e, s, k, v + 1))),
    "setting-lost": ("atr_period", lambda t, mp, i: _alter_setting(
        mp, "atr_period", lambda real, e, s, k, v: None)),
    "bool-flipped": ("allow_automated_trade_modification", lambda t, mp, i: _alter_setting(
        mp, "allow_automated_trade_modification", lambda real, e, s, k, v: real(e, s, k, not v))),
    "schedule-day": ("execution_schedule_enter_market", lambda t, mp, i: _alter_setting(
        mp, "execution_schedule_enter_market",
        lambda real, e, s, k, v: real(e, s, k, {**v, "days": {**v["days"], "tuesday": True}}))),
    "entry-threshold": ("enter_market", _edit_db(
        "UPDATE eventaction SET triggers=replace(triggers,'80.0','70.0') WHERE id="
        + _RULE_OF.format("enter_market_ruleset_id"))),
    "exit-action": ("open_positions", _edit_db(
        "UPDATE eventaction SET actions='{}' WHERE id=" + _RULE_OF.format("open_positions_ruleset_id"))),
    "exit-rule-lost": ("open_positions", _edit_db(
        "DELETE FROM ruleset_eventaction_link WHERE ruleset_id=(SELECT open_positions_ruleset_id "
        "FROM expertinstance WHERE id=:i)")),
    "slots-swapped": ("enter_market", _edit_db(
        "UPDATE expertinstance SET enter_market_ruleset_id=open_positions_ruleset_id, "
        "open_positions_ruleset_id=enter_market_ruleset_id WHERE id=:i")),
    "alias": ("alias", _edit_db("UPDATE expertinstance SET alias='other' WHERE id=:i")),
}


@pytest.mark.parametrize("case", MISMATCHES)
def test_a_difference_between_the_payload_and_what_was_stored_undoes_the_row(
        tool, tmp_path, monkeypatch, capsys, case):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    named, arrange = MISMATCHES[case]
    arrange(tool, monkeypatch, inst_id)
    rc = run(tool, tmp_path, monkeypatch,
             [row("new", inst_id, day="friday", confidence=80.0, atr_period=21)])
    out = capsys.readouterr().out
    assert dump(tool) == before
    assert rc == 1 and "ROUND TRIP" in out and named in out and "ROLLED BACK" in out


def test_a_working_deploy_says_what_it_compared(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 0
    assert "round trip: 2 rule(s) and" in capsys.readouterr().out


@pytest.mark.parametrize("key,value", [
    ("atr_period", 14.5), ("use_atr_stop", "maybe"),
    ("max_virtual_equity_per_instrument_percent", "ten"), ("some_undeclared_switch", False)])
def test_a_value_the_settings_table_cannot_hold_is_refused_before_any_write(
        tool, tmp_path, monkeypatch, capsys, key, value):
    """14.5 in an int setting is stored as 14; an undeclared bool reads back as the TEXT "false"."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, **{key: value})]) == 1
    out = capsys.readouterr().out
    assert "FATAL: new:" in out and "NOTHING was written" in out
    assert dump(tool) == before


@pytest.mark.parametrize("key,default", [
    ("smart_risk_manager_model_kwargs", ""), ("atr_period", 14), ("atr_risk_budget_pct", None)])
def test_none_in_the_payload_is_an_absent_setting(tool, tmp_path, monkeypatch, capsys, key, default):
    """The settings reader answers a stored None with the class default, live and in a backtest."""
    assert run(tool, tmp_path, monkeypatch, [row("new", None, **{key: None})]) == 0
    out = capsys.readouterr().out
    assert f"{key}=None" in out and f"default {default!r}" in out
    con = sqlite3.connect(f"file:{tool.LIVE_DB}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM expertsetting WHERE key=?", (key,)).fetchone() == (0,)
    con.close()


# ======================================================= what a payload carries and is not applied
def _warnings(capsys):
    return "\n".join(ln for ln in capsys.readouterr().out.splitlines()
                     if "WARNING" in ln or "NOTE" in ln or "not applied" in ln)


@pytest.mark.parametrize("where", [
    lambda r: r, lambda r: r["settings"], lambda r: r["settings"]["settings"],
    lambda r: r["settings"]["execution"], lambda r: r["ruleset"],
    lambda r: r["settings"]["execution"]["run_schedule_override"]],
    ids=["row", "settings", "settings.settings", "execution", "ruleset", "schedule"])
def test_a_payload_field_this_tool_does_not_know_is_named(tool, tmp_path, monkeypatch, capsys, where):
    """How ``universe``, ``manage_times`` and the schedule were lost before: carried, never read."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    r = row("new", inst_id)
    where(r)["brand_new_field"] = 3
    assert run(tool, tmp_path, monkeypatch, [r]) == 0
    out = _warnings(capsys)
    assert "brand_new_field" in out and "does not know" in out


def test_an_ordinary_payload_names_no_unknown_field(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 0
    assert "does not know" not in capsys.readouterr().out


def test_a_static_universe_on_an_instance_that_screens_is_named(tool, tmp_path, monkeypatch, capsys):
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertInstance
    inst_id = add_instance(ExpertInstance(account_id=1, expert="FMPRating", alias="x", enabled=True))
    assert run(tool, tmp_path, monkeypatch,
               [row("old", inst_id, instrument_selection_method="screener")]) == 0
    capsys.readouterr()
    r = row("new", inst_id)
    r["settings"]["universe"] = {"mode": "static", "symbols": ["AAA", "BBB"]}
    assert run(tool, tmp_path, monkeypatch, [r], "--keep-leftovers") == 0
    out = _warnings(capsys)
    assert "static universe of 2 symbol(s)" in out and "'screener'" in out
    assert run(tool, tmp_path, monkeypatch, [r], "--reset-leftovers") == 0
    out = _warnings(capsys)
    assert "'static'" in out and "will not trade until you set the list" in out


def test_the_equity_share_and_account_of_an_existing_instance_are_kept_and_said(
        tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)       # account 1, 12 %
    r = row("new", inst_id)
    r["account_id"] = 3
    assert run(tool, tmp_path, monkeypatch, [r]) == 0
    out = _warnings(capsys)
    assert "virtual_equity_pct" in out and "12" in out and "account 3" in out
    assert (instance(inst_id).account_id, instance(inst_id).virtual_equity_pct) == (1, 12.0)


def test_a_payload_without_a_forced_permission_is_named(tool, tmp_path, monkeypatch, capsys):
    """Every backtest runs with it True; the live default is False = exits never submitted."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    r = row("new", inst_id)
    del r["settings"]["settings"]["expert_params"]["allow_automated_trade_modification"]
    assert run(tool, tmp_path, monkeypatch, [r]) == 0
    assert "allow_automated_trade_modification" in _warnings(capsys)


def test_a_rule_part_the_converter_drops_is_named(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    r = row("new", inst_id)
    r["ruleset"]["entry_rules"][0]["actions"].append({"action_type": "frobnicate"})
    r["ruleset"]["exit_rules"][0]["conditions"]["conditions"].append(
        {"id": "gone", "field": "no_such_field", "comparison": ">", "value": 1})
    r["ruleset"]["exit_rules"].append({"id": "off", "name": "off", "enabled": False, "conditions": None,
                                       "actions": [{"action_type": "close"}]})
    assert run(tool, tmp_path, monkeypatch, [r]) == 0
    out = _warnings(capsys)
    assert "frobnicate" in out and "gone" in out and "'off'" in out


def test_a_ctrl_c_during_the_commit_does_not_hide_a_live_row(tool, tmp_path, monkeypatch, capsys):
    """The commit finishes, the row is recorded, and only then is the run interrupted."""
    import signal

    from sqlalchemy import event
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    event.listen(tool._ba2_db.get_engine(), "commit", lambda conn: signal.raise_signal(signal.SIGINT))
    with pytest.raises(KeyboardInterrupt):
        run(tool, tmp_path, monkeypatch, [row("new", inst_id), row("later", None)])
    out = capsys.readouterr().out
    assert instance(inst_id).alias == "new"
    assert "ROLLED BACK" not in out
    assert f"new (instance {inst_id}) was already committed: it is LIVE" in out
    assert f'{{"expert_instance_id": {inst_id}}}' in out[out.index("RELOAD NEEDED"):]


def test_a_console_that_cannot_print_a_character_stops_nothing(tool, tmp_path, monkeypatch, capsys):
    """The Windows console is cp1252: a label or a setting outside it raised out of ``print``."""
    import io
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    label = "drift \u2192 \u0394"
    assert run(tool, tmp_path, monkeypatch, [row(label, inst_id)]) == 0
    sys.stdout.flush()
    assert b"deployed so far: 1 of 1 row(s): drift \\u2192 \\u0394" in raw.getvalue()
    assert instance(inst_id).alias == label


def test_output_that_fails_after_the_commit_leaves_the_row_recorded(
        tool, tmp_path, monkeypatch, capsys):
    """A closed pipe (``| head``) raises in the first line printed after the commit."""
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(tool, "verify_row", lambda plan, i: _Unprintable())
    with pytest.raises(OSError):
        run(tool, tmp_path, monkeypatch, [row("new", inst_id)])
    out = capsys.readouterr().out
    assert instance(inst_id).alias == "new" and "ROLLED BACK" not in out
    assert f'{{"expert_instance_id": {inst_id}}}' in out[out.index("RELOAD NEEDED"):]


class _Unprintable:
    def __str__(self):
        raise OSError("the pipe is closed")


# ============================================================== the running app must reload
def test_a_deploy_ends_by_asking_for_the_reload_and_says_what_happens_until_then(
        tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id), row("fresh", None)]) == 0
    out = capsys.readouterr().out
    end = out[out.index("RELOAD NEEDED"):]
    assert "/api/reload" in end and "restart" in end and "Authorization: Bearer" in end
    assert f'{{"expert_instance_id": {inst_id}}}' in end
    assert f'{{"expert_instance_id": {inst_id + 1}}}' in end
    assert "NEW rules with the OLD settings" in end and "not scheduled" in end


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_the_reload_is_asked_for_when_only_some_rows_were_deployed(
        tool, tmp_path, monkeypatch, capsys, error):
    a, b = (seed(tool, tmp_path, monkeypatch, capsys, f"old-{x}") for x in "ab")
    real, calls = tool.update_instance, []

    def second_fails(inst):
        real(inst)
        calls.append(1)
        if len(calls) == 2:
            raise error("injected")
    monkeypatch.setattr(tool, "update_instance", second_fails)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            run(tool, tmp_path, monkeypatch, [row("new-a", a), row("new-b", b)])
    else:
        assert run(tool, tmp_path, monkeypatch, [row("new-a", a), row("new-b", b)]) == 1
    end = capsys.readouterr().out.split("RELOAD NEEDED")[1]
    assert f'{{"expert_instance_id": {a}}}' in end and f'{{"expert_instance_id": {b}}}' not in end


def test_no_reload_is_asked_for_when_nothing_was_written(tool, tmp_path, monkeypatch, capsys):
    inst_id = seed(tool, tmp_path, monkeypatch, capsys)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, atr=True)]) == 1
    _fail_after(monkeypatch, tool, "update_instance")
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 1
    assert "RELOAD NEEDED" not in capsys.readouterr().out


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

"""Settings of the PREVIOUS strategy on an instance that receives a new one.

``import_deploy_payload.py`` deletes no setting. A gene of the old genome that the new payload does not
state therefore stays in force while the new backtest ran on the class default, and the read-back called
that deploy "identical" (review 2026-12-22: ATR stop on, sized with the previous strategy's
``atr_risk_budget_pct``). The operator now chooses, and what belongs to the operator is never touched.
"""
from __future__ import annotations

import os
import sys

import pytest

from tests.test_import_deploy_payload_atomic import (  # noqa: F401  (``tool`` is a fixture)
    MISMATCHES, dump, instance, row, run, tool,
)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import deploy_setting_owners as owners  # noqa: E402

#: What the "previous strategy" left: a number, a bool, a text, and one whose default is None.
OLD = dict(min_stop_loss_pct=17.5, evaluate_entry_rules_on_hold=True, risk_manager_mode="smart",
           atr_risk_budget_pct=1.5)


def _instance():
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertInstance
    return add_instance(ExpertInstance(account_id=1, expert="FMPRating", alias="x", enabled=True))


@pytest.fixture
def used(tool, tmp_path, monkeypatch, capsys):
    """An instance that traded another strategy, with settings the operator made too."""
    inst_id = _instance()
    assert run(tool, tmp_path, monkeypatch, [row("old", inst_id, **OLD)]) == 0
    tool._expert_class("FMPRating")(inst_id).save_settings({
        "min_available_balance_pct": (25.0, None), "risk_manager_model": ("Some/model", None),
        "smart_risk_manager_max_iterations": (7, None),
        "enabled_instruments": ({"AAA": {"enabled": True, "weight": 50}}, None)})
    capsys.readouterr()
    return inst_id


def _settings(tool, inst_id):
    return tool._expert_class("FMPRating")(inst_id).settings


# ------------------------------------------------------------------------------ the choice
def test_leftovers_are_listed_and_refused_before_any_write(tool, used, tmp_path, monkeypatch, capsys):
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", used)]) == 1
    out = capsys.readouterr().out
    assert dump(tool) == before and "NOTHING was written" in out
    assert "4 setting(s) of the previous strategy" in out
    for said in ("min_stop_loss_pct = 17.5 (default 7.0)", "atr_risk_budget_pct = 1.5 (default None)",
                 "evaluate_entry_rules_on_hold = True (default False)",
                 "risk_manager_mode = 'smart' (default 'classic')"):
        assert said in out
    assert "--reset-leftovers" in out and "--keep-leftovers" in out
    for operators in ("min_available_balance_pct", "risk_manager_model", "max_iterations",
                      "enabled_instruments"):
        assert operators not in out


def test_reset_puts_them_on_the_default_and_leaves_the_operators_settings(
        tool, used, tmp_path, monkeypatch, capsys):
    assert run(tool, tmp_path, monkeypatch, [row("new", used)], "--reset-leftovers") == 0
    out = capsys.readouterr().out
    got = _settings(tool, used)
    assert (got["min_stop_loss_pct"], got["evaluate_entry_rules_on_hold"], got["risk_manager_mode"],
            got["atr_risk_budget_pct"]) == (7.0, False, "classic", None)
    assert (got["min_available_balance_pct"], got["risk_manager_model"],
            got["smart_risk_manager_max_iterations"]) == (25.0, "Some/model", 7)
    assert got["enabled_instruments"] == {"AAA": {"enabled": True, "weight": 50}}
    assert "4 leftover setting(s) RESET" in out and "KEPT" not in out
    # and the next deploy has nothing left to ask about
    assert run(tool, tmp_path, monkeypatch, [row("again", used)]) == 0


def test_keep_deploys_as_before_and_does_not_call_it_identical(
        tool, used, tmp_path, monkeypatch, capsys):
    assert run(tool, tmp_path, monkeypatch, [row("new", used)], "--keep-leftovers") == 0
    out = capsys.readouterr().out
    assert _settings(tool, used)["min_stop_loss_pct"] == 17.5
    line, = [ln for ln in out.splitlines() if ln.startswith("round trip")]
    assert "4 leftover setting(s) KEPT" in line and "min_stop_loss_pct" in line


def test_both_choices_at_once_are_refused(tool, used, tmp_path, monkeypatch):
    before = dump(tool)
    with pytest.raises(SystemExit, match="one of"):
        run(tool, tmp_path, monkeypatch, [row("new", used)], "--keep-leftovers", "--reset-leftovers")
    assert dump(tool) == before


def test_a_setting_the_payload_states_or_that_is_on_its_default_is_no_leftover(
        tool, used, tmp_path, monkeypatch, capsys):
    stated = {**OLD, "min_stop_loss_pct": 9.0}
    assert run(tool, tmp_path, monkeypatch, [row("new", used, **stated)]) == 0, capsys.readouterr().out
    assert _settings(tool, used)["min_stop_loss_pct"] == 9.0


def test_none_in_the_payload_does_not_hide_a_leftover(tool, used, tmp_path, monkeypatch, capsys):
    r = row("new", used, **{**OLD, "atr_risk_budget_pct": None})
    assert run(tool, tmp_path, monkeypatch, [r]) == 1
    assert "atr_risk_budget_pct = 1.5 (default None)" in capsys.readouterr().out


# ------------------------------------------------------------------- same transaction, read back
def test_a_reset_is_undone_with_the_row(tool, used, tmp_path, monkeypatch, capsys):
    before = dump(tool)
    MISMATCHES["alias"][1](tool, monkeypatch, used)
    assert run(tool, tmp_path, monkeypatch, [row("new", used)], "--reset-leftovers") == 1
    assert "ROLLED BACK" in capsys.readouterr().out
    assert dump(tool) == before


@pytest.mark.parametrize("key", ["min_stop_loss_pct", "atr_risk_budget_pct"])
def test_a_reset_that_did_not_take_is_found_by_the_read_back(
        tool, used, tmp_path, monkeypatch, capsys, key):
    before = dump(tool)
    real = tool.write_row

    def and_back(plan):
        inst_id = real(plan)
        plan.expert_cls(inst_id).save_settings({key: (99.0, None)})
        return inst_id
    monkeypatch.setattr(tool, "write_row", and_back)
    assert run(tool, tmp_path, monkeypatch, [row("new", used)], "--reset-leftovers") == 1
    out = capsys.readouterr().out
    assert "ROUND TRIP" in out and key in out
    assert dump(tool) == before


# --------------------------------------------------------------- settings nobody declares; reused ids
def test_an_undeclared_stored_key_is_named_but_is_no_leftover(tool, tmp_path, monkeypatch, capsys):
    """Prod instances carry ``market_cap_max``, ``vendor_cashflow``, ...: no class declares them, so
    nothing reads them and there is no default to put back."""
    inst_id = _instance()
    tool._expert_class("FMPRating")(inst_id).save_settings({"market_cap_max": (5.0, None)})
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 0
    assert "['market_cap_max']" in capsys.readouterr().out


def test_a_new_instance_does_not_inherit_the_settings_of_a_deleted_one(
        tool, tmp_path, monkeypatch, capsys):
    """SQLite hands out the highest id again after its row is deleted, and the settings rows stay."""
    from sqlalchemy import text
    from sqlmodel import Session
    inst_id = _instance()
    tool._expert_class("FMPRating")(inst_id).save_settings({"min_stop_loss_pct": (17.5, None)})
    with Session(tool._ba2_db.get_engine()) as s:
        s.execute(text("DELETE FROM expertinstance WHERE id=:i"), {"i": inst_id})
        s.commit()
    assert run(tool, tmp_path, monkeypatch, [row("new", None)]) == 0
    assert instance(inst_id).alias == "new"
    assert _settings(tool, inst_id)["min_stop_loss_pct"] is None
    assert "1 setting(s) of a deleted instance" in capsys.readouterr().out


def _deleted_instance(tool, *rows):
    """An id whose instance row is gone and whose other rows stayed. Returns the id, which SQLite
    gives to the next instance."""
    from ba2_common.core.db import add_instance
    from sqlalchemy import text
    from sqlmodel import Session
    inst_id = _instance()
    for make_row in rows:
        add_instance(make_row(inst_id))
    with Session(tool._ba2_db.get_engine()) as s:
        s.execute(text("DELETE FROM expertinstance WHERE id=:i"), {"i": inst_id})
        s.commit()
    return inst_id


def _transaction(status):
    from ba2_common.core.models import Transaction
    from ba2_common.core.types import OrderDirection, TransactionStatus
    return lambda i: Transaction(symbol="ACN", quantity=1, side=OrderDirection.BUY, expert_id=i,
                                 status=TransactionStatus(status))


@pytest.mark.parametrize("status", ["WAITING", "OPENED", "CLOSING"])
def test_a_reused_id_that_still_has_open_positions_is_refused(
        tool, tmp_path, monkeypatch, capsys, status):
    """The new instance would manage the deleted one's positions with its own rules."""
    inst_id = _deleted_instance(tool, _transaction(status), _transaction("CLOSED"))
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", None)]) == 1
    out = capsys.readouterr().out
    assert dump(tool) == before and "ROLLED BACK: no instance was created" in out
    assert f"id {inst_id}" in out and "1 open position(s) of a deleted instance (transaction 1)" in out


def test_a_reused_id_with_closed_history_only_is_a_warning_with_the_counts(
        tool, tmp_path, monkeypatch, capsys):
    from ba2_common.core.models import ExpertRecommendation, MarketAnalysis
    from ba2_common.core.types import OrderRecommendation, RiskLevel, TimeHorizon

    def recommendation(i):
        return ExpertRecommendation(
            instance_id=i, symbol="ACN", recommended_action=OrderRecommendation.BUY,
            expected_profit_percent=1.0, price_at_date=1.0, confidence=50.0,
            risk_level=RiskLevel.MEDIUM, time_horizon=TimeHorizon.SHORT_TERM)
    inst_id = _deleted_instance(tool, _transaction("CLOSED"), _transaction("FAILED"), recommendation,
                                lambda i: MarketAnalysis(symbol="ACN", expert_instance_id=i))
    assert run(tool, tmp_path, monkeypatch, [row("new", None)]) == 0
    line, = [ln for ln in capsys.readouterr().out.splitlines() if "HISTORY of a deleted" in ln]
    assert "WARNING" in line and f"id {inst_id}" in line
    for said in ("transaction 2", "expertrecommendation 1", "marketanalysis 1"):
        assert said in line
    after = dump(tool)
    assert [len(after[t]) for t in ("transaction", "expertrecommendation", "marketanalysis")] == [2, 1, 1]


def test_a_fresh_id_says_nothing_about_history(tool, tmp_path, monkeypatch, capsys):
    assert run(tool, tmp_path, monkeypatch, [row("new", None)]) == 0
    assert "deleted instance" not in capsys.readouterr().out


# ------------------------------------------------------------------------------ the two groups
def _experts():
    from ba2_trade_platform.modules.experts import experts
    return experts


@pytest.mark.parametrize("cls", _experts(), ids=lambda c: c.__name__)
def test_every_declared_setting_belongs_to_exactly_one_group(cls):
    """A NEW setting fails here until somebody decides whose it is (``tools/deploy_setting_owners.py``)."""
    name = cls.__name__
    strategy = owners.STRATEGY_SETTINGS["*"] | owners.STRATEGY_SETTINGS.get(name, frozenset())
    operator = set(owners.OPERATOR_SETTINGS["*"]) | set(owners.OPERATOR_SETTINGS.get(name, {}))
    declared = set(cls.get_merged_settings_definitions())
    assert declared - strategy - operator == set(), "in neither group"
    assert strategy & operator == set(), "in both groups"
    own = owners.STRATEGY_SETTINGS.get(name, frozenset()) | set(owners.OPERATOR_SETTINGS.get(name, {}))
    assert own - declared == set(), "listed for this expert, which does not declare it"


def test_every_shared_entry_is_declared_somewhere():
    declared = set().union(*(c.get_merged_settings_definitions() for c in _experts()))
    shared = owners.STRATEGY_SETTINGS["*"] | set(owners.OPERATOR_SETTINGS["*"])
    assert shared - declared == set(), "listed, but declared by nobody"


def test_every_operator_entry_has_a_reason_and_every_scope_is_an_expert():
    names = {c.__name__ for c in _experts()} | {"*"}
    assert set(owners.OPERATOR_SETTINGS) <= names and set(owners.STRATEGY_SETTINGS) <= names
    assert all(len(reason) > 10 for group in owners.OPERATOR_SETTINGS.values() for reason in group.values())


def test_the_settings_the_export_forces_and_the_searched_ones_are_the_strategys():
    """Anything a payload can state must not be waved through as the operator's, except the four
    permissions and the schedules (which the tool reports or writes on their own)."""
    from ba2_common.core.deploy_parity import LIVE_SCREENER_SETTINGS
    assert not {k for k in LIVE_SCREENER_SETTINGS if owners.is_operator_setting("FMPRating", k)} - {
        "screener_provider"}
    assert not owners.is_operator_setting("FMPRating", "use_atr_stop")
    assert not owners.is_operator_setting("FMPRating", "a_setting_nobody_listed")

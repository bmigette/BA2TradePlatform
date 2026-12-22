"""Deploying onto an instance that still HOLDS positions (owner 2026-12-22).

The deploy replaces the instance's exit rules and settings; the positions of the previous strategy stay.
A stock position is then managed by the new exit rules, which the tool says. An OPTION position is also
managed through settings: ``risk_manager_mode`` decides whether the live option pass owns its exits, and
that pass refuses a sleeve missing one of its thresholds. A deploy (or a leftover reset) that changes
those under a held option is refused before any write, and no flag overrides it.
"""
from __future__ import annotations

import os
import re
import sys

import pytest

from tests.test_import_deploy_payload_atomic import (  # noqa: F401  (``tool`` is a fixture)
    dump, instance, row, run, tool,
)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import deploy_setting_owners as owners  # noqa: E402

#: A complete ``classic_options`` sleeve, as the exporter writes it.
SLEEVE = dict(risk_manager_mode="classic_options", profit_capture_pct=1_000_000.0,
              strangle_capture_pct=1_000_000.0, roll_dte=0, tested_delta_enabled=False,
              dr_stop_enabled=False, ur_stop_enabled=False, circuit_breaker_pct=30.0,
              max_concurrent_structures=20, max_deployment_pct=80.0, max_notional_leverage=10.0,
              undefined_risk_max_pct=0.0)


def _hold(inst_id, symbol="ACN", status="OPENED", option=False, tag=None, **kw):
    """One position with its entry order; ``tag`` = the style member that opened it."""
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import TradingOrder, Transaction
    from ba2_common.core.types import AssetClass, OrderDirection, OrderStatus, OrderType, TransactionStatus
    if option:
        kw = {"asset_class": AssetClass.OPTION, "multiplier": 100, "option_strategy": "bull_call_spread",
              **kw}
    txn = add_instance(Transaction(symbol=symbol, quantity=1, side=OrderDirection.BUY, open_price=10.0,
                                   status=TransactionStatus(status), expert_id=inst_id, **kw))
    add_instance(TradingOrder(
        account_id=1, symbol=symbol, quantity=1, side=OrderDirection.BUY, order_type=OrderType.MARKET,
        status=OrderStatus.FILLED, transaction_id=txn, data=None if tag is None else {"entry_tag": tag},
        asset_class=AssetClass.OPTION if option else AssetClass.EQUITY))
    return txn


@pytest.fixture
def make(tool, tmp_path, monkeypatch, capsys):
    """``make(**settings)``: an instance already trading a strategy with those settings."""
    def _make(**settings):
        from ba2_common.core.db import add_instance
        from ba2_common.core.models import ExpertInstance
        inst_id = add_instance(ExpertInstance(account_id=1, expert="FMPRating", alias="x", enabled=True))
        assert run(tool, tmp_path, monkeypatch, [row("old", inst_id, **settings)]) == 0, \
            capsys.readouterr().out
        capsys.readouterr()
        return inst_id
    return _make


# ------------------------------------------------------------------- an option position, refused
@pytest.mark.parametrize("status", ["WAITING", "OPENED", "CLOSING"])
def test_a_reset_that_takes_a_held_option_out_of_the_option_pass_is_refused(
        tool, make, tmp_path, monkeypatch, capsys, status):
    inst_id = make(**SLEEVE)
    txn = _hold(inst_id, status=status, option=True)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)], "--reset-leftovers") == 1
    out = capsys.readouterr().out
    assert dump(tool) == before and "NOTHING was written" in out
    assert f"transaction {txn}  ACN  option  bull_call_spread  {status}" in out
    fatal = out[out.index("FATAL: new:"):]
    assert f"holds 1 option position(s) ({txn})" in fatal
    assert "risk_manager_mode: 'classic_options' -> 'classic'" in fatal
    assert "profit_capture_pct: 1000000.0 -> None" in fatal
    assert "Close them first" in fatal and "--keep-leftovers" in fatal


def test_keeping_the_leftovers_keeps_the_management_and_deploys_with_a_warning(
        tool, make, tmp_path, monkeypatch, capsys):
    inst_id = make(**SLEEVE)
    _hold(inst_id, option=True)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)], "--keep-leftovers") == 0
    out = capsys.readouterr().out
    assert "WARNING: new: the new exit rules will manage" in out
    assert tool._expert_class("FMPRating")(inst_id).settings["risk_manager_mode"] == "classic_options"


def test_the_leftover_refusal_does_not_send_the_operator_to_a_flag_that_is_refused(
        tool, make, tmp_path, monkeypatch, capsys):
    inst_id = make(**SLEEVE)
    _hold(inst_id, option=True)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 1
    fatal = capsys.readouterr().out.split("FATAL: new:")[1]
    assert "--reset-leftovers is refused while the instance holds option position(s)" in fatal


CHANGES = {
    "into-the-option-pass": ({}, SLEEVE, "risk_manager_mode"),
    "to-the-llm": ({}, dict(risk_manager_mode="smart"), "risk_manager_mode"),
    "breaker": (SLEEVE, {**SLEEVE, "circuit_breaker_pct": 50.0}, "circuit_breaker_pct"),
    "exits-switched-on": (dict(allow_automated_trade_modification=False), {},
                          "allow_automated_trade_modification"),
    "assignment-policy": ({}, dict(hold_assigned_stock=True), "hold_assigned_stock"),
}


@pytest.mark.parametrize("flags", [(), ("--keep-leftovers",), ("--reset-leftovers",)])
@pytest.mark.parametrize("case", CHANGES)
def test_a_payload_that_changes_who_manages_a_held_option_is_refused_whatever_the_flag(
        tool, make, tmp_path, monkeypatch, capsys, case, flags):
    old, new, named = CHANGES[case]
    inst_id = make(**old)
    _hold(inst_id, option=True)
    before = dump(tool)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, **new)], *flags) == 1
    fatal = capsys.readouterr().out.split("FATAL: new:")[1]
    assert f"{named}" in fatal and "Close them first" in fatal
    assert "--keep-leftovers" not in fatal          # it would not help here
    assert dump(tool) == before


@pytest.mark.parametrize("stored,payload,tag,change", [
    # never stored = live KEEPS the stock (with an error at every assignment); False = it is sold
    ({}, dict(hold_assigned_stock=False), None, "KEPT today, SOLD after"),
    ({}, dict(hold_assigned_stock=True), None, None),
    # an EMPTY tag list is not "no list" live: it is refused as malformed, and the stock is kept
    (dict(hold_assigned_stock=False, hold_assigned_stock_tags=[]), dict(hold_assigned_stock=True),
     None, None),
    (dict(hold_assigned_stock_tags=[]), dict(hold_assigned_stock=True), None, None),
    # the member list answers for the held position's OWN tag
    (dict(hold_assigned_stock=False, hold_assigned_stock_tags=[2]),
     dict(hold_assigned_stock=False, hold_assigned_stock_tags=[2, 3]), 2, None),
    (dict(hold_assigned_stock=False, hold_assigned_stock_tags=[2]),
     dict(hold_assigned_stock=False, hold_assigned_stock_tags=[2, 3]), 3, "SOLD today, KEPT after"),
], ids=["unset-false", "unset-true", "empty-list-kept", "only-empty-list", "same-member",
        "other-member"])
def test_the_assignment_policy_is_compared_by_what_live_does_with_the_held_position(
        tool, tmp_path, monkeypatch, capsys, stored, payload, tag, change):
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertInstance
    inst_id = add_instance(ExpertInstance(account_id=1, expert="FMPRating", alias="x", enabled=True))
    tool._expert_class("FMPRating")(inst_id).save_settings(
        {k: (v, None) for k, v in {"allow_automated_trade_modification": True, **stored}.items()})
    txn = _hold(inst_id, option=True, tag=tag)
    r = row("new", inst_id)
    params = r["settings"]["settings"]["expert_params"]
    del params["hold_assigned_stock"]
    params.update(payload)
    rc = run(tool, tmp_path, monkeypatch, [r], "--keep-leftovers")
    out = capsys.readouterr().out
    assert rc == (1 if change else 0), out
    if change:
        assert f"stock assigned to transaction {txn}: {change}" in out


def test_the_check_inside_the_transaction_reads_the_settings_again(
        tool, make, tmp_path, monkeypatch, capsys):
    """Somebody switches the instance to the option pass between the check and the write."""
    inst_id = make()
    _hold(inst_id, option=True)
    real = tool.deploy_row

    def switched_first(*a):
        tool._expert_class("FMPRating")(inst_id).save_settings(
            {"risk_manager_mode": ("classic_options", None)})
        return real(*a)
    monkeypatch.setattr(tool, "deploy_row", switched_first)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, risk_manager_mode="classic")]) == 1
    out = capsys.readouterr().out
    assert "risk_manager_mode: 'classic_options' -> 'classic'" in out and "ROLLED BACK" in out
    assert instance(inst_id).alias == "old"


@pytest.mark.parametrize("old,new", [
    (SLEEVE, SLEEVE), ({}, {}),
    # thresholds of a pass that is not running manage nothing
    ({}, dict(circuit_breaker_pct=25.0, roll_dte=7)),
    # an ENTRY rail does not touch a held position
    (SLEEVE, {**SLEEVE, "max_deployment_pct": 40.0}),
], ids=["same-sleeve", "classic", "inert", "rail"])
def test_an_option_position_whose_management_does_not_change_is_no_refusal(
        tool, make, tmp_path, monkeypatch, capsys, old, new):
    inst_id = make(**old)
    _hold(inst_id, option=True)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id, **new)]) == 0
    assert "WARNING: new: the new exit rules will manage" in capsys.readouterr().out


def test_an_option_opened_between_the_check_and_the_write_undoes_the_row(
        tool, make, tmp_path, monkeypatch, capsys):
    inst_id = make(**SLEEVE)
    real = tool.deploy_row

    def opened_first(*a):
        _hold(inst_id, option=True)
        return real(*a)
    monkeypatch.setattr(tool, "deploy_row", opened_first)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)], "--reset-leftovers") == 1
    out = capsys.readouterr().out
    assert "holds 1 option position(s)" in out and "ROLLED BACK" in out
    assert instance(inst_id).alias == "old"


# ----------------------------------------------------- the exit rules are a manager too
def _exit(action, target=None, name="out", **trigger):
    config = {"action_type": action, **({"close_target": target} if target else {})}
    leaf = trigger or {"field": "days_opened", "comparison": ">", "value": 20.0}
    return {"id": name, "name": name, "continue_processing": False, "actions": [config],
            "conditions": {"operator": "AND", "type": "AND", "conditions": [{"id": "l", **leaf}]}}


def _with_exits(r, *rules):
    r["ruleset"]["exit_rules"] = list(rules)
    return r


@pytest.fixture
def trading(tool, make, tmp_path, monkeypatch, capsys):
    """An instance whose exit rules are the given ones."""
    def _trading(*rules, **settings):
        inst_id = make(**settings)
        assert run(tool, tmp_path, monkeypatch, [_with_exits(row("old", inst_id, **settings), *rules)]) == 0
        capsys.readouterr()
        return inst_id
    return _trading


@pytest.mark.parametrize("settings", [{}, SLEEVE], ids=["classic", "classic_options"])
@pytest.mark.parametrize("new", [
    [], [_exit("close")], [_exit("adjust_stop_loss")], [_exit("close_option", name="plain")]],
    ids=["no-rules", "close-is-for-stock", "stop-only", "plain-close_option-sees-the-stock"])
def test_covered_calls_whose_only_closing_rule_disappears_are_refused(
        tool, trading, tmp_path, monkeypatch, capsys, settings, new):
    """8082 instance 5: two covered calls, closed by ``cc_dte`` alone."""
    inst_id = trading(_exit("close_option", "covered_call", name="cc_dte"), **settings)
    _hold(inst_id, "MSFT")
    call = _hold(inst_id, "MSFT", option=True, option_strategy="covered_call")
    before = dump(tool)
    for rule in new:
        if rule["actions"][0]["action_type"] == "adjust_stop_loss":
            rule["actions"][0].update(reference_value="order_open_price", action_value=-5.0)
    r = _with_exits(row("new", inst_id, **settings), *new)
    for flags in ((), ("--keep-leftovers",), ("--reset-leftovers",)):
        assert run(tool, tmp_path, monkeypatch, [r], *flags) == 1
        fatal = capsys.readouterr().out.split("FATAL: new:")[1]
        assert (f"today 'cc_dte' can close transaction {call} (MSFT covered_call), no new rule can"
                in fatal) and "Close them first" in fatal
    assert dump(tool) == before


@pytest.mark.parametrize("new,refused", [
    ([], True), ([_exit("close")], True), ([_exit("close_option", name="again")], False)],
    ids=["none", "stock-only", "same-kind"])
def test_a_rule_that_would_close_the_call_once_the_stock_is_gone_counts_too(
        tool, trading, tmp_path, monkeypatch, capsys, new, refused):
    """8082 instance 5 as it really is: a wheel with plain ``close_option`` rules and no ``cc_dte``. No
    rule reaches its calls while the stock is open, but these would the day it is sold or called away."""
    inst_id = trading(_exit("close_option", name="plain"))
    _hold(inst_id, "NFLX")
    call = _hold(inst_id, "NFLX", option=True, option_strategy="covered_call")
    r = _with_exits(row("new", inst_id), *new)
    assert run(tool, tmp_path, monkeypatch, [r], "--keep-leftovers") == (1 if refused else 0)
    out = capsys.readouterr().out
    if refused:
        assert (f"today 'plain' can close transaction {call} (NFLX covered_call) once the older stock "
                f"position on the symbol is gone, no new rule can") in out


def test_new_rules_that_still_close_the_call_are_deployed(
        tool, trading, tmp_path, monkeypatch, capsys):
    inst_id = trading(_exit("close_option", "covered_call", name="cc_dte"))
    _hold(inst_id, "MSFT")
    _hold(inst_id, "MSFT", option=True, option_strategy="covered_call")
    r = _with_exits(row("new", inst_id), _exit("close_option", "covered_call", name="other"), _exit("close"))
    assert run(tool, tmp_path, monkeypatch, [r]) == 0


def test_a_position_no_rule_could_close_before_either_is_a_warning(
        tool, trading, tmp_path, monkeypatch, capsys):
    inst_id = trading(_exit("close"))
    stock, option = _hold(inst_id, "KO"), _hold(inst_id, "MSFT", option=True)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 0
    warning, = [ln for ln in capsys.readouterr().out.splitlines() if "the new exit rules will manage" in ln]
    assert f"NO new rule can close: transaction {option}." in warning


def test_an_exit_scoped_to_another_member_does_not_replace_the_old_one(
        tool, trading, tmp_path, monkeypatch, capsys):
    scoped = [_exit("close_option", name=f"m{n}") for n in (2, 3)]
    for n, rule in zip((2, 3), scoped):
        rule["conditions"]["conditions"].append(
            {"id": "t", "field": "entry_tag", "comparison": "==", "value": n})
    inst_id = trading(scoped[0])
    txn = _hold(inst_id, option=True, tag=2)
    assert run(tool, tmp_path, monkeypatch, [_with_exits(row("new", inst_id), scoped[1])]) == 1
    assert f"today 'm2' can close transaction {txn}" in capsys.readouterr().out


def test_the_current_rules_are_read_again_inside_the_transaction(
        tool, trading, tmp_path, monkeypatch, capsys):
    """An option that opens after the check meets the rules, not only the settings."""
    inst_id = trading(_exit("close_option"))
    real = tool.deploy_row

    def opened_first(*a):
        _hold(inst_id, option=True)
        return real(*a)
    monkeypatch.setattr(tool, "deploy_row", opened_first)
    assert run(tool, tmp_path, monkeypatch, [_with_exits(row("new", inst_id))]) == 1
    out = capsys.readouterr().out
    assert "no new rule can" in out and "ROLLED BACK" in out and instance(inst_id).alias == "old"


# ------------------------------------------------------------------- other positions, a warning
def test_stock_positions_are_listed_and_the_deploy_goes_on(
        tool, make, tmp_path, monkeypatch, capsys):
    inst_id, other = make(**SLEEVE), make()
    a, b = _hold(inst_id, "MSFT"), _hold(inst_id, "KO", status="CLOSING")
    _hold(inst_id, "GONE", status="CLOSED")
    _hold(inst_id, "NEVER", status="FAILED")
    _hold(other, "ELSE")
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)], "--reset-leftovers") == 0
    out = capsys.readouterr().out
    assert "2 open position(s) on instance" in out and "(2 stock, 0 option)" in out
    assert re.search(rf"transaction {a}  MSFT  stock  OPENED", out)
    assert re.search(rf"transaction {b}  KO  stock  CLOSING", out)
    assert not {"GONE", "NEVER", "ELSE"} & set(re.findall(r"\b[A-Z]{4,5}\b", out))
    warning, = [ln for ln in out.splitlines() if "the new exit rules will manage" in ln]
    assert "from the next exit pass on" in warning


def test_new_exit_rules_that_can_close_nothing_are_said(tool, make, tmp_path, monkeypatch, capsys):
    inst_id = make()
    txn = _hold(inst_id)
    r = row("new", inst_id)
    r["ruleset"]["exit_rules"][0]["actions"] = [
        {"action_type": "adjust_stop_loss", "reference_value": "order_open_price", "action_value": -5.0}]
    assert run(tool, tmp_path, monkeypatch, [r]) == 0
    assert f"NO new rule can close: transaction {txn}." in capsys.readouterr().out


def test_an_instance_without_positions_says_nothing_about_them(
        tool, make, tmp_path, monkeypatch, capsys):
    inst_id = make(**SLEEVE)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id), row("fresh", None)],
               "--reset-leftovers") == 0
    out = capsys.readouterr().out
    assert "open position(s)" not in out and "exit rules will manage" not in out


@pytest.mark.parametrize("holds", [False, True])
def test_a_disabled_target_is_said_and_louder_when_it_holds_positions(
        tool, make, tmp_path, monkeypatch, capsys, holds):
    from ba2_common.core.db import update_instance
    inst_id = make()
    inst = instance(inst_id)
    inst.enabled = False
    update_instance(inst)
    if holds:
        _hold(inst_id)
    assert run(tool, tmp_path, monkeypatch, [row("new", inst_id)]) == 0
    line, = [ln for ln in capsys.readouterr().out.splitlines() if "DISABLED" in ln]
    assert ("WARNING" if holds else "NOTE") in line and f"instance {inst_id}" in line
    assert ("NOBODY runs the exit rules of its 1 open position(s)" in line) is holds
    assert instance(inst_id).enabled is False          # the tool does not enable it


def test_an_enabled_target_says_nothing_about_it(tool, make, tmp_path, monkeypatch, capsys):
    assert run(tool, tmp_path, monkeypatch, [row("new", make()), row("fresh", None)]) == 0
    assert "DISABLED" not in capsys.readouterr().out


# ------------------------------------------------------------------------------- the list itself
def test_every_threshold_the_live_option_pass_reads_is_counted_except_the_entry_rails():
    """From the live constants: a threshold added upstream fails here until it is listed."""
    from ba2_trade_platform.core.option_lifecycle_service import OPTIONAL_SETTINGS, REQUIRED_SETTINGS
    entry_rails = {"max_deployment_pct", "undefined_risk_max_pct", "max_notional_leverage",
                   "max_concurrent_structures"}
    assert set(owners.OPTION_PASS_THRESHOLDS) == (
        set(REQUIRED_SETTINGS) | set(OPTIONAL_SETTINGS)) - entry_rails
    assert set(owners.OPTION_MANAGEMENT_SETTINGS) == {
        "risk_manager_mode", "allow_automated_trade_modification", "hold_assigned_stock",
        "hold_assigned_stock_tags"}
    assert all(len(r) > 10 for group in (owners.OPTION_PASS_THRESHOLDS, owners.OPTION_MANAGEMENT_SETTINGS)
               for r in group.values())

"""Step 2 of a backtest -> live-instance deploy: read the payload dumped by
export_deploy_payload.py and write it into the LIVE trade DB.

Generalised 2026-08-09 from the Senate-only version: works for ANY expert (the class is resolved
from the payload's expert_name via the live registry instead of being hardcoded), and CREATES the
ExpertInstance when ``target_instance_id`` is null so a first-of-its-kind deploy needs no
hand-made row.

allow_automated_trade_opening is forced ON for a freshly created instance: it defaults to False,
and an instance that silently never places an order looks identical to one whose strategy simply
found no setup -- a trap this project has already hit once.

instrument_selection_method is forced to the expert class's own
``required_instrument_selection_method`` whenever it declares one (basket experts: Senate
Weight/Copy). It defaults to "static", and a static instance with no instrument rows makes
JobManager skip enter_market job creation entirely -- the same silent "enabled but never trades"
shape as the flag above. Cost the first Senate deploy (instance 13, 2026-09-13) its entry job
until it was set by hand.

OPERATOR NOTE (2026-09-03): every live O_CC / O_WHEEL ExpertInstance deployed BEFORE 2026-09-03
must be re-exported and re-imported through this pair of tools (then POST /api/reload): the live
option lifecycle pass no longer closes the written call at the roll window -- the ruleset's
`cc_dte` rule (repository-resolved, identical in backtest and live) owns that exit, and an old
payload does not carry it. The forced/derived settings the backtest handler applies now travel in
the payload through the shared table in ba2_common.core.deploy_parity (pinned by
testplatform/backend/tests/backtest/test_deploy_round_trip_parity.py).

The market-condition profile is an EXPERT SETTING and travels in ``settings.expert_params``, so
transport needs nothing special -- but it is CHECKED here against the receiving server's profile
registry, and against the payload's own entry rules: a gated ruleset whose leaf no listed profile
serves would deploy a strategy that can never enter, which is indistinguishable from one that
found no setup.

ALL OR NOTHING (2026-12-22). ``check_row`` holds every check that can refuse and runs for EVERY row
of the file before the first write of the first one. ``write_row`` then writes one row inside ONE
SQLite transaction (``one_transaction``): if anything fails in it, a killed process included, the
instance keeps exactly its previous rulesets, settings, alias, priority and schedule, and the tool
says so. The first failed row stops the file; the rows before it stay deployed and are named.

THE ROUND TRIP. Before that transaction is committed, ``verify_row`` reads the instance back through
the expert's own settings reader and the rules exporter and compares every setting and every rule
with the payload. A difference is an error like any other: the row is undone.

WHAT IS NOT APPLIED IS SAID. A payload field this tool does not know or a rule part the converter
drops is printed in the check phase (``_say_what_is_not_applied``). Silence is how the universe
block, the schedule and the manage time were each lost for weeks.

LEFTOVERS. This tool deletes no setting, so an instance that traded another strategy keeps each one the
new payload does not state. Those that differ from the class default are listed and the row is REFUSED
until the operator chooses: ``--reset-leftovers`` puts them on the default (same transaction, read
back), ``--keep-leftovers`` leaves them. Settings the operator owns are never touched nor counted:
``deploy_setting_owners.py`` says which, and why.

OPEN POSITIONS stay on the instance and pass to the new exit rules; the check phase lists them and warns.
A row that changes who manages a held OPTION is refused and no flag overrides it: by a setting, from the
payload or a reset (``OPTION_MANAGEMENT_SETTINGS`` / ``OPTION_PASS_THRESHOLDS`` in the same file), or by
exit rules that can no longer close it while today's can (``deploy_option_exits.py``).

THE RUNNING APP IS NOT RELOADED. It caches settings and schedules but reads the rules from the database
at every run, so until ``POST /api/reload`` (or a restart) an existing instance trades the NEW rules with
the OLD settings and schedule, and a new one is not scheduled. The run ends by printing the calls to make;
it ends that way after a failure too, when an earlier row is already live.

A ``classic_options`` payload is REFUSED (whole file, before any write) unless it states every
setting the live platform requires of such a sleeve -- ``option_lifecycle_service.REQUIRED_SETTINGS``
plus ``OptionRiskManagement.REQUIRED_RAIL_SETTINGS``, read from the live code -- with the lifecycle
thresholds in the form that reproduces the backtest (``deploy_option_lifecycle``; written by the
exporter since 2026-11-13, so an older payload must be re-exported).

For each row: converts entry/exit TradeRule lists to a live ruleset export via
``trade_rules_to_live_export`` (in the check phase), imports it as NEW Ruleset+EventAction rows via
``RulesImporter.import_multiple_rulesets`` (never touches the existing rulesets -- old ones are
left orphaned, not deleted, so this is reversible), repoints the target ExpertInstance's
enter_market_ruleset_id/open_positions_ruleset_id at the new rulesets, and writes the expert_params
via the expert's own ``save_settings`` (so value typing follows get_settings_definitions exactly,
same as any other settings save through the app).

The risk-manager toggles (use_atr_stop, regime_overlay_enabled) are written EXPLICITLY on every
deploy: each row gets what ITS OWN backtest ran with, and one line per row says so. ``--use-atr`` /
``--use-regime-overlay`` switch nothing on by themselves: they are the owner's confirmation, without
which a row that ran with the feature is refused (see ``_apply_rm_toggles``).

Usage: python tools/import_deploy_payload.py <payload.json> [--use-atr] [--use-regime-overlay]
           [--reset-leftovers | --keep-leftovers] [--shift-daily-clock-weekdays]
"""
import contextlib
import json
import math
import os
import signal
import sys
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

REPO = os.environ.get("BA2_REPO", r"C:\Users\basti\Documents\dev\BA2TradePlatform")
# This script's own directory, ABSOLUTE: deploy_option_lifecycle lives here.
_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in (REPO, os.path.join(REPO, "packages", "experts"), _TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

LIVE_DB = os.environ.get("BA2_LIVE_DB", os.path.expanduser(r"~\Documents\ba2\trade\db.sqlite"))

from ba2_common.core import db as _ba2_db  # noqa: E402
_ba2_db.configure_db(LIVE_DB)

from sqlalchemy import func, inspect, text  # noqa: E402
from sqlmodel import Session, SQLModel, col, delete, select  # noqa: E402

from ba2_common.core.db import (  # noqa: E402
    InstanceNotFound, add_instance, get_instance, ruleset_event_actions, update_instance,
)
from ba2_common.core.market_condition_rules import (  # noqa: E402
    PROFILE_SETTING, assert_market_conditions_resolved, assert_market_fields_live_servable,
    assert_market_fields_served, drop_unread_chain_profiles, OPTION_SOURCE_SETTING,
    assert_market_rule_actions, parse_profile_setting,
)
from ba2_common.core.deploy_parity import (  # noqa: E402
    BACKTEST_FORCED_SETTINGS, SCREENER_UNIVERSE_SETTING, explicit_default_settings, legacy_hold_settings,
    live_settings_from_universe,
    reportable_backtest_only, unmapped_screener_keys,
)
from ba2_common.core.assignment_hold import decide_live_assigned_stock  # noqa: E402
from ba2_common.core.entry_order import transaction_entry_tag  # noqa: E402
from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool  # noqa: E402
from ba2_common.core.models import ExpertInstance, ExpertSetting, Transaction  # noqa: E402
from ba2_common.core.rule_builders import tree_leaves, trigger_leaf_ids  # noqa: E402
from ba2_common.core.rules_convert import (  # noqa: E402
    live_actions_from_trade_rule, trade_rules_to_live_export,
)
from ba2_common.core.rules_export_import import RulesExporter, RulesImporter  # noqa: E402
from ba2_common.core.OptionRiskManagement import (  # noqa: E402
    REQUIRED_RAIL_SETTINGS, RISK_MANAGER_MODE_CLASSIC_OPTIONS,
)
from ba2_common.core.types import CAPITAL_HOLDING_TRANSACTION_STATUSES  # noqa: E402
from ba2_trade_platform.core.ExpertPriority import priority_from_settings  # noqa: E402
from ba2_trade_platform.core.option_lifecycle_service import (  # noqa: E402
    REQUIRED_SETTINGS as LIFECYCLE_REQUIRED_SETTINGS,
)
from deploy_option_lifecycle import assert_deployable_lifecycle  # noqa: E402
from deploy_option_exits import exits_for, is_option, lost_exits  # noqa: E402
from deploy_setting_owners import (  # noqa: E402
    OPTION_MANAGEMENT_SETTINGS, OPTION_PASS_THRESHOLDS, is_operator_setting,
)

#: What the live platform requires BY NAME of a ``classic_options`` sleeve: the lifecycle pass's
#: thresholds (it refuses to manage a sleeve without them, breaker and cover checks included) and
#: the entry rails (every option entry is refused without them). Built from the live code's OWN
#: constants, never a copy, so a requirement added upstream is enforced here with no edit.
LIVE_CLASSIC_OPTIONS_REQUIRED = tuple(dict.fromkeys(LIFECYCLE_REQUIRED_SETTINGS
                                                    + REQUIRED_RAIL_SETTINGS))


def _expert_class(name: str):
    """Resolve an expert class by name from the LIVE registry (no hardcoded import)."""
    from ba2_trade_platform.modules.experts import experts as _live_experts
    for cls in _live_experts:
        if cls.__name__ == name:
            return cls
    raise SystemExit(f"expert {name!r} not found in the live registry")


#: The risk-manager toggles most backtests ran WITHOUT, mapped to the flag that CONFIRMS deploying a
#: row that ran WITH one.
#:
#: Every run before the 2027 grids had both pinned off (a bool was stored as the JSON string "1" and
#: read as False; ``coerce_bool`` fixed the encoding and ``strategy_param_space.INERT_RM_TOGGLES``
#: then pinned them off so results stay comparable). A run launched with ``--rm-toggle-policy``
#: searches them, so one grid holds winners with and without the feature.
#:
#: On a row that ran without it, the genome's ``atr_multiplier`` / ``atr_period`` / ``regime_*_scale``
#: values are INERT -- carried, never read. The deploy says so, because a settings page showing
#: ``atr_multiplier = 5.0`` on a live instance reads exactly like a tuned parameter.
_PINNED_RM_TOGGLES = {
    "use_atr_stop": "--use-atr",
    "regime_overlay_enabled": "--use-regime-overlay",
}
_TOGGLE_GENES = {
    "use_atr_stop": "atr_multiplier / atr_period",
    "regime_overlay_enabled": "regime_risk_scale / regime_stop_scale / regime_tp_scale",
}


def _apply_rm_toggles(expert_params: dict, enabled: dict, *, label: str) -> None:
    """Give one row the RM toggles ITS OWN backtest ran with, and print one line saying which.

    ``expert_params`` carries what the backtest ACTUALLY ran with for each toggle (the ONE TABLE in
    ba2_common.core.deploy_parity, fed from the row's own model:* gene). That value is what gets
    written. ``enabled`` (the command-line flags) never switches a feature on: it is the owner's
    confirmation that a row which NEEDS the feature may be deployed with it. Without the
    confirmation such a row is refused (ValueError; the caller names the row and writes nothing),
    because deploying it switched off is a different strategy from the one that was scored.

    A payload that does not state a toggle was exported before the table existed, and every such run
    had it off. It is written False explicitly: the live default of ``use_atr_stop`` is True.
    """
    said, missing = [], []
    for setting, flag in _PINNED_RM_TOGGLES.items():
        stated = setting in expert_params
        on = coerce_bool(expert_params[setting]) if stated else False
        if on and not enabled[setting]:
            missing.append((setting, flag))
            continue
        expert_params[setting] = on
        if on:
            said.append(f"{setting} ON (its backtest ran with it, confirmed by {flag})")
        else:
            why = ("its backtest ran without it" if stated else
                   "the payload does not state it: exported before it was carried, when every run "
                   "had it off")
            said.append(f"{setting} off ({why}; {_TOGGLE_GENES[setting]} in its genome are inert, "
                        f"not tuned values)")
    if missing:
        raise ValueError(
            f"the backtest this row came from ran with {' and '.join(m[0] for m in missing)} on, and "
            f"{' '.join(m[1] for m in missing)} was not passed. Deploying it switched off would be a "
            f"strategy the backtest never scored. Pass {' '.join(m[1] for m in missing)} to confirm; "
            f"rows whose backtest ran without the feature keep it off.")
    print(f"  risk toggles of {label}: " + "; ".join(said))


_SHIFT_DAILY_FLAG = "--shift-daily-clock-weekdays"
_WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday")


def _clock_kind(execution_interval) -> str:
    """``"intraday"`` | ``"daily"`` | ``"other"`` for a payload's ``execution_interval``.

    Same split as the engine's ``price_source._is_intraday`` (m / h / min suffix = intraday);
    ``1d`` is the daily clock; anything else (1wk, 1mo, unknown spelling) is ``"other"``. A
    missing interval raises: the clock decides what a weekday MEANS, so it must never be guessed.
    """
    if execution_interval is None or not str(execution_interval).strip():
        raise ValueError(
            "the payload carries no execution_interval, so the clock its entry weekdays were "
            "scored on is unknown; refusing to copy a weekday schedule to live without it")
    iv = str(execution_interval).strip().lower()
    if iv.endswith("m") or iv.endswith("h") or iv.endswith("min"):
        return "intraday"
    if iv in ("1d", "d", "1day", "daily"):
        return "daily"
    return "other"


def live_entry_days(days: dict, execution_interval, *, shift_daily_clock: bool = False
                    ) -> tuple[dict, str]:
    """The LIVE entry weekdays equivalent to a backtest's, and a one-line note saying what was done.

    The entry weekday of a backtest is a CLOCK-DEPENDENT statement:

    * INTRADAY clock (the 5-minute clock every stored classic row ran on): the decision bar is
      09:30 of the weekday itself. Live fires at 09:30 of the same weekday. Copied unchanged.
    * DAILY clock (``1d``): the bar stamped D decides on D's CLOSE and fills at D+1's open, which
      is what live does when it fires at 09:30 of the NEXT trading day (reading data through D's
      close). A backtest "Monday" is therefore a live TUESDAY, "Friday" a live MONDAY. Copying
      the gene unchanged runs the strategy one session early with data one session older.

    A daily-clock schedule is REFUSED unless ``shift_daily_clock`` is passed, in which case each
    enabled weekday moves to the next trading weekday (Fri -> Mon). Refusing by default is the
    point: a deploy that silently misaligns looks exactly like one that is correct.
    """
    kind = _clock_kind(execution_interval)
    if kind == "intraday":
        return dict(days), f"execution_interval {execution_interval!r} is intraday: weekdays copied unchanged"
    if kind != "daily":
        raise ValueError(
            f"execution_interval {execution_interval!r} is neither intraday nor the 1d daily "
            f"clock; the live weekday equivalent is not defined, refusing to copy the schedule")
    if not shift_daily_clock:
        raise ValueError(
            f"this backtest ran on the DAILY clock ({execution_interval!r}): its entry weekday "
            f"decides on that day's close and fills the next session, so the live equivalent is "
            f"the NEXT trading weekday (backtest Monday = live Tuesday 09:30). Copying the "
            f"weekday unchanged would misalign the instance with its backtest. Re-run with "
            f"{_SHIFT_DAILY_FLAG} to deploy the shifted schedule (Mon->Tue ... Fri->Mon).")
    out = {d: False for d in days}
    for d, on in days.items():
        if not on:
            continue
        if d not in _WEEKDAY_NAMES:
            raise ValueError(
                f"entry day {d!r} is enabled but a daily clock has no {d} bars; refusing to shift "
                f"a weekday the backtest could not have evaluated")
        out[_WEEKDAY_NAMES[(_WEEKDAY_NAMES.index(d) + 1) % len(_WEEKDAY_NAMES)]] = True
    return out, (f"execution_interval {execution_interval!r} is the DAILY clock: entry weekdays "
                 f"shifted to the next trading weekday ({_SHIFT_DAILY_FLAG})")


#: The live decision time of a DAILY-clock deploy (owner 2026-11-02). A daily-clock backtest decides
#: on D's close and fills at D+1's open, so it has no intraday decision time and the stored "09:30"
#: is nominal. Live fires after the opening minutes instead: at 09:30-09:34 option chains came back
#: empty (APH 2026-10-15/20, BHP 2026-10-20 on 8082) and the opening spread is the day's widest,
#: which a live entry pays at the touch. The same reason moved the stock grids to 09:45/10:00.
DAILY_CLOCK_LIVE_TIME = "09:45"


def live_decision_times(times, execution_interval) -> tuple[list, str]:
    """The LIVE decision time(s) for a backtest's stored ``times``, and a one-line note.

    INTRADAY clock: the backtest decided at those bars, so live fires at the same times (copied).
    DAILY clock: no intraday time exists to copy; live fires at ``DAILY_CLOCK_LIVE_TIME``.
    Any other clock is refused, like ``live_entry_days``."""
    kind = _clock_kind(execution_interval)
    if kind == "intraday":
        return list(times), f"decision time(s) {list(times)} copied (intraday clock)"
    if kind != "daily":
        raise ValueError(
            f"execution_interval {execution_interval!r} is neither intraday nor the 1d daily "
            f"clock; the live decision time is not defined, refusing to copy the schedule")
    return [DAILY_CLOCK_LIVE_TIME], (
        f"daily clock: stored time(s) {list(times)} are nominal; live fires at "
        f"{DAILY_CLOCK_LIVE_TIME} (DAILY_CLOCK_LIVE_TIME, after the opening minutes)")


class RowRefused(ValueError):
    """A payload row this tool must not deploy. Raised by ``check_row`` only: before any write."""


@dataclass
class RowPlan:
    """One checked row: everything ``write_row`` needs, so that writing decides nothing."""
    label: str
    backtest_id: Any
    expert_name: str
    expert_cls: type
    #: None = create the instance.
    instance_id: Optional[int]
    account_id: Optional[int]
    #: Used for a NEW instance only.
    virtual_equity_pct: float
    #: The payload row itself (``priority`` is read from it at write time).
    entry: Dict[str, Any]
    live_export: Dict[str, Any]
    expert_params: Dict[str, Any]
    #: Settings of the previous strategy to put back on the class default ({key: default}).
    resets: Dict[str, Any]
    #: ... or left in force because the operator said so, as printed text.
    kept: List[str]


@contextlib.contextmanager
def _ctrl_c_held():
    """Ctrl-C pressed inside the block is raised at its END: a commit and the note that it happened
    must not be separated."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pressed = []
    previous = signal.signal(signal.SIGINT, lambda *_: pressed.append(1))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if pressed:
        raise KeyboardInterrupt


@contextlib.contextmanager
def one_transaction(on_commit: Callable[[], None]):
    """Every DB write made in the block is ONE SQLite transaction: all of it, or none of it.

    The helpers a deploy goes through (``add_instance``, ``RulesImporter``, ``update_instance``,
    ``save_settings`` -- one commit per KEY) each open their own ``Session(get_engine())`` and
    commit it. Here ``get_engine()`` answers with one CONNECTION whose transaction is already open,
    inside a savepoint: SQLAlchemy then turns each session's commit into the release of its own
    savepoint, and only the ``outer.commit()`` below reaches the file. So an exception at any step
    -- or a killed process -- leaves the database exactly as it was, and the running platform
    (another process, WAL) never sees a half-written instance.

    ``BEGIN IMMEDIATE`` is sent by hand: pysqlite opens a transaction only before the first
    INSERT/UPDATE, and a savepoint released outside one would commit.

    For this single-threaded command only. It swaps the module's engine rather than adding a
    parameter to four shared helpers: a change under ``packages/`` that a backtest imports raises
    the workers' minimum version, which cannot be pushed while a grid runs.

    ``on_commit`` runs as soon as the row is in the database, before anything is printed and with
    Ctrl-C held back: whatever happens next, the caller knows the row is live.
    """
    engine = _ba2_db.get_engine()
    with engine.connect() as conn:
        outer = conn.begin()
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            inner = conn.begin_nested()
            _ba2_db._engine = conn
            try:
                yield
            finally:
                _ba2_db._engine = engine
        except BaseException:
            outer.rollback()
            raise
        with _ctrl_c_held():
            try:
                inner.commit()
                outer.commit()
            except BaseException:
                outer.rollback()
                raise
            on_commit()


def _state(plan: RowPlan) -> Dict[str, list]:
    """What a deploy of ``plan`` writes, raw: the instance's five fields, the settings it sets or
    resets, the rules of both its rulesets, and how many instances / rulesets carry the row's label.
    Read before the write and again after a rollback, so "back to its previous state" is something the
    tool READ, not something it hopes.

    ONLY that. The running platform goes on writing to this database (another setting of the instance,
    a user's edit elsewhere, a new instance), and none of it says anything about the rollback."""
    with Session(_ba2_db.get_engine()) as session:
        def rows(sql, **kw):
            return [tuple(r) for r in session.execute(text(sql), kw)]

        out = {"labelled": rows("SELECT COUNT(*) FROM expertinstance WHERE alias=:label",
                                label=plan.label)}
        for ruleset in plan.live_export["rulesets"]:
            out[ruleset["name"]] = rows(
                "SELECT id FROM ruleset WHERE substr(name, 1, length(:n)) = :n ORDER BY id",
                n=ruleset["name"])
        if plan.instance_id is not None:
            written = {**plan.expert_params, **plan.resets}
            out["instance"] = rows(
                "SELECT alias, priority, user_description, enter_market_ruleset_id, "
                "open_positions_ruleset_id FROM expertinstance WHERE id=:i", i=plan.instance_id)
            out["settings"] = [r for r in rows(
                "SELECT key, value_str, value_json, value_float FROM expertsetting "
                "WHERE instance_id=:i ORDER BY key", i=plan.instance_id) if r[0] in written]
            out["rules"] = rows(
                "SELECT l.*, e.* FROM expertinstance x JOIN ruleset_eventaction_link l ON "
                "l.ruleset_id IN (x.enter_market_ruleset_id, x.open_positions_ruleset_id) "
                "JOIN eventaction e ON e.id = l.eventaction_id WHERE x.id=:i "
                "ORDER BY l.ruleset_id, l.order_index, e.id", i=plan.instance_id)
    return out


class RoundTripMismatch(RuntimeError):
    """What was read back after writing a row is not what the payload says."""


def _setting_kind(expert_cls: type, key: str) -> Optional[str]:
    """The declared type of a setting, or None for a key the expert class does not declare."""
    definitions = expert_cls.get_merged_settings_definitions()
    return definitions[key]["type"] if key in definitions else None


def _refuse_unstorable(expert_cls: type, expert_params: Dict[str, Any]) -> None:
    """Refuse a value the settings table cannot give back as it was scored, BEFORE any write:
    ``14.5`` in an int setting comes back 14, and a bool under a name the class does not declare
    comes back as the text "false" (which reads as true)."""
    bad = []
    for key, value in expert_params.items():
        kind = _setting_kind(expert_cls, key)
        try:
            if kind == "bool":
                coerce_bool(value)
            elif kind in ("int", "float"):
                number = float(value)
                if not math.isfinite(number) or (kind == "int" and int(number) != number):
                    raise ValueError
            elif kind in ("json", "list"):
                if not isinstance(value, (dict, list) if kind == "json" else list):
                    raise ValueError
            elif kind is None and isinstance(value, bool):
                raise ValueError
        except (TypeError, ValueError):
            bad.append(f"{key}={value!r} ({f'declared {kind}' if kind else 'not declared'})")
    if bad:
        raise RowRefused(f"setting value(s) {expert_cls.__name__} cannot store as they were scored: "
                         f"{'; '.join(bad)}")


def _same_value(kind: Optional[str], want: Any, got: Any) -> bool:
    """Is ``got`` (read back, typed) the payload's ``want``, whatever spelling it came in?"""
    if want is None or got is None:
        return want is got
    if kind == "bool":
        return isinstance(got, bool) and coerce_bool(want) == got
    if isinstance(got, (int, float)) and not isinstance(got, bool):
        return math.isclose(float(want), float(got), rel_tol=1e-12, abs_tol=1e-12)
    if isinstance(want, (dict, list)):
        return json.loads(json.dumps(want)) == got
    return str(want) == got


def verify_row(plan: RowPlan, inst_id: int) -> str:
    """Read the instance back and compare it with the plan: every setting (typed, through a FRESH
    expert object, with the class default standing in for an absent one, i.e. what live will act on),
    every rule of both rulesets in order, and the instance's own fields. Raises
    ``RoundTripMismatch`` naming every difference; returns a one-line summary."""
    wrong = []
    inst = get_instance(ExpertInstance, inst_id)
    fields = {"alias": plan.label, "expert": plan.expert_name,
              "priority": priority_from_settings(plan.entry, current=inst.priority)}
    if plan.instance_id is None:
        fields.update(account_id=plan.account_id, virtual_equity_pct=plan.virtual_equity_pct,
                      enabled=True)
    for name, want in fields.items():
        if getattr(inst, name) != want:
            wrong.append(f"{name}: payload {want!r}, stored {getattr(inst, name)!r}")

    definitions = plan.expert_cls.get_merged_settings_definitions()
    settings = plan.expert_cls(inst_id).settings
    for key, want in {**plan.expert_params, **plan.resets}.items():
        got = settings[key] if key in settings else None
        if got is None and key in definitions:
            got = definitions[key].get("default")
        if not _same_value(_setting_kind(plan.expert_cls, key), want, got):
            said = "default" if key in plan.resets else "payload"
            wrong.append(f"setting {key}: {said} {want!r}, stored {got!r}")

    n_rules = 0
    expected = {rs["subtype"]: rs for rs in plan.live_export["rulesets"]}
    compared = ("type", "subtype", "triggers", "actions", "continue_processing", "extra_parameters",
                "order_index")
    for subtype, ruleset_id in (("enter_market", inst.enter_market_ruleset_id),
                                ("open_positions", inst.open_positions_ruleset_id)):
        if subtype not in expected or ruleset_id is None:
            if subtype in expected or ruleset_id is not None:
                wrong.append(f"{subtype} ruleset: payload "
                             f"{'has one' if subtype in expected else 'has none'}, instance points "
                             f"at {ruleset_id}")
            continue
        body = RulesExporter.export_ruleset(ruleset_id)["ruleset"]
        if body["subtype"] != subtype:
            wrong.append(f"{subtype} ruleset: {ruleset_id} is an {body['subtype']} ruleset")
        want, got = ([{k: r[k] for k in compared} for r in rules]
                     for rules in (json.loads(json.dumps(expected[subtype]["rules"])), body["rules"]))
        n_rules += len(want)
        if len(want) != len(got):
            wrong.append(f"{subtype} rules: payload {len(want)}, stored {len(got)}")
        for i, (w, g) in enumerate(zip(want, got)):
            for k in compared:
                if w[k] != g[k]:
                    name = expected[subtype]["rules"][i]["name"]
                    wrong.append(f"{subtype} rule {name!r} {k}: payload {w[k]!r}, stored {g[k]!r}")
    if wrong:
        raise RoundTripMismatch("ROUND TRIP: what was stored is not what the payload says -- "
                                + "; ".join(wrong))
    return (f"round trip: {n_rules} rule(s) and {len(plan.expert_params)} setting(s) read back, "
            f"identical to the payload"
            + (f"; {len(plan.resets)} leftover setting(s) RESET to the default and read back"
               if plan.resets else "")
            + (f"; but {len(plan.kept)} leftover setting(s) KEPT, which the backtest did not run with: "
               f"{', '.join(plan.kept)}" if plan.kept else ""))


#: Every field of a payload row this tool knows, by place: applied, or named below as not applied.
#: Anything else is reported by ``_say_what_is_not_applied``. Adding a name here is a statement that
#: the code reads it (or that it states nothing a live instance could use).
_KNOWN_FIELDS = {
    "": {"backtest_id", "target_instance_id", "account_id", "virtual_equity_pct", "expert_name",
         "label", "priority", "ruleset", "settings"},
    "ruleset": {"entry_rules", "exit_rules", "backtest_id", "name", "optimized_genes"},
    "settings": {"settings", "universe", "execution", "execution_interval", "backtest_only",
                 "benchmark_regime", "expert",
                 # what the run was, not how it trades:
                 "backtest_id", "name", "engine_type", "start_date", "end_date", "initial_capital",
                 "fr_top_n_repaired"},
    "settings.settings": {"expert_params"},
    "settings.universe": {"mode", "symbols", "screener_settings", "screener_store",
                          "screener_cadence_days"},
    "settings.execution": {"run_schedule_override", "manage_times", "enable_short", "seed",
                           "fill_model", "warmup_days", "commission", "slippage"},
    "settings.execution.run_schedule_override": {"days", "times"},
}
#: Known, and meaningless live: how the SIMULATION ran.
_SIMULATION_ONLY = ("seed", "fill_model", "warmup_days", "commission", "slippage")
_SECRET_NAMES = ("key", "token", "secret", "password")


def _show(key: str, value: Any) -> str:
    """``key=value`` for the console: never a credential, and nothing long."""
    if any(s in key.lower() for s in _SECRET_NAMES):
        return f"{key}=<not shown>"
    text_ = repr(value)
    return f"{key}={text_ if len(text_) <= 80 else text_[:77] + '...'}"


_RESET_FLAG = "--reset-leftovers"
_KEEP_FLAG = "--keep-leftovers"


def _leftovers(expert_cls: type, stored: Dict[str, Any], expert_params: Dict[str, Any], *,
               label: str) -> Dict[str, Any]:
    """{key: stored value} of the PREVIOUS strategy's settings the new payload does not state.

    ``save_settings`` deletes nothing, so each of these would stay in force, while this row's backtest
    ran with the class default. Not counted: a value that IS the default, and what belongs to the
    operator (``deploy_setting_owners``, with the reasons). A stored key the class does not declare is
    only named: nothing reads it and it has no default to go back to."""
    definitions = expert_cls.get_merged_settings_definitions()
    undeclared = sorted(k for k, v in stored.items()
                        if v is not None and k not in definitions and k not in expert_params)
    if undeclared:
        print(f"  NOTE: {label}: the instance also stores {undeclared}, which {expert_cls.__name__} does "
              f"not declare: left alone, read by nothing")
    return {k: v for k, v in sorted(stored.items())
            if v is not None and k in definitions and k not in expert_params
            and v != definitions[k].get("default")
            and not is_operator_setting(expert_cls.__name__, k)}


def _held_positions(inst_id: int) -> List[Transaction]:
    """The instance's transactions that are waiting, open or closing."""
    with Session(_ba2_db.get_engine()) as session:
        return list(session.exec(
            select(Transaction).where(Transaction.expert_id == inst_id)
            .where(col(Transaction.status).in_(CAPITAL_HOLDING_TRANSACTION_STATUSES))
            .order_by(col(Transaction.id))).all())


def _current_exit_rules(inst_id: int) -> List[tuple]:
    """``(name, triggers, actions)`` of the instance's open-positions ruleset, as stored now."""
    ruleset_id = get_instance(ExpertInstance, inst_id).open_positions_ruleset_id
    return [] if ruleset_id is None else [
        (rule.name, rule.triggers, rule.actions) for rule in ruleset_event_actions(ruleset_id)]


def _new_exit_rules(live_export: Dict[str, Any]) -> List[tuple]:
    return [(rule["name"], rule["triggers"], rule["actions"]) for ruleset in live_export["rulesets"]
            if ruleset["subtype"] == "open_positions" for rule in ruleset["rules"]]


def _option_management_changes(expert_cls: type, inst_id: int, written: Dict[str, Any],
                               live_export: Dict[str, Any], held: List[Transaction]) -> List[str]:
    """What the row changes about who manages the options in ``held``, as text, one line each: the
    settings it writes (``deploy_setting_owners`` holds the list and the reasons), and the exit rules it
    replaces (``deploy_option_exits``: a rule that can close a held option today with no successor).

    Reads the STORED settings and rules now, every time it is called: the check phase and the write must
    each judge what is there."""
    options = [t for t in held if is_option(t)]
    if not options:
        return []
    definitions = expert_cls.get_merged_settings_definitions()
    stored = expert_cls(inst_id).settings
    after = {**stored, **written}

    def effective(settings, key):
        value = settings[key] if key in settings else None
        return definitions[key].get("default") if value is None else value

    modes = {effective(s, "risk_manager_mode") for s in (stored, after)}
    keys = {k: why for k, why in OPTION_MANAGEMENT_SETTINGS.items() if k not in _ASSIGNMENT_KEYS}
    if RISK_MANAGER_MODE_CLASSIC_OPTIONS in modes:
        keys.update(OPTION_PASS_THRESHOLDS)
    changes = [f"{key}: {effective(stored, key)!r} -> {effective(after, key)!r} ({why})"
               for key, why in keys.items()
               if not _same_value(_setting_kind(expert_cls, key), effective(after, key),
                                  effective(stored, key))]
    for txn in options:
        tag = transaction_entry_tag(txn.id)
        was, will = (_keeps_assigned_stock(settings, tag, txn.id) for settings in (stored, after))
        if was != will:
            say = {True: "KEPT", False: "SOLD"}
            changes.append(f"stock assigned to transaction {txn.id}: {say[was]} today, {say[will]} after "
                           f"({' / '.join(_ASSIGNMENT_KEYS)})")
    return changes + lost_exits(options, held, _current_exit_rules(inst_id), _new_exit_rules(live_export))


_ASSIGNMENT_KEYS = ("hold_assigned_stock", "hold_assigned_stock_tags")


def _keeps_assigned_stock(settings: Dict[str, Any], tag: Optional[int], txn_id: int) -> bool:
    """The LIVE decision for one position, from settings as the app would read them."""
    policy = {k: settings[k] if k in settings else None for k in _ASSIGNMENT_KEYS}
    if policy["hold_assigned_stock"] is not None:
        policy["hold_assigned_stock"] = coerce_bool(policy["hold_assigned_stock"])
    return decide_live_assigned_stock(policy, tag, where=f"transaction {txn_id}").hold


def _refuse_option_management_change(inst_id: int, options: List[Transaction], changes: List[str],
                                     *, hint: str = "") -> None:
    """No flag overrides this: a held option would change hands without anybody deciding it."""
    if changes:
        raise RowRefused(
            f"instance {inst_id} holds {len(options)} option position(s) "
            f"({', '.join(str(t.id) for t in options)}), and this deploy would change who manages them:"
            + "".join(f"\n      {change}" for change in changes) + f"\n  Close them first{hint}.")


def _say_what_is_not_applied(entry: Dict[str, Any], inst: Optional[ExpertInstance],
                             stored: Dict[str, Any], expert_cls: type,
                             expert_params: Dict[str, Any]) -> None:
    """Print everything the row states that will NOT reach the instance. ``stored`` is what the
    instance holds next to ``expert_params`` (resets included). Refuses nothing: each line is for the
    operator."""
    label = entry["label"]
    for place, known in _KNOWN_FIELDS.items():
        node = entry
        for part in filter(None, place.split(".")):
            node = (node or {}).get(part)
        for key in sorted(set(node or {}) - known):
            print(f"  WARNING: {label}: the payload carries {place + '.' if place else ''}"
                  f"{_show(key, node[key])}, which this tool does not know: NOT applied")

    # RULES. The converter is the one the backtest engine seeds its rules with, so what it drops
    # here the backtest ran without too -- but the payload shows it, so it is named.
    for side in ("entry_rules", "exit_rules"):
        for i, rule in enumerate(entry["ruleset"][side] or []):
            name = f"{side} {(rule.get('name') or rule.get('id') or i)!r}"
            if rule.get("enabled") is False:
                print(f"  NOTE: {label}: {name} is disabled in the genome: not deployed")
                continue
            for action in rule.get("actions") or []:
                if live_actions_from_trade_rule({"actions": [action]}) is None:
                    print(f"  WARNING: {label}: {name}: action "
                          f"{action.get('action_type') or action.get('action')!r} has no live form: "
                          f"NOT applied (the backtest ran without it too)")
            leaves = list(tree_leaves(rule.get("conditions")))
            kept = trigger_leaf_ids(rule.get("conditions"))
            for n, leaf in enumerate(leaves):
                if f"cond_{n}" not in kept:
                    print(f"  WARNING: {label}: {name}: condition {leaf.get('id') or n!r} "
                          f"({leaf.get('field')}) has no live form: NOT applied (the backtest ran "
                          f"without it too)")

    execution = entry["settings"].get("execution") or {}
    universe = entry["settings"].get("universe") or {}
    simulated = [_show(k, execution[k]) for k in _SIMULATION_ONLY if execution.get(k) is not None]
    if universe.get("screener_cadence_days") is not None:
        simulated.append(f"screener_cadence_days={universe['screener_cadence_days']!r} (live screens "
                         f"at each scheduled entry run)")
    if simulated:
        print(f"  not applied (how the simulation ran): {', '.join(simulated)}")
    if (execution.get("enable_short") is not None and "enable_sell" in expert_params
            and bool(execution["enable_short"]) != coerce_bool(expert_params["enable_sell"])):
        print(f"  WARNING: {label}: execution.enable_short={execution['enable_short']!r} but "
              f"enable_sell={expert_params['enable_sell']!r}: enable_sell is what gets applied")

    if universe.get("mode") == "static":
        method = "instrument_selection_method"
        now = expert_params.get(method) or stored.get(method) or "static"
        print(f"  {'NOTE' if now != 'screener' else 'WARNING'}: {label}: static universe of "
              f"{len(universe.get('symbols') or [])} symbol(s): NOT applied; the instance selects its "
              f"instruments by {method}={now!r}"
              + (" and has NO instrument enabled: it will not trade until you set the list"
                 if now == "static" and not stored.get("enabled_instruments") else ""))

    for row in BACKTEST_FORCED_SETTINGS:
        key = row.live_setting
        if key is None or not row.applied_in_backtest or key in expert_params:
            continue
        value = stored.get(key)
        print(f"  WARNING: {label}: the payload does not state {key}, which every backtest is run "
              f"with explicitly; the instance keeps "
              + (f"its stored {value!r}" if value is not None else
                 f"the default {expert_cls.get_merged_settings_definitions()[key]['default']!r}")
              + ". Re-export the backtest.")

    undeclared = sorted(k for k in expert_params if _setting_kind(expert_cls, k) is None)
    if undeclared:
        print(f"  WARNING: {label}: {undeclared} are not settings {expert_cls.__name__} declares: "
              f"stored, but probably read by nothing")
    if inst is None:
        return
    if entry.get("virtual_equity_pct") is not None and entry["virtual_equity_pct"] != inst.virtual_equity_pct:
        print(f"  NOTE: {label}: virtual_equity_pct stays {inst.virtual_equity_pct:g} (the payload's "
              f"{entry['virtual_equity_pct']:g} is for a new instance)")
    if entry.get("account_id") is not None and int(entry["account_id"]) != inst.account_id:
        print(f"  WARNING: {label}: the payload names account {entry['account_id']}, instance "
              f"{inst.id} is on account {inst.account_id} and stays there")


def _live_schedules(entry: Dict[str, Any], *, shift_daily_clock: bool) -> Optional[Dict[str, dict]]:
    """The two live schedule settings of a row, or None when its payload states no cadence.

    THE ENTRY WEEKDAYS MEAN SOMETHING DIFFERENT PER CLOCK: see ``live_entry_days``. Refused: a
    schedule with days and no time, an empty manage time list, a time whose pass cannot finish
    before the close, and a clock whose live equivalent is not defined."""
    execution = entry["settings"].get("execution") or {}
    sched = execution.get("run_schedule_override") or {}
    if not sched.get("days"):
        return None
    if not sched.get("times"):
        raise RowRefused("the stored schedule carries days but NO decision time; refusing to guess "
                         "one (live must fire at the time the backtest decided at)")
    from ba2_common.core.schedule_genes import live_deploy_time_refusal, normalise_hhmm
    entry_times = [normalise_hhmm(t) for t in sched["times"]]   # '9:30' -> '09:30'
    # goal2027 2.4: a split-gene payload carries the MANAGE time(s) separately (execution.manage_times);
    # absent -> the manage schedule uses the entry times, as before. BOTH lists face the same refusal.
    manage_times = execution.get("manage_times")
    if manage_times is not None:
        if not manage_times:
            raise RowRefused("execution.manage_times is present but empty; refusing to guess "
                             "the open-positions time")
        manage_times = [normalise_hhmm(t) for t in manage_times]
    for t in entry_times + list(manage_times or []):
        late = live_deploy_time_refusal(t)
        if late:
            raise RowRefused(late)
    interval = entry["settings"].get("execution_interval")
    days, clock_note = live_entry_days({d: bool(v) for d, v in sched["days"].items()}, interval,
                                       shift_daily_clock=shift_daily_clock)
    print(f"entry weekday clock: {clock_note}")
    # The deployment fires at the backtest's OWN decision time (a strategy optimized at
    # 09:40 is deployed at 09:40): copied from the stored schedule, never defaulted. A
    # DAILY-clock backtest has no intraday time, so it fires at DAILY_CLOCK_LIVE_TIME.
    times, time_note = live_decision_times(entry_times, interval)
    print(f"decision time: {time_note}")
    live_manage = times if manage_times is None else live_decision_times(manage_times, interval)[0]
    return {
        "execution_schedule_enter_market": {
            "days": days, "times": list(times), "time_basis": "market"},
        # EXITS RUN EVERY WEEKDAY, not on the entry cadence. Entry is typically one or two
        # days a week (that is when the screener re-ranks), but an open position's stop and
        # target have to be evaluated daily -- inheriting the entry schedule here would
        # leave live positions unmanaged for the rest of the week.
        "execution_schedule_open_positions": {
            "days": {d: d not in ("saturday", "sunday") for d in days},
            "times": list(live_manage), "time_basis": "market"},
    }


def check_row(entry: Dict[str, Any], enabled: Dict[str, bool], *,
              shift_daily_clock: bool, leftovers: Optional[str]) -> RowPlan:
    """Everything that can REFUSE one row, and the plan of what will be written for it.

    READS ONLY. ``main`` calls this for every row of the file before the first write of the first
    one, so a refusal can never leave an instance half deployed (found 2026-12-21: the ATR/regime
    refusal ran after the instance was already pointed at the new rulesets). A new check belongs
    HERE; raise ``RowRefused`` or another ``ValueError`` with the reason.

    ``leftovers`` is the operator's choice for the previous strategy's settings: ``_RESET_FLAG``,
    ``_KEEP_FLAG`` or None (a row that has any is refused).
    """
    inst_id = entry["target_instance_id"]
    label = entry["label"]
    expert_name = entry["expert_name"]   # payload is authoritative; no silent default
    entry_rules = entry["ruleset"]["entry_rules"]
    exit_rules = entry["ruleset"]["exit_rules"]
    expert_params = dict(entry["settings"]["settings"]["expert_params"])

    # THE CLASSIC_OPTIONS REQUIREMENTS. Found live 2026-11-13: four instances deployed without the
    # lifecycle thresholds came up enabled, and the first option they held stopped the live option
    # pass for good -- no premium management, no breaker update, no cover check. A payload that would
    # do that is refused here by setting name (deploy_option_lifecycle.assert_deployable_lifecycle).
    verified = assert_deployable_lifecycle(expert_params, entry_rules, exit_rules,
                                           LIVE_CLASSIC_OPTIONS_REQUIRED, where=label)
    if verified is not None:
        print(f"{label}: classic_options -- states every setting the live option pass "
              f"requires ({', '.join(LIVE_CLASSIC_OPTIONS_REQUIRED)}); lifecycle thresholds in "
              f"the backtest's form: {verified}")

    # MARKET-CONDITION GATES. The ruleset carries the leaves and the SETTING says which profile
    # feeds them, and the two travel in different halves of the payload. Refused here:
    #
    #   * an unregistered profile name -- a payload built against a newer ba2_common -- would
    #     leave the live resolver unable to build a reader at all;
    #   * a gated ruleset whose leaf field no listed profile serves (the empty setting being
    #     the common case) deploys a strategy that CANNOT ENTER: every gated entry is refused
    #     for ever, and the instance looks exactly like one whose strategy found no setup.
    #
    # ``expert_params`` is the payload's own dict and nothing below adds or removes the
    # profile key (the universe block, the RM toggles, the forced instrument-selection method
    # and the schedule all write other names), so checking it here checks what gets saved.
    #
    # The EXIT rules too (plan 2026-09-24 Task B2), for the same reason and in the same place:
    #   * an unserved exit leaf reads unknown for ever -- the exit it guards never happens;
    #   * a market leaf on an exit rule that does more than close or adjust TP/SL, or that
    #     sits under OR/NOT, is refused (``assert_market_rule_actions``);
    #   * an unresolved optimizer template on EITHER side is refused.
    mc_profiles = parse_profile_setting(expert_params.get(PROFILE_SETTING))
    # A profile with no live source that NO leaf reads (an all-off iv genome) is dropped from the
    # setting: it decides nothing, and live would report "NO live data source" every pass.
    mc_profiles, _unread = drop_unread_chain_profiles(mc_profiles, entry_rules, exit_rules)
    if _unread:
        expert_params[PROFILE_SETTING] = ",".join(mc_profiles)
        print(f"NOTE: {label}: dropped market-condition profile(s) {list(_unread)} from "
              f"{PROFILE_SETTING}: no rule leaf reads them")
    # an iv-v1 gate is deployable only if trained on an option source live reads (alphavantage).
    _osrc = expert_params.get(OPTION_SOURCE_SETTING)
    assert_market_fields_live_servable(entry_rules, f"{label}: entry rules", _osrc)
    assert_market_fields_live_servable(exit_rules, f"{label}: exit rules", _osrc)
    assert_market_fields_served(entry_rules, mc_profiles, where=f"{label}: entry rules")
    assert_market_fields_served(exit_rules, mc_profiles, where=f"{label}: exit rules")
    assert_market_rule_actions(exit_rules, f"{label}: exit rules")
    assert_market_conditions_resolved(entry_rules, f"{label}: entry rules")
    assert_market_conditions_resolved(exit_rules, f"{label}: exit rules")
    # THE CONVERTER refuses the rest (pure, writes nothing): a NOT group, a condition tree too wide
    # to expand into AND-rules, a rule that would convert always-true, or a market field this
    # installation has no event type for (importing would drop the gate and trade the strategy
    # ungated). Its result IS what gets imported.
    live_export = trade_rules_to_live_export(entry_rules, exit_rules, name=label)
    print(f"live_export: {len(live_export['rulesets'])} ruleset(s) "
          f"({[r['subtype'] for r in live_export['rulesets']]})")
    # SPY regime gates: live reads SPY from FMP. A backtest on another source is a WARNING, not
    # a refusal (the gate itself is served by the host, no profile needed).
    from ba2_common.core.benchmark_regime import benchmark_import_warnings
    for _w in benchmark_import_warnings(entry["settings"].get("benchmark_regime"),
                                        entry_rules, exit_rules):
        print(f"WARNING: {label}: {_w}")
    if mc_profiles:
        print(f"market-condition profile(s): {list(mc_profiles)} (every market gate in the "
              f"entry and exit rules is served)")

    schedules = _live_schedules(entry, shift_daily_clock=shift_daily_clock)

    # THE TARGET.
    inst = None
    if inst_id is None:
        if entry.get("account_id") is None:
            raise RowRefused("target_instance_id is null but no account_id in payload")
        priority_from_settings(entry)
    else:
        try:
            inst = get_instance(ExpertInstance, inst_id)
        except InstanceNotFound:
            raise RowRefused(f"ExpertInstance {inst_id} not found in {LIVE_DB}") from None
        if inst.expert != expert_name:
            raise RowRefused(f"instance {inst_id} is expert={inst.expert!r}, "
                             f"expected {expert_name!r}")
        priority_from_settings(entry, current=inst.priority)
        print(f"current rulesets: enter={inst.enter_market_ruleset_id} "
              f"open={inst.open_positions_ruleset_id}")
    if entry["settings"].get("expert") not in (None, expert_name):
        raise RowRefused(f"the settings were exported for expert {entry['settings']['expert']!r}, "
                         f"the row says {expert_name!r}")
    expert_cls = _expert_class(expert_name)
    # NONE IS NOT A VALUE. The settings reader answers a stored None with the class default (live and
    # in a backtest), so a payload None says the same as leaving the key out.
    definitions = expert_cls.get_merged_settings_definitions()
    for key in [k for k, v in expert_params.items() if v is None]:
        del expert_params[key]
        print(f"  {key}=None in the payload: treated as absent"
              + (f" (default {definitions[key].get('default')!r})" if key in definitions else ""))
    #: What the instance stores today, typed ({} for a new one).
    stored = dict(expert_cls(inst_id).settings) if inst_id is not None else {}

    def _prior(key):
        value = stored[key] if key in stored else None
        if value is not None:
            return value
        return definitions[key].get("default")

    # THE UNIVERSE BLOCK, which this tool used to DROP -- the common root of review
    # findings V1 (the six screener:* genes) and V2 (the $100 underlying-price cap every
    # option grid screened on). The exporter has always built it; consuming only
    # ``settings.expert_params`` meant a genome selected on cheap names was deployed onto
    # whatever universe the live instance happened to have. The live settings mostly exist
    # under the same names -- but NOT all of them: the run-level base settings use the metric
    # store's unprefixed vocabulary, so live_settings_from_universe canonicalises them onto
    # the screener_* names StockScreener reads (2026-09-07; see its docstring).
    universe_params = live_settings_from_universe(entry["settings"].get("universe"))
    # A screener key that reaches live under a name nothing reads is inert, and silence is
    # how `market_cap_max` survived six deploys with the whole upper bound of the cap band
    # missing (parity review 2026-09-07). live_settings_from_universe now canonicalises the
    # known ones; anything left over gets said out loud rather than written and forgotten.
    stray = unmapped_screener_keys(entry["settings"].get("universe"))
    if stray:
        print(f"  WARNING: screener key(s) with no live setting of that name: {stray} -- "
              f"they will be stored but NOTHING READS THEM")
    if universe_params:
        # The universe is part of WHAT WAS SCORED, so it wins over the run's base settings
        # for the same reason the forced gates do.
        expert_params = {**expert_params, **universe_params}
        # NOTHING is left to StockScreener's defaults (price_min 20, volume_min 500,000, float_min 10M ...):
        # every selection key is written explicitly (the "off" value for a bound the backtest never stated)
        from ba2_common.core.deploy_parity import complete_screener_settings
        expert_params = {**expert_params, **complete_screener_settings(expert_params)}   # None resolved to the table value, never written
        print(f"universe: {len(universe_params)} screener setting(s) carried into "
              f"expert_params ({SCREENER_UNIVERSE_SETTING}="
              f"{universe_params[SCREENER_UNIVERSE_SETTING]!r})")
    # The RM toggles: what THIS row's backtest ran with; refused without the owner's confirmation.
    _apply_rm_toggles(expert_params, enabled, label=label)
    # Settings a payload omits when the backtest ran on the default, written EXPLICITLY:
    # save_settings never deletes, so an omitted key would keep whatever a PRIOR deploy put
    # there (e.g. macro_short_side="mirror" from an option genome under a new equity one).
    for key, value in explicit_default_settings(expert_cls, expert_params).items():
        expert_params[key] = value
        print(f"  {key}={value!r} (absent from the payload = the expert default; written "
              f"explicitly so a prior deploy's value cannot survive)")

    # INSTRUMENT SELECTION, forced when the expert class declares one. Same failure mode as
    # the two settings below, found live 2026-09-13 on the first Senate deploy (instance 13).
    #
    # A basket expert -- FMPSenateTraderWeight, FMPSenateTraderCopy -- picks its own symbols
    # and declares required_instrument_selection_method="expert". JobManager only creates the
    # single placeholder EXPERT job when the INSTANCE's instrument_selection_method says
    # "expert"; the setting defaults to "static", and a static instance with no instrument
    # rows yields an empty list, so `_get_enabled_instruments` returns [] and NO enter_market
    # job is ever created. The instance comes up enabled, correctly configured, schedule
    # attached, visible in the UI -- and never trades. Indistinguishable from a strategy that
    # found no setup, which is exactly the trap the two lines below already exist to close.
    #
    # ASSIGNED, not setdefault: this is a hard requirement of the expert class, not a
    # default. A payload (or an operator) disagreeing with it is wrong by construction, and
    # silently honouring that disagreement is what cost instance 13 its first trading day.
    # Applied for an EXISTING instance too -- a re-deploy onto a wrongly-configured row must
    # repair it, not inherit the fault.
    required_ism = (expert_cls.get_expert_properties() or {}).get(
        "required_instrument_selection_method")
    if required_ism:
        prior = _prior("instrument_selection_method")
        expert_params["instrument_selection_method"] = required_ism
        if prior != required_ism:
            print(f"instrument_selection_method: {prior!r} -> {required_ism!r} "
                  f"(REQUIRED by {expert_cls.__name__}; without it JobManager creates "
                  f"no enter_market job and the instance never trades)")

    if inst_id is None:
        # Defaults to False; without it the instance analyses and never trades. The export
        # now carries it explicitly (deploy_parity), so this is a floor for an OLD payload.
        expert_params.setdefault("allow_automated_trade_opening", True)

    # THE SCHEDULE -- applied on EVERY deploy, not only on creation.
    #
    # The payload carries the backtest's own cadence as execution.run_schedule_override.
    # Originally nothing wrote it at all, so a freshly deployed instance came up enabled,
    # correctly configured, and with NO schedule -- it loaded, showed in the UI and never
    # fired (found 2026-09-06 on five instances with an empty Scheduled Jobs table). That was
    # fixed for NEW instances only, which left the mirror-image bug:
    #
    # RE-DEPLOYING a DIFFERENT strategy onto an EXISTING instance kept the OLD cadence. The
    # GA optimizes the entry WEEKDAY (see reference-ga-schedule-genes), so the instance then
    # runs the new genome on the previous strategy's calendar -- a silent parity break, with
    # every other setting correct. Hit live 2026-09-14 swapping prod instance 13 from
    # sen-S5 (mon/wed/fri) to sen-S6 (mon/tue/fri): the rules and settings changed, the
    # schedule did not, and only a post-deploy read caught it.
    #
    # ASSIGNED, not setdefault, for the same reason: the payload's cadence IS the strategy's,
    # and silently keeping a stale one is the failure being closed here.
    if schedules is not None:
        prior = (_prior("execution_schedule_enter_market") or {}).get("days") or {}
        expert_params.update(schedules)
        on = sorted(d for d, v in schedules["execution_schedule_enter_market"]["days"].items() if v)
        was = sorted(d for d, v in prior.items() if v)
        if was and was != on:
            print(f"  entry schedule: {was} -> {on}  (the new strategy's OWN cadence; the GA "
                  f"optimizes the entry weekday, so keeping the old one would run this "
                  f"genome on the previous strategy's calendar)")
        else:
            print(f"  entry schedule: {on} (exits every weekday)")
    else:
        print("  WARNING: payload carries no run_schedule_override -- the instance will "
              "have NO schedule and will never fire. Set one before enabling it.")
    # ASSIGNED-STOCK POLICY (hold_assigned_stock / hold_assigned_stock_tags): live decides
    # per instance exactly as the backtest did. A payload exported before live carried them
    # holds the facts under backtest_only; apply those so the instance is not left UNDECIDED
    # (undecided = stock held + an ERROR at every assignment).
    for k, v in legacy_hold_settings(entry["settings"].get("backtest_only")).items():
        if expert_params.get(k) is None:
            expert_params[k] = v
            print(f"  assigned-stock policy: {k}={v!r} taken from the legacy backtest_only block")
    _hold_keys = ("hold_assigned_stock", "hold_assigned_stock_tags")
    for k in _hold_keys:
        if k not in expert_params:
            print(f"  WARNING: the payload states no {k}; stored value is "
                  f"{stored[k] if k in stored else None!r}"
                  + ("  -- an instance with NEITHER key stored is UNDECIDED (stock held, "
                     "ERROR logged at every assignment)" if all(
                         (stored[x] if x in stored else None) is None
                         and x not in expert_params for x in _hold_keys) else ""))
    print(f"  assigned-stock policy: hold_assigned_stock="
          f"{expert_params.get('hold_assigned_stock')!r} "
          f"hold_assigned_stock_tags={expert_params.get('hold_assigned_stock_tags')!r}")
    # Behaviours the backtest derived that live has no analogue for. NOT applied -- a
    # deploy that differs from its backtest must SAY so (review V4/V5).
    # A None row the table marks silent_when_none states nothing (e.g.
    # hold_assigned_stock_tags on every deployable run) and is omitted.
    for k, v in reportable_backtest_only(entry["settings"].get("backtest_only")).items():
        print(f"  BACKTEST-ONLY, not applied: {k}={v!r}")
    _refuse_unstorable(expert_cls, expert_params)

    # THE PREVIOUS STRATEGY'S SETTINGS: the operator chooses, the tool never does.
    left = _leftovers(expert_cls, stored, expert_params, label=label)
    resets = {k: definitions[k].get("default") for k in left} if leftovers == _RESET_FLAG else {}
    lines = [f"{_show(k, v).replace('=', ' = ', 1)} (default {definitions[k].get('default')!r})"
             for k, v in left.items()]
    # POSITIONS THE PREVIOUS STRATEGY LEFT OPEN. The new exit rules and settings take them over.
    held = _held_positions(inst_id) if inst_id is not None else []
    options = [t for t in held if is_option(t)]
    if inst is not None and not inst.enabled:       # the app schedules nothing for it, exits included
        print(f"  {'WARNING' if held else 'NOTE'}: {label}: instance {inst_id} is DISABLED and stays so: it "
              f"will not trade until you enable it"
              + (f", and NOBODY runs the exit rules of its {len(held)} open position(s), before or after "
                 f"this deploy" if held else "") + ".")
    if held:
        print(f"  {label}: {len(held)} open position(s) on instance {inst_id} "
              f"({len(held) - len(options)} stock, {len(options)} option):")
        for t in held:
            print(f"      transaction {t.id}  {t.symbol}  "
                  + (f"option  {t.option_strategy or 'strategy not recorded'}" if is_option(t) else "stock")
                  + f"  {t.status.value}")
    changes_kept = _option_management_changes(expert_cls, inst_id, expert_params, live_export, held)
    changes = _option_management_changes(expert_cls, inst_id, {
        **expert_params, **{k: definitions[k].get("default") for k in left}}, live_export, held)
    _refuse_option_management_change(inst_id, options, changes_kept)     # whatever the flag
    if resets:
        _refuse_option_management_change(
            inst_id, options, changes,
            hint=f", or pass {_KEEP_FLAG}, which leaves their management unchanged")
    if left:
        print(f"  {label}: {len(left)} setting(s) of the previous strategy are on the instance and not in "
              f"the payload; this row's backtest ran with the default:")
        for line in lines:
            print(f"      {line}")
        if "hold_assigned_stock_tags" in left and leftovers == _KEEP_FLAG:
            print("  WARNING: hold_assigned_stock_tags kept: the policy resolver refuses it together with "
                  "hold_assigned_stock=True (stock held, ERROR at every assignment)")
        if leftovers is None:
            raise RowRefused(
                f"{len(left)} setting(s) of the previous strategy would stay in force: {', '.join(left)}. "
                f"Pass {_RESET_FLAG} to put them on the default this row's backtest ran with, or "
                f"{_KEEP_FLAG} to leave them as they are."
                + (f" {_RESET_FLAG} is refused while the instance holds option position(s) "
                   f"({', '.join(str(t.id) for t in options)}): it would change who manages them."
                   if changes else ""))
        print(f"      -> {'RESET to the default' if resets else 'KEPT as they are'} ({leftovers})")
    if held:
        rules = _new_exit_rules(live_export)
        closes_stock = {"close", "sell", "buy"} & {
            action["action_type"] for _name, _triggers, actions in rules for action in actions.values()}
        stuck = [t.id for t in held
                 if not (exits_for(t, held, rules)["close"] if is_option(t) else closes_stock)]
        print(f"  WARNING: {label}: the new exit rules will manage these {len(held)} position(s) from the "
              f"next exit pass on, not the rules they were opened with. Their stop and target orders already "
              f"at the broker are not touched by this tool."
              + (f" NO new rule can close: transaction {', '.join(map(str, stuck))}." if stuck else ""))
    _say_what_is_not_applied(entry, inst, {**stored, **resets}, expert_cls, expert_params)

    return RowPlan(
        label=label, backtest_id=entry["backtest_id"], expert_name=expert_name,
        expert_cls=expert_cls, instance_id=inst_id,
        account_id=None if entry.get("account_id") is None else int(entry["account_id"]),
        virtual_equity_pct=float(entry.get("virtual_equity_pct") or 10.0),
        entry=entry, live_export=live_export, expert_params=expert_params,
        resets=resets, kept=[] if resets else lines)


def _delete_settings(inst_id: int, keys: Optional[List[str]] = None) -> int:
    """Delete the instance's rows for ``keys`` (all of them when None); returns how many."""
    with Session(_ba2_db.get_engine()) as session:
        query = delete(ExpertSetting).where(col(ExpertSetting.instance_id) == inst_id)
        if keys is not None:
            query = query.where(col(ExpertSetting.key).in_(keys))
        n = session.execute(query).rowcount
        session.commit()
    return n


def _refuse_or_name_history(inst_id: int) -> None:
    """What still refers to a NEW instance's id. SQLite hands the highest id out again once its row is
    deleted, and deleting an instance leaves its other rows behind.

    An OPEN position would be managed by the new strategy: refused. Closed history only pollutes what
    is computed per instance (its trades, its last recommendations), so it is named and left alone."""
    open_ids = [t.id for t in _held_positions(inst_id)]
    if open_ids:
        raise RowRefused(
            f"SQLite gave the new instance id {inst_id}, and {len(open_ids)} open position(s) of a "
            f"deleted instance (transaction {', '.join(map(str, open_ids))}) still carry that id: the new "
            f"strategy would manage them. Close them, or detach them from id {inst_id}, first")
    counts = []
    with Session(_ba2_db.get_engine()) as session:
        present = set(inspect(session.connection()).get_table_names())
        for table in SQLModel.metadata.sorted_tables:
            owner = [fk.parent for fk in table.foreign_keys if fk.target_fullname == "expertinstance.id"]
            if table.name not in present or table.name == ExpertSetting.__tablename__:
                continue
            for column in owner:
                n = session.execute(select(func.count()).select_from(table)
                                    .where(column == inst_id)).scalar_one()
                if n:
                    counts.append(f"{table.name} {n}")
    if counts:
        print(f"  WARNING: id {inst_id} carries the HISTORY of a deleted instance, which the app will "
              f"show and count as this one's: {', '.join(counts)}. Nothing was deleted.")


def write_row(plan: RowPlan) -> int:
    """Write one checked row; returns the instance id. MUST run inside ``one_transaction``: outside
    it, each call below commits on its own."""
    if plan.instance_id is None:
        inst = ExpertInstance(
            account_id=plan.account_id, expert=plan.expert_name, alias=plan.label,
            virtual_equity_pct=plan.virtual_equity_pct, enabled=True)
        inst_id = add_instance(inst)
        print(f"CREATED ExpertInstance {inst_id} ({plan.expert_name}, account {plan.account_id}, "
              f"{plan.virtual_equity_pct:g}% virtual equity)")
        # SQLite gives the highest id out again once its row is deleted, and deleting an instance
        # leaves its settings behind: the new instance would start with them.
        orphans = _delete_settings(inst_id)
        if orphans:
            print(f"  removed {orphans} setting(s) of a deleted instance that had id {inst_id}")
        _refuse_or_name_history(inst_id)
    else:
        inst_id = plan.instance_id
    inst = get_instance(ExpertInstance, inst_id)
    old_enter, old_open = inst.enter_market_ruleset_id, inst.open_positions_ruleset_id

    live_export = plan.live_export
    ruleset_ids, warnings = RulesImporter.import_multiple_rulesets(live_export)
    for w in warnings:
        print(f"  warning: {w}")
    by_subtype = dict(zip((r["subtype"] for r in live_export["rulesets"]), ruleset_ids))
    inst.enter_market_ruleset_id = by_subtype.get("enter_market")
    inst.open_positions_ruleset_id = by_subtype.get("open_positions")
    print(f"created rulesets: enter={inst.enter_market_ruleset_id} "
          f"open={inst.open_positions_ruleset_id}")
    inst.user_description = (
        f"Deployed from {plan.label} (backtest {plan.backtest_id}). "
        + ("Created by import_deploy_payload." if plan.instance_id is None
           else f"Old rulesets {old_enter}/{old_open} left orphaned (not deleted).")
    )
    inst.alias = plan.label
    inst.priority = priority_from_settings(plan.entry, current=inst.priority)
    update_instance(inst)
    print(f"expertinstance {inst_id}: rulesets repointed, alias/description updated")

    # A leftover goes back to its default as a stated value; one whose default is None cannot be
    # stated (a number has no None), so its row goes and the reader answers the default.
    _delete_settings(inst_id, [k for k, default in plan.resets.items() if default is None])
    plan.expert_cls(inst_id).save_settings(
        {k: (v, None) for k, v in {**plan.expert_params, **plan.resets}.items() if v is not None})
    print(f"expertsetting: saved {len(plan.expert_params)} keys for instance {inst_id}"
          + (f", {len(plan.resets)} leftover(s) reset" if plan.resets else "")
          + ("  (incl. allow_automated_trade_opening)" if plan.instance_id is None else ""))
    return inst_id


def _say_reload(deployed: List[tuple]) -> None:
    """What the operator must do next. This tool writes the database only: it does not know which
    platform process, port or token serves it, and does not call it."""
    if not deployed:
        return
    ids = [inst_id for _plan, inst_id in deployed]
    print(f"\nRELOAD NEEDED: the running app has not seen this deploy yet (instance(s) {ids}).")
    print("  Until it reloads, an instance that existed before keeps its cached settings and its "
          "scheduled times,\n  but reads its rules from the database at every run: it trades the NEW rules "
          "with the OLD settings.\n  A new instance is not scheduled at all.")
    print("  Before the next scheduled run, on the port of the app that uses this database "
          "(8080 dev, 8081 prod, 8082 options):")
    for inst_id in ids:
        print(f'    POST http://localhost:<port>/api/reload   {{"expert_instance_id": {inst_id}}}')
    print("  with the header 'Authorization: Bearer <the app's API token>' (403 = that app has no token "
          "set), or restart the app.", flush=True)


def deploy_row(plan: RowPlan, deployed: List[tuple]) -> bool:
    """Write one row, all or nothing. ``deployed`` gets ``(plan, instance id)`` the moment the row is
    committed. False when anything failed before that, after printing why and the state the instance is
    in."""
    before, done = None, len(deployed)
    try:
        with one_transaction(lambda: deployed.append((plan, inst_id))):
            before = _state(plan)                    # inside: nobody else can write until the end
            if plan.instance_id is not None:         # as it is NOW, not as the check phase saw it
                held = _held_positions(plan.instance_id)
                _refuse_option_management_change(
                    plan.instance_id, [t for t in held if is_option(t)], _option_management_changes(
                        plan.expert_cls, plan.instance_id, {**plan.expert_params, **plan.resets},
                        plan.live_export, held))
            inst_id = write_row(plan)
            checked = verify_row(plan, inst_id)      # still inside: a difference undoes the row
    except BaseException as e:
        if len(deployed) > done:       # committed: whatever interrupts from here on, the row is live
            print(f"INTERRUPTED ({type(e).__name__}), but {plan.label} (instance {deployed[-1][1]}) was "
                  f"already committed: it is LIVE.", flush=True)
            raise
        print(f"FATAL: {plan.label}: {type(e).__name__}: {e}")
        if before is None:
            print("The transaction did not start: nothing was written.")
        elif _state(plan) == before:
            print("ROLLED BACK: " + (
                "no instance was created" if plan.instance_id is None else
                f"instance {plan.instance_id} is back to exactly its previous state (rulesets, "
                f"rules, settings, schedule, alias, priority)")
                + "; re-read from the database and compared.")
        else:
            print("ROLLED BACK, but something this deploy writes now differs from what was read before "
                  "the write: somebody else changed it in the meantime. CHECK THE INSTANCE BY HAND.")
        if not isinstance(e, Exception):
            raise      # Ctrl-C / SystemExit: said, rolled back, still an interruption
        return False
    print(checked)
    print(f"instance {inst_id}: deployed")
    return True


def main() -> int:
    # A character the console cannot show (cp1252 on Windows) is printed as its escape: ``print`` must
    # not be able to stop a deploy half way through a file.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    argv = [a for a in sys.argv[1:]]
    shift_daily_clock = _SHIFT_DAILY_FLAG in argv
    if shift_daily_clock:
        argv.remove(_SHIFT_DAILY_FLAG)
    enabled = {s: False for s in _PINNED_RM_TOGGLES}
    for setting, flag in _PINNED_RM_TOGGLES.items():
        if flag in argv:
            enabled[setting] = True
            argv.remove(flag)
    leftovers = None
    for flag in (_RESET_FLAG, _KEEP_FLAG):
        if flag in argv:
            if leftovers is not None:
                raise SystemExit(f"pass one of {_RESET_FLAG} and {_KEEP_FLAG}, not both")
            leftovers = flag
            argv.remove(flag)
    # Exactly one argument is left: the payload. A misspelt flag must not be dropped in silence.
    if len(argv) != 1 or argv[0].startswith("-"):
        unknown = [a for a in argv if a.startswith("-")] or argv[1:]
        raise SystemExit(
            (f"unknown argument(s): {' '.join(unknown)}\n" if unknown else "")
            + "usage: import_deploy_payload.py <payload.json> [--shift-daily-clock-weekdays] "
            + " ".join(f"[{f}]" for f in _PINNED_RM_TOGGLES.values())
            + f" [{_RESET_FLAG} | {_KEEP_FLAG}]")
    payload_path = argv[0]
    with open(payload_path) as f:
        payloads = json.load(f)

    print(f"LIVE_DB = {LIVE_DB}")

    # PHASE 1: every row is checked, and every refusal printed, before anything is written.
    plans, refused, targets = [], [], {}
    for entry in payloads:
        label, inst_id = entry["label"], entry["target_instance_id"]
        print(f"\n=== CHECK {label}: backtest {entry['backtest_id']} -> instance "
              f"{'NEW' if inst_id is None else inst_id} ===")
        try:
            if inst_id is not None and inst_id in targets:
                raise RowRefused(f"instance {inst_id} is also the target of {targets[inst_id]!r} in "
                                 f"this file; the second deploy would replace the first")
            targets[inst_id] = label
            plans.append(check_row(entry, enabled, shift_daily_clock=shift_daily_clock,
                                   leftovers=leftovers))
        except ValueError as e:
            print(f"FATAL: {label}: {e}")
            refused.append(label)
    if refused:
        print(f"\n{len(refused)} of {len(payloads)} row(s) refused: {refused}. NOTHING was written "
              f"(every row is checked before the first write).")
        return 1

    # A confirmation nobody asked for: refused, or the operator would believe the feature is on.
    idle = [(setting, flag) for setting, flag in _PINNED_RM_TOGGLES.items()
            if enabled[setting] and not any(p.expert_params[setting] for p in plans)]
    for setting, flag in idle:
        print(f"\nFATAL: {flag} was passed, but no row's backtest ran with {setting}: every row would be "
              f"deployed with it OFF. Drop the flag if that is what you want; if not, this is the wrong "
              f"payload.")
    if idle:
        print("NOTHING was written.")
        return 1

    # PHASE 2: one transaction per row; the first failure stops the file.
    deployed = []
    try:
        for n, plan in enumerate(plans):
            print(f"\n=== DEPLOY {plan.label}: backtest {plan.backtest_id} -> instance "
                  f"{'NEW' if plan.instance_id is None else plan.instance_id} ===")
            if not deploy_row(plan, deployed):
                print(f"\nrows deployed: {[p.label for p in plans[:n]]}; rolled back: {plan.label!r}; "
                      f"not attempted: {[p.label for p in plans[n + 1:]]}")
                return 1
            # Right after the commit, and flushed: a killed run must still show what is live.
            print(f"deployed so far: {len(deployed)} of {len(plans)} row(s): "
                  + ", ".join(f"{p.label} (instance {i})" for p, i in deployed), flush=True)
        print("\n=== deploy complete ===")
        return 0
    finally:
        _say_reload(deployed)      # after a failure or Ctrl-C too: the rows before it are live


if __name__ == "__main__":
    sys.exit(main())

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

The pinned risk-manager toggles (use_atr_stop, regime_overlay_enabled) are written EXPLICITLY on
every deploy and reported either way. Off by default, which is parity with every backtest on
record; ``--use-atr`` / ``--use-regime-overlay`` turn them on and print a loud block saying the
instance will no longer reproduce its backtest. The OFF notice exists so that a live settings page
showing ``atr_multiplier = 5.0`` is never mistaken for a tuned value -- see _PINNED_RM_TOGGLES.

Usage: python tools/import_deploy_payload.py <payload.json> [--use-atr] [--use-regime-overlay]
"""
import contextlib
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, Optional

REPO = os.environ.get("BA2_REPO", r"C:\Users\basti\Documents\dev\BA2TradePlatform")
# This script's own directory, ABSOLUTE: deploy_option_lifecycle lives here.
_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in (REPO, os.path.join(REPO, "packages", "experts"), _TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

LIVE_DB = os.environ.get("BA2_LIVE_DB", os.path.expanduser(r"~\Documents\ba2\trade\db.sqlite"))

from ba2_common.core import db as _ba2_db  # noqa: E402
_ba2_db.configure_db(LIVE_DB)

from sqlalchemy import text  # noqa: E402

from ba2_common.core.db import (  # noqa: E402
    InstanceNotFound, add_instance, get_instance, update_instance,
)
from ba2_common.core.market_condition_rules import (  # noqa: E402
    PROFILE_SETTING, assert_market_conditions_resolved, assert_market_fields_live_servable,
    assert_market_fields_served, drop_unread_chain_profiles, OPTION_SOURCE_SETTING,
    assert_market_rule_actions, parse_profile_setting,
)
from ba2_common.core.deploy_parity import (  # noqa: E402
    SCREENER_UNIVERSE_SETTING, explicit_default_settings, legacy_hold_settings,
    live_settings_from_universe,
    reportable_backtest_only, unmapped_screener_keys,
)
from ba2_common.core.models import ExpertInstance  # noqa: E402
from ba2_common.core.rules_convert import trade_rules_to_live_export  # noqa: E402
from ba2_common.core.rules_export_import import RulesImporter  # noqa: E402
from ba2_common.core.OptionRiskManagement import REQUIRED_RAIL_SETTINGS  # noqa: E402
from ba2_trade_platform.core.ExpertPriority import priority_from_settings  # noqa: E402
from ba2_trade_platform.core.option_lifecycle_service import (  # noqa: E402
    REQUIRED_SETTINGS as LIFECYCLE_REQUIRED_SETTINGS,
)
from deploy_option_lifecycle import assert_deployable_lifecycle  # noqa: E402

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


#: The risk-manager toggles that are currently pinned OFF everywhere -- search space, trial
#: config and deploy -- mapped to the flag that turns each one ON for a deployed instance.
#:
#: They are NOT dead code and NOT a permanent state. ``use_atr_stop`` and
#: ``regime_overlay_enabled`` never took effect in any run on record (a bool was stored as the
#: JSON string "1" and read as False); ``coerce_bool`` fixed the encoding, and
#: ``strategy_param_space.INERT_RM_TOGGLES`` then pinned them OFF deliberately so that enabling
#: them could not silently make new results incomparable with the whole archive. Turning them on
#: is planned, as its own re-optimization and its own baseline.
#:
#: Until that happens the genome's ``atr_multiplier`` / ``atr_period`` / ``regime_*_scale`` values
#: are INERT -- carried, never read. A deploy therefore has to say so out loud, because a settings
#: page showing ``atr_multiplier = 5.0`` on a live instance reads exactly like a tuned parameter.
_PINNED_RM_TOGGLES = {
    "use_atr_stop": "--use-atr",
    "regime_overlay_enabled": "--use-regime-overlay",
}


def _apply_rm_toggles(expert_params: dict, enabled: dict, *, label: str) -> None:
    """Set the currently-pinned RM toggles and SAY what was done, either way.

    OFF (the default, and what every backtest on record ran): a one-line notice per toggle naming
    the genes it renders inert, so nobody reads those numbers as live tuning.

    ON: a loud block, because it is the dangerous direction -- the backtest that justified this
    deploy did NOT exercise the feature, so live stops matching it the moment the flag is passed.
    That is a legitimate thing to do on purpose (it is how the planned ATR baseline starts) and an
    expensive thing to do by accident.

    ``expert_params`` already carries what the backtest this payload came from ACTUALLY ran with
    for each toggle (the ONE TABLE in ba2_common.core.deploy_parity -- forced_expert_settings,
    fed from the row's own model:* gene via app.api.backtests._executed_toggle). That EXERCISED
    value is read BEFORE this function overwrites the dict with the CLI flag. A row that
    exercised ``use_atr_stop=True`` (an atr-searched policy run whose winner searched the gene
    ON) but is deployed without ``--use-atr`` would otherwise silently become
    ``use_atr_stop=False`` on the live instance -- a DIFFERENT strategy from the one that was
    scored. Refuse rather than guess (raises ValueError; the caller names the row and exits).
    """
    for setting, flag in _PINNED_RM_TOGGLES.items():
        exercised = bool(expert_params.get(setting))
        on = bool(enabled.get(setting))
        if exercised and not on:
            raise ValueError(
                f"the backtest this payload came from ran with {setting}=True (its genome "
                f"exercised the gene) but {flag} was not passed. Deploying now would silently "
                f"reset it to False on the live instance, which the backtest never scored -- "
                f"pass {flag} to deploy it as-scored, or investigate why a payload disagrees "
                f"with the pin.")
        expert_params[setting] = on
        if not on:
            genes = ("atr_multiplier / atr_period" if setting == "use_atr_stop"
                     else "regime_risk_scale / regime_stop_scale / regime_tp_scale")
            print(f"  {setting}=False (pinned; pass {flag} to enable) "
                  f"-- {genes} in this genome are INERT, not tuned values")
        elif exercised:
            # POLICY ROW: the backtest genuinely ran with this ON (atr_grid_2027 §3.2) -- the
            # banner below (for the historical "pinned off in every run on record" case) would
            # be a lie here, so it is reworded to say what actually happened.
            print("  " + "!" * 74)
            print(f"  !! {setting}=True -- ENABLED BY {flag}, and the backtest this payload")
            print("  !! came from ACTUALLY EXERCISED it (an atr-searched policy run). This")
            print("  !! deploy reproduces the backtest's stop behaviour as-scored.")
            print("  " + "!" * 74)
        else:
            print("  " + "!" * 74)
            print(f"  !! {setting}=True -- ENABLED BY {flag}")
            print("  !! Every backtest on record, INCLUDING the one this deploy is derived from,")
            print("  !! ran with this OFF (strategy_param_space.INERT_RM_TOGGLES). This live")
            print("  !! instance will NOT reproduce its backtest. Only do this deliberately, as")
            print("  !! part of a re-optimized ATR/regime baseline.")
            print("  " + "!" * 74)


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


@contextlib.contextmanager
def one_transaction():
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
            inner.commit()
            outer.commit()
        except BaseException:
            outer.rollback()
            raise


def _state(instance_id: Optional[int]) -> Dict[str, list]:
    """The rows a deploy of ``instance_id`` can touch, raw: the instance, its settings, the rules of
    both its rulesets, and how many instances / rulesets / rules exist. Compared before and after a
    rollback, so "back to its previous state" is something the tool READ, not something it hopes."""
    with _ba2_db.get_engine().connect() as conn:
        def rows(sql, **kw):
            return [tuple(r) for r in conn.execute(text(sql), kw)]

        out = {"counts": rows("SELECT (SELECT COUNT(*) FROM expertinstance), "
                              "(SELECT COUNT(*) FROM ruleset), (SELECT COUNT(*) FROM eventaction), "
                              "(SELECT COUNT(*) FROM ruleset_eventaction_link)")}
        if instance_id is not None:
            out["instance"] = rows("SELECT * FROM expertinstance WHERE id=:i", i=instance_id)
            out["settings"] = rows("SELECT * FROM expertsetting WHERE instance_id=:i ORDER BY id",
                                   i=instance_id)
            out["rules"] = rows(
                "SELECT l.*, e.* FROM expertinstance x JOIN ruleset_eventaction_link l ON "
                "l.ruleset_id IN (x.enter_market_ruleset_id, x.open_positions_ruleset_id) "
                "JOIN eventaction e ON e.id = l.eventaction_id WHERE x.id=:i "
                "ORDER BY l.ruleset_id, l.order_index, e.id", i=instance_id)
    return out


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
              shift_daily_clock: bool) -> RowPlan:
    """Everything that can REFUSE one row, and the plan of what will be written for it.

    READS ONLY. ``main`` calls this for every row of the file before the first write of the first
    one, so a refusal can never leave an instance half deployed (found 2026-12-21: the ATR/regime
    refusal ran after the instance was already pointed at the new rulesets). A new check belongs
    HERE; raise ``RowRefused`` or another ``ValueError`` with the reason.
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
    expert_cls = _expert_class(expert_name)
    #: What the instance stores today, typed ({} for a new one).
    stored = dict(expert_cls(inst_id).settings) if inst_id is not None else {}

    def _prior(key):
        value = stored[key] if key in stored else None
        if value is not None:
            return value
        return expert_cls.get_merged_settings_definitions()[key].get("default")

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
    # The pinned RM toggles, applied EXPLICITLY rather than inherited from the payload, so a
    # deploy always states its ATR/regime posture instead of silently carrying whatever the
    # exporting run happened to embed. Off by default = parity with the backtest.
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
    if (expert_params.get("hold_assigned_stock_tags") is None
            and (stored["hold_assigned_stock_tags"] if "hold_assigned_stock_tags" in stored
                 else None) is not None):
        print("  WARNING: the instance still stores hold_assigned_stock_tags from an earlier "
              "deploy and this payload has none -- clear it by hand or the policy resolver "
              "refuses the combination with hold_assigned_stock=True (stock held, ERROR)")
    print(f"  assigned-stock policy: hold_assigned_stock="
          f"{expert_params.get('hold_assigned_stock')!r} "
          f"hold_assigned_stock_tags={expert_params.get('hold_assigned_stock_tags')!r}")
    # Behaviours the backtest derived that live has no analogue for. NOT applied -- a
    # deploy that differs from its backtest must SAY so (review V4/V5).
    # A None row the table marks silent_when_none states nothing (e.g.
    # hold_assigned_stock_tags on every deployable run) and is omitted.
    for k, v in reportable_backtest_only(entry["settings"].get("backtest_only")).items():
        print(f"  BACKTEST-ONLY, not applied: {k}={v!r}")

    return RowPlan(
        label=label, backtest_id=entry["backtest_id"], expert_name=expert_name,
        expert_cls=expert_cls, instance_id=inst_id,
        account_id=None if entry.get("account_id") is None else int(entry["account_id"]),
        virtual_equity_pct=float(entry.get("virtual_equity_pct") or 10.0),
        entry=entry, live_export=live_export, expert_params=expert_params)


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

    plan.expert_cls(inst_id).save_settings({k: (v, None) for k, v in plan.expert_params.items()})
    print(f"expertsetting: saved {len(plan.expert_params)} keys for instance {inst_id}"
          + ("  (incl. allow_automated_trade_opening)" if plan.instance_id is None else ""))
    return inst_id


def deploy_row(plan: RowPlan) -> bool:
    """Write one row, all or nothing. False when anything failed, after printing why and the state
    the instance is in."""
    before = _state(plan.instance_id)
    try:
        with one_transaction():
            inst_id = write_row(plan)
    except BaseException as e:
        print(f"FATAL: {plan.label}: {type(e).__name__}: {e}")
        if _state(plan.instance_id) == before:
            print("ROLLED BACK: " + (
                "no instance was created" if plan.instance_id is None else
                f"instance {plan.instance_id} is back to exactly its previous state (rulesets, "
                f"rules, settings, schedule, alias, priority)")
                + "; re-read from the database and compared.")
        else:
            print("ROLLED BACK, but the target now differs from what was read before the write: "
                  "something else is writing to this database. CHECK THE INSTANCE BY HAND.")
        if not isinstance(e, Exception):
            raise      # Ctrl-C / SystemExit: said, rolled back, still an interruption
        return False
    print(f"instance {inst_id}: deployed")
    return True


def main() -> int:
    argv = [a for a in sys.argv[1:]]
    shift_daily_clock = _SHIFT_DAILY_FLAG in argv
    if shift_daily_clock:
        argv.remove(_SHIFT_DAILY_FLAG)
    enabled = {s: False for s in _PINNED_RM_TOGGLES}
    for setting, flag in _PINNED_RM_TOGGLES.items():
        if flag in argv:
            enabled[setting] = True
            argv.remove(flag)
    if not argv:
        raise SystemExit(
            "usage: import_deploy_payload.py <payload.json> [--shift-daily-clock-weekdays] "
            + " ".join(f"[{f}]" for f in _PINNED_RM_TOGGLES.values()))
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
            plans.append(check_row(entry, enabled, shift_daily_clock=shift_daily_clock))
        except ValueError as e:
            print(f"FATAL: {label}: {e}")
            refused.append(label)
    if refused:
        print(f"\n{len(refused)} of {len(payloads)} row(s) refused: {refused}. NOTHING was written "
              f"(every row is checked before the first write).")
        return 1

    # PHASE 2: one transaction per row; the first failure stops the file.
    for n, plan in enumerate(plans):
        print(f"\n=== DEPLOY {plan.label}: backtest {plan.backtest_id} -> instance "
              f"{'NEW' if plan.instance_id is None else plan.instance_id} ===")
        if not deploy_row(plan):
            print(f"\nrows deployed: {[p.label for p in plans[:n]]}; rolled back: {plan.label!r}; "
                  f"not attempted: {[p.label for p in plans[n + 1:]]}")
            return 1

    print("\n=== deploy complete ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())

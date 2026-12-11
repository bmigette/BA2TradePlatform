"""Multi-expert backtest: several experts on ONE BacktestAccount (design docs/plans/2026-12-10-multi-expert-backtest-design.md).

spec -> members (resolver) -> ONE run config with a ``multi_expert`` block -> run_daily_backtest -> report.
Every behaviour this adds to the engine/account is gated on MORE THAN ONE member; a one-member run is today's run."""
from __future__ import annotations

import copy
import math
import os
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY
from ba2_common.core.ohlcv_history import OHLCV_HISTORY_SOURCE_KEY

from app.services.backtest.rerun_handler import rebuild_config_for_backtest


class MultiExpertRefused(ValueError):
    """The run cannot be replayed faithfully; raised before any bar runs. The message names the member and why."""


SPEC_KEYS = ("start", "end", "initial_cash", "margin_factor", "run", "members")
RUN_REQUIRED_KEYS = ("execution_interval", "ohlcv_history_source", "estimates_source", "account_settings", "seed")
#: Option data keys a run block MAY carry; when present they must equal every stored-row member's value.
RUN_OPTIONAL_KEYS = ("options_cache_db", "options_store", "options_parquet_root", "options_risk_free_rate",
                     "option_trade_records", "subtype", "stress_spread_bps", "intraday_basis_exclusions")
#: A member's source is exactly one of these kinds, carrying exactly these fields.
SOURCE_KINDS = {"backtest": ("id",), "live": ("db", "instance_id")}


@dataclass(frozen=True)
class MemberSpec:
    index: int                       # 1-based spec position = the seeded instance id = the priority tie-break
    source: Dict[str, Any]           # {"backtest": {"id": N}} | {"live": {"db": PATH, "instance_id": N}}
    virtual_equity_pct: float
    overalloc_min_res_pct: float
    priority: int
    label: str


@dataclass(frozen=True)
class MultiExpertSpec:
    start: str
    end: str
    initial_cash: float
    margin_factor: float
    run: Dict[str, Any]
    members: Tuple[MemberSpec, ...]

    @property
    def total_share_pct(self) -> float:
        return float(sum(m.virtual_equity_pct for m in self.members))

    @property
    def oversubscribed(self) -> bool:
        """Shares may total more than 100% (live allows it); the report states the total and this flag."""
        return self.total_share_pct > 100.0


def _is_number(raw: Any) -> bool:
    return not isinstance(raw, bool) and isinstance(raw, (int, float)) and math.isfinite(float(raw))


def _pct(raw: Any, what: str) -> float:
    if not _is_number(raw):
        raise MultiExpertRefused(f"{what} must be a number in [0, 100], got {raw!r}")
    if not 0.0 <= float(raw) <= 100.0:
        raise MultiExpertRefused(f"{what} must be in [0, 100], got {raw!r}")
    return float(raw)


def _priority(raw: Any, what: str) -> int:
    # The live rule (ExpertPriority.validate_expert_priority): a positive integer, never a bool.
    if not _is_number(raw) or float(raw) != int(raw) or int(raw) < 1:
        raise MultiExpertRefused(f"{what} must be a positive integer, got {raw!r}")
    return int(raw)


def _positive_int(raw: Any) -> bool:
    return not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1


def _source(m: Dict[str, Any], where: str) -> Dict[str, Any]:
    shape = "exactly one of {backtest: {id}} or {live: {db, instance_id}}"
    if "source" not in m:
        raise MultiExpertRefused(f"{where}: no 'source'; it must be {shape}")
    src = m["source"]
    if not isinstance(src, dict) or len(src) != 1 or next(iter(src)) not in SOURCE_KINDS:
        raise MultiExpertRefused(f"{where}: source must be {shape}, got {src!r}")
    kind = next(iter(src))
    body = src[kind]
    if not isinstance(body, dict) or set(body) != set(SOURCE_KINDS[kind]):
        raise MultiExpertRefused(f"{where}: source {kind!r} must carry exactly {list(SOURCE_KINDS[kind])}, "
                                 f"got {body!r}")
    if kind == "backtest":
        if not _positive_int(body["id"]):
            raise MultiExpertRefused(f"{where}: source backtest id must be a positive integer, got {body['id']!r}")
    else:
        if not isinstance(body["db"], str) or not body["db"].strip():
            raise MultiExpertRefused(f"{where}: source live db must be a non-empty path, got {body['db']!r}")
        if not _positive_int(body["instance_id"]):
            raise MultiExpertRefused(f"{where}: source live instance_id must be a positive integer, "
                                     f"got {body['instance_id']!r}")
    return {kind: copy.deepcopy(body)}


def _source_identity(src: Dict[str, Any]) -> Tuple[Any, ...]:
    """Two members with the same identity would replay ONE expert twice on the book (a live db path is normalised,
    so ``C:/x/db.sqlite`` and ``c:/x/sub/../db.sqlite`` are the same source on Windows)."""
    kind = next(iter(src))
    body = src[kind]
    if kind == "backtest":
        return ("backtest", body["id"])
    return ("live", os.path.normcase(os.path.abspath(body["db"])), body["instance_id"])


def _iso_date(raw: Any, what: str) -> date:
    if not isinstance(raw, str):
        raise MultiExpertRefused(f"the spec's {what} must be an ISO date string (YYYY-MM-DD), got {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise MultiExpertRefused(f"the spec's {what} is not a valid ISO date (YYYY-MM-DD): {raw!r}") from None


def _label(m: Dict[str, Any], i: int, where: str) -> str:
    if "label" not in m:
        return f"member-{i}"
    raw = m["label"]
    if not isinstance(raw, str) or not raw.strip():
        raise MultiExpertRefused(f"{where}: label must be a non-empty string, got {raw!r}")
    return raw


def parse_spec(raw: Dict[str, Any]) -> MultiExpertSpec:
    """Validate a multi-expert run spec. Every refusal is a ``MultiExpertRefused`` naming the member and field."""
    if not isinstance(raw, dict):
        raise MultiExpertRefused(f"the spec must be a JSON object, got {type(raw).__name__}")
    for key in SPEC_KEYS:
        if key not in raw:
            raise MultiExpertRefused(f"the spec has no {key!r}")
    start, end = _iso_date(raw["start"], "start"), _iso_date(raw["end"], "end")
    if start >= end:
        raise MultiExpertRefused(f"the spec's start {raw['start']!r} must be before its end {raw['end']!r}")
    run = raw["run"]
    if not isinstance(run, dict):
        raise MultiExpertRefused(f"the spec's 'run' must be an object, got {run!r}")
    for key in RUN_REQUIRED_KEYS:
        if key not in run:
            raise MultiExpertRefused(f"the spec's run block has no {key!r}")
    if not _is_number(raw["margin_factor"]) or float(raw["margin_factor"]) != 1.0:
        raise MultiExpertRefused(
            f"margin_factor={raw['margin_factor']!r}: the backtest account is UNLEVERED (operator decision 2026-09-08); "
            f"model a levered live account with initial_cash = its equity x the factor and margin_factor 1.0")
    if not _is_number(raw["initial_cash"]) or float(raw["initial_cash"]) <= 0:
        raise MultiExpertRefused(f"initial_cash must be a positive number, got {raw['initial_cash']!r}")
    initial_cash = float(raw["initial_cash"])
    if not isinstance(raw["members"], list) or not raw["members"]:
        raise MultiExpertRefused(f"the spec's members must be a non-empty list, got {raw['members']!r}")
    members = []
    seen: Dict[Tuple[Any, ...], int] = {}
    for i, m in enumerate(raw["members"], start=1):
        where = f"member {i}"
        if not isinstance(m, dict):
            raise MultiExpertRefused(f"{where}: must be an object, got {m!r}")
        src = _source(m, where)
        ident = _source_identity(src)
        if ident in seen:
            raise MultiExpertRefused(f"{where}: its source {src!r} repeats member {seen[ident]}'s; one expert cannot "
                                     f"be two members of one book")
        seen[ident] = i
        for key in ("virtual_equity_pct", "overalloc_min_res_pct", "priority"):
            if key not in m:
                raise MultiExpertRefused(f"{where}: no {key!r}")
        members.append(MemberSpec(
            index=i, source=src,
            virtual_equity_pct=_pct(m["virtual_equity_pct"], f"{where} virtual_equity_pct"),
            overalloc_min_res_pct=_pct(m["overalloc_min_res_pct"], f"{where} overalloc_min_res_pct"),
            priority=_priority(m["priority"], f"{where} priority"),
            label=_label(m, i, where)))
    return MultiExpertSpec(start=start.isoformat(), end=end.isoformat(), initial_cash=initial_cash,
                           margin_factor=1.0, run=copy.deepcopy(run), members=tuple(members))


@dataclass
class ResolvedMember:
    spec: MemberSpec
    class_name: str
    config: Dict[str, Any]                     # a COMPLETE single-expert run config on the spec window
    symbols: Tuple[str, ...]
    uses_options: bool
    live: Optional[Dict[str, Any]] = None      # LiveMemberRecord as a dict, live sources only
    notes: List[str] = field(default_factory=list)


def _single_expert_class(cfg: Dict[str, Any], where: str) -> str:
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS
    experts = cfg["experts"]
    if len(experts) != 1:
        raise MultiExpertRefused(f"{where}: a member must be a row with exactly one expert, this one has "
                                 f"{len(experts)}")
    spec = experts[0]
    name = spec["class"] if isinstance(spec, dict) else spec
    if name not in _SUPPORTED_EXPERTS:
        raise MultiExpertRefused(f"{where}: expert class {name!r} is not backtestable "
                                 f"(supported: {sorted(_SUPPORTED_EXPERTS)})")
    return name


def resolve_backtest_member(spec: MultiExpertSpec, member: MemberSpec, bt: Any, *, db: Any) -> ResolvedMember:
    """Rebuild a stored row through the SAME reconstruction /rerun uses (``rebuild_config_for_backtest``), so the
    row's stored pins still beat the genome. An optimization-derived row is rebuilt on the spec window; a standalone
    row can only be re-run on its own window (the re-run path allows no override there), so another window refuses.

    The row's ``equity_cap`` is dropped (a multi-expert run has no cap; design "Parity with live") and the member's
    notes say so. ``_ga_trial`` is EXPECTED on an optimization-derived rebuild (``_build_daily_trial_config`` stamps
    it on every optimizer config, the stored-row re-run included; the run-config builder drops it); on a standalone
    rebuild it can only mean the config did not come from the stored row, so it refuses."""
    from app.services.backtest.daily_backtest_handler import strategy_uses_options
    where = f"{member.label} (backtest {bt.id})"
    if not bt.optimization_id:
        stored = (str(bt.start_date)[:10], str(bt.end_date)[:10])
        if stored != (spec.start, spec.end):
            raise MultiExpertRefused(f"{where}: a standalone row can only be re-run on its own window {stored}, "
                                     f"the spec asks {(spec.start, spec.end)}")
    try:
        if bt.optimization_id:
            cfg = rebuild_config_for_backtest(bt, db, window=(spec.start, spec.end))
        else:
            cfg = rebuild_config_for_backtest(bt, db)
    except (KeyError, ValueError) as e:       # the re-run path's own "cannot re-run" refusals
        raise MultiExpertRefused(f"{where}: the row cannot be rebuilt through the re-run path: {e}") from e
    if cfg.get("_ga_trial") and not bt.optimization_id:   # optional flag: absent on a standalone rebuild
        raise MultiExpertRefused(f"{where}: the rebuilt standalone config carries _ga_trial (an optimizer "
                                 f"config); not a replayable stored row")
    name = _single_expert_class(cfg, where)
    symbols = tuple(cfg["enabled_instruments"] or ())
    if not symbols:
        raise MultiExpertRefused(f"{where}: the rebuilt row has an empty universe (enabled_instruments)")
    uses_options = bool(cfg.get("options_cache_db")) or strategy_uses_options(cfg)
    if uses_options and "options_cache_db" not in spec.run:
        raise MultiExpertRefused(f"{where}: an option member needs the run block's option data keys "
                                 f"(options_cache_db, ...); the spec's run block has none")
    notes: List[str] = []
    acct = dict(cfg["account_settings"])       # a copy: the optimizer config may share its stored block's dict
    if acct.pop("equity_cap", None) is not None:
        notes.append(f"{where}: its equity_cap was dropped (multi-expert runs have no cap; design 'Parity with live')")
    cfg = {**cfg, "account_settings": acct}
    return ResolvedMember(spec=member, class_name=name, config=cfg, symbols=symbols, uses_options=uses_options,
                          notes=notes)


# ---------------------------------------------------------------------------------------------------------------------
# Live members (plan Task 8): one ExpertInstance read READ-ONLY from a trade DB file, with its CURRENT settings.
# ---------------------------------------------------------------------------------------------------------------------

def _read_only_engine(src: "Path") -> Any:
    """A SQLAlchemy engine over ``src`` that cannot write: the SQLite URI ``mode=ro`` (the file is opened read-only by
    the OS call, and a missing file is an error, never created) plus ``PRAGMA query_only`` on every connection. No
    ``create_all``, no migration, no pool that outlives ``dispose()``."""
    import sqlite3
    from urllib.parse import quote
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    uri = f"file:{quote(src.as_posix(), safe='/:')}?mode=ro"

    def connect() -> sqlite3.Connection:
        con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        con.execute("PRAGMA query_only = ON")
        return con
    return create_engine("sqlite://", creator=connect, poolclass=NullPool)


def _refuse_unreadable_rows(rows: List[Any], definitions: Dict[str, Any], where: str) -> None:
    """``decode_setting_rows`` reads an unreadable bool as False (one WARNING) and an unparsable legacy int as None, so
    one bad row cannot take a live expert down. A replay must not run on a value nobody chose: refuse instead. A bool
    is read through ``coerce_bool``, the SAME reader as live, so the legacy ``"1"`` spelling reads True (parity review
    2026-09-07), and only a spelling nothing can mean refuses."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
    for r in rows:
        kind = definitions.get(r.key, {}).get("type")
        if kind == "bool":
            try:
                coerce_bool(r.value_json)
            except ValueError as e:
                raise MultiExpertRefused(f"{where}: its bool setting {r.key!r} cannot be read ({e}); live reads it "
                                         f"as False with a warning, a replay refuses to guess") from e
        elif kind == "int" and r.value_float is None and r.value_str not in (None, "None"):
            try:
                int(r.value_str)
            except ValueError:
                raise MultiExpertRefused(f"{where}: its int setting {r.key!r} holds {r.value_str!r}, which is not "
                                         f"an integer") from None


def _bypass_universe_source(cls: Any, decoded: Dict[str, Any], instance_id: int) -> str:
    """A bypass expert's static-vs-screener choice through the CLASS'S OWN resolver (FactorRanker's
    ``_resolve_universe_source``: an explicit ``instrument_selection_method`` static/screener beats ``universe_source``),
    called on a settings-only view, so the replay can never read the precedence differently from live."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface
    resolve = getattr(cls, "_resolve_universe_source", None)
    if resolve is None:
        raise MultiExpertRefused(f"live instance {instance_id}: bypass expert {cls.__name__} has no "
                                 f"_resolve_universe_source; cannot tell whether its universe is rebuildable")
    view_type = type("_LiveSettingsView", (), {
        "get_merged_settings_definitions": staticmethod(cls.get_merged_settings_definitions),
        "get_setting_with_interface_default": ExtendableSettingsInterface.get_setting_with_interface_default})
    view = view_type()
    view.settings, view.id = decoded, instance_id
    return str(resolve(view)).lower()


def _classic_universe_method(cls: Any, decoded: Dict[str, Any]) -> str:
    """Where a classic expert's live universe comes from, read as ``MarketExpertInterface.get_enabled_instruments``
    reads it: ``screener``/``dynamic`` always, ``expert`` only for a class that ``can_recommend_instruments``; anything
    else (``static``, unset) is the ``enabled_instruments`` list."""
    ism = decoded.get("instrument_selection_method")
    if ism in ("screener", "dynamic"):
        return ism
    if ism == "expert" and cls.get_expert_properties().get("can_recommend_instruments", False):
        return ism
    return "static"


def _body_names_option(body: Optional[Dict[str, Any]]) -> bool:
    """True when any action of any rule in a ``ruleset_export_body`` is an option action. The action type is read the
    way ``TradeActionEvaluator`` reads it (``action_type`` else ``type``)."""
    from ba2_common.core.types import is_option_action
    for rule in (body or {}).get("rules") or ():
        for action in (rule.get("actions") or {}).values():
            if isinstance(action, dict) and is_option_action(action.get("action_type") or action.get("type")):
                return True
    return False


def read_live_instance(db_path: str, instance_id: int) -> Dict[str, Any]:
    """One live ExpertInstance, its RAW setting rows and its rule bodies, read READ-ONLY from a trade DB file.

    Rows are copied verbatim (the backtest decodes them with the expert's own reader, as live does); rules travel as
    ``ruleset_export_body`` dicts (the shape ``RulesImporter`` consumes), read through the ruleset->rule LINK ordered
    by ``order_index`` -- the same query ``db.ruleset_event_actions`` runs live (the link decides which pass a rule
    runs on, not the rule's own subtype; the order is precedence, first match wins). The record is a deep-copied
    snapshot: the settings are frozen at the values the DB holds NOW. Refuses anything that cannot be rebuilt."""
    import importlib
    from pathlib import Path
    from sqlmodel import Session, select
    from ba2_common.core.interfaces.ExtendableSettingsInterface import decode_setting_rows
    from ba2_common.core.models import EventAction, ExpertInstance, ExpertSetting, Ruleset, RulesetEventActionLink
    from ba2_common.core.rule_order import resolve_order_indices
    from ba2_common.core.rules_export_import import ruleset_export_body
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS

    src = Path(db_path).resolve()
    where = f"live instance {instance_id} ({src})"
    if not src.is_file():
        raise MultiExpertRefused(f"{where}: no such trade DB file")
    notes: List[str] = []
    engine = _read_only_engine(src)
    try:
        with Session(engine) as s:
            inst = s.get(ExpertInstance, instance_id)
            if inst is None:
                raise MultiExpertRefused(f"{where}: no such instance in that DB")
            if inst.expert not in _SUPPORTED_EXPERTS:
                raise MultiExpertRefused(f"{where}: expert class {inst.expert!r} is not backtestable "
                                         f"(supported: {sorted(_SUPPORTED_EXPERTS)})")
            cls = getattr(importlib.import_module(_SUPPORTED_EXPERTS[inst.expert]), inst.expert)
            definitions = cls.get_merged_settings_definitions()
            rows = s.exec(select(ExpertSetting).where(ExpertSetting.instance_id == instance_id)
                          .order_by(ExpertSetting.id)).all()
            raw_rows = copy.deepcopy([{"key": r.key, "value_str": r.value_str, "value_json": r.value_json,
                                       "value_float": r.value_float} for r in rows])
            _refuse_unreadable_rows(rows, definitions, where)
            try:
                decoded = copy.deepcopy(decode_setting_rows(rows, definitions))
            except Exception as e:  # noqa: BLE001 -- any decode failure is "unreadable settings": refuse loudly
                raise MultiExpertRefused(f"{where}: its settings cannot be read ({type(e).__name__}: {e})") from e

            def body(rid: Optional[int], slot: str) -> Optional[Dict[str, Any]]:
                if rid is None:
                    return None
                rs = s.get(Ruleset, rid)
                if rs is None:
                    raise MultiExpertRefused(f"{where}: its {slot} ruleset {rid} is missing")
                links = s.exec(select(RulesetEventActionLink, EventAction)
                               .join(EventAction, RulesetEventActionLink.eventaction_id == EventAction.id)
                               .where(RulesetEventActionLink.ruleset_id == rid)
                               .order_by(RulesetEventActionLink.order_index)).all()
                out = copy.deepcopy(ruleset_export_body(rs, [(link.order_index, rule) for link, rule in links]))
                try:
                    _orders, warning = resolve_order_indices(out["rules"], out["name"])
                except ValueError as e:
                    raise MultiExpertRefused(f"{where}: its {slot} ruleset {rid} has an unreadable rule order: "
                                             f"{e}") from e
                if warning:      # tied indices: the import keeps the order this DB returned them in
                    notes.append(f"{where}: {slot} ruleset {rid}: {warning}")
                return out

            bypass = bool(getattr(cls, "bypasses_classic_rm", False))
            enter = body(inst.enter_market_ruleset_id, "enter")
            if enter is None and not bypass:
                raise MultiExpertRefused(f"{where}: no enter ruleset; a classic expert cannot enter without one")
            record = {"instance_id": inst.id, "class_name": inst.expert, "alias": inst.alias,
                      "live_enabled": bool(inst.enabled), "live_priority": int(inst.priority),
                      "live_virtual_equity_pct": float(inst.virtual_equity_pct),
                      "setting_rows": raw_rows, "enter_ruleset": enter,
                      "open_positions_ruleset": body(inst.open_positions_ruleset_id, "open-positions")}
    finally:
        engine.dispose()
    if bypass:
        source = _bypass_universe_source(cls, decoded, instance_id)
        if source == "screener":
            raise MultiExpertRefused(f"{where}: a screener-universe {inst.expert} cannot be rebuilt in v1 (its universe "
                                     f"comes from the live screener, not from a stored list)")
    else:
        method = _classic_universe_method(cls, decoded)
        if method != "static":
            raise MultiExpertRefused(f"{where}: instrument_selection_method is {method!r}, so its live universe does "
                                     f"not come from enabled_instruments; v1 replays a static universe only")
    record["decoded"] = decoded
    record["notes"] = notes
    return record


def resolve_live_member(spec: MultiExpertSpec, member: MemberSpec) -> ResolvedMember:
    """A live member as a COMPLETE single-expert run config on the spec window. Live instances carry no run facts, so
    data sources, account settings and seed come from the spec's run block; the expert's own settings travel as its
    raw rows in ``live`` (decoded by the expert's reader at seeding, exactly as live) and ``experts[0].settings`` is
    empty. The member runs with TODAY's settings for the whole window; the notes say so."""
    from ba2_common.core.interfaces.MarketExpertInterface import enabled_instruments_config
    from app.services.backtest.daily_backtest_handler import derive_warmup_days
    if "live" not in member.source:
        raise MultiExpertRefused(f"{member.label}: source {member.source!r} is not a live source")
    src = member.source["live"]
    rec = read_live_instance(src["db"], src["instance_id"])
    where = f"{member.label} (live instance {rec['instance_id']})"
    symbols = tuple(sorted(enabled_instruments_config(rec["decoded"])))
    if not symbols:
        raise MultiExpertRefused(f"{where}: its enabled_instruments is empty; nothing to replay")
    uses_options = _body_names_option(rec["enter_ruleset"]) or _body_names_option(rec["open_positions_ruleset"])
    if uses_options and "options_cache_db" not in spec.run:
        raise MultiExpertRefused(f"{where}: an option member needs the run block's option data keys "
                                 f"(options_cache_db, ...); the spec's run block has none")
    cfg = {"start_date": spec.start, "end_date": spec.end, "enabled_instruments": list(symbols),
           "experts": [{"class": rec["class_name"], "settings": {}}],
           "warmup_days": derive_warmup_days([{"class": rec["class_name"]}]),
           "account_settings": copy.deepcopy(spec.run["account_settings"]), "seed": spec.run["seed"],
           "execution_interval": spec.run["execution_interval"],
           OHLCV_HISTORY_SOURCE_KEY: spec.run["ohlcv_history_source"],
           ESTIMATES_SOURCE_KEY: spec.run["estimates_source"],
           **{k: copy.deepcopy(spec.run[k]) for k in RUN_OPTIONAL_KEYS if k in spec.run}}
    notes = [f"{where}: a live member runs with TODAY's settings and rules for the whole window "
             f"{spec.start}..{spec.end}"]
    if not rec["live_enabled"]:
        notes.append(f"{where}: the instance is DISABLED in its DB; replayed as enabled")
    if rec["live_priority"] != member.priority or rec["live_virtual_equity_pct"] != member.virtual_equity_pct:
        notes.append(f"{where}: live priority/share ({rec['live_priority']}, {rec['live_virtual_equity_pct']}%) "
                     f"differ from the spec's ({member.priority}, {member.virtual_equity_pct}%); the spec's are used")
    notes.extend(rec["notes"])
    return ResolvedMember(spec=member, class_name=rec["class_name"], config=cfg, symbols=symbols,
                          uses_options=uses_options, live=rec, notes=notes)

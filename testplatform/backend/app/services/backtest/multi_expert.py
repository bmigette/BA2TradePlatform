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

"""Multi-expert backtest: several experts on ONE BacktestAccount (design docs/plans/2026-12-10-multi-expert-backtest-design.md).

spec -> members (resolver) -> ONE run config with a ``multi_expert`` block -> run_daily_backtest -> report.
Every behaviour this adds to the engine/account is gated on MORE THAN ONE member; a one-member run is today's run."""
from __future__ import annotations

import copy
import logging
import math
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY
from ba2_common.core.ohlcv_history import OHLCV_HISTORY_SOURCE_KEY

from app.services.backtest.rerun_handler import rebuild_config_for_backtest

logger = logging.getLogger(__name__)


class MultiExpertRefused(ValueError):
    """The run cannot be replayed faithfully; raised before any bar runs. The message names the member and why."""


SPEC_KEYS = ("start", "end", "initial_cash", "margin_factor", "run", "members")
RUN_REQUIRED_KEYS = ("execution_interval", "ohlcv_history_source", "estimates_source", "account_settings", "seed")
#: Option data keys a run block MAY carry; when present they must equal every stored-row member's value.
RUN_OPTIONAL_KEYS = ("options_cache_db", "options_store", "options_parquet_root", "options_risk_free_rate",
                     "option_history_source", "option_trade_records", "subtype", "stress_spread_bps",
                     "intraday_basis_exclusions")
#: A member's source is exactly one of these kinds, carrying exactly these fields.
SOURCE_KINDS = {"backtest": ("id",), "live": ("db", "instance_id")}
#: Run-block keys read ONLY by the live-member resolver (plan Task 11b): the BACKTEST data a live SCREENER member is
#: replayed on. Live settings carry no store or panel; absent, the canonical local metric store
#: (``SCREENER_STORE_DIR``) and this machine's newest complete daily panel are used (what the launcher resolves for a
#: new job) and the member's notes name both. Never copied into a member's config.
RUN_SCREENER_KEYS = ("screener_store", "screener_panel")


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
    for key in RUN_SCREENER_KEYS:
        if key in run and (not isinstance(run[key], str) or not run[key].strip()):
            raise MultiExpertRefused(f"the spec's run block {key} must be a non-empty path, got {run[key]!r}")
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

def _ro_uri(path: "Path") -> str:
    from urllib.parse import quote
    return f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"


def _read_only_engine(src: "Path") -> Any:
    """A SQLAlchemy engine over ``src`` that cannot write: the SQLite URI ``mode=ro`` (the file is opened read-only by
    the OS call, and a missing file is an error, never created) plus ``PRAGMA query_only`` on every connection. No
    ``create_all``, no migration, no pool that outlives ``dispose()``. Used on the SNAPSHOT copy (``_live_snapshot``),
    never on a live trade DB."""
    import sqlite3
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    uri = _ro_uri(src)

    def connect() -> sqlite3.Connection:
        con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        con.execute("PRAGMA query_only = ON")
        return con
    return create_engine("sqlite://", creator=connect, poolclass=NullPool)


#: Raw-copy attempts before a snapshot of a DB that keeps changing under the copy is refused.
_SNAPSHOT_ATTEMPTS = 5


def _sibling(src: "Path", suffix: str) -> "Path":
    return src.with_name(src.name + suffix)


def _files_state(src: "Path") -> Tuple[Optional[Tuple[int, int]], ...]:
    """(size, mtime_ns) of the DB file and its -wal / -shm / -journal siblings; None for an absent one."""
    out = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            st = _sibling(src, suffix).stat()
        except FileNotFoundError:
            out.append(None)
        else:
            out.append((st.st_size, st.st_mtime_ns))
    return tuple(out)


def _snapshot_into(src: "Path", dst: "Path", where: str) -> None:
    """Write a consistent copy of ``src``'s COMMITTED state to ``dst`` without the source directory gaining or losing a
    file (live trade DBs run in WAL mode and are open by a running app).

    * A -wal AND a -shm exist (an app has the DB open): the SQLite ONLINE BACKUP API from a ``mode=ro`` +
      ``query_only`` source connection, in ONE step (``pages=-1``). One step is one read transaction: a WAL reader sees
      one committed snapshot (committed WAL frames included, an open transaction never) and does not block the writer.
      The ro connection uses the existing -wal/-shm and creates or deletes no file. It is still a WAL reader, not an
      inert observer: it maps the -shm (the wal-index) and, when that index needs recovery, may rewrite its header,
      as any reader of the open DB would. The DB file and the -wal are never written. A raw file copy is NOT used here: a checkpoint
      (and the WAL restart after it) between copying the main file and the -wal yields a main/-wal pair from two
      different moments, which is corruption, not a snapshot.
    * Otherwise (no live WAL connection, e.g. a cleanly closed app): a ``mode=ro`` open would CREATE -wal/-shm next to
      a WAL-mode file (measured, SQLite 3.49), so the main file (and any leftover -wal / -journal, which SQLite replays
      or rolls back in the copy) is copied RAW, and the copy is kept only if no source file changed during it (size +
      mtime of every sibling equal before and after); else retried. A -shm is never copied: it is derived from the
      -wal and is rebuilt in the copy.
    The copy is then switched to journal_mode=DELETE so the read-only reader needs no -wal/-shm of its own."""
    import shutil
    import sqlite3
    for _attempt in range(_SNAPSHOT_ATTEMPTS):
        before = _files_state(src)
        if before[0] is None:
            raise MultiExpertRefused(f"{where}: no such trade DB file")
        if before[1] is not None and before[2] is not None:
            try:
                source = sqlite3.connect(_ro_uri(src), uri=True, timeout=30)
                try:
                    source.execute("PRAGMA query_only = ON")
                    target = sqlite3.connect(dst)
                    try:
                        source.backup(target, pages=-1)
                        target.execute("PRAGMA journal_mode = DELETE")
                    finally:
                        target.close()
                finally:
                    source.close()
            except sqlite3.Error as e:
                raise MultiExpertRefused(f"{where}: cannot snapshot the open trade DB ({type(e).__name__}: {e})") from e
            return
        for suffix in ("", "-wal", "-journal"):
            if _sibling(src, suffix).exists():
                try:
                    shutil.copyfile(_sibling(src, suffix), _sibling(dst, suffix))
                except FileNotFoundError:       # a sibling vanished mid-copy: the state check below retries
                    pass
                except OSError as e:            # e.g. PermissionError: the app holds a Windows lock on the file
                    raise MultiExpertRefused(f"{where}: cannot copy {_sibling(src, suffix)} for the snapshot "
                                             f"({type(e).__name__}: {e})") from e
        if _files_state(src) == before:
            try:
                con = sqlite3.connect(dst)
                try:
                    con.execute("PRAGMA journal_mode = DELETE")     # replays a copied -wal / hot journal into dst
                finally:
                    con.close()
            except sqlite3.Error as e:
                raise MultiExpertRefused(f"{where}: the trade DB copy cannot be opened ({type(e).__name__}: {e})") from e
            return
        for suffix in ("", "-wal", "-journal"):         # changed under the copy: start again from nothing
            _sibling(dst, suffix).unlink(missing_ok=True)
    raise MultiExpertRefused(f"{where}: the trade DB kept changing during {_SNAPSHOT_ATTEMPTS} copy attempts; "
                             f"no consistent snapshot")


@contextmanager
def _live_snapshot(src: "Path", where: str) -> Iterator[Any]:
    """A read-only engine over a consistent temp COPY of the trade DB ``src`` (``_snapshot_into``); the temp dir is
    removed afterwards, refusal or not. No file is created or deleted next to the live DB and the DB file is never
    written (an open DB's -shm may see the wal-index header update any WAL reader makes; see ``_snapshot_into``)."""
    import shutil
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp(prefix="ba2-live-snapshot-"))
    try:
        copy_path = tmp / "snapshot.sqlite"
        _snapshot_into(src, copy_path, where)
        engine = _read_only_engine(copy_path)
        try:
            yield engine
        finally:
            engine.dispose()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if tmp.exists():
            logger.warning("multi_expert: could not remove the live-DB snapshot dir %s", tmp)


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


#: Live universe methods a replay cannot reproduce, and why (plan Task 11b keeps refusing these two).
_UNREPLAYABLE_METHODS = {
    "dynamic": "live picks its symbols with an AI (LLM) selection at each run (JobManager DYNAMIC expansion); the "
               "backtest has no record of those picks and no point-in-time way to repeat them",
    "expert": "the class surfaces its own symbols live from its data feed (JobManager EXPERT expansion); the backtest "
              "trades a PRELOADED universe and has no rule for the superset live could reach, so names live would "
              "trade would be silently missing",
}


def _body_names_option(body: Optional[Dict[str, Any]]) -> bool:
    """True when any action of any rule in a ``ruleset_export_body`` is an option action. The action type is read the
    way ``TradeActionEvaluator`` reads it (``action_type`` else ``type``)."""
    from ba2_common.core.types import is_option_action
    for rule in (body or {}).get("rules") or ():
        for action in (rule.get("actions") or {}).values():
            if isinstance(action, dict) and is_option_action(action.get("action_type") or action.get("type")):
                return True
    return False


#: A setting KEY that names a credential. Such rows are dropped from a live member, never copied: no backtestable
#: expert defines one (credentials are app settings, e.g. ``finnhub_api_key``), so dropping cannot change a decision.
#: The key EQUALS or ENDS WITH the credential word (``api_key``, ``broker_password``, ``client_secret``,
#: ``stocktwits_oauth_token``); a word merely containing it (``token_budget``, ``max_tokens``) is a setting, kept.
_CREDENTIAL_KEY = re.compile(r"(?:api_key|apikey|secret|password|passwd|credentials?|(?:^|_)token)$", re.IGNORECASE)


def _automated_opening_allowed(decoded: Dict[str, Any], definitions: Dict[str, Any]) -> bool:
    """``allow_automated_trade_opening`` as live reads it (``get_setting_with_interface_default``: the stored value
    unless None/"None", else the declared default, False). A classic expert with it off places no entries live, so
    the replay places none either (its rows are copied verbatim); the caller notes it, never silently."""
    key = "allow_automated_trade_opening"
    value = decoded[key] if key in decoded else None
    if value is None or value == "None":
        value = definitions[key]["default"]
    return bool(value)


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
    with _live_snapshot(src, where) as engine:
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
            dropped = [r.key for r in rows if _CREDENTIAL_KEY.search(r.key)]
            if dropped:      # names only: a value never reaches the record, the config or a note
                rows = [r for r in rows if not _CREDENTIAL_KEY.search(r.key)]
                notes.append(f"{where}: dropped {len(dropped)} credential-like setting(s): {', '.join(dropped)}")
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
    if bypass:
        method = "screener" if _bypass_universe_source(cls, decoded, instance_id) == "screener" else "static"
    else:
        method = _classic_universe_method(cls, decoded)
        if method in _UNREPLAYABLE_METHODS:
            raise MultiExpertRefused(f"{where}: instrument_selection_method is {method!r}: "
                                     f"{_UNREPLAYABLE_METHODS[method]}")
        if not _automated_opening_allowed(decoded, definitions):
            notes.append(f"{where}: entries disabled on the live instance (allow_automated_trade_opening is off): it "
                         f"will only manage positions")
    record["decoded"] = decoded
    record["universe_method"] = method          # "static" | "screener" (plan Task 11b)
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
    screener = rec["universe_method"] == "screener"
    if screener:
        symbols = ()                       # the member's screen decides them below
    else:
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
    if screener:
        rec = copy.deepcopy(rec)
        screened, screen_notes = _resolve_live_screener(spec, rec, cfg, where)
        cfg.update(screened)
        symbols = tuple(cfg["enabled_instruments"])
        notes.extend(screen_notes)
    return ResolvedMember(spec=member, class_name=rec["class_name"], config=cfg, symbols=symbols,
                          uses_options=uses_options, live=rec, notes=notes)


# ---------------------------------------------------------------------------------------------------------------------
# Live SCREENER members (plan Task 11b): the live screen rebuilt as the backtest gate a stored row with the same
# settings runs on, through the SAME launch preparation and trial-config assembly (no second mapping).
# ---------------------------------------------------------------------------------------------------------------------

#: The keys ``_build_daily_trial_config`` writes for a screener run that belong to the MEMBER (its gate, its loaded
#: universe, its guard); everything else of that trial config is ignored (the live member's rules, settings and run
#: facts come from its DB rows and the spec).
_SCREENER_TRIAL_KEYS = ("enabled_instruments", "screener_runtime", "screener_universe_guard",
                        "screener_static_universe")

#: ``StockScreener._DEFAULTS`` keys the live-screen mapping (``normalize_screener_settings``) does NOT carry, each with
#: the reason. Every other default key must map onto the metric store's vocabulary: ``_live_classic_screen`` refuses a
#: resolved key that is neither (a new live screener setting must be classified, never silently dropped), and
#: ``test_every_stockscreener_default_key_is_mapped_or_known_unmapped`` fails when ``_DEFAULTS`` gains one.
LIVE_SCREEN_UNMAPPED = {
    "screener_provider": "not a filter: the replay simulates the FMP screener only; any other provider is refused",
    "universe_mode": "read only on StockScreener's historical as_of path, never by a live screen",
}

#: The broker filter live applies after the screen and the replay cannot (classic members' notes).
BROKER_FILTER_NOTE = ("live drops the symbols the broker cannot trade after the screen (JobManager: "
                      "account.filter_supported_symbols, i.e. the broker's symbols_exist TODAY); the replay does not: "
                      "the backtest has no point-in-time broker tradability list (its account knows only which symbols "
                      "have bars)")


def live_screen_key_maps(key: str) -> bool:
    """True when the live ``StockScreener`` setting ``key`` is carried onto the metric store's vocabulary by
    ``normalize_screener_settings`` (the mapping ``_live_classic_screen`` applies)."""
    from ba2_providers.screener.metric_store import normalize_screener_settings
    return bool(normalize_screener_settings({key: 0}))


def _live_classic_screen(decoded: Dict[str, Any], where: str) -> Tuple[Dict[str, Any], Optional[List[str]], List[str]]:
    """The live screen of a CLASSIC member as the backtest vocabulary: ``(base_settings, restriction, notes)``.

    Read through live's OWN reader: ``StockScreener(expert.settings)`` is exactly what ``JobManager.
    _execute_screener_analysis`` constructs, so its ``resolved_settings`` (stored value coerced to the default's type,
    ``StockScreener._DEFAULTS`` for an absent one) and its parsed ``symbol_universe`` are what live screens on. A
    resolved key neither mapped nor in ``LIVE_SCREEN_UNMAPPED`` refuses. The ``screener_*`` names are mapped onto the metric store's by ``normalize_screener_settings`` -- the inverse
    of the deploy's ``deploy_parity.live_settings_from_universe`` prefixing. Keys that do NOT round-trip:
      * ``screener_provider``: the simulation reproduces the FMP screener only; any other provider refuses.
      * ``screener_symbol_universe`` (live) <-> ``universe_restriction`` (backtest): reversed here; the deploy never
        writes it (an exported restriction is backtest-only), so a live list is the operator's own.
      * ``screener_dollar_volume_min``: live StockScreener never reads it (the simulation refuses it as backtest-only);
        not applied, as live, and noted when non-zero.
      * ``universe_mode`` (StockScreener): read only on its historical as_of path, never live; not applied."""
    from ba2_providers.StockScreener import StockScreener
    from ba2_providers.screener.metric_store import normalize_screener_settings
    try:
        live = StockScreener(dict(decoded))
    except ValueError as e:          # StockScreener's strict readers (wheel keys, flags): unreadable live settings
        raise MultiExpertRefused(f"{where}: its screener settings cannot be read the way live reads them: {e}") from e
    eff = live.resolved_settings                     # what live screens on (the live reader's own resolution; a copy)
    unclassified = sorted(k for k in eff if k not in LIVE_SCREEN_UNMAPPED and not live_screen_key_maps(k))
    if unclassified:
        raise MultiExpertRefused(f"{where}: live StockScreener setting(s) {unclassified} are neither mapped onto the "
                                 f"metric store's vocabulary nor listed in LIVE_SCREEN_UNMAPPED; classify them before "
                                 f"a live screen can be replayed")
    if eff["screener_provider"] != "fmp":
        raise MultiExpertRefused(f"{where}: screener_provider is {eff['screener_provider']!r}; the backtest simulates "
                                 f"the FMP screener only (criteria live-daily-v2)")
    notes: List[str] = [f"{where}: {BROKER_FILTER_NOTE}"]
    dv = decoded["screener_dollar_volume_min"] if "screener_dollar_volume_min" in decoded else None
    if dv not in (None, "None") and float(dv) > 0:
        notes.append(f"{where}: screener_dollar_volume_min={dv} is not applied: live StockScreener never reads it")
    restriction = sorted(live.symbol_universe) if live.symbol_universe is not None else None
    return normalize_screener_settings(eff), restriction, notes


def _live_bypass_screen(cls: Any, decoded: Dict[str, Any], instance_id: int) -> Dict[str, Any]:
    """A BYPASS (FactorRanker) member's screen settings, read by the class's OWN translator
    (``FactorRanker._metric_store_settings``) on a settings-only view -- the exact dict its backtest universe
    resolution (``_screen_universe`` on the metric store) passes to the store gate."""
    from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface
    translate = getattr(cls, "_metric_store_settings", None)
    if translate is None:
        raise MultiExpertRefused(f"live instance {instance_id}: bypass expert {cls.__name__} has no "
                                 f"_metric_store_settings; its screen cannot be rebuilt")
    view_type = type("_LiveSettingsView", (), {
        "get_merged_settings_definitions": staticmethod(cls.get_merged_settings_definitions),
        "get_setting_with_interface_default": ExtendableSettingsInterface.get_setting_with_interface_default})
    view = view_type()
    view.settings, view.id, view.logger = decoded, instance_id, logger
    return translate(view)


def _require_store_covers(store: str, cfg: Dict[str, Any], where: str) -> None:
    """The weekly metric store a bypass member screens on must serve every decision of the window: a scan dated on or
    before the start, and one fresh enough for the end (``metric_store.check_scan_freshness``, the reader's own rule).
    Refuses naming the store, its history source and the scans it has."""
    from ba2_providers.screener import metric_store as ms
    from app.services.backtest.history_source import load_job_store
    try:
        df = load_job_store(store, cfg)
    except (ValueError, RuntimeError, OSError) as e:
        raise MultiExpertRefused(f"{where}: metric store {store} cannot be read for this run: {e}") from e
    days = ms.scan_dates(df, store_key=store) if not df.empty else []
    start, end = str(cfg["start_date"])[:10], str(cfg["end_date"])[:10]
    what = (f"metric store {store} (history {ms.store_history_source(store)}, scans "
            f"{days[0] + '..' + days[-1] if days else 'none'})")
    if not days or days[0] > start:
        raise MultiExpertRefused(f"{where}: {what} has no scan on or before the window start {start}; build it from "
                                 f"an earlier date (ba2-test build-screener-metrics --store {store} --start <date>)")
    try:
        ms.check_scan_freshness(end, days[-1], days)
    except ms.MetricStoreStaleError as e:
        raise MultiExpertRefused(f"{where}: {what} does not reach the window end {end}: {e}") from e


def _resolve_live_screener(spec: MultiExpertSpec, rec: Dict[str, Any], cfg: Dict[str, Any],
                           where: str) -> Tuple[Dict[str, Any], List[str]]:
    """The screener keys of a live screener member (``_SCREENER_TRIAL_KEYS``) and its notes. ``rec`` is the member's
    own copy; a bypass member's ``screener_store`` row is pointed at the run's store (live never reads it: a live
    FactorRanker screens through StockScreener).

    ONE construction with a stored row: ``screener_launch.build_screener_launch`` (the launcher/API's launch step:
    the base settings, the daily panel's coverage of window + warm-up, the static universe, the hermetic cache check)
    then ``_build_hoisted_state`` + ``_build_daily_trial_config`` (the re-run path's trial assembly: the gate runtime,
    the per-trial candidate bound, the universe guard). The live settings are the launch's BASE with no genes, so the
    gate a stored row with the same screener settings runs is the gate this member runs."""
    import importlib
    from ba2_common.config import SCREENER_STORE_DIR
    from app.services.backtest import screener_launch as sl
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS
    from app.services.strategy_optimization_handler import _build_daily_trial_config, _build_hoisted_state
    name = rec["class_name"]
    cls = getattr(importlib.import_module(_SUPPORTED_EXPERTS[name]), name)
    bypass = bool(getattr(cls, "bypasses_classic_rm", False))
    decoded = rec["decoded"]
    notes: List[str] = []
    if bypass:
        base, restriction = _live_bypass_screen(cls, decoded, rec["instance_id"]), None
        notes.append(f"{where}: cadence differs: live {name} screens through StockScreener at its own live cadence "
                     f"(today's FMP screen at each of its runs); the replay reads the newest weekly metric-store scan "
                     f"visible at each decision")
        if base.get("dollar_volume_min"):
            notes.append(f"{where}: screener_dollar_volume_min={base['dollar_volume_min']} applies in the backtest's "
                         f"store gate; live FactorRanker screens through StockScreener, which never reads it")
    else:
        base, restriction, notes = _live_classic_screen(decoded, where)
    store = spec.run["screener_store"] if "screener_store" in spec.run else SCREENER_STORE_DIR
    if not os.path.isdir(store):
        raise MultiExpertRefused(f"{where}: screener metric store {store} does not exist (set the spec's run "
                                 f"screener_store, or build it: ba2-test build-screener-metrics --store {store} ...)")
    if bypass:
        _require_store_covers(store, cfg, where)
    req = sl.ScreenerLaunchRequest(
        store=store, start=spec.start, end=spec.end, interval=spec.run["execution_interval"],
        history_source=spec.run["ohlcv_history_source"], base_settings=base, scr_opt={},
        cadence_days=7,                                       # the launcher's; no gate of a live member reads it
        bypass=bypass, panel=spec.run["screener_panel"] if "screener_panel" in spec.run else None,
        universe_restriction=restriction)
    try:
        launch = sl.build_screener_launch(req, emit=lambda msg: logger.info("multi_expert %s: %s", where, msg))
    except sl.ScreenerLaunchRefused as e:
        raise MultiExpertRefused(f"{where}: its live screen cannot be replayed: {e.body}") from e
    block = {**copy.deepcopy(cfg), "initial_capital": spec.initial_cash, "backtest_id": 0,
             "enabled_instruments": list(launch.enabled_instruments), "screener_opt": launch.screener_opt,
             "screener_universe_rule": launch.universe_rule}
    try:
        trial = _build_daily_trial_config(block, {}, _build_hoisted_state(block), option_trade_records=True,
                                          stored_row=True)
    except (ValueError, RuntimeError, KeyError) as e:
        raise MultiExpertRefused(f"{where}: its live screen cannot be replayed: {type(e).__name__}: {e}") from e
    out = {k: copy.deepcopy(trial[k]) for k in _SCREENER_TRIAL_KEYS if k in trial and trial[k] is not None}
    if not out["enabled_instruments"]:
        raise MultiExpertRefused(f"{where}: its live screen selects no symbol over {spec.start}..{spec.end}")
    rt = out["screener_runtime"]
    gate = (f"daily panel {rt['panel']} (fingerprint {rt['panel_fingerprint']}, criteria {rt['criteria_version']})"
            if rt.get("criteria_version") else f"weekly metric store {rt['store']}")
    notes.append(f"{where}: live instrument_selection_method screener replayed through the {gate}; "
                 f"{len(out['enabled_instruments'])} symbols loaded"
                 + (f", restricted to its screener_symbol_universe ({len(restriction)} symbols)" if restriction else ""))
    if bypass:
        _point_bypass_store(rec, rt["store"], where, notes)
    return out, notes


def _point_bypass_store(rec: Dict[str, Any], store: str, where: str, notes: List[str]) -> None:
    """A bypass member reads its universe off its OWN ``screener_store`` setting in a backtest (as a stored row's
    trial config pushes it): point that row at the run's store. Live never reads the setting (live FactorRanker
    screens through StockScreener), so nothing the live instance decides on changes."""
    old = rec["decoded"]["screener_store"] if "screener_store" in rec["decoded"] else None
    rec["setting_rows"] = [r for r in rec["setting_rows"] if r["key"] != "screener_store"]
    rec["setting_rows"].append({"key": "screener_store", "value_str": store, "value_json": None, "value_float": None})
    rec["decoded"]["screener_store"] = store
    if old != store:
        notes.append(f"{where}: its screener_store setting ({old!r}, never read live) is replayed as the run's store "
                     f"{store}")


# ---------------------------------------------------------------------------------------------------------------------
# Run-config builder (plan Task 9): the members merged into ONE run_daily_backtest config with a ``multi_expert`` block.
# ---------------------------------------------------------------------------------------------------------------------

#: Set from the SPEC on every run (never taken from a member). ``persist_trading_db`` is never set: absent is off, so a
#: replayed stored row can never overwrite its own trading DB. ``option_trade_records`` is output shape only
#: (results.OPTION_TRADE_RECORDS_KEY: never a decision, fill or P&L): a >1-member option run states True, like a
#: standalone run; a one-member run keeps its own. ``name`` is NOT here: no run path reads it (the AST key guard in
#: test_multi_expert_config proves it), a one-member passthrough keeps the member's own, a >1-member run has none.
FIXED_KEYS = frozenset({"start_date", "end_date", "backtest_id", "seed", "initial_capital", "persist_trading_db",
                        "multi_expert", "option_trade_records"})
#: Option DATA: an OPTION member must equal the spec's run block on each of these. An equity member's copies are inert
#: (``_build_config`` writes ``options_store`` on every row) and are not compared.
OPTION_DATA_KEYS = ("options_cache_db", "options_store", "options_parquet_root", "options_risk_free_rate")
#: Every member must equal the spec's run block (the design's data-source refusal).
MUST_MATCH_KEYS = ("execution_interval", OHLCV_HISTORY_SOURCE_KEY, ESTIMATES_SOURCE_KEY, "subtype",
                   "stress_spread_bps", "intraday_basis_exclusions")
#: Read ONLY through another key's resolver: compared, and carried on a >1-member run, as that key's resolved value.
#: ``option_history_source`` is read by ``options_store.resolve_options_store`` alone (the vendor IS the store; a
#: contradicting explicit store is refused there), so the ``options_store`` comparison covers it and the merged run
#: states the resolved store.
RESOLVED_THROUGH = {"option_history_source": "options_store"}
if set(RUN_OPTIONAL_KEYS) != (set(OPTION_DATA_KEYS) | {"option_trade_records"} | set(MUST_MATCH_KEYS[3:])
                              | set(RESOLVED_THROUGH)):
    raise RuntimeError("multi_expert: RUN_OPTIONAL_KEYS changed; classify the new key in the run-config builder")
#: Merged across members (data preparation needs the union).
UNION_KEYS = frozenset({"enabled_instruments", "warmup_days", "market_condition_profiles",
                        "market_condition_manifests", "market_condition_profile", "market_condition_manifest",
                        "benchmark_regime_gates"})
#: Belong to ONE member (its rules, schedule, screener, run facts); moved into its block on a >1-member run.
#: ``exit_conditions`` is the API-shaped alias of ``exit_rules`` (``strategy_uses_options`` reads it). The screener
#: gate AND its universe guard are the member's: the engine judges each member's gate selections against that
#: member's own loaded universe (``daily_engine._MemberRuntime``), never against the run's union.
PER_MEMBER_KEYS = ("experts", "entry_rules", "exit_rules", "exit_conditions", "buy_tree", "entry_action",
                   "enable_short", "run_schedule_override", "manage_schedule_override", "screener_runtime",
                   "screener_universe_guard", "screener_static_universe", "option_style")
#: Scoring-only (fitness) keys a run never trades on, and the optimizer stamp; dropped from every multi-expert run.
#: ``car_*_trades_*`` are the CAR fitness trade-count floors (``_car_trade_thresholds_for_experts``): scoring only.
DROPPED_KEYS = frozenset({"robust_fitness", "fitness_win_rate_factor", "fitness_trade_scale_target",
                          "fitness_trade_scale_cap", "fitness_trade_scale", "profit_share_cap_pct",
                          "profit_cap_pct", "_ga_trial", "car_hard_min_trades_per_year", "car_min_trades_per_year",
                          "car_min_trades_each_year"})
CLASSIFIED_RUN_KEYS = (FIXED_KEYS | set(MUST_MATCH_KEYS) | set(OPTION_DATA_KEYS) | UNION_KEYS | set(PER_MEMBER_KEYS)
                       | DROPPED_KEYS | set(RESOLVED_THROUGH) | {"account_settings", "commission_per_trade"})


def _resolved(key: str, cfg: Dict[str, Any]) -> Any:
    """``key`` as the run READS it, so two spellings of one decision compare equal (absent history = the legacy
    source, absent interval = 1d, absent store = the resolved default, absent stress spread = 0)."""
    from ba2_common.core import estimates_source as es
    from ba2_common.core.ohlcv_history import resolve_job_history_source
    from app.services.backtest.options_store import resolve_options_store
    if key == OHLCV_HISTORY_SOURCE_KEY:
        return resolve_job_history_source(cfg)
    if key == ESTIMATES_SOURCE_KEY:
        return es.resolve_job_estimates_source(cfg)
    if key == "options_store":
        return resolve_options_store(cfg)
    if key == "execution_interval":
        return cfg[key] if key in cfg else "1d"                 # the engine's reading (config.get(..., "1d"))
    if key == "stress_spread_bps":
        return float(cfg[key] or 0.0) if key in cfg else 0.0    # results' reading (config.get(...) or 0.0)
    return cfg[key] if key in cfg else None        # absent == "this run has none"


def _run_view(spec: MultiExpertSpec) -> Dict[str, Any]:
    return {**spec.run, OHLCV_HISTORY_SOURCE_KEY: spec.run["ohlcv_history_source"],
            ESTIMATES_SOURCE_KEY: spec.run["estimates_source"]}


def _who(m: ResolvedMember) -> str:
    """A member as a refusal names it: its label and its source."""
    src = m.spec.source
    if "backtest" in src:
        return f"{m.spec.label} (backtest {src['backtest']['id']})"
    return f"{m.spec.label} (live {src['live']['db']} instance {src['live']['instance_id']})"


def _shown(d: Dict[str, Any], key: str) -> str:
    return repr(d[key]) if key in d else "(absent)"


def _check_member_matches_run(spec: MultiExpertSpec, m: ResolvedMember) -> None:
    """Every refusal names the member (label + source), the key, the member's value and the run block's, and what to
    put in the run block."""
    where = _who(m)
    window = (str(m.config["start_date"])[:10], str(m.config["end_date"])[:10])
    if window != (spec.start, spec.end):
        raise MultiExpertRefused(f"{where}: its config runs on the window {window}, the spec's is "
                                 f"{(spec.start, spec.end)}")
    run_view = _run_view(spec)
    keys = MUST_MATCH_KEYS + (OPTION_DATA_KEYS if m.uses_options else ())
    for key in keys:
        try:
            mine, run = _resolved(key, m.config), _resolved(key, run_view)
        except (KeyError, ValueError) as e:
            raise MultiExpertRefused(f"{where}: its {key} cannot be resolved: {e}") from e
        if mine != run:
            unset = " (the run block does not set it)" if key not in spec.run else ""
            raise MultiExpertRefused(
                f"{where}: its {key} is {mine!r}, but the run block's {key} is {run!r}{unset}; set run.{key} to "
                f"{mine!r} if every member runs on it (members on different data sources cannot share one account)")
    acct = {k: v for k, v in m.config["account_settings"].items() if k != "starting_cash"}
    want = {k: v for k, v in spec.run["account_settings"].items() if k != "starting_cash"}
    if acct != want:
        diff = sorted(k for k in set(acct) | set(want) if (k in acct) != (k in want) or acct[k] != want[k])
        raise MultiExpertRefused(
            f"{where}: its account_settings differ from the run block's on {diff} ("
            + "; ".join(f"{k}: member {_shown(acct, k)}, run {_shown(want, k)}" for k in diff)
            + "); make run.account_settings equal the member's (equity_cap excepted: a run has none)")


#: Run-block keys that are a stored row's own facts, which an operator cannot reasonably know (its job subtype, its
#: stress spread, its intraday basis exclusions). Absent from the run block, ``derive_run_keys`` takes each from the
#: stored-row members when they ALL agree, and the report says so; when they disagree, it refuses with every value.
DERIVABLE_RUN_KEYS = ("subtype", "stress_spread_bps", "intraday_basis_exclusions")
#: The same for an OPTION stored row's option data facts (compared for option members only).
DERIVABLE_OPTION_KEYS = ("options_parquet_root", "options_risk_free_rate")


def derive_run_keys(spec: MultiExpertSpec, members: List[ResolvedMember]
                    ) -> Tuple[MultiExpertSpec, List[ResolvedMember], Dict[str, Any], List[str]]:
    """``(spec, members, derived, notes)``: each ``DERIVABLE_*`` key the run block does NOT set, taken from the
    stored-row members (option members only for an option key) when every one of them states the same value, and
    different from what the run reads with the key absent. The returned spec's run block carries it; a LIVE member
    (whose config copies the run block, ``resolve_live_member``) gets it too. Neither input is mutated; a stored-row
    member is returned as is. Stored rows that disagree refuse, naming each member's value: one account runs on one
    value. A key the run block sets is never touched (``_check_member_matches_run`` then compares it)."""
    from dataclasses import replace
    run_view = _run_view(spec)
    derived: Dict[str, Any] = {}
    notes: List[str] = []
    for key in DERIVABLE_RUN_KEYS + DERIVABLE_OPTION_KEYS:
        if key in spec.run:
            continue
        option_key = key in DERIVABLE_OPTION_KEYS
        pool = [m for m in members if "backtest" in m.spec.source and (m.uses_options or not option_key)]
        if not pool:
            continue
        values = [(m, _resolved(key, m.config)) for m in pool]
        if any(v != values[0][1] for _m, v in values):
            raise MultiExpertRefused(
                f"the stored-row members disagree on {key} and the run block does not set it: "
                + ", ".join(f"{_who(m)} has {v!r}" for m, v in values)
                + f"; one account runs on one {key}, so these rows cannot share a run")
        value = values[0][1]
        if value == _resolved(key, run_view):
            continue
        derived[key] = copy.deepcopy(value)
        notes.append(f"run.{key} = {value!r} was derived: the spec's run block does not set it and every stored-row "
                     f"member{' using options' if option_key else ''} ({', '.join(m.spec.label for m in pool)}) has it")
    if not derived:
        return spec, list(members), {}, []
    out = []
    for m in members:
        if m.live is None:
            out.append(m)
            continue
        extra = {k: copy.deepcopy(v) for k, v in derived.items() if k not in DERIVABLE_OPTION_KEYS or m.uses_options}
        out.append(replace(m, config={**m.config, **extra}) if extra else m)
    return replace(spec, run={**copy.deepcopy(spec.run), **derived}), out, derived, notes


def _member_pins(m: ResolvedMember) -> Dict[str, Any]:
    """The member's canonical market-condition pins (``seam_wiring.normalize_market_condition_keys``: plural profiles
    + ``{profile: digest}``). A LIVE member's profile is an expert setting in its raw rows and live pins no manifest:
    its pins name the profiles with NO digest, and ``_union_market_conditions`` lets it read another member's pinned
    snapshot (noted) or refuses."""
    from ba2_common.core.market_condition_rules import PROFILE_SETTING, parse_profile_setting
    from app.services.backtest.seam_wiring import normalize_market_condition_keys
    if m.live is not None:
        decoded = m.live["decoded"]
        try:
            named = parse_profile_setting(decoded[PROFILE_SETTING] if PROFILE_SETTING in decoded else None)
        except ValueError as e:
            raise MultiExpertRefused(f"{m.spec.label}: its {PROFILE_SETTING} setting cannot be read: {e}") from e
        return {"market_condition_profiles": list(named), "market_condition_manifests": {}}
    try:
        return normalize_market_condition_keys(m.config)
    except (KeyError, ValueError) as e:
        raise MultiExpertRefused(f"{m.spec.label}: its market-condition pins cannot be read: {e}") from e


def _union_market_conditions(pins: List[Tuple[ResolvedMember, Dict[str, Any]]]
                             ) -> Tuple[List[str], Dict[str, str], Dict[int, List[str]], Dict[str, List[ResolvedMember]]]:
    """Profiles in first-appearance order; each profile's ONE manifest digest; notes per member (by instance id); and
    the profiles ONLY live members name, which nobody pins (``{profile: [live members]}``; ``_pin_live_profiles``
    resolves a local snapshot for each).

    * Two digests for one profile refuse (two snapshots cannot serve one reader).
    * A STORED-ROW member naming a profile must pin its digest ITSELF: it never silently inherits another member's
      snapshot (the row was scored on the snapshot it pinned, or on none; either way not on someone else's), nor one
      resolved for a live member.
    * A LIVE member pins no digest (live computes conditions; it has no snapshot): it reads the snapshot another member
      pins for that profile, and its notes name the digest it inherited. When no member pins it, the profile is
      returned for ``_pin_live_profiles`` (plan Task 11b). Without a pinned snapshot the run would compute conditions on
      a miss, which ``seam_wiring`` only LOGS outside a GA trial."""
    profiles: List[str] = []
    manifests: Dict[str, str] = {}
    pinned_by: Dict[str, str] = {}
    for m, p in pins:
        for profile in p["market_condition_profiles"]:
            if profile not in profiles:
                profiles.append(profile)
            digest = p["market_condition_manifests"].get(profile)
            if not digest:
                continue
            if profile in manifests and manifests[profile] != digest:
                raise MultiExpertRefused(f"market-condition profile {profile!r}: {pinned_by[profile]} pins manifest "
                                         f"{manifests[profile]!r}, {m.spec.label} pins {digest!r}; one run reads one "
                                         f"snapshot")
            manifests[profile], pinned_by[profile] = digest, m.spec.label
    notes: Dict[int, List[str]] = {}
    live_unpinned: Dict[str, List[ResolvedMember]] = {}
    stored_unpinned: List[str] = []
    for m, p in pins:
        for profile in p["market_condition_profiles"]:
            if p["market_condition_manifests"].get(profile):
                continue
            if m.live is None:
                if profile in manifests:
                    raise MultiExpertRefused(
                        f"{m.spec.label}: names market-condition profile {profile!r} but pins no manifest for it "
                        f"itself; it would silently inherit {pinned_by[profile]}'s {manifests[profile]!r}. Pin the "
                        f"snapshot the row was scored on")
                stored_unpinned.append(profile)
                continue
            if profile not in manifests:
                live_unpinned.setdefault(profile, []).append(m)
                continue
            notes.setdefault(m.spec.index, []).append(
                f"{m.spec.label}: its live market_condition_profile {profile!r} reads manifest "
                f"{manifests[profile]!r}, inherited from {pinned_by[profile]} (live pins no snapshot)")
    if stored_unpinned:
        raise MultiExpertRefused(f"market-condition profile(s) {sorted(set(stored_unpinned))!r} have no pinned manifest; "
                                 f"a multi-expert run reads published snapshots only (tools/warm_market_conditions.py)")
    return profiles, manifests, notes, live_unpinned


def _pin_live_profiles(spec: MultiExpertSpec, live_unpinned: Dict[str, List[ResolvedMember]],
                       universe: List[str], notes: Dict[int, List[str]]) -> Dict[str, str]:
    """``{profile: digest}`` for every profile only live members name (plan Task 11b): the NEWEST manifest of this
    machine's market-condition store (``MarketConditionStore.list_manifests``) that the run's seam will accept -- built
    from the run's OHLCV history, its calculator accepted by this registry, covering every symbol of the run's
    ``universe`` (the seam checks the run's union, ``market_condition_universe``) and serving the spec window's rows
    (``missing_coverage`` / ``window_coverage_problems``, the seam's own checks). Each live member's notes name the
    digest. None covering refuses with the commands that build one; nothing is built here."""
    from ba2_common import config as bc
    from ba2_common.core.market_condition_reader import (MappedMarketConditionReader, missing_coverage,
                                                          window_coverage_problems)
    from ba2_common.core.market_condition_source import source_profile_for_history
    from ba2_common.core.market_condition_store import MarketConditionStore
    from app.services.backtest.price_source import _is_intraday
    history = spec.run["ohlcv_history_source"]
    want_source = source_profile_for_history(history)
    intraday = _is_intraday(spec.run["execution_interval"])
    store = MarketConditionStore(bc.CACHE_FOLDER)
    out: Dict[str, str] = {}
    for profile, members in live_unpinned.items():
        labels = ", ".join(m.spec.label for m in members)
        tried: List[str] = []
        for digest in reversed(store.list_manifests(profile)):         # newest first
            try:
                reader = MappedMarketConditionReader(bc.CACHE_FOLDER, digest, profile)
            except Exception as e:  # noqa: BLE001 -- any unreadable/mismatched manifest is "not this one", named below
                tried.append(f"{digest}: {type(e).__name__}: {e}")
                continue
            source = reader.manifest.get("source_profile")
            if source != want_source:
                tried.append(f"{digest}: built from {source!r}, the run's history needs {want_source!r}")
                continue
            missing = missing_coverage(reader, universe)
            if missing:
                tried.append(f"{digest}: does not cover {len(missing)} of the {len(universe)} symbols "
                             f"({', '.join(missing[:10])}{', ...' if len(missing) > 10 else ''})")
                continue
            problems = window_coverage_problems(reader, universe, spec.start, spec.end, intraday=intraday)
            if problems:
                tried.append(f"{digest}: does not serve {spec.start}..{spec.end}: {'; '.join(problems[:3])}")
                continue
            out[profile] = digest
            for m in members:
                notes.setdefault(m.spec.index, []).append(
                    f"{m.spec.label}: its live market_condition_profile {profile!r} reads manifest {digest!r}, the "
                    f"newest local snapshot covering the run's {len(universe)} symbols over {spec.start}..{spec.end} "
                    f"(live pins no snapshot)")
            break
        if profile not in out:
            uf = f"me-{profile}-universe.txt"
            raise MultiExpertRefused(
                f"{labels}: its live market_condition_profile {profile!r} needs a published snapshot covering the run's "
                f"{len(universe)} symbols over {spec.start}..{spec.end}, and no manifest under "
                f"{os.path.join(bc.CACHE_FOLDER, 'market_conditions', profile)} does"
                + (": " + " | ".join(tried) if tried else " (there is none)") +
                f". Build one (write the symbols one per line to {uf}: {' '.join(universe)}):\n"
                f"  python tools/warm_market_conditions.py plan --profile {profile} --universe-file {uf} "
                f"--start {spec.start} --end {spec.end} --ohlcv-history-source {history} --out me-{profile}-plan.json\n"
                f"  python tools/warm_market_conditions.py build --plan me-{profile}-plan.json --cache-only "
                f"--ohlcv-history-source {history} --print-digest\n"
                f"  python tools/warm_market_conditions.py prepare-host --manifest <digest> "
                f"--ohlcv-history-source {history}")
    return out


def _member_block(m: ResolvedMember, extra_notes: List[str]) -> Dict[str, Any]:
    return {"instance_id": m.spec.index, "label": m.spec.label, "class": m.class_name,
            "source": copy.deepcopy(m.spec.source),
            "virtual_equity_pct": m.spec.virtual_equity_pct, "overalloc_min_res_pct": m.spec.overalloc_min_res_pct,
            "priority": m.spec.priority, "symbols": list(m.symbols), "uses_options": m.uses_options,
            "member_config": copy.deepcopy({k: m.config[k] for k in PER_MEMBER_KEYS if k in m.config}),
            "live": copy.deepcopy(m.live), "notes": list(m.notes) + list(extra_notes)}


def member_results(config: Dict[str, Any]) -> Dict[str, Any]:
    """``results["multi_expert"]`` (set by ``run_daily_backtest`` on any run carrying the block): one row per member in
    spec order -- its id, label, class, source and the resolver's NOTES (the pinned market-condition manifest digest,
    the screener panel and its fingerprint, the dropped equity cap, the approximations a live member runs under), so
    what the run returns states what it was replayed on. Task 14's attribution extends these rows."""
    return {"members": [{"instance_id": b["instance_id"], "label": b["label"], "class": b["class"],
                         "source": copy.deepcopy(b["source"]), "notes": list(b["notes"])}
                        for b in config["multi_expert"]["members"]]}


NO_CAPITAL_SAMPLES_NOTE = ("capital in use is sampled on a run with more than one member only (a one-member run "
                           "takes the single-expert path, which samples nothing)")


def _as_date(raw: Any) -> Optional[date]:
    """A transaction date (datetime or date) as a date; None stays None."""
    if raw is None:
        return None
    return raw.date() if hasattr(raw, "date") and callable(raw.date) else raw


def shared_symbols(transactions: List[Any], labels: Dict[int, str], *, run_end: Any) -> List[Dict[str, Any]]:
    """Symbols two members held at the same time: per symbol and pair of members, the first day their holding
    intervals ``[open_date, close_date or run_end]`` overlap. A transaction that never opened is not a holding.
    Pure; sorted by symbol, then pair."""
    end = _as_date(run_end)
    spans: Dict[str, Dict[int, List[Tuple[date, date]]]] = {}
    for t in transactions:
        opened = _as_date(t.open_date)
        if opened is None or t.expert_id not in labels:
            continue
        closed = _as_date(t.close_date) or end
        spans.setdefault(t.symbol, {}).setdefault(t.expert_id, []).append((opened, closed))
    out = []
    for symbol in sorted(spans):
        ids = sorted(spans[symbol])
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                starts = [max(sa, sb) for sa, ea in spans[symbol][a] for sb, eb in spans[symbol][b]
                          if max(sa, sb) <= min(ea, eb)]
                if starts:
                    out.append({"symbol": symbol, "members": [labels[a], labels[b]], "instance_ids": [a, b],
                                "first_overlap": min(starts).isoformat()})
    return out


#: What ``unattributed_pnl_residual`` (account P&L minus the members' round-trip P&L) holds. The backtest account
#: charges no margin interest, pays no interest on idle cash and simulates no dividends.
RESIDUAL_NOTE = ("account P&L minus the members' round-trip P&L: the short borrow fee (charged to the account per "
                 "session, not to a trade; residual_components.short_borrow_cost), round trips no member owns "
                 "(residual_components.unattributed_trades_pnl), option settlement cash no round-trip row carries, and "
                 "the averaging of a scaled add/reduce into one row per transaction. No margin interest, idle-cash "
                 "interest or dividends are modelled, so a long-only commission-only run reconciles to ~0.")


def member_attribution(engine: Any, account: Any, config: Dict[str, Any]) -> Dict[str, Any]:
    """``results["multi_expert"]`` of a run carrying the block: the ``member_results`` rows (the resolver's notes),
    EXTENDED per member with its round-trip ``pnl`` and ``trades`` and the average and peak of its capital in use at
    each session close, plus the run's conflict log, the symbols two members held at once and the margin events.

    Trades are the account's round trips (the same rows the results' trade list is built from), each attributed to
    the member owning its transaction. A trade whose transaction no member owns is reported, never dropped.

    RECONCILED: ``account_pnl`` (the last equity point less the initial capital) = ``sum_member_pnl`` +
    ``unattributed_pnl_residual``, with the residual's measured components and ``RESIDUAL_NOTE`` on what it holds."""
    from ba2_common.core.trade_store import transactions_where
    out = member_results(config)
    txns = list(transactions_where())
    owner = {t.id: t.expert_id for t in txns}
    pnl: Dict[int, float] = {}
    trades: Dict[int, int] = {}
    stray: List[Dict[str, Any]] = []
    for row in account.get_round_trip_trades(option_records=False):
        iid = owner.get(row["transaction_id"])
        if iid is None:
            stray.append({"transaction_id": row["transaction_id"], "symbol": row["symbol"], "pnl": row["pnl"]})
            continue
        pnl[iid] = pnl.get(iid, 0.0) + float(row["pnl"])
        trades[iid] = trades.get(iid, 0) + 1
    samples = engine.capital_samples
    labels = {}
    for m in out["members"]:
        iid = m["instance_id"]
        labels[iid] = m["label"]
        m["pnl"] = pnl.get(iid, 0.0)
        m["trades"] = trades.get(iid, 0)
        s = samples.get(iid)
        if s:
            m["avg_capital_in_use"] = sum(s) / len(s)
            m["peak_capital_in_use"] = max(s)
        else:
            m["avg_capital_in_use"] = m["peak_capital_in_use"] = None
            m["notes"].append(NO_CAPITAL_SAMPLES_NOTE)
    margin_events = [c for c in engine.conflicts if c["kind"] == "margin_call_liquidation"]
    if getattr(account, "_wiped_out", False):
        wiped_at = getattr(account, "_wiped_out_date", None)
        margin_events.append({"kind": "wiped_out", "at": wiped_at.isoformat() if wiped_at else None,
                              "reason": getattr(account, "_wiped_out_reason", None)})
    history = account.get_balance_history()
    account_pnl = ((float(history[-1]["net_liquidating_value"]) if history else float(config["initial_capital"]))
                   - float(config["initial_capital"]))
    sum_member_pnl = sum(m["pnl"] for m in out["members"])
    out["account_pnl"] = account_pnl
    out["sum_member_pnl"] = sum_member_pnl
    out["unattributed_pnl_residual"] = account_pnl - sum_member_pnl
    out["residual_components"] = {"short_borrow_cost": float(account.short_borrow_cost),
                                  "unattributed_trades_pnl": sum(float(t["pnl"]) for t in stray)}
    out["residual_note"] = RESIDUAL_NOTE
    out["conflicts"] = list(engine.conflicts)
    out["shared_symbols"] = shared_symbols(txns, labels, run_end=config["end_date"])
    out["margin_events"] = margin_events
    if stray:
        logger.error(f"multi-expert: {len(stray)} round trip(s) belong to no member: {stray}")
        out["unattributed_trades"] = stray
    return out


def build_run_config(spec: MultiExpertSpec, members: List[ResolvedMember], *, backtest_id: int) -> Dict[str, Any]:
    """ONE ``run_daily_backtest`` config for the members. Never mutates or shares a member's config (every nested
    value is deep-copied: a stored-row rebuild shares its ``experts``/``settings`` dicts with its source).

    ONE member: the member's own config passes through unchanged (strict parity with the plain single-expert run),
    except the spec's run facts (backtest id, seed, cash), the dropped scoring/optimizer keys and
    ``persist_trading_db``, plus the ``multi_expert`` block.

    MORE than one: run facts from the spec; the data sources every member agrees on; unions (universe, warmup,
    market-condition pins); each member's own rules/schedule/screener gate and screener guard in its block.

    ``_ga_trial`` is dropped, which would turn seam_wiring's market-condition refusals (no pinned manifest, a snapshot
    not covering the universe or the window) into logged errors; ``seam_wiring`` keeps them FATAL for any config that
    carries the ``multi_expert`` block, and this builder refuses an unpinned profile up front."""
    if not members:
        raise MultiExpertRefused("a multi-expert run needs at least one member")
    for m in members:
        _check_member_matches_run(spec, m)
    profiles, manifests, mc_notes, live_unpinned = _union_market_conditions([(m, _member_pins(m)) for m in members])
    if live_unpinned:
        # The universe the seam checks every pin against: the run's (the union on a >1-member run).
        universe = sorted({str(s).upper() for m in members for s in m.config["enabled_instruments"]})
        manifests.update(_pin_live_profiles(spec, live_unpinned, universe, mc_notes))
    blocks = [_member_block(m, mc_notes.get(m.spec.index, [])) for m in members]
    if len(members) == 1:
        m = members[0]
        cfg = copy.deepcopy({k: v for k, v in m.config.items()
                             if k not in DROPPED_KEYS and k != "persist_trading_db"})
        cfg.update(backtest_id=backtest_id, seed=spec.run["seed"], initial_capital=spec.initial_cash)
        cfg["account_settings"]["starting_cash"] = spec.initial_cash
        cfg["multi_expert"] = {"members": blocks}
        if m.live is not None and profiles:
            # A live member's profile is a raw setting row, not a config key: state the resolved pins (a stored row's
            # own keys pass through untouched above).
            cfg.update(market_condition_profiles=list(profiles),
                       market_condition_manifests={p: manifests[p] for p in profiles})
            _refuse_unreadable_merged_pins(cfg)
        return cfg
    run_view = _run_view(spec)
    cfg: Dict[str, Any] = {"start_date": spec.start, "end_date": spec.end, "backtest_id": backtest_id,
                           "seed": spec.run["seed"], "initial_capital": spec.initial_cash,
                           "account_settings": {**copy.deepcopy(spec.run["account_settings"]),
                                                "starting_cash": spec.initial_cash}}
    for key in MUST_MATCH_KEYS:
        value = _resolved(key, run_view)
        if value is not None:
            cfg[key] = copy.deepcopy(value)
    if any(m.uses_options for m in members):
        for key in OPTION_DATA_KEYS:
            value = _resolved(key, run_view)
            if value is not None:
                cfg[key] = copy.deepcopy(value)
        cfg["option_trade_records"] = True
    cfg["enabled_instruments"] = sorted({s for m in members for s in m.config["enabled_instruments"]})
    cfg["warmup_days"] = max(int(m.config["warmup_days"]) for m in members)
    cfg["experts"] = [copy.deepcopy(m.config["experts"][0]) for m in members]
    cfg.update(market_condition_profiles=_in_setting_order(profiles, cfg["experts"]),
               market_condition_manifests={p: manifests[p] for p in profiles})
    if any(m.config.get("benchmark_regime_gates") for m in members):    # optional launcher flag
        cfg["benchmark_regime_gates"] = True
    cfg["multi_expert"] = {"members": blocks}
    _refuse_unreadable_merged_pins(cfg)
    return cfg


def _in_setting_order(profiles: List[str], experts: List[Dict[str, Any]]) -> List[str]:
    """The unioned profiles in the order the seam reads them from the run's expert SETTINGS
    (``seam_wiring.market_condition_profile_setting``: first appearance across ``experts``), then any the settings do
    not name. The seam compares that setting list with ``market_condition_profiles`` IN ORDER, so a live member (whose
    profile is in its raw rows, not in ``experts[i].settings``) listed before the stored member pinning the same
    profiles must not reorder them. A different SET is left as is: the seam refuses it, and so does the read-back."""
    from app.services.backtest.seam_wiring import market_condition_profile_setting
    has_setting, named = market_condition_profile_setting({"experts": experts})
    if not has_setting:
        return profiles
    return [p for p in named if p in profiles] + [p for p in profiles if p not in named]


def _refuse_unreadable_merged_pins(cfg: Dict[str, Any]) -> None:
    """The merged config must read back as exactly the unioned pins, order aside (e.g. a legacy-key member next to a
    setting member would contradict at the seam): refuse it now, naming the cause, not mid-run."""
    from app.services.backtest.seam_wiring import market_condition_pins
    try:
        profiles, manifests = market_condition_pins(cfg, required=False)
    except (KeyError, ValueError) as e:
        raise MultiExpertRefused(f"the merged market-condition pins do not read back: {e}") from e
    # ORDER-INSENSITIVE: the pins are a set of (profile, digest); the order of the profile list decides nothing.
    if (sorted(profiles), manifests) != (sorted(cfg["market_condition_profiles"]), cfg["market_condition_manifests"]):
        raise MultiExpertRefused(f"the merged market-condition pins read back as {profiles!r}/{manifests!r}, not "
                                 f"{cfg['market_condition_profiles']!r}/{cfg['market_condition_manifests']!r}")


# ---------------------------------------------------------------------------------------------------------------------
# The report (plan Task 15): the combined account, each member's share of it, the conflict log, and the standalone sum.
# ---------------------------------------------------------------------------------------------------------------------

#: The synthetic backtest id of a multi-expert run (``tools/rerun_stored_row.py`` uses 900_000_000 + row). No Backtest
#: row is written and the trading DB is not persisted (``build_run_config`` never sets ``persist_trading_db``). The
#: combined run takes this id, the k-th standalone run this id + k.
MULTI_EXPERT_BACKTEST_ID = 970_000_000

#: Stated on every report, whatever the members.
STANDING_NOTES = (
    "Live members run with TODAY's settings for the whole window (no settings history).",
    "Option rails (max_deployment_pct, ...) measure the WHOLE account, not a member's slice (live behaviour).",
    "Equal priorities: live processes them concurrently; this run orders them by spec position.",
    "No equity cap: slices are a percent of the real, compounding account equity; per-member figures are "
    "attribution. A stored row's equity_cap is dropped (its member notes say so).",
    "Leverage is not simulated (margin_factor 1.0); a levered live account is modelled by initial_cash.",
)

#: What the standalone sum is, on the report.
STANDALONE_NOTE = ("Each member run ALONE on the full initial cash at its own slice (share, reserve, priority as in "
                   "the spec); the sum adds each run's P&L to the initial cash, date by date. gap = combined - sum: what "
                   "sharing one account changed (cash and buying power, reserves, priority, and the shared equity base "
                   "every slice is a percent of -- two TRADING members always interact through it).")

#: A one-member spec: the solo run would be the combined run again (same member, same config), so it is not run.
ONE_MEMBER_STANDALONE_NOTE = ("One member: the standalone run IS the combined run (the same member on the same config), "
                              "so it was not run a second time; the standalone figures are the combined run's and the "
                              "gap is 0 by construction.")

#: Stated on every report of more than one member.
MULTI_MEMBER_NOTES = (
    "The standalone solo runs use each member's own warm-up and universe; the combined run uses the longest warm-up "
    "and the union of the universes.",
    "results intraday_clock.undecidable_symbol_days counts per member on a run of more than one member (a symbol-day "
    "is counted once for each member's entry pass, against the run's union universe): it overcounts and is a "
    "diagnostic only.",
)

#: Stated when any member trades options.
OPTION_CONFLICT_NOTE = ("Option conflict records (stage 'option') carry no own-room comparison: an option entry "
                        "submits as it sizes, so it cannot be sized a second time on the member's own room. Such a "
                        "record means 'cut or refused for capital while the account clamped the member', not 'its own "
                        "room would have funded more'.")

#: The figures the report states for a run and compares in the gap.
SUMMARY_KEYS = ("total_return", "max_drawdown", "annualized_return", "profit", "final_equity", "total_trades")
GAP_KEYS = ("total_return", "profit", "max_drawdown", "annualized_return")


def resolve_members(spec: MultiExpertSpec, db: Any) -> List[ResolvedMember]:
    """Each spec member resolved from its source: a stored row through the host DB session ``db`` (the re-run path),
    a live instance read-only from its trade DB. Refuses a stored row that does not exist."""
    from app.models.backtest import Backtest
    out = []
    for m in spec.members:
        if "backtest" in m.source:
            bt_id = int(m.source["backtest"]["id"])
            bt = db.query(Backtest).filter(Backtest.id == bt_id).first()
            if bt is None:
                raise MultiExpertRefused(f"{m.label}: backtest {bt_id} not found")
            out.append(resolve_backtest_member(spec, m, bt, db=db))
        else:
            out.append(resolve_live_member(spec, m))
    return out


def standalone_sum(initial: float, curves: List[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """The members' standalone equity curves summed as P&L on ONE initial cash: on the union of their dates, each
    curve forward-filled and ``initial`` before its first point, ``equity = initial + sum(curve - initial)``. With the
    combined run's figures: total return, max drawdown (``results._drawdown_curve``), annualised return and profit,
    rounded as the run's results are. Pure."""
    from app.services.backtest.results import _annualized_return, _drawdown_curve, _years_spanned
    dates = sorted({str(p["date"]) for c in curves for p in c})
    by_date = [{str(p["date"]): float(p["equity"]) for p in c} for c in curves]
    last = [float(initial)] * len(curves)
    curve = []
    for d in dates:
        for k, points in enumerate(by_date):
            if d in points:
                last[k] = points[d]
        curve.append({"date": d, "equity": float(initial) + sum(v - float(initial) for v in last)})
    final = curve[-1]["equity"] if curve else float(initial)
    drawdown = _drawdown_curve(curve)
    return {"equity_curve": curve,
            "total_return": round((final - initial) / initial * 100.0, 2),
            "max_drawdown": round(min((p["drawdown"] for p in drawdown), default=0.0), 2),
            "annualized_return": round(_annualized_return(initial, final, _years_spanned(curve)), 2),
            "profit": round(final - initial, 2),
            "final_equity": round(final, 2)}


def _run_summary(results: Dict[str, Any], initial: float) -> Dict[str, Any]:
    """One run's headline figures (``annualized_return`` is the CAR; ``profit`` = final equity - initial cash)."""
    return {"total_return": results["total_return"], "max_drawdown": results["max_drawdown"],
            "annualized_return": results["annualized_return"],
            "profit": round(results["final_equity"] - initial, 2), "final_equity": results["final_equity"],
            "total_trades": results["total_trades"]}


def assemble_report(spec: MultiExpertSpec, members: List[ResolvedMember], combined: Dict[str, Any],
                    solo: List[Dict[str, Any]], *, derived: Optional[Dict[str, Any]] = None,
                    run_notes: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """The report of one multi-expert run: the spec (total share, oversubscribed, the run keys derived from the
    members), the combined account (curve, drawdown, CAR, profit), each member's attribution (P&L, trades, capital in
    use) with its share/reserve/priority, the conflict log, the symbols two members held at once, the margin events,
    the P&L reconciliation, the standalone sum with its gap, and every note (``STANDING_NOTES``, the run-level
    ``run_notes``, the multi-member / option notes that apply, and each member's resolver notes). Pure."""
    me = combined["multi_expert"]
    by_id = {m.spec.index: m.spec for m in members}
    rows = []
    for row in me["members"]:
        s = by_id[row["instance_id"]]
        rows.append({**row, "virtual_equity_pct": s.virtual_equity_pct,
                     "overalloc_min_res_pct": s.overalloc_min_res_pct, "priority": s.priority})
    summed = standalone_sum(spec.initial_cash, [r["equity_curve"] for r in solo])
    summed["total_trades"] = sum(int(r["total_trades"]) for r in solo)
    combined_summary = {**_run_summary(combined, spec.initial_cash), "equity_curve": combined["equity_curve"],
                        "drawdown_curve": combined["drawdown_curve"]}
    notes: List[str] = list(STANDING_NOTES) + list(run_notes)
    if len(members) > 1:
        notes.extend(MULTI_MEMBER_NOTES)
    else:
        notes.append(ONE_MEMBER_STANDALONE_NOTE)
    if any(m.uses_options for m in members):
        notes.append(OPTION_CONFLICT_NOTE)
    for row in me["members"]:
        for n in row["notes"]:
            if n not in notes:
                notes.append(n)
    return {
        "spec": {"start": spec.start, "end": spec.end, "initial_cash": spec.initial_cash,
                 "margin_factor": spec.margin_factor, "total_share_pct": spec.total_share_pct,
                 "oversubscribed": spec.oversubscribed, "derived_run_keys": copy.deepcopy(derived or {}),
                 "members": [{"instance_id": m.index, "label": m.label, "source": copy.deepcopy(m.source),
                              "virtual_equity_pct": m.virtual_equity_pct,
                              "overalloc_min_res_pct": m.overalloc_min_res_pct, "priority": m.priority}
                             for m in spec.members]},
        "combined": combined_summary,
        "members": rows,
        "conflicts": list(me["conflicts"]),
        "shared_symbols": list(me["shared_symbols"]),
        "margin_events": list(me["margin_events"]),
        "reconciliation": {k: me[k] for k in ("account_pnl", "sum_member_pnl", "unattributed_pnl_residual",
                                              "residual_components", "residual_note")},
        "standalone": {
            "members": [{"instance_id": m.spec.index, "label": m.spec.label, **_run_summary(r, spec.initial_cash)}
                        for m, r in zip(members, solo)],
            "sum": summed,
            "gap": {k: round(combined_summary[k] - summed[k], 2) for k in GAP_KEYS},
            "note": STANDALONE_NOTE if len(members) > 1 else ONE_MEMBER_STANDALONE_NOTE},
        "notes": notes,
    }


#: ``_quiet_info_logging``: INFO is off while at least one multi-expert run is in flight. ``logging.disable`` is
#: process-global, so overlapping runs (the serve master runs jobs as threads) share ONE saved level and a count; the
#: level is restored only when the LAST run ends (a per-run save/restore could leave INFO off server-wide).
_QUIET_LOCK = threading.Lock()
_QUIET_STATE = {"depth": 0, "prior": logging.NOTSET}


@contextmanager
def _quiet_info_logging() -> Iterator[None]:
    """INFO (and below) disabled for the block; a standalone run logs 10x+ slower. Never lowers a level someone else
    already disabled; the prior level comes back when the last overlapping run leaves."""
    with _QUIET_LOCK:
        if _QUIET_STATE["depth"] == 0:
            _QUIET_STATE["prior"] = logging.root.manager.disable
            logging.disable(max(logging.INFO, _QUIET_STATE["prior"]))
        _QUIET_STATE["depth"] += 1
    try:
        yield
    finally:
        with _QUIET_LOCK:
            _QUIET_STATE["depth"] -= 1
            if _QUIET_STATE["depth"] == 0:
                logging.disable(_QUIET_STATE["prior"])


def run_multi_expert(raw_spec: Dict[str, Any], *, db: Any) -> Dict[str, Any]:
    """Resolve the members, derive the run keys they all state (``derive_run_keys``), run the combined account, run
    each member alone at its slice, and assemble the report. A ONE-member spec is not run twice: its standalone run
    is the combined run (``ONE_MEMBER_STANDALONE_NOTE``). INFO logging is off for the runs (``_quiet_info_logging``)."""
    from dataclasses import replace

    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    spec = parse_spec(raw_spec)
    members = resolve_members(spec, db)
    spec, members, derived, derived_notes = derive_run_keys(spec, members)
    with _quiet_info_logging():
        combined = run_daily_backtest(build_run_config(spec, members, backtest_id=MULTI_EXPERT_BACKTEST_ID))
        if len(members) == 1:
            solo = [combined]
        else:
            solo = []
            for k, m in enumerate(members, start=1):
                alone = replace(spec, members=(m.spec,))
                solo.append(run_daily_backtest(build_run_config(alone, [m],
                                                                backtest_id=MULTI_EXPERT_BACKTEST_ID + k)))
    return assemble_report(spec, members, combined, solo, derived=derived, run_notes=tuple(derived_notes))

"""THE ONE TABLE of settings a backtest FORCES or DERIVES onto a trial's expert.

The operator principle is that a GA gene may live only in the emitted ruleset or the expert
settings, because those two artefacts are what a deploy carries from a scored ``Backtest`` row to
a live ``ExpertInstance``. The 2026-09-02 final review (§2a, V1-V5) found the *other* direction
open: the backtest handler forces four trading permissions and derives several run-level
behaviours that no deploy payload carried, so a deployed genome ran under different settings from
the one that was scored. The worst of them, ``allow_automated_trade_modification``, defaults
False on ``MarketExpertInterface`` and gates EVERY open-positions action in
``TradeManager`` — a deployed genome evaluated its exits and never submitted them.

**Why a table and not four assignments.** The gap existed because the forcing lived in one
function (``daily_backtest_handler._build_experts``) and the carrying lived in another
(``app.api.backtests._derive_export_payload``), with nothing joining them. Both now read
``BACKTEST_FORCED_SETTINGS``, so a new forced setting cannot be added to one without the other:
adding a row makes the exporter carry it, and dropping a row makes the deploy round-trip pin
(``tests/backtest/test_deploy_round_trip_parity.py``) fail.

**Two kinds of row.**

* ``live_setting`` set -- the value has a live ``ExpertInstance`` setting of the same meaning, so
  the payload carries it and ``tools/import_deploy_payload.py`` applies it through the expert's
  own ``save_settings``. The deployed instance ends up with what the engine had.
* ``live_setting is None`` -- the behaviour has NO live analogue. It is still carried, under
  ``backtest_only`` in the payload, so a deploy is explicitly different rather than silently
  different, and the round-trip pin allowlists it against ``why_no_live_analogue``. Closing one
  of these needs a change to live broker/engine code and is an operator decision, not a
  deploy-tooling one.

Lives in ``ba2_common`` because three different trees read it: the testplatform handler, the
testplatform export API, and ``tools/import_deploy_payload.py`` (which runs against the LIVE
platform checkout and has only the packages on its path).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "BacktestRunFacts",
    "ForcedSetting",
    "BACKTEST_FORCED_SETTINGS",
    "forced_expert_settings",
    "deploy_expert_settings",
    "legacy_hold_settings",
    "backtest_only_settings",
    "reportable_backtest_only",
    "live_settings_from_universe",
    "SCREENER_UNIVERSE_SETTING",
    "explicit_default_settings",
    "UndeployableRunRefused",
    "refuse_undeployable",
    "member_hold_tags_fact",
]


@dataclass(frozen=True)
class BacktestRunFacts:
    """The run-level facts every forced/derived setting is a function of.

    Deliberately explicit rather than a raw config dict: the handler reads these off the trial
    config and the exporter off the persisted ``optimization_config['backtest']`` block, and the
    two dicts spell some of them differently. Naming the facts is what makes those two reads
    provably the same read.
    """

    #: The run's short-side permission. Seeds the symmetric SELL entry rule AND the RM's sell gate.
    enable_short: bool
    #: BacktestAccount setting: keep stock delivered by a short-option assignment instead of
    #: liquidating it at the next bar's open. A per-strategy LAUNCHER decision (the wheel).
    hold_assigned_stock: bool
    #: Pure-option ENTRY template. Truthy means the engine submits option entries directly
    #: instead of staging an RM candidate.
    entry_action: Optional[Any]

    #: What the run ACTUALLY executed for the two historically-inert RM toggles. MEASURED, not
    #: assumed: these were hardcoded ``False`` here, which is true of every run on record and
    #: becomes a lie the first time one is deployed with the ATR stop genuinely on. Both sides
    #: read the value the run resolved -- the handler from the expert's own settings (where
    #: INERT_RM_TOGGLES is applied last), the exporter from the row's ``model:*`` genes -- so
    #: the export follows automatically the day ``INERT_RM_TOGGLES`` is lifted, with no second
    #: edit here to forget. Default False keeps every legacy row (and every expert that never
    #: had the gene) reading exactly as it did.
    use_atr_stop: bool = False
    regime_overlay_enabled: bool = False
    #: BacktestAccount setting (stage-2 E2): the style members whose assigned stock is HELD;
    #: every other member's assignment is liquidated. None = the run-level
    #: ``hold_assigned_stock`` alone decided (every run before stage 2). Read off the same
    #: ``account_settings`` block as ``hold_assigned_stock``, by both the handler and the
    #: exporter.
    hold_assigned_stock_tags: Optional[Tuple[int, ...]] = None


@dataclass(frozen=True)
class ForcedSetting:
    """One row of the table."""

    #: The name the BACKTEST knows it by.
    key: str
    #: The live ``ExpertInstance`` setting that carries the same meaning, or ``None`` when the
    #: behaviour has no live analogue.
    live_setting: Optional[str]
    #: Where the backtest sets it, for anyone reading a diff.
    source: str
    #: Why the backtest forces/derives it.
    why: str
    #: For a ``live_setting is None`` row: what closing the gap would take. The deploy round-trip
    #: pin quotes this, so an un-carried behaviour cannot be forgotten, only accepted.
    why_no_live_analogue: str = ""
    #: For a ``live_setting is None`` row: True when a None VALUE states no behaviour for the run
    #: (e.g. no member-scoped hold, no option entry action), so the deploy report omits it rather
    #: than print it on every deploy. Set per row, never as a blanket "skip None".
    silent_when_none: bool = False
    #: False for a row the BACKTEST never reads as an expert setting (its engine takes the fact from
    #: the account config). ``forced_expert_settings`` (the handler's reader) skips such a row so a
    #: backtest stays byte-identical; ``deploy_expert_settings`` (the export's reader) carries it.
    applied_in_backtest: bool = True

    def value(self, facts: BacktestRunFacts) -> Any:
        return _VALUES[self.key](facts)


#: key -> how the backtest derives it. Separate from the rows so a row stays a plain description.
_VALUES = {
    "allow_automated_trade_opening": lambda f: True,
    "enable_buy": lambda f: True,
    "allow_automated_trade_modification": lambda f: True,
    "enable_sell": lambda f: bool(f.enable_short),
    "hold_assigned_stock": lambda f: bool(f.hold_assigned_stock),
    "hold_assigned_stock_tags": lambda f: (sorted(f.hold_assigned_stock_tags)
                                           if f.hold_assigned_stock_tags else None),
    "entry_action": lambda f: f.entry_action,
    "use_atr_stop": lambda f: bool(f.use_atr_stop),
    "regime_overlay_enabled": lambda f: bool(f.regime_overlay_enabled),
}


BACKTEST_FORCED_SETTINGS = (
    ForcedSetting(
        key="use_atr_stop",
        live_setting="use_atr_stop",
        source="strategy_param_space.INERT_RM_TOGGLES -> _build_daily_trial_config; "
               "ba2test_launcher._INERT_RM_TOGGLES for the run-level settings",
        why="THE INTERFACE DEFAULTS THIS True, and no run on record ever had it on. The GA "
            "passes genes as integers and the old settings writer stored a bool as the JSON "
            "string \"1\", which the reader did not read as true -- so every backtest ran with "
            "the ATR stop-leg disabled whatever its genome claimed. coerce_bool fixed the "
            "encoding, so the value is now pinned off rather than left to flip a whole grid into "
            "a different experiment. It MUST travel: a deploy that omits it gets the True "
            "default and sizes its stops differently from the run it came from.",
    ),
    ForcedSetting(
        key="regime_overlay_enabled",
        live_setting="regime_overlay_enabled",
        source="strategy_param_space.INERT_RM_TOGGLES -> _build_daily_trial_config; "
               "ba2test_launcher._INERT_RM_TOGGLES for the run-level settings",
        why="same defect and same pin as use_atr_stop. This one declares False, so a deploy that "
            "omitted it would happen to agree -- carried explicitly anyway, because parity that "
            "holds by coincidence stops holding the day a default changes.",
    ),
    ForcedSetting(
        key="allow_automated_trade_opening",
        live_setting="allow_automated_trade_opening",
        source="daily_backtest_handler._build_experts (gate_settings)",
        why="a backtest simulates AUTOMATED trading; the interface defaults this False and the "
            "RM drops every order without it.",
    ),
    ForcedSetting(
        key="enable_buy",
        live_setting="enable_buy",
        source="daily_backtest_handler._build_experts (gate_settings)",
        why="the RM filters BUY candidates on it; a backtest always allows the long side.",
    ),
    ForcedSetting(
        key="allow_automated_trade_modification",
        live_setting="allow_automated_trade_modification",
        source="daily_backtest_handler._build_experts (gate_settings)",
        why="THE HIGHEST-SEVERITY ROW (review V3). TradeManager gates every open-positions "
            "action -- adjust TP/SL and CLOSE -- on this flag, and the interface defaults it "
            "False. A deploy that does not carry it evaluates its exits and creates them "
            "pending, never submitted: the sleeve runs live with no automated exits at all.",
    ),
    ForcedSetting(
        key="enable_sell",
        live_setting="enable_sell",
        source="daily_backtest_handler._build_experts (gate_settings), from enable_short",
        why="the RM gates SHORT entries on enable_sell; the backtest derives it from the run's "
            "enable_short so the two cannot disagree.",
    ),
    ForcedSetting(
        key="hold_assigned_stock",
        live_setting="hold_assigned_stock",
        source="ba2test_launcher._hold_assigned_stock -> account_settings; consumed by "
               "BacktestAccount at assignment reconciliation",
        why="review V5. True only for the wheel family; every other option key SELLS stock "
            "delivered by assignment. LIVE now makes the same decision per instance "
            "(assignment_hold.decide_live_assigned_stock, AlpacaAccount.reconcile_option_assignments) "
            "and liquidates a not-held lot with a market SELL swept on every refresh "
            "(assignment_liquidation). The deployed instance MUST carry it: with no stored value "
            "live holds the stock and logs an ERROR.",
        applied_in_backtest=False,
    ),
    ForcedSetting(
        key="hold_assigned_stock_tags",
        live_setting="hold_assigned_stock_tags",
        source="BacktestAccount account_settings['hold_assigned_stock_tags'] (stage-2 E2; the "
               "style launcher, Task 7) -> assignment_hold.holds_assigned_stock per assignment",
        why="plan 2026-09-25 option-stage2-build E2: in a style run only the wheel member "
            "keeps its assigned stock; a CSP / jade-lizard / ratio-spread member's assignment "
            "is liquidated at the next bar's open, decided from the assigned position's entry "
            "tag. Live decides from the same tag through the same function. None (no member "
            "scope) is not written.",
        applied_in_backtest=False,
    ),
    ForcedSetting(
        key="entry_action",
        live_setting=None,
        source="ba2test_launcher -> backtest_cfg['entry_action'] -> the options-run wiring "
               "(daily_backtest_handler.strategy_uses_options, BacktestRunFacts)",
        why="review V4. It no longer routes entries: since plan 2026-09-25 E1 BOTH runtimes route "
            "each fired entry by its own actions through trade_cycle.entry_route (all-option "
            "self-sizes, equity goes to the RM, a mix is refused). It still marks the run as an "
            "options run.",
        why_no_live_analogue=
            "live has no such key and needs none: a live account's option capability comes from "
            "its broker, and entry routing is the shared per-entry decision. Recorded so a deploy "
            "states it.",
        # None = an equity run: no option entry action to state.
        silent_when_none=True,
    ),
)

#: The live setting that says WHERE an instance's universe comes from. A screener-universe run
#: exports its screener block; without this the imported instance keeps its static list and the
#: screener settings sit there inert.
SCREENER_UNIVERSE_SETTING = "instrument_selection_method"

#: The screener settings MarketExpertInterface declares (get_settings_definitions). Used to
#: canonicalise a payload's screener block onto the names ``StockScreener`` actually reads --
#: see live_settings_from_universe. Kept as an explicit tuple rather than imported from the
#: interface: this module is the deploy CONTRACT, so a name disappearing upstream should show
#: up as a parity failure here, not silently change what a deploy writes.
LIVE_SCREENER_SETTINGS = frozenset((
    "screener_provider",
    "screener_market_cap_min", "screener_market_cap_max",
    "screener_volume_min", "screener_volume_max",
    "screener_dollar_volume_min",
    "screener_float_min", "screener_float_max",
    "screener_price_min", "screener_price_max",
    "screener_relative_volume_min",
    "screener_price_drop_pct", "screener_price_drop_days",
    "screener_max_stocks", "screener_sort_metric",
    "screener_weinstein_stage2_only",
    # the option jobs' fixed candidate list (backtest ``screener_opt.universe_restriction``), comma-separated
    "screener_symbol_universe",
    # the wheel/CSP screen (2026-12, ``ba2_providers.screener.wheel_filters``): optional, OFF by default
    "screener_avg_volume_min", "screener_avg_volume_days",
    "screener_trend_filter", "screener_quality_filter",
))


#: THE screener settings that decide WHICH symbols a screen returns (unprefixed, the vocabulary of the backtest
#: gate and of ``screener_opt.base_settings``; live reads them as ``screener_<key>``).  A live instance that lacks
#: one runs it on ``StockScreener._DEFAULTS`` (price_min 20, volume_min 500,000, float_min 10,000,000, max_stocks 10,
#: price_drop_pct 15, ...), so NOTHING may be left to those defaults: the simulation refuses a missing key, the
#: launcher writes every key, the deploy writes every key.  Pinned equal to ``StockScreener._DEFAULTS`` and to the
#: interface definitions by ``packages/providers/tests/test_screener_setting_keys.py``.
SCREENER_SELECTION_KEYS = (
    "market_cap_min", "market_cap_max", "price_min", "price_max", "volume_min", "volume_max", "float_min", "float_max",
    "relative_volume_min", "price_drop_pct", "price_drop_days", "max_stocks", "sort_metric", "weinstein_stage2_only",
)
#: The keys whose backtested value is "off" when a job states nothing (the metric-store gate treated an absent bound as
#: not enforced, and the enabled prod instances carry explicit zeros): what a deploy of a payload that omits them writes.
SCREENER_OFF_VALUES = {"market_cap_max": 0, "price_min": 0, "price_max": 0, "volume_min": 0, "volume_max": 0,
                       "float_min": 0, "float_max": 0, "sort_metric": "market_cap"}
#: OPTIONAL selection keys (the wheel/CSP screen, 2026-12, ``ba2_providers.screener.wheel_filters``): unlike
#: ``SCREENER_SELECTION_KEYS`` they are NEVER required, because absent and OFF are the same value everywhere --
#: ``StockScreener._DEFAULTS`` (live), the simulation and the store gate all read an absent key as this table's value
#: (pinned by ``packages/providers/tests/test_screener_setting_keys.py``). That is what keeps every instance, stored
#: backtest row and running job from before them bit-for-bit unchanged. A deploy still WRITES them (OFF when the
#: payload states nothing), because a deploy never deletes: a later genome must not inherit an earlier one's filter.
SCREENER_OPTIONAL_KEYS = ("avg_volume_min", "avg_volume_days", "trend_filter", "quality_filter")
SCREENER_OPTIONAL_OFF_VALUES = {"avg_volume_min": 0, "avg_volume_days": 30, "trend_filter": 0, "quality_filter": 0}


def missing_screener_keys(settings: Dict[str, Any]) -> list:
    """The selection keys absent from ``settings`` (unprefixed OR ``screener_``-prefixed names; None = absent)."""
    out = []
    for k in SCREENER_SELECTION_KEYS:
        if settings.get(k) is None and settings.get(f"screener_{k}") is None:
            out.append(k)
    return out


def complete_screener_settings(expert_params: Dict[str, Any]) -> Dict[str, Any]:
    """``{screener_<key>: value}`` for EVERY selection key, from ``expert_params`` (live names) with the "off" value
    (what the backtest ran) for the bound keys it does not carry.  A key that has no "off" value (a gene such as
    ``max_stocks``) and is absent raises: a deploy must not invent it."""
    out: Dict[str, Any] = {}
    missing = []
    for k in SCREENER_SELECTION_KEYS:
        v = expert_params.get(f"screener_{k}")
        if v is None:                                  # an explicit None is "not stated", never a value
            v = expert_params.get(k)
        if v is None:
            if k in SCREENER_OFF_VALUES:
                v = SCREENER_OFF_VALUES[k]
            else:
                missing.append(k)
                continue
        out[f"screener_{k}"] = v
    for k in SCREENER_OPTIONAL_KEYS:                   # optional keys: OFF when not stated, but always written
        v = expert_params.get(f"screener_{k}")
        if v is None:
            v = expert_params.get(k)
        out[f"screener_{k}"] = SCREENER_OPTIONAL_OFF_VALUES[k] if v is None else v
    if missing:
        raise ValueError(f"screener setting(s) {missing} are neither in the payload nor have an 'off' value: refusing "
                         f"to leave them to StockScreener's defaults")
    return out


def forced_expert_settings(facts: BacktestRunFacts) -> Dict[str, Any]:
    """{live setting: value} for every row that HAS a live analogue AND that the backtest applies
    to its own expert (``applied_in_backtest``) -- the handler's reader.

    Applied last by the handler (so a payload override cannot turn a gate off).
    """
    return {row.live_setting: row.value(facts)
            for row in BACKTEST_FORCED_SETTINGS
            if row.live_setting is not None and row.applied_in_backtest}


def deploy_expert_settings(facts: BacktestRunFacts) -> Dict[str, Any]:
    """{live setting: value} for EVERY row with a live analogue -- the export's reader: the
    handler's forced settings plus the facts the backtest takes from its account config
    (assigned-stock policy). A None value (no member scope) is omitted: it states nothing and a
    None must not be written as a setting. Merged last into the export's ``expert_params``."""
    return {row.live_setting: v
            for row in BACKTEST_FORCED_SETTINGS if row.live_setting is not None
            for v in (row.value(facts),) if v is not None}


def legacy_hold_settings(backtest_only: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The assigned-stock policy settings of a payload exported BEFORE live carried them: the facts
    sat under ``backtest_only`` ("carried, never applied"). Returns the non-None ones so an importer
    can apply them -- live now implements both, and an instance without them is undecided."""
    keys = [r.live_setting for r in BACKTEST_FORCED_SETTINGS
            if r.live_setting is not None and not r.applied_in_backtest]
    return {k: (backtest_only or {})[k] for k in keys
            if (backtest_only or {}).get(k) is not None}


def backtest_only_settings(facts: BacktestRunFacts) -> Dict[str, Any]:
    """{backtest key: value} for every row with NO live analogue -- carried, never applied."""
    return {row.key: row.value(facts)
            for row in BACKTEST_FORCED_SETTINGS if row.live_setting is None}


def reportable_backtest_only(backtest_only: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``backtest_only`` rows of a payload a deploy tool must REPORT -- carried, never
    applied, and SAID so (review V4/V5). A row is omitted only when its value is None AND its
    table row declares ``silent_when_none`` (None states no behaviour for the run). A None on
    any other row, or on a key the table does not know, is reported: never a blanket skip."""
    silent = {row.key for row in BACKTEST_FORCED_SETTINGS if row.silent_when_none}
    # A key live now CARRIES (the assigned-stock policy) is not "not applied": a legacy payload
    # still lists it here and the importer applies it (``legacy_hold_settings``).
    carried = {row.key for row in BACKTEST_FORCED_SETTINGS if row.live_setting is not None}
    return {k: v for k, v in (backtest_only or {}).items()
            if k not in carried and not (v is None and k in silent)}


def live_settings_from_universe(universe: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The expert settings a payload's ``universe`` block implies (review V1 + V2).

    ``_derive_export_payload`` has always BUILT this block; ``import_deploy_payload`` consumed
    only ``settings.expert_params`` and dropped it, which is the common root of V1 (the six
    ``screener:*`` genes) and V2 (the $100 underlying-price cap the option grids screen on). The
    live settings already exist under the SAME names on ``MarketExpertInterface``, so the whole
    repair is this mapping plus the selection method that switches them on.

    A static-universe payload maps to nothing: its symbols are the run's candidate list, not a
    setting, and overwriting a live instance's ``enabled_instruments`` from a backtest's universe
    is a different (and much bigger) decision than carrying the screener config.

    "THE SAME NAMES" WAS ONLY HALF TRUE. The block mixes two vocabularies: the GA's
    ``screener:*`` genes decode to live names already (``screener_market_cap_min``), but the
    run-level ``screener_opt.base_settings`` use the metric store's UNPREFIXED names
    (``market_cap_max``). Copied verbatim, the unprefixed ones land in expertsetting under a key
    ``StockScreener`` never reads, so the live screener silently keeps its own default. For
    ``market_cap_max`` that default is 0 = NO CEILING: prod instances 8-12 were deployed with the
    upper bound of their cap band missing entirely, which is what stops "small" and "mid" from
    describing a bounded live universe at all (parity review 2026-09-07, P1 #1). Canonicalising
    the prefix is the whole repair -- the values were always right.
    """
    if not isinstance(universe, dict) or universe.get("mode") != "screener":
        return {}
    settings: Dict[str, Any] = {}
    for key, value in (universe.get("screener_settings") or {}).items():
        if key not in LIVE_SCREENER_SETTINGS and f"screener_{key}" in LIVE_SCREENER_SETTINGS:
            key = f"screener_{key}"
        settings[key] = value
    settings[SCREENER_UNIVERSE_SETTING] = "screener"
    return settings


def explicit_default_settings(expert_cls: Any, expert_params: Dict[str, Any]) -> Dict[str, Any]:
    """{key: class default} for each setting the expert class lists in
    ``DEPLOY_EXPLICIT_DEFAULT_SETTINGS`` that ``expert_params`` does not carry.

    A deploy writes settings key by key and deletes nothing, while a payload leaves a setting
    out when the backtest ran on its default ("absent = default"). For most keys that is
    harmless; for one a PRIOR deploy may have set to a non-default value it is not: the old
    value stays live under the new genome. DeterministicScorer's ``macro_short_side`` is the
    case -- an equity genome (default "same") deployed onto an instance that once held a
    "mirror" option genome would keep scoring its SELLs mirrored, a strategy no backtest ran.
    Writing the default explicitly closes that. The default is read from the class's own
    definitions (a missing one is a KeyError, not a guess).
    """
    keys = getattr(expert_cls, "DEPLOY_EXPLICIT_DEFAULT_SETTINGS", ())
    if not keys:
        return {}
    defs = dict(expert_cls.get_settings_definitions())
    missing = [k for k in keys if k not in defs]
    if missing:        # the interface's own (builtin) settings are not in the expert-specific table
        from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
        MarketExpertInterface._ensure_builtin_settings()
        defs.update({k: MarketExpertInterface._builtin_settings[k] for k in missing})
    return {k: defs[k]["default"] for k in keys if k not in expert_params}


def unmapped_screener_keys(universe: Optional[Dict[str, Any]]) -> list:
    """Screener keys that reach live under a name nothing reads -- the caller must SAY so.

    A key that is neither a live screener setting nor one prefix away from being one is
    carried into expertsetting and then ignored, exactly as ``market_cap_max`` was. Silence is
    how that survived a deploy; an importer prints this instead.
    """
    if not isinstance(universe, dict) or universe.get("mode") != "screener":
        return []
    return sorted(
        k for k in (universe.get("screener_settings") or {})
        if k not in LIVE_SCREENER_SETTINGS and f"screener_{k}" not in LIVE_SCREENER_SETTINGS
    )


class UndeployableRunRefused(ValueError):
    """A scored run used a behaviour live cannot express, so it has no honest deploy payload."""


def refuse_undeployable(facts: BacktestRunFacts) -> None:
    """Raise ``UndeployableRunRefused`` when the run cannot be deployed as it was scored.

    NOTHING is refused today. It used to refuse a member-scoped assigned-stock hold
    (``hold_assigned_stock_tags``) because live never liquidated assigned stock; live now makes
    that decision itself (``assignment_hold.decide_live_assigned_stock``), so the export carries
    the policy instead. The hook stays so the exporter's call site has one place to add the next
    behaviour live genuinely cannot express.
    """
    return None


def member_hold_tags_fact(raw: Any) -> Optional[Tuple[int, ...]]:
    """``BacktestRunFacts.hold_assigned_stock_tags`` from a stored ``account_settings`` value:
    None stays None; anything else is validated exactly as the account validates it
    (``assignment_hold.resolve_assigned_stock_hold_policy``) and returned sorted -- a malformed
    stored value raises rather than reading as "no member-scoped hold"."""
    if raw is None:
        return None
    from ba2_common.core.assignment_hold import (
        HOLD_ASSIGNED_STOCK_TAGS_KEY, resolve_assigned_stock_hold_policy)
    policy = resolve_assigned_stock_hold_policy({HOLD_ASSIGNED_STOCK_TAGS_KEY: raw})
    return tuple(sorted(policy.member_tags))

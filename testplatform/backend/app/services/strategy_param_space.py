"""Joint optimization parameter space for strategy/expert optimization.

Collects ONE flat param_ranges dict (the GeneticOptimizer shape
{name: {'type','min','max','step'}}) from a Strategy row + expert numeric
settings, and decodes a flat decoded-params dict back into concrete
``entry_rules``/``exit_rules`` TradeRule lists by deep-copying the rules and
substituting condition values / action values by id. The Strategy row is never
mutated.

The Strategy is the unified EventAction-shaped model (migration 028, see
docs/plans/2026-07-08-unified-rule-model.md): ``Strategy.entry_rules`` and
``Strategy.exit_rules`` are ordered TradeRule lists — each rule = conditions
tree + one-or-more actions + continue_processing. Genes are derived per rule
and per action, so a per-rule bracket (live's per-tier TP/SL) optimizes
independently per rule.

RM sizing is optimized through the expert ``model:*`` path keyed by the REAL
ba2 setting names (e.g. ``risk_per_trade_pct``); there is no separate rm
namespace.

Namespacing:
  model:<p>                        expert numeric decision settings (incl. RM sizing)
  cond:<id>:value                  a condition node's threshold (any rule's tree)
  cond:<id>:confirmation_bars      that node's confirmation bars
  cond:<id>:enabled                that node's ON/OFF toggle
  cond:<id>:mode                   that leaf's MODE (choice; design 2026-09-15 §5): numeric
                                   leaf off|below|above (with its :value threshold gene),
                                   categorical leaf off + the field's registry values in
                                   ascending code order (no :value gene). off removes the leaf.
  cond:<id>:field                  that leaf's FIELD (choice over its field_choices; the pullback RSI
                                   period). Decode writes it into the leaf and drops field_*; inert
                                   (and dropped from the memo key) when the leaf's mode is off.
  entry:<rid>:enabled              entry rule ON/OFF toggle (rule.toggle_optimize)
  entry:<rid>:a<i>:action_value    entry rule action i's value
  entry:<rid>:a<i>:enabled         entry rule action i's ON/OFF toggle
  exit:<rid>:enabled               exit rule ON/OFF toggle
  exit:<rid>:a<i>:action_value     exit rule action i's value
  exit:<rid>:a<i>:enabled          exit rule action i's ON/OFF toggle
  exit:<rid>:a<i>:option_strike_param  option strike PERCENT-OTM (option actions; was
                                       misnamed option_delta, still accepted on decode)
  exit:<rid>:a<i>:option_strike_method strike selection method (choice: percent_otm | delta)
  exit:<rid>:a<i>:option_strike_delta  option strike DELTA (used when the method is delta;
                                   the SHORT leg when a _long companion is declared)
  exit:<rid>:a<i>:option_strike_delta_long  the LONG leg's DELTA for a two-leg builder that
                                   targets its legs independently (backspreads)
  exit:<rid>:a<i>:option_structure which option ACTION TYPE the entry submits (choice)
  exit:<rid>:a<i>:option_dte       option DTE window center
  exit:<rid>:a<i>:option_wing_width  option wing width %
  exit:<rid>:a<i>:option_sizing    option position size (% of equity per structure)
  exit:<rid>:a<i>:option_min_arc   minimum annualised return on collateral a CREDIT
                                   structure must offer (fraction; credit actions only)
  exit:<rid>:roll_mode             CSP ROLL MODE (choice off|out|up|both; design 2026-12-15
                                   csp-roll): <rid> is the ``gene_rule_id`` the launcher's roll
                                   rules share (``csp_roll``). Each roll rule carries a
                                   ``csp_roll_kind`` marker (out|up) and is authored OFF; decode
                                   keeps it only when the mode selects its kind. Absent = off.
  exit:<rid>:a<i>:option_roll_min_credit_pct  the roll's minimum net CREDIT, % of the put's
                                   original credit (> 0 by construction: a roll is never for a
                                   debit or even money, whatever this gene says)
  exit:<rid>:a<i>:option_entry_cross  fraction of the contract's own MODELLED bid-ask
                                   spread the entry gives up when it quotes (0 = mid,
                                   1 = the far touch the fill engine models)
  optsel:<half>:<w>                a SelectionPolicy weight (w_premium | w_iv | w_rvol),
                                   SHARED across every option entry action of one
                                   debit/credit half (keyed on the action's stamped
                                   option_selection_half, NOT on the rule id) -- one gene
                                   per half per weight, identical keys in single-member and
                                   group jobs so stage-1 winners seed the stage-2 space
  schedule:<day>                   ON/OFF toggle for that weekday's entry scan
  schedule:time                    DECISION TIME: choice among the job's explicit HH:MM list
                                   (--decision-times); decoded into the ``times`` of BOTH the
                                   entry and the manage schedule
  schedule:entry_time              SPLIT decision times (--decision-times split, goal2027 2.4):
  schedule:manage_time             two choice genes, entry time -> the entry schedule, manage time
                                   -> the manage schedule; mutually exclusive with schedule:time
  screener:<setting>               screener settings
  market:enabled                   MASTER GENE (int 0/1; atr_grid_2027 market master-gene
                                   addendum) -- present ONLY when the strategy template carries
                                   at least one market-condition gate (a --market-condition-
                                   profile was applied under --market-condition-mode searched).
                                   ALWAYS the last key collect_param_space emits, so it never
                                   shifts any other gene's index. 0 forces every market-condition
                                   cond:*:mode gene to 'off' and every market exit rule's
                                   exit:*:enabled gene to 0, overriding whatever those individual
                                   genes decoded to; 1 (or absent) leaves them as decoded.

The pre-028 namespaces (``exit:<id>:action_value`` with the action fields on
the rule itself, ``entry:<id>:*`` for the flat entry_actions list) are decoded
nowhere here anymore — saved rows carrying them are reconstructed by the
quick-load path, not by this module.
"""
import copy
import logging
from typing import Any, Dict, Iterable, Optional

from ba2_common.core.market_conditions import field_codes, field_spec
from ba2_common.core.rule_models import MODE_OFF, NUMERIC_MODE_CHOICES, leaf_mode_kind
from ba2_common.core.schedule_genes import (  # noqa: F401 -- re-bound for existing callers
    SCHEDULE_DAYS,
    SCHEDULE_ENTRY_TIME_GENE,
    SCHEDULE_MANAGE_TIME_GENE,
    SCHEDULE_TIME_GENE,
    WEEKDAYS as _WEEKDAYS,
    hhmm_to_minutes as _hhmm_to_minutes,
    repair_no_weekday as _repair_no_weekday,
    schedule_override_from_genes,
)

logger = logging.getLogger(__name__)


def _strategy_is_option_run(strategy) -> bool:
    """Whether a Strategy's template makes this an OPTIONS run, by the same definition the
    backtest handler uses to wire the options seam (``strategy_uses_options``: any entry/exit
    rule action, or the transient ``entry_action``, names an option action).

    Read from the TEMPLATE rules, not a run flag, so every decode caller (GA trial, re-run,
    export, top-N persist, tools) classifies a genome identically with no new argument
    threaded through them -- and a Strategy reloaded from the DB (which does not persist the
    launcher's transient ``entry_action``) still classifies correctly from its rules. Measured
    against every launcher builder: S1-S7 and O_STK are equity, every other O_* key is options.
    Lazy import: the handler module pulls in the DB/session stack this module otherwise avoids.
    """
    from app.services.backtest.daily_backtest_handler import strategy_uses_options
    return strategy_uses_options({
        "entry_rules": getattr(strategy, "entry_rules", None),
        "exit_rules": getattr(strategy, "exit_rules", None),
        "entry_action": getattr(strategy, "entry_action", None),
    })

#: The SelectionPolicy weights emitted as shared per-half genes (``optsel:<half>:<w>``).
#: Deliberately NOT w_spread (the parquet store this grid reads synthesises bid == ask, so
#: spread_pct is a constant 0.0 that scores uniformly BEST -- it fails OPEN, not closed),
#: NOT w_rr (F15: collinear with premium within a chain), NOT w_profit (needs a structure_fn
#: no builder supplies yet) -- see the launcher's _OPTION_SELECTION_WEIGHT_BANDS for the
#: full evidence trail, including why an option job cannot run on the sqlite store at all.
OPTION_SELECTION_WEIGHTS = ("w_premium", "w_iv", "w_rvol")

#: EVERY gene namespace ``decode_params`` accepts (the ``<ns>:`` head of a gene key; ``tp``/``sl``
#: are the two bare keys). The ONE list: ``rerun_handler._gene_params`` filters a stored
#: ``strategy_params`` by it, so a namespace added to ``decode_params`` and not here is silently
#: STRIPPED from every re-run (it happened three times: ``schedule`` 2026-09-07, ``market``, and
#: ``optsel`` 2026-10-13, where a stored +8,649% row re-ran as +1,493% on default selection
#: weights). ``test_rerun_keeps_every_gene_namespace.py`` pins it against decode_params' own
#: dispatch and against every strategy the launcher builds.
DECODE_GENE_NAMESPACES = ("model", "screener", "schedule", "cond", "entry", "exit", "optsel",
                          "market")

#: goal2027 item 2.1 -- the sizing-mode gene. ``--search-sizing-mode`` adds ``model:sizing_mode`` as a
#: choice gene over ``SIZING_MODES`` (this ORDER is a persisted contract: the GA stores the index).
SIZING_MODE_GENE = "model:sizing_mode"
SIZING_MODES = ("risk_atr", "notional")

#: Genes with NO effect under ``sizing_mode == "notional"`` (audit:
#: docs/plans/2026-10-25-goal2027-sizing-gene-plan.md). ``atr_risk_budget_pct`` is the risk_atr SIZE budget
#: and only ``_risk_atr_quantity`` reads it. The stop-distance genes (risk_per_trade_pct, atr_multiplier,
#: atr_period, min_stop_loss_pct, use_atr_stop) drive the safeguard stop in BOTH modes, and
#: ``max_virtual_equity_per_instrument_percent`` is the notional sizer itself, so none of those belong here.
NOTIONAL_INERT_MODEL_GENES = ("model:atr_risk_budget_pct",)


def neutralise_sizing_genes(flat_params: Dict[str, Any]) -> Dict[str, Any]:
    """Canonicalise a decoded genome by its sizing mode: under ``notional`` every gene in
    ``NOTIONAL_INERT_MODEL_GENES`` is REMOVED (canonical value = absent), so two genomes that differ only in
    a dead gene decode to the same trial and the same memo key. Absent is also exactly what a fixed
    ``--sizing-mode notional`` run builds (its gene space has no such gene), so the trial config equals that
    run's. Under ``risk_atr`` nothing is dropped.

    Returns ``flat_params`` ITSELF when nothing changes (no gene, risk_atr, or nothing to drop): older jobs
    keep their keys and their decode untouched. Never mutates the input. Refuses an unknown mode."""
    if SIZING_MODE_GENE not in flat_params:
        return flat_params
    mode = flat_params[SIZING_MODE_GENE]
    if mode not in SIZING_MODES:
        raise ValueError(f"{SIZING_MODE_GENE}: unknown sizing_mode {mode!r}; expected one of {SIZING_MODES}")
    if mode != "notional" or not any(k in flat_params for k in NOTIONAL_INERT_MODEL_GENES):
        return flat_params
    return {k: v for k, v in flat_params.items() if k not in NOTIONAL_INERT_MODEL_GENES}


# goal2027 item 2.8: the DeterministicScorer factor genes and their canonicalisation live in ba2_common (the deploy
# export, which the public site shares, applies the SAME function); re-exported here for the decode path.
from ba2_common.core.ds_factor_genes import (  # noqa: E402,F401
    DS_ANALYST_DETAIL_GENES, DS_ANALYST_LEG_GENES, DS_FACTOR_GENES, DS_FUND_WEIGHT_GENES, DS_MOM_LOOKBACK_GENE,
    DS_TECH_WEIGHT_GENES, neutralise_ds_factor_genes,
)


#: goal2027 item 2.2 -- the market-profile gene. ``--search-market-profile`` adds ``market:profile`` as a choice gene
#: over ``MARKET_PROFILE_CHOICES`` (this ORDER is a persisted contract: the GA stores the index). It REPLACES the
#: ``market:enabled`` master gene for the jobs that use it. ``off`` selects no profile (everything market is off,
#: exactly what ``market:enabled == 0`` does); ``both`` selects both.
MARKET_PROFILE_GENE = "market:profile"
MARKET_PROFILE_OHLCV = "ohlcv-v1"
MARKET_PROFILE_STRUCTURE = "ta-structure-v1"
MARKET_PROFILE_CHOICES = ("off", MARKET_PROFILE_OHLCV, MARKET_PROFILE_STRUCTURE, "both")
_MARKET_PROFILE_SELECTION = {
    "off": frozenset(),
    MARKET_PROFILE_OHLCV: frozenset({MARKET_PROFILE_OHLCV}),
    MARKET_PROFILE_STRUCTURE: frozenset({MARKET_PROFILE_STRUCTURE}),
    "both": frozenset({MARKET_PROFILE_OHLCV, MARKET_PROFILE_STRUCTURE}),
}


def assert_market_profiles_covered(used: Iterable[str]) -> None:
    """Every profile a strategy's market LEAVES read must be one ``market:profile`` can select: a leaf of any other
    profile would decode as "not selected" (silently off) in every genome; fail loudly instead.

    SCOPED TO THE PROFILES IN USE (2026-11-15, iv-v1). It used to refuse any registered profile outside the
    choice list, so registering a third profile (``iv-v1``) refused every ``--search-market-profile`` job even
    when no leaf of it was on the strategy. The failure it guards -- a leaf the gene can never select -- needs
    the leaf; the choice list itself is a persisted contract and is NOT extended here."""
    known = {MARKET_PROFILE_OHLCV, MARKET_PROFILE_STRUCTURE}
    extra = sorted(set(used) - known)
    if extra:
        raise ValueError(f"market-condition profile(s) {extra} have leaves on this strategy but MARKET_PROFILE_CHOICES "
                         f"{MARKET_PROFILE_CHOICES} cannot select them; drop {MARKET_PROFILE_GENE} for this job, or "
                         f"extend the choice list (a persisted contract) first")


def market_profile_selection(value: Any) -> frozenset:
    """The profiles a decoded ``market:profile`` value selects. Refuses an unknown value (no silent default)."""
    try:
        return _MARKET_PROFILE_SELECTION[value]
    except (KeyError, TypeError):
        raise ValueError(f"{MARKET_PROFILE_GENE}: unknown value {value!r}; expected one of "
                         f"{MARKET_PROFILE_CHOICES}") from None


def market_profile_members(strategy) -> Dict[str, Any]:
    """Which profile each market-condition LEAF and each toggled market RULE of a Strategy TEMPLATE belongs to.

    ``{"leaf_profile": {leaf_id: profile}, "rule_profiles": {rule_id: frozenset(profiles)},
    "rule_leaves": {rule_id: [leaf_id, ...]}}``. A leaf's profile is the registered profile that owns its ``field``
    (a field belongs to exactly one profile, refused otherwise). A market EXIT rule (membership as in
    ``_market_condition_members``: rule-level ``toggle_optimize`` plus a market leaf) belongs to the profiles of
    ALL its market leaves, so an exit rule can only run when every profile it reads is selected.
    """
    from ba2_common.core.market_conditions import PROFILES

    owner: Dict[str, str] = {}
    for pname, prof in PROFILES.items():
        for f in prof.fields:
            if f.name in owner and owner[f.name] != pname:
                raise ValueError(f"market field {f.name!r} is owned by both {owner[f.name]!r} and {pname!r}")
            owner[f.name] = pname
    leaf_profile: Dict[str, str] = {}
    rule_leaves: Dict[str, list] = {}
    _, rule_ids = _market_condition_members(strategy)

    def walk(node, sink: list) -> None:
        if not isinstance(node, dict):
            return
        for child in (node.get("conditions") or []):
            walk(child, sink)
        cid = node.get("id")
        if cid and node.get("field") in owner:
            leaf_profile[cid] = owner[node["field"]]
            sink.append(cid)

    for attr in ("entry_rules", "exit_rules"):
        for rule in (getattr(strategy, attr, None) or []):
            if not isinstance(rule, dict):
                continue
            sink: list = []
            walk(rule.get("conditions"), sink)
            # EXIT rules only: an equity ENTRY rule (S1's conviction tiers carry a rule-level toggle) holds the
            # market leaves among its ordinary gates, so gating the RULE would drop the whole entry.
            if attr == "exit_rules" and rule.get("id") in rule_ids:
                rule_leaves[rule["id"]] = sink
    assert_market_profiles_covered(set(leaf_profile.values()))
    rule_profiles = {rid: frozenset(leaf_profile[c] for c in leaves) for rid, leaves in rule_leaves.items()}
    return {"leaf_profile": leaf_profile, "rule_profiles": rule_profiles, "rule_leaves": rule_leaves}


def neutralise_market_profile_genes(flat_params: Dict[str, Any], members: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Canonicalise a decoded genome by its ``market:profile`` for the TRIAL MEMO KEY: whatever belongs to an
    UNSELECTED profile cannot act (decode forces it off), so two genomes differing only there must share one key.

    * an entry leaf of an unselected profile: ``cond:<id>:mode`` -> ``off`` (its value gene then follows the
      existing mode-anchor pass in ``canonical_trial_params``);
    * a market rule reading any unselected profile: ``exit:<rid>:enabled`` -> 0 and its action genes
      (``exit:<rid>:a*``) and leaf genes (``cond:<leaf>:*``) are REMOVED.

    Returns ``flat_params`` ITSELF when there is no ``market:profile`` gene (every older job) or nothing changes.
    Never mutates the input."""
    if MARKET_PROFILE_GENE not in flat_params:
        return flat_params
    selected = market_profile_selection(flat_params[MARKET_PROFILE_GENE])
    if not members:
        return flat_params
    out = dict(flat_params)
    rule_leaf_ids = {c for leaves in members["rule_leaves"].values() for c in leaves}
    for cid, prof in members["leaf_profile"].items():
        key = f"cond:{cid}:mode"
        if prof not in selected and cid not in rule_leaf_ids and key in out:
            cur = out[key]
            out[key] = MODE_OFF if isinstance(cur, str) else 0   # index 0 is ``off`` in every mode choice list
    for rid, profs in members["rule_profiles"].items():
        if profs <= selected:
            continue
        for ns in ("exit", "entry"):
            if f"{ns}:{rid}:enabled" in out:
                out[f"{ns}:{rid}:enabled"] = 0
            for k in [k for k in out if k.startswith(f"{ns}:{rid}:a")]:
                del out[k]
        for cid in members["rule_leaves"][rid]:
            for k in [k for k in out if k.startswith(f"cond:{cid}:")]:
                del out[k]
    return flat_params if out == flat_params else out


def neutralise_independent_exit_genes(flat_params: Dict[str, Any]) -> Dict[str, Any]:
    """Canonicalise a decoded genome for the TRIAL MEMO KEY: a ``--market-exit rsi|spy`` rule whose toggle
    decoded to 0 is absent from the run, so its threshold / RSI-period / stop-percent genes describe nothing and
    are REMOVED from the key (never from the config the trial runs): two genomes differing only there share one
    key. The rules are found by id suffix (``market_condition_templates.INDEPENDENT_EXIT_RULE_SUFFIXES``): rule
    genes are ``exit:<rid>:enabled`` / ``exit:<rid>:a*``, leaf genes ``cond:<rid>-*``.

    Returns ``flat_params`` ITSELF when there is no such rule (every older job) or nothing changes."""
    from ba2_common.core.market_condition_templates import INDEPENDENT_EXIT_RULE_SUFFIXES

    off = [k[len("exit:"):-len(":enabled")] for k, v in flat_params.items()
           if k.startswith("exit:") and k.endswith(":enabled") and v == 0
           and k[len("exit:"):-len(":enabled")].endswith(INDEPENDENT_EXIT_RULE_SUFFIXES)]
    if not off:
        return flat_params
    dead = tuple(f"exit:{rid}:a" for rid in off) + tuple(f"cond:{rid}-" for rid in off)
    out = {k: v for k, v in flat_params.items() if not k.startswith(dead)}
    return flat_params if len(out) == len(flat_params) else out


#: CSP roll (design 2026-12-15 csp-roll §9). The launcher's roll rules carry the RULE-level marker
#: ``CSP_ROLL_KIND_MARKER`` (``out`` | ``up``), share ``gene_rule_id`` ``CSP_ROLL_GENE_RULE_ID`` and are
#: authored ``enabled: False``. ONE choice gene ``exit:<gene_rule_id>:roll_mode`` over ``CSP_ROLL_MODES``
#: (this ORDER is a persisted contract: the GA stores the index) decides which of them a trial runs.
#: ``off`` -- the authored value, and the value of a genome that predates the gene -- drops all of them,
#: so the decoded ruleset is byte-identical to the one built before the roll existed.
CSP_ROLL_KIND_MARKER = "csp_roll_kind"
CSP_ROLL_GENE_RULE_ID = "csp_roll"
CSP_ROLL_MODE_FIELD = "roll_mode"
CSP_ROLL_MODES = ("off", "out", "up", "both")
_CSP_ROLL_MODE_KINDS = {"off": frozenset(), "out": frozenset({"out"}), "up": frozenset({"up"}),
                        "both": frozenset({"out", "up"})}
#: The roll rules' OWN leaf ids, by the roll kind that reads them (the launcher authors them with these
#: ids; a style prefixes them with the member, exactly as it prefixes ``csp_roll``). ``dte`` is NOT here:
#: the out roll's DTE leaf shares ``opt_dte``'s gene, which stays live whatever the mode.
CSP_ROLL_LEAF_IDS = {"out": ("roll_delta",), "up": ("roll_up_captured", "roll_up_dte"),
                     "any": ("roll_count",)}


def csp_roll_mode_token(raw: Any, rid: str) -> str:
    """The roll MODE a decoded ``exit:<rid>:roll_mode`` gene means (``None`` = absent = ``off``).
    A token or an index into ``CSP_ROLL_MODES``; anything else raises naming the rule."""
    if raw is None:
        return "off"
    if isinstance(raw, str):
        token = raw
    elif (isinstance(raw, (int, float)) and not isinstance(raw, bool)
          and float(raw).is_integer() and 0 <= int(raw) < len(CSP_ROLL_MODES)):
        token = CSP_ROLL_MODES[int(raw)]
    else:
        raise ValueError(f"exit rule {rid!r}: roll_mode gene {raw!r} is neither a choice token nor an "
                         f"index into {CSP_ROLL_MODES!r}")
    if token not in _CSP_ROLL_MODE_KINDS:
        raise ValueError(f"exit rule {rid!r}: roll_mode {token!r} is not one of {CSP_ROLL_MODES!r}")
    return token


def neutralise_csp_roll_genes(flat_params: Dict[str, Any]) -> Dict[str, Any]:
    """Canonicalise a decoded genome for the TRIAL MEMO KEY by its CSP roll mode: a roll rule the mode
    does not select is absent from the run, so the genes only it reads describe nothing and are REMOVED
    from the key (never from the config the trial runs). ``off`` kills every roll-only gene (the
    min-credit action gene and the ``CSP_ROLL_LEAF_IDS`` leaves), ``out`` the up-only leaves, ``up`` the
    out-only leaf. The leaf ids carry the same member prefix as the roll's ``gene_rule_id`` (a style's
    ``o_csp-csp_roll`` reads ``o_csp-roll_delta``).

    Returns ``flat_params`` ITSELF when there is no roll mode gene (every older job) or nothing changes."""
    suffix = f":{CSP_ROLL_MODE_FIELD}"
    modes = {k: v for k, v in flat_params.items() if k.startswith("exit:") and k.endswith(suffix)}
    if not modes:
        return flat_params
    dead = []
    for key, raw in modes.items():
        rid = key[len("exit:"):-len(suffix)]
        if not rid.endswith(CSP_ROLL_GENE_RULE_ID):
            raise ValueError(f"{key}: a roll_mode gene on a rule that is not a CSP roll "
                             f"(gene_rule_id must end in {CSP_ROLL_GENE_RULE_ID!r})")
        prefix = rid[:-len(CSP_ROLL_GENE_RULE_ID)]
        kinds = _CSP_ROLL_MODE_KINDS[csp_roll_mode_token(raw, rid)]
        groups = ["out", "up", "any"] if not kinds else [k for k in ("out", "up") if k not in kinds]
        if not kinds:
            dead.append(f"exit:{rid}:a")
        dead += [f"cond:{prefix}{leaf}:" for g in groups for leaf in CSP_ROLL_LEAF_IDS[g]]
    if not dead:
        return flat_params
    out = {k: v for k, v in flat_params.items() if not k.startswith(tuple(dead))}
    return flat_params if len(out) == len(flat_params) else out


# Actions that must NEVER be dropped by a per-action toggle: removing the open action would
# turn an entry rule into a no-op bracket; guards must stay. (Rule-level toggles can still
# drop the whole rule.)
_UNDROPPABLE_ACTIONS = {"buy", "sell"}


def _range_entry(min_v, max_v, step_v, is_int: bool) -> Dict[str, Any]:
    """Build one GeneticOptimizer range entry; fail-early on missing bounds."""
    if min_v is None or max_v is None or step_v is None:
        raise ValueError(f"range requires min/max/step, got {min_v}/{max_v}/{step_v}")
    return {
        "type": "int" if is_int else "float",
        "min": int(min_v) if is_int else float(min_v),
        "max": int(max_v) if is_int else float(max_v),
        "step": int(step_v) if is_int else float(step_v),
    }


def _collect_expert(expert_cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """model:<p> ranges from per-expert numeric settings marked optimize=True.

    expert_cfg shape: {param_name: {'optimize': bool,'min','max','step','type'}}.
    """
    out: Dict[str, Any] = {}
    if not expert_cfg:
        return out
    for name, spec in expert_cfg.items():
        if spec and spec.get("optimize"):
            if spec.get("type") == "choice":
                # Categorical expert setting (e.g. FMPRating target_price_type). Encoded as an
                # int index into 'choices'; the GA evolves the index and decode_individual maps
                # it back to the choice VALUE, which flows through model:<name> -> expert_overrides.
                choices = list(spec["choices"])
                out[f"model:{name}"] = {
                    "type": "choice", "choices": choices,
                    "min": 0, "max": len(choices) - 1, "step": 1,
                }
                continue
            is_int = spec.get("type") == "int"
            out[f"model:{name}"] = _range_entry(spec.get("min"), spec.get("max"),
                                                spec.get("step"), is_int=is_int)
    return out


def _collect_screener(screener_cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """screener:<setting> ranges from a screener_cfg ({setting: {min,max,step,type,optimize}})."""
    out: Dict[str, Any] = {}
    for name, spec in (screener_cfg or {}).items():
        if not spec or not spec.get("optimize"):
            continue
        if spec.get("type") == "choice":
            # Categorical screener gene (screener_sort_metric): an int INDEX into 'choices', decoded to the VALUE.
            choices = list(spec["choices"])
            out[f"screener:{name}"] = {"type": "choice", "choices": choices, "min": 0, "max": len(choices) - 1, "step": 1}
            continue
        is_int = spec.get("type") == "int"
        out[f"screener:{name}"] = _range_entry(spec.get("min"), spec.get("max"),
                                               spec.get("step"), is_int=is_int)
    return out


def _collect_schedule_days(schedule_cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """schedule:<day> ON/OFF toggle genes from a schedule_cfg ({day: {optimize: bool}}).

    One boolean gene per weekday the GA can independently flip. ``decode_params`` enforces at
    least one day stays ON (an all-OFF individual would never scan for entries at all — a dead
    config, not a legitimately weak one)."""
    out: Dict[str, Any] = {}
    for day, spec in (schedule_cfg or {}).items():
        if day in SCHEDULE_DAYS and spec and spec.get("optimize"):
            out[f"schedule:{day}"] = _range_entry(0, 1, 1, is_int=True)
    # THE DECISION-TIME GENE, after the day genes (so adding it never shifts a day gene's index):
    # a categorical ``choice`` over the job's explicit list, encoded as an int index like every
    # other choice gene (genetic.py ``_create_individual`` / ``decode_individual``).
    # goal2027 2.4: the SPLIT pair (entry_time, manage_time) replaces the single gene; the two modes are
    # mutually exclusive and the pair is all-or-nothing.
    declared = [g for g in (SCHEDULE_TIME_GENE, SCHEDULE_ENTRY_TIME_GENE, SCHEDULE_MANAGE_TIME_GENE)
                if ((schedule_cfg or {}).get(g[len("schedule:"):]) or {}).get("optimize")]
    if SCHEDULE_TIME_GENE in declared and len(declared) > 1:
        raise ValueError(f"{SCHEDULE_TIME_GENE} and {SCHEDULE_ENTRY_TIME_GENE} / "
                         f"{SCHEDULE_MANAGE_TIME_GENE} are mutually exclusive")
    if SCHEDULE_TIME_GENE not in declared and 0 < len(declared) < 2:
        raise ValueError(f"the split decision-time genes need both {SCHEDULE_ENTRY_TIME_GENE} and "
                         f"{SCHEDULE_MANAGE_TIME_GENE}, got only {declared}")
    for gene in declared:
        choices = list(schedule_cfg[gene[len("schedule:"):]]["choices"])
        for c in choices:
            _hhmm_to_minutes(c)
        if len(set(choices)) != len(choices) or len(choices) < 2 or choices != sorted(choices):
            raise ValueError(
                f"{gene}: choices must be >= 2 distinct HH:MM values in ascending "
                f"order, got {choices!r}")
        out[gene] = {
            "type": "choice", "choices": choices, "min": 0, "max": len(choices) - 1, "step": 1,
            # Generation 0 is balanced over the values (genetic.py ``_initial_population``).
            "stratify": True,
        }
    return out


def _walk_condition_nodes(cond: Optional[Dict[str, Any]], out: Dict[str, Any]) -> None:
    """Emit cond:<id>:value / :confirmation_bars / :enabled for optimizable nodes.

    AND/OR nodes recurse via 'conditions'; leaf nodes carry id + value + optimize flags.
    """
    if not isinstance(cond, dict):
        return
    for child in (cond.get("conditions") or []):
        _walk_condition_nodes(child, out)
    cid = cond.get("id")
    if not cid:
        return
    if cond.get("optimize") or cond.get("optimize_enabled"):
        if cond.get("mode_optimize") and all(
                cond.get(k) is None for k in ("value_min", "value_max", "value_step")):
            raise ValueError(
                f"condition {cid!r}: optimize is set on a mode leaf with no value_min/value_max/"
                f"value_step -- a categorical leaf has no threshold gene")
        out[f"cond:{cid}:value"] = _range_entry(
            cond.get("value_min"), cond.get("value_max"), cond.get("value_step"),
            is_int=False,
        )
    if cond.get("confirmation_bars_min") is not None:
        out[f"cond:{cid}:confirmation_bars"] = _range_entry(
            cond.get("confirmation_bars_min"), cond.get("confirmation_bars_max"),
            cond.get("confirmation_bars_step"), is_int=True,
        )
    if cond.get("toggle_optimize"):
        out[f"cond:{cid}:enabled"] = _range_entry(0, 1, 1, is_int=True)
    if cond.get("mode_optimize"):
        _collect_mode_gene(cond, cid, out)
    if cond.get("field_optimize") or cond.get("fieldOptimize"):
        _collect_field_gene(cond, cid, out)


def _expected_mode_choices(leaf: Dict[str, Any], cid: str, kind: Optional[str]) -> list:
    """The ONLY mode choice list a leaf of this kind may declare: numeric -> off/below/above;
    categorical -> off + the field's registry values in ascending CODE order (a persisted
    contract: the choice gene's index follows it). An unknown categorical field propagates the
    registry's KeyError, re-raised naming the leaf."""
    if kind == "numeric":
        return list(NUMERIC_MODE_CHOICES)
    try:
        spec = field_spec(leaf["field"])
    except KeyError as e:
        raise KeyError(f"condition {cid!r}: {e.args[0] if e.args else e}") from e
    return [MODE_OFF, *spec.codes]


def _collect_mode_gene(cond: Dict[str, Any], cid: str, out: Dict[str, Any]) -> None:
    """``cond:<id>:mode`` choice gene for a ``mode_optimize`` leaf (design 2026-09-15 §5).

    The toggle check comes first so the message names the id even though the model rejects
    the combination too: ``off`` already removes the leaf, a second removal gene is redundant.
    ``leaf_mode_kind`` validates the leaf through ConditionLeaf and raises on a group, hence
    the explicit group check before it.
    """
    if cond.get("toggle_optimize"):
        raise ValueError(
            f"condition {cid!r}: mode_optimize and toggle_optimize cannot both be set (the mode "
            f"gene's 'off' choice already removes the leaf)")
    if "conditions" in cond:
        raise ValueError(f"condition {cid!r}: mode_optimize is only valid on a leaf, not a group")
    kind = leaf_mode_kind(cond)
    expected = _expected_mode_choices(cond, cid, kind)
    declared = list(cond.get("mode_choices") or [])
    if declared != expected:
        raise ValueError(
            f"condition {cid!r}: a {kind} leaf's mode_choices must be exactly {expected!r}, "
            f"got {declared!r}")
    out[f"cond:{cid}:mode"] = {
        "type": "choice", "choices": expected, "min": 0, "max": len(expected) - 1, "step": 1,
    }


def _collect_field_gene(cond: Dict[str, Any], cid: str, out: Dict[str, Any]) -> None:
    """``cond:<id>:field`` choice gene for a ``field_optimize`` leaf (the pullback RSI period).

    The choices are the leaf's own ``field_choices`` (condition field names); the authored ``field``
    must be one of them and each must be a registered condition field, so a typo fails at collection,
    once per job, not as a per-trial crash. Needs ``mode_optimize``: ``off`` removes the leaf, which is
    what makes the field gene inert (and lets the memo key drop it)."""
    if "conditions" in cond:
        raise ValueError(f"condition {cid!r}: field_optimize is only valid on a leaf, not a group")
    if not cond.get("mode_optimize") and cond.get("mode") in (None, MODE_OFF):
        raise ValueError(f"condition {cid!r}: field_optimize is only supported beside mode_optimize "
                         f"(or on a fixed leaf with a resolved non-off mode)")
    choices = list(cond.get("field_choices") or cond.get("fieldChoices") or [])
    if not choices:
        raise ValueError(f"condition {cid!r}: field_optimize requires field_choices")
    if len(set(choices)) != len(choices):
        raise ValueError(f"condition {cid!r}: field_choices has duplicates: {choices!r}")
    if cond.get("field") not in choices:
        raise ValueError(f"condition {cid!r}: field {cond.get('field')!r} is not one of field_choices {choices!r}")
    from ba2_common.core.rule_builders import FIELD_EVENT

    unknown = [c for c in choices if c not in FIELD_EVENT]
    if unknown:
        raise ValueError(f"condition {cid!r}: field_choices {unknown!r} are not registered condition fields")
    out[f"cond:{cid}:field"] = {
        "type": "choice", "choices": choices, "min": 0, "max": len(choices) - 1, "step": 1,
    }


def _validate_value_offsets(tree: Optional[Dict[str, Any]], where: str) -> None:
    """Fail EARLY (once per job, at gene collection) on a dangling ``value_offset_from``.

    Without this the dangling reference only surfaces per-trial inside ``_apply_to_tree``,
    i.e. as N identical crashed trials rather than one actionable message.
    """
    known: Dict[str, Any] = {}
    _collect_authored_values(tree, known)
    refs: Dict[str, str] = {}

    def _walk(node):
        if not isinstance(node, dict):
            return
        for child in (node.get("conditions") or []):
            _walk(child)
        base = node.get("value_offset_from")
        if base is not None:
            refs[str(node.get("id"))] = str(base)

    _walk(tree)
    bad = {cid: base for cid, base in refs.items() if base not in known}
    if bad:
        raise ValueError(
            f"{where}: value_offset_from references no threshold-carrying leaf in the same "
            f"condition tree: {bad}. A relative threshold with an unresolvable base is "
            f"unmeasurable, not zero."
        )


def _collect_action_genes(ns: str, rid: str, idx: int, action: Dict[str, Any],
                          out: Dict[str, Any]) -> None:
    """Genes for ONE action of a rule: value, per-action toggle, and option selection params."""
    prefix = f"{ns}:{rid}:a{idx}"
    if action.get("action_value_optimize"):
        out[f"{prefix}:action_value"] = _range_entry(
            action.get("action_value_min"), action.get("action_value_max"),
            action.get("action_value_step"), is_int=False,
        )
    at = str(action.get("action_type") or action.get("action") or "")
    if action.get("toggle_optimize") and at not in _UNDROPPABLE_ACTIONS:
        out[f"{prefix}:enabled"] = _range_entry(0, 1, 1, is_int=True)
    # OPTION action selection params: strike param / strike method / delta / DTE / wing width.
    #
    # NAMING (OPT-C3). This gene used to be emitted as ``option_delta`` while carrying
    # PERCENT-OTM values in every range the grid declared -- two quantities, one name. It is
    # now ``option_strike_param``, which is the field it actually writes; the real delta is
    # ``option_strike_delta``. ``option_delta`` is still ACCEPTED on decode (see
    # _decode_rule_list) as the legacy spelling of the percent param, so a persisted
    # best-params blob or a warm start from an older optimization still applies -- silently
    # re-reading it as a delta would turn a "6" into a 6-delta lookup, i.e. deep ITM.
    if action.get("option_strike_param_optimize"):
        out[f"{prefix}:option_strike_param"] = _range_entry(
            action.get("option_strike_param_min"),
            action.get("option_strike_param_max"),
            action.get("option_strike_param_step"), is_int=False,
        )
    # STRIKE METHOD as a categorical gene (percent_otm | delta | ...). percent_otm is
    # volatility-BLIND -- 5 % OTM on a 15-vol utility and on a 90-vol biotech are not the same
    # proposition -- while delta is normalised across symbols and is the live default. Emitted
    # only where the producer asked for it; the producer is responsible for asking only on
    # actions whose builder actually reads strike_method (types.honours_strike_method), since
    # eight of the nineteen builders hard-code percent_otm and would make this gene inert.
    if action.get("option_strike_method_optimize"):
        choices = list(action["option_strike_method_choices"])
        if len(choices) < 2:
            raise ValueError(
                f"{prefix}: option_strike_method_optimize needs >= 2 choices, got {choices}")
        # A delta choice is meaningless without a delta-scaled parameter to go with it: the
        # percent range (e.g. 0..8) read as a delta target picks the deepest-ITM contract on
        # the chain. Fail here rather than silently mis-select for a whole campaign.
        if "delta" in choices and action.get("option_strike_delta_min") is None:
            raise ValueError(
                f"{prefix}: option_strike_method_choices offers 'delta' but the action "
                f"declares no option_strike_delta_min/_max/_step, so the percent-OTM range "
                f"would be used as a delta target")
        out[f"{prefix}:option_strike_method"] = {
            "type": "choice", "choices": choices,
            "min": 0, "max": len(choices) - 1, "step": 1,
        }
    if action.get("option_strike_delta_optimize"):
        out[f"{prefix}:option_strike_delta"] = _range_entry(
            action.get("option_strike_delta_min"),
            action.get("option_strike_delta_max"),
            action.get("option_strike_delta_step"), is_int=False,
        )
    # THE SECOND LEG's delta, for the two-leg builders that target the legs INDEPENDENTLY.
    #
    # ``option_strike_delta`` alone cannot express a backspread (grid-2 O_CBS/O_PBS, design
    # 2026-08-31 §2: short leg 0.35-0.50, long leg 0.15-0.30). ``_spread_params`` on the
    # builder side already accepts a per-leg pair -- ``[long, short]`` or
    # ``{"long":..,"short":..}`` -- and every vertical/backspread builder reads it; what was
    # missing was a GENE for the second target, so a single value had to serve both legs and
    # the selector merely picked the two nearest strikes to ONE delta. That is not the
    # structure the design searches.
    #
    # ``option_strike_delta`` is the SHORT leg and this is the LONG leg whenever both are
    # declared (see ``_apply_option_strike``); a builder declaring only the first is
    # unchanged, so no existing action's genome moves.
    if action.get("option_strike_delta_long_optimize"):
        out[f"{prefix}:option_strike_delta_long"] = _range_entry(
            action.get("option_strike_delta_long_min"),
            action.get("option_strike_delta_long_max"),
            action.get("option_strike_delta_long_step"), is_int=False,
        )
    # STRUCTURE as a categorical gene: which option ACTION TYPE the entry submits.
    #
    # Grid-2's ``O_ERN`` searches "straddle or strangle" (design §2), which is a choice
    # between two BUILDERS rather than between two parameter values. Expressed as one choice
    # gene on the action rather than as two toggleable entry rules because the alternative
    # duplicates the entry rule's whole gate set (signal/iv_rank/iv_rv/expected_profit) for a
    # single either/or, and both rules' ``has_no_position`` guard means only one could ever
    # fire anyway -- so the second copy would be pure gene budget at a population of 40.
    #
    # The producer is responsible for offering only OPTION action types (the decode below
    # writes ``action_type`` verbatim); ``_UNDROPPABLE_ACTIONS`` and the rest of the action
    # machinery are keyed off that field, so an equity value here would be a category error.
    if action.get("option_structure_optimize"):
        choices = list(action["option_structure_choices"])
        if len(choices) < 2:
            raise ValueError(
                f"{prefix}: option_structure_optimize needs >= 2 choices, got {choices}")
        from ba2_common.core.types import is_option_action
        non_option = [c for c in choices if not is_option_action(str(c))]
        if non_option:
            raise ValueError(
                f"{prefix}: option_structure_choices must all be OPTION action types; "
                f"{non_option} are not")
        out[f"{prefix}:option_structure"] = {
            "type": "choice", "choices": choices,
            "min": 0, "max": len(choices) - 1, "step": 1,
        }
    if action.get("option_dte_optimize"):
        out[f"{prefix}:option_dte"] = _range_entry(
            action.get("option_dte_min_range"),
            action.get("option_dte_max_range"),
            action.get("option_dte_step"), is_int=True,
        )
    if action.get("option_wing_width_optimize"):
        out[f"{prefix}:option_wing_width"] = _range_entry(
            action.get("option_wing_width_min"),
            action.get("option_wing_width_max"),
            action.get("option_wing_width_step"), is_int=False,
        )
    # POSITION SIZE (% of equity per structure). Bounded and symbol-comparable -- the same
    # category as the other option genes -- but it was a per-structure CONSTANT the GA could
    # not touch. It also gates any return-on-collateral fitness: contracts x max_loss IS
    # option_sizing % of equity by construction, so with sizing frozen that ratio divides by a
    # constant and degenerates back into plain return.
    if action.get("option_sizing_optimize"):
        out[f"{prefix}:option_sizing"] = _range_entry(
            action.get("option_sizing_min"),
            action.get("option_sizing_max"),
            action.get("option_sizing_step"), is_int=False,
        )
    # PREMIUM RICHNESS (OPT-C1): the minimum per-contract annualised return on collateral a
    # CREDIT structure must offer, as a FRACTION (0.15 == 15 %/yr). The producer emits this
    # ONLY for structures that post collateral -- a debit structure has no denominator, so a
    # configured floor would turn its unmeasurable ARC into a blanket refusal.
    if action.get("option_min_arc_optimize"):
        out[f"{prefix}:option_min_arc"] = _range_entry(
            action.get("option_min_arc_min"),
            action.get("option_min_arc_max"),
            action.get("option_min_arc_step"), is_int=False,
        )
    # ENTRY-QUOTE CONCESSION (F3): what fraction of the contract's own MODELLED spread the
    # entry gives up when it quotes. The default fill model (next_bar_open) makes the NEXT
    # bar cross a quote struck at the ANALYSIS bar, and the historical store's bid==ask puts
    # that quote at the MID -- so an entry has to earn the whole modelled spread back
    # overnight before anything fills, and premium sellers structurally almost never do.
    # 0.0 is the pre-F3 quote exactly; 1.0 is the touch the fill engine already models.
    # CSP ROLL CREDIT FLOOR (design 2026-12-15 csp-roll §2): % of the put's original credit the roll's
    # net credit must reach. The band must lie above 0 -- a roll is a strict credit in the action itself,
    # and a floor of 0 or below would read as "any credit" in the gene and be refused in the action.
    if action.get("option_roll_min_credit_pct_optimize"):
        lo = action.get("option_roll_min_credit_pct_min")
        if lo is None or float(lo) <= 0:
            raise ValueError(f"{prefix}: option_roll_min_credit_pct_min must be > 0 (got {lo!r}); a CSP "
                             f"roll is never for a debit or even money")
        out[f"{prefix}:option_roll_min_credit_pct"] = _range_entry(
            lo, action.get("option_roll_min_credit_pct_max"),
            action.get("option_roll_min_credit_pct_step"), is_int=False,
        )
    if action.get("option_entry_cross_optimize"):
        out[f"{prefix}:option_entry_cross"] = _range_entry(
            action.get("option_entry_cross_min"),
            action.get("option_entry_cross_max"),
            action.get("option_entry_cross_step"), is_int=False,
        )
    # SELECTION-POLICY WEIGHTS, SHARED PER HALF. The key is ``optsel:<half>:<w>`` -- built
    # from the action's stamped ``option_selection_half``, NOT from ``prefix`` -- so every
    # member action of one half collapses onto ONE gene per weight (dict identity), and a
    # single-member job emits exactly the keys the group job searches (the seeding
    # requirement; encode_params silently drops keys the target space lacks). Two guards:
    # a flag with no half has nothing to share on and must not silently fall back to a
    # per-rule key shape, and two members declaring different domains for one shared key
    # would otherwise resolve by dict-overwrite, last member silently winning.
    for w in OPTION_SELECTION_WEIGHTS:
        if not action.get(f"option_{w}_optimize"):
            continue
        half = action.get("option_selection_half")
        if half not in ("debit", "credit"):
            raise ValueError(
                f"{prefix}: option_{w}_optimize is set but option_selection_half is "
                f"{half!r}; a selection-weight gene is shared per debit/credit half and "
                f"cannot be emitted without one")
        key = f"optsel:{half}:{w}"
        spec = _range_entry(action.get(f"option_{w}_min"), action.get(f"option_{w}_max"),
                            action.get(f"option_{w}_step"), is_int=False)
        if key in out and out[key] != spec:
            raise ValueError(
                f"{prefix}: conflicting domains for shared gene {key}: {out[key]} vs "
                f"{spec}; members of one half must declare identical bands")
        out[key] = spec


#: Rule-level marker (``--regime-split-entry``): the rule's rule/action genes are keyed by THIS id instead of
#: its own ``id``, so two rules (the SPY-up and SPY-down copies of one entry rule) can share one gene set.
#: Rule-level on purpose: ``normalize_trade_rules`` keeps unknown RULE keys (not leaf keys); stripped on decode.
GENE_RULE_ID_MARKER = "gene_rule_id"


def _gene_rule_id(rule: Dict[str, Any]):
    """The id a rule's own ``entry:``/``exit:`` genes are keyed by: its ``gene_rule_id`` marker, else its ``id``."""
    return rule.get(GENE_RULE_ID_MARKER) or rule.get("geneRuleId") or rule.get("id")


def _collect_rule_list(rules, ns: str, out: Dict[str, Any]) -> None:
    """cond:* + rule/action genes across ONE TradeRule list (ns = 'entry' or 'exit')."""
    for rule in (rules or []):
        if not isinstance(rule, dict):
            continue
        rid = _gene_rule_id(rule)
        if rid and rule.get("toggle_optimize"):
            out[f"{ns}:{rid}:enabled"] = _range_entry(0, 1, 1, is_int=True)
        if rid and rule.get(CSP_ROLL_KIND_MARKER):
            if rule.get("toggle_optimize"):
                raise ValueError(f"{ns} rule {rule.get('id')!r}: a CSP roll rule is switched by its "
                                 f"roll_mode gene; a toggle gene as well would be two switches")
            out[f"{ns}:{rid}:{CSP_ROLL_MODE_FIELD}"] = {
                "type": "choice", "choices": list(CSP_ROLL_MODES),
                "min": 0, "max": len(CSP_ROLL_MODES) - 1, "step": 1,
            }
        if rid:
            for idx, action in enumerate(a for a in (rule.get("actions") or [])
                                         if isinstance(a, dict)):
                _collect_action_genes(ns, rid, idx, action, out)
        _validate_value_offsets(rule.get("conditions"), f"{ns} rule {rid!r}")
        _walk_condition_nodes(rule.get("conditions"), out)


def _collect_conditions(strategy) -> Dict[str, Any]:
    """All cond:*/entry:*/exit:* genes across the strategy's two rule lists."""
    out: Dict[str, Any] = {}
    _collect_rule_list(getattr(strategy, "entry_rules", None), "entry", out)
    _collect_rule_list(getattr(strategy, "exit_rules", None), "exit", out)
    return out


def _market_condition_field_names() -> set:
    """Every registered market-condition FIELD name, across every profile.

    Lazy import: a decode/collect call that touches no market-condition leaf at all (the
    overwhelming majority — any run without ``--market-condition-profile``) never imports the
    market-conditions registry.
    """
    from ba2_common.core.market_conditions import PROFILES

    return {f.name for prof in PROFILES.values() for f in prof.fields}


#: OPT-IN MARKER (atr_grid_2027 market master-gene addendum, review fix): whether a strategy
#: TEMPLATE collects the ``market:enabled`` master gene at all. Stamped RULE-LEVEL by exactly
#: two launcher functions -- ``_append_equity_market_condition_gates`` and
#: ``_append_equity_market_exit_rules`` -- i.e. ONLY on the goal2027atr equity S1-S7 jobs, and
#: only under ``--market-condition-mode searched``. Every other market-condition consumer
#: (O_LC/O_CC/O_PP/... option strategies, the ``tools/strategy_research/exploration`` driver)
#: builds its market leaves through OTHER functions (``_append_market_condition_gates``,
#: ``_option_entry_rule``, ``market_conditions.py``'s own attach_exits) that never stamp it, so
#: their gene space and checkpoint fingerprint are byte-identical to before this feature existed
#: -- deliberately: those jobs pause/resume by gene-space identity, and silently adding a gene
#: to an in-flight option/exploration job would restart it at generation 0.
#:
#: RULE-level, not leaf-level, on purpose: ``ConditionLeaf.to_canonical_dict``
#: (``ba2_common.core.rule_models``) is a fixed whitelist that does not re-emit an unrecognised
#: extra key, so a marker stamped on a LEAF is silently dropped by the very
#: ``normalize_trade_rules`` call the launcher makes right after appending it.
#: ``TradeRule.to_canonical_dict`` DOES preserve extras (``extra='allow'`` merges
#: ``__pydantic_extra__`` back into the canonical dict), so the RULE is the only place this
#: marker survives a normalize pass -- and, by the same JSON-round-trip mechanism, the Strategy
#: row, a re-run, and an export (stripped from the DECODED artifact by ``_decode_rule_list``,
#: since a decoded rule is a rule, not a template -- see its docstring).
_MARKET_MASTER_GENE_MARKER = "market_master_gene"


#: goal2027 2.2 marker, stamped (next to ``market_master_gene``) by the launcher under ``--search-market-profile``:
#: the strategy collects ``market:profile`` INSTEAD OF ``market:enabled``. Same rule-level survival as above.
_MARKET_PROFILE_GENE_MARKER = "market_profile_gene"


def _strategy_opts_into_market_profile_gene(strategy) -> bool:
    for attr in ("entry_rules", "exit_rules"):
        for rule in (getattr(strategy, attr, None) or []):
            if isinstance(rule, dict) and (rule.get(_MARKET_PROFILE_GENE_MARKER)
                                           or rule.get("marketProfileGene")):
                return True
    return False


def _strategy_opts_into_market_master_gene(strategy) -> bool:
    """Whether ANY rule of this strategy TEMPLATE carries :data:`_MARKET_MASTER_GENE_MARKER`.

    This -- not ``_market_condition_members`` -- is what ``collect_param_space`` gates the
    master gene on: field-membership alone (what ``_market_condition_members`` checks) is
    family-agnostic and would also match option strategies and exploration jobs, which carry
    real market-condition leaves of their own but must NOT collect this gene (see the marker's
    own docstring)."""
    for attr in ("entry_rules", "exit_rules"):
        for rule in (getattr(strategy, attr, None) or []):
            if isinstance(rule, dict) and (rule.get(_MARKET_MASTER_GENE_MARKER)
                                           or rule.get("marketMasterGene")):
                return True
    return False


def _market_condition_members(strategy) -> "tuple[set, set]":
    """``(leaf_ids, rule_ids)`` of every market-condition gate on this Strategy TEMPLATE.

    Used ONLY to RESOLVE ``market:enabled`` at decode time (which leaves/rules to force off) --
    NOT to decide whether the gene is collected at all; that gating is
    ``_strategy_opts_into_market_master_gene``, the opt-in marker check. Decode only ever
    reaches this when ``market:enabled`` is actually present in the genome, which (for a genome
    a real run produced) only happens for a strategy ``collect_param_space`` added the gene to
    in the first place -- an equity S1-S7 template, whose market leaves/rules ALL come from the
    marker-stamping functions. Broad field-based matching is therefore complete for that case
    without itself needing the marker.

    The FIELD decides membership, not the id spelling — mirrors the launcher's
    ``_rename_market_condition_gates`` ("The FIELD decides, not the id spelling"). This is what
    makes the master gene (``market:enabled``) a decode-time concept with no dependency on the
    launcher's id conventions (``<prefix>-market-<short>``, ``<prefix>-mkt-exit-*`` etc.):

    * a LEAF is a market-condition leaf when its own ``field`` is one of the registered
      market-condition fields (``ba2_common.core.market_conditions.PROFILES``), however deep it
      sits inside a mixed AND tree (the entry gates are appended into the SAME tree as the
      strategy's ordinary confidence/price gates — design section 5.1);
    * a RULE is a market-condition rule only when it is an EXIT rule that DECLARES ITS OWN rule-level
      ``toggle_optimize`` (the ``exit:<rid>:enabled`` gene) AND at least one of its own condition leaves is a
      market-condition leaf. Entry rules are NEVER market rules, even though S1's three conviction-tier entry
      rules DO carry ``toggle_optimize`` (the market leaves sit among their ordinary gates, so dropping the rule
      would drop the strategy's entry; only the individual market leaf is switched off). The older text below
      claimed the equity entry rule has NO rule-level toggle of its own; that is false for S1 — the market leaves are appended INTO its ordinary, always-present tree alongside
      the strategy's own confidence/price gates — so treating "contains a market leaf" alone as
      rule membership would make the master gene drop that WHOLE entry rule (every ordinary gate
      with it) via a rule-level ``enabled`` gene the template never declared, instead of leaving
      only the individual market leaf off. Every leaf the launcher's ``market_exit_rules``
      builds IS a market field (``market_condition_templates.py``: structure_state /
      trend_slope / adx) and every one of those rules DOES declare ``toggle_optimize`` — so this
      still captures exactly the market-exit rules for every rule the launcher builds.

    Returns ``(set(), set())`` for a strategy with no market-condition profile applied (the
    ``none``/absent-profile case) and for an ``all-off`` control run (the launcher never
    appends the leaves/rules there), which is exactly why the master gene is absent in both —
    see ``collect_param_space``.
    """
    fields = _market_condition_field_names()
    leaf_ids: set = set()
    rule_ids: set = set()

    def _walk_tree(node) -> bool:
        """Recurse one condition (sub)tree; True if it or any descendant is a market leaf."""
        if not isinstance(node, dict):
            return False
        found = False
        for child in (node.get("conditions") or []):
            if _walk_tree(child):
                found = True
        cid = node.get("id")
        if cid and node.get("field") in fields:
            leaf_ids.add(cid)
            found = True
        return found

    for attr in ("entry_rules", "exit_rules"):
        for rule in (getattr(strategy, attr, None) or []):
            if not isinstance(rule, dict):
                continue
            has_market_leaf = _walk_tree(rule.get("conditions"))
            rule_toggleable = bool(rule.get("toggle_optimize") or rule.get("toggleOptimize"))
            # EXIT rules only (fixed 2026-10-25). An equity ENTRY rule can carry a rule-level toggle too (S1's three
            # conviction-tier rules do, ``entry:buy-N:enabled``) while holding the market leaves among its ordinary
            # gates; counting it as a market RULE made market:enabled == 0 drop the whole entry (0 S1 entries).
            if attr == "exit_rules" and has_market_leaf and rule_toggleable and rule.get("id"):
                rule_ids.add(rule["id"])
    return leaf_ids, rule_ids


def collect_param_space(
    strategy,
    expert_cfg: Optional[Dict[str, Any]] = None,
    bypass: bool = False,
    screener_cfg: Optional[Dict[str, Any]] = None,
    schedule_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return the flat joint param_ranges dict for GeneticOptimizer.

    Merges expert (model:*, including RM sizing settings) + rule/action/condition
    (cond:*/entry:*/exit:*) ranges. Key order is deterministic (model, rules) so the gene
    list is stable across runs — required for reproducibility.

    BYPASS experts: when ``bypass`` is True the strategy/expert does NOT use the classic RM
    or the enter/exit ruleset (e.g. FactorRanker rebalances to target weights via its own
    portfolio manager). The search space is restricted to the expert's OWN params (model:*)
    ONLY — cond:*/entry:*/exit:* and schedule:* are EXCLUDED (no effect on the rebalance
    path). ``screener:*`` genes apply on BOTH paths.
    """
    space: Dict[str, Any] = {}
    space.update(_collect_expert(expert_cfg))
    if bypass and any(((schedule_cfg or {}).get(k) or {}).get("optimize")
                      for k in ("time", "entry_time", "manage_time")):
        # A bypass expert's schedule genes are excluded wholesale (see the docstring); a time gene
        # declared for one would be silently dead, so refuse it instead.
        raise ValueError(f"{SCHEDULE_TIME_GENE} (or the split entry/manage time genes) is declared for "
                         f"a bypass expert, whose schedule genes are not searched: refusing a dead gene")
    if not bypass:
        space.update(_collect_conditions(strategy))
        space.update(_collect_schedule_days(schedule_cfg))
    space.update(_collect_screener(screener_cfg))
    # MASTER GENE (``market:enabled``), APPENDED LAST so every other gene's index is unchanged
    # (atr_grid_2027 design, market master-gene addendum). Added iff this strategy TEMPLATE
    # carries the OPT-IN MARKER (see ``_strategy_opts_into_market_master_gene`` /
    # ``_MARKET_MASTER_GENE_MARKER``) -- i.e. ONLY the goal2027atr equity S1-S7 jobs
    # (``ba2test_launcher._append_equity_market_condition_gates`` /
    # ``_append_equity_market_exit_rules``, only under --market-condition-mode searched).
    #
    # Deliberately NOT "does the strategy carry any market-condition gene" (field membership
    # alone, ``_market_condition_members``): option strategies (O_LC/O_CC/O_PP/...) and the
    # ``tools/strategy_research/exploration`` driver ALSO gate on real market-condition fields,
    # through OTHER launcher/driver code paths that never stamp the marker -- their gene space
    # and checkpoint fingerprint must stay byte-identical to before this feature existed, or a
    # paused/resumed option or exploration job would silently restart at generation 0 (review
    # finding, 2026-09-29). bypass experts never collect cond:*/entry:*/exit:* at all (see
    # above), so they get no master gene either -- there is nothing for it to control.
    if not bypass and _strategy_opts_into_market_master_gene(strategy):
        if _strategy_opts_into_market_profile_gene(strategy):
            # goal2027 2.2: the profile choice REPLACES the on/off master gene (never both).
            space[MARKET_PROFILE_GENE] = {"type": "choice", "choices": list(MARKET_PROFILE_CHOICES),
                                          "min": 0, "max": len(MARKET_PROFILE_CHOICES) - 1, "step": 1}
        else:
            space["market:enabled"] = _range_entry(0, 1, 1, is_int=True)
    if not space:
        raise ValueError(
            "No optimizable parameters found: "
            + (
                "a bypass expert searches only its own params — mark at least one expert "
                "param optimize=True."
                if bypass
                else "mark at least one of expert settings, entry/exit rule conditions "
                "or actions optimize=True."
            )
        )
    logger.info(
        f"Collected {'bypass ' if bypass else ''}joint param space: "
        f"{len(space)} params: {list(space.keys())}"
    )
    return space


def _collect_authored_values(tree: Optional[Dict[str, Any]], out: Dict[str, Any]) -> None:
    """Map node id -> its AUTHORED (template) ``value``, for ``value_offset_from`` resolution."""
    if not isinstance(tree, dict):
        return
    for child in (tree.get("conditions") or []):
        _collect_authored_values(child, out)
    cid = tree.get("id")
    if cid is not None and "value" in tree:
        out[cid] = tree["value"]


def _apply_to_tree(tree: Optional[Dict[str, Any]], by_id: Dict[str, Dict[str, Any]]
                   ) -> Optional[Dict[str, Any]]:
    """Deep-copy a condition tree, substituting value/confirmation_bars by node id and
    dropping toggle-disabled nodes. The input tree is never mutated.

    ``value_offset_from`` — RELATIVE thresholds (see OPT-C5)
    -------------------------------------------------------
    A leaf may declare ``"value_offset_from": "<other leaf id>"``, in which case its
    ``cond:<id>:value`` gene is a **width above that leaf's threshold**, not an absolute
    threshold: the decoded value is ``resolved(other) + gene``.

    This exists because two leaves testing the SAME field with opposing operators
    (``x > a`` AND ``x < b``) are an interval, and as two INDEPENDENT absolute genes roughly
    half their joint grid is ``b <= a`` — an empty conjunction that guarantees zero trades for
    every symbol on every bar, scoring the identical zero-trade sentinel. Measured on the
    built ``O_LC`` entry rule before this change: **25.8 % of the four price-vs-target gates'
    joint gene space was guaranteed-empty, including the authored all-zero default** that
    warm-start and every hand-seeded individual begins from. Re-parameterising the upper bound
    as (lower bound + width >= step) makes every point in the grid a live interval, with no
    loss of expressiveness — each bound still has its own independent ON/OFF gene, so
    lower-only, upper-only and band patterns all remain reachable.

    The AUTHORED ``value`` on an offset leaf stays ABSOLUTE (so an un-decoded template still
    seeds a correct ruleset); only ``value_min/max/step`` — which nothing but the gene
    collector reads — describe the width.

    A dangling reference RAISES rather than defaulting the base to 0: silently treating an
    unresolvable base as zero would turn a width gene back into an absolute threshold and
    quietly reintroduce exactly the empty conjunctions this mechanism removes.
    """
    if tree is None:
        return None
    new = copy.deepcopy(tree)
    authored: Dict[str, Any] = {}
    _collect_authored_values(new, authored)

    def _resolved(cid: str) -> Any:
        """The other leaf's EFFECTIVE threshold: its decoded gene when it has one, else its
        authored value. Read from the gene map (not from the tree) so resolution does not
        depend on recursion order, and so a base leaf dropped by its own ON/OFF gene still
        anchors the offset."""
        sub = by_id.get(cid)
        if sub is not None and "value" in sub:
            return sub["value"]
        return authored.get(cid)

    modes = _resolve_modes(new, by_id)
    if isinstance(new, dict) and modes.get(new.get("id")) == MODE_OFF:
        # Removing the ROOT would leave the rule with no conditions at all -- the opposite of
        # "this gate is off" for a rule with other gates; refuse loudly instead.
        raise ValueError(
            f"condition {new.get('id')!r}: mode 'off' on the ROOT of a condition tree cannot be "
            f"removed; a mode leaf must sit inside an AND/OR group")

    def _recurse(node):
        if not isinstance(node, dict):
            return
        kids = node.get("conditions")
        if kids:
            kept = []
            for child in kids:
                ccid = child.get("id") if isinstance(child, dict) else None
                # ON/OFF toggle: a child whose 'enabled' gene decoded to 0 is dropped -- but ONLY
                # a child that itself declares toggle_optimize. Genes are keyed by node id across
                # the whole strategy, so a toggle gene collected for SOME OTHER node with the same
                # id (an entry leaf colliding with an exit leaf) must not remove this one: removing
                # the only leaf of a close rule leaves an empty AND, which is always true. The
                # collector emits cond:<id>:enabled only for toggle_optimize nodes
                # (_walk_condition_nodes), so every genome it produced decodes identically.
                if (ccid and (child.get("toggle_optimize") or child.get("toggleOptimize"))
                        and by_id.get(ccid, {}).get("enabled") == 0):
                    continue
                # MODE off: removed exactly like a toggle-off -- never evaluated, even when
                # its data is missing.
                if ccid and modes.get(ccid) == MODE_OFF:
                    continue
                _recurse(child)
                kept.append(child)
            node["conditions"] = kept
        cid = node.get("id")
        if node.get("field_choices") or node.get("fieldChoices") or node.get("field_optimize"):
            _apply_field(node, cid, by_id.get(cid, {}))
        if cid and cid in by_id:
            sub = by_id[cid]
            if "value" in sub:
                base_id = node.get("value_offset_from")
                if base_id is None:
                    node["value"] = sub["value"]
                else:
                    base = _resolved(base_id)
                    if base is None:
                        raise ValueError(
                            f"condition {cid!r} declares value_offset_from="
                            f"{base_id!r}, which resolves to no value (no such leaf, or "
                            f"that leaf carries no threshold). A relative threshold with "
                            f"an unresolvable base is unmeasurable, not zero."
                        )
                    node["value"] = float(base) + float(sub["value"])
            if "confirmation_bars" in sub:
                node["confirmation_bars"] = sub["confirmation_bars"]
            if cid in modes:
                _apply_mode(node, cid, modes[cid])

    _recurse(new)
    return new


def mode_token(raw: Any, choices: Any, cid: str) -> str:
    """The mode TOKEN a decoded ``cond:<id>:mode`` gene means, for one leaf's ``mode_choices``.

    ``GeneticOptimizer.decode_individual`` already hands back the token (a choice gene is
    chromosome-encoded as an index and mapped back); a raw int index (a hand-built flat dict, a
    checkpoint, a persisted genome) is resolved through the choices. Anything else raises naming
    the leaf -- a mode gene nothing can interpret is a broken genome, not "leave it as authored".

    PUBLIC because the optimization handler resolves the same genes when it canonicalises an
    inactive threshold for deduplication: two readings of one gene are two behaviours waiting to
    diverge. This is resolution only -- no canonicalisation lives in this module (plan Task 3).
    """
    if not choices:
        raise ValueError(
            f"condition {cid!r}: a cond:{cid}:mode gene was decoded but the template leaf "
            f"declares no mode_choices")
    choices = list(choices)
    if isinstance(raw, str):
        token = raw
    elif (isinstance(raw, (int, float)) and not isinstance(raw, bool)
          and float(raw).is_integer() and 0 <= int(raw) < len(choices)):
        token = choices[int(raw)]
    else:
        raise ValueError(
            f"condition {cid!r}: mode gene {raw!r} is neither a choice token nor an index "
            f"into {choices!r}")
    if token not in choices:
        raise ValueError(f"condition {cid!r}: mode {token!r} is not one of {choices!r}")
    return token


def field_token(raw: Any, choices: Any, cid: str) -> str:
    """The field name a decoded ``cond:<id>:field`` gene means, for one leaf's ``field_choices``
    (the choice gene's token, or a raw index from a hand-built flat dict). Anything else raises
    naming the leaf: an unreadable field gene is a broken genome, never "keep the authored field"."""
    if not choices:
        raise ValueError(
            f"condition {cid!r}: a cond:{cid}:field gene was decoded but the template leaf "
            f"declares no field_choices")
    choices = list(choices)
    if isinstance(raw, str):
        token = raw
    elif (isinstance(raw, (int, float)) and not isinstance(raw, bool)
          and float(raw).is_integer() and 0 <= int(raw) < len(choices)):
        token = choices[int(raw)]
    else:
        raise ValueError(
            f"condition {cid!r}: field gene {raw!r} is neither a choice token nor an index into {choices!r}")
    if token not in choices:
        raise ValueError(f"condition {cid!r}: field {token!r} is not one of {choices!r}")
    return token


def _apply_field(node: Dict[str, Any], cid: str, sub: Dict[str, Any]) -> None:
    """Resolve a ``field_optimize`` leaf into an ordinary concrete leaf (deep-copied node).

    Writes the decoded field (or keeps the authored one when the genome carries no field gene, like a
    value gene that is absent) and removes ``field_optimize``/``field_choices``: a decoded leaf is a
    RULE, and a leaf still carrying them is refused downstream (``assert_market_conditions_resolved``)."""
    choices = node.get("field_choices") or node.get("fieldChoices")
    if "field" in sub:
        node["field"] = field_token(sub["field"], choices, cid)
    elif choices and node.get("field") not in choices:
        raise ValueError(f"condition {cid!r}: field {node.get('field')!r} is not one of {list(choices)!r}")
    for key in ("field_optimize", "fieldOptimize", "field_choices", "fieldChoices"):
        node.pop(key, None)


def _resolve_modes(tree: Any, by_id: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """Map leaf id -> decoded mode TOKEN for every node in ``tree`` with a ``mode`` gene.

    Normalised ONCE per tree, before any node is dropped or rewritten. GeneticOptimizer's
    ``decode_individual`` already hands back the token (a choice gene is chromosome-encoded as
    an index and mapped back); a raw int index (a hand-built flat dict) is resolved through
    the TEMPLATE leaf's own ``mode_choices``. Anything unresolvable raises naming the leaf --
    a mode gene the tree cannot interpret is a broken genome, not "leave it as authored"."""
    if not any("mode" in sub for sub in by_id.values()):
        return {}  # no mode genes at all: legacy trees pay nothing
    found: Dict[str, str] = {}

    def _walk(node):
        if not isinstance(node, dict):
            return
        for child in (node.get("conditions") or []):
            _walk(child)
        cid = node.get("id")
        if not cid or "mode" not in by_id.get(cid, {}):
            return
        found[cid] = mode_token(by_id[cid]["mode"], node.get("mode_choices"), cid)

    _walk(tree)
    return found


_THRESHOLD_OPS = {"below": "<", "above": ">"}


def _apply_mode(node: Dict[str, Any], cid: str, token: str) -> None:
    """Write a decoded non-off mode onto its (deep-copied) leaf.

    ``op`` AND ``comparison`` are both set: ConditionLeaf reads ``comparison`` first, but a
    stale ``op`` alias surviving export would otherwise restore the authored operator. A legacy
    ``operator`` spelling, when present on the leaf, is synchronised for the same reason."""
    if token == MODE_OFF:  # dropped by the parent's child loop; nothing to write
        return
    # PER-TRIAL path: the kind is derived structurally, never by model validation. below/above
    # <=> numeric (ConditionLeaf forbids those tokens on a categorical leaf, and collection
    # already validated the template); any other non-off token <=> categorical.
    if token in _THRESHOLD_OPS:
        op = _THRESHOLD_OPS[token]
    else:
        codes = field_codes(node["field"])  # memoised in the registry: one dict hit per trial
        # Kept at decode on purpose: catches a remote worker whose ba2_common registry dropped
        # a value the master's template still offers.
        if token not in codes:
            raise ValueError(
                f"condition {cid!r}: categorical mode {token!r} is not a registered value of "
                f"{node['field']!r} ({list(codes)!r})")
        op = "=="
        node["value"] = float(codes[token])
    node["op"] = node["comparison"] = op
    if "operator" in node:
        node["operator"] = op
    node["mode"] = token
    # A DECODED leaf is a RULE, not a template. ``mode_optimize``/``mode_choices`` describe the
    # SEARCH (which modes the optimizer may pick); once one is chosen they describe nothing, and
    # leaving them on is what made every real gated genome unexportable -- the deploy exporter
    # refuses an unresolved mode gene, and a resolved leaf still carrying ``mode_optimize`` looks
    # exactly like one. ``mode`` stays as provenance (which choice won), and ``optimize`` plus the
    # value range stay exactly as they are on any other optimized numeric leaf: they are the
    # THRESHOLD gene's metadata, unrelated to the mode gene, and every export path already
    # carries them.
    #
    # ``toggle_optimize`` survives a decode and this does not, deliberately: a decoded ruleset is
    # the RULE that was deployed, and the mode metadata is the only part of it that describes a
    # choice already made. Nothing reads it back off a decoded tree either -- re-runs,
    # warm-starts, robustness variants and the top-N persist all re-decode from the BASE strategy
    # plus the genes, never from a previous decode's output.
    for key in ("mode_optimize", "modeOptimize", "mode_choices", "modeChoices"):
        node.pop(key, None)


def _apply_option_dte(action: Dict[str, Any], center_val: Any) -> None:
    """option_dte gene tunes the DTE WINDOW CENTER; keep a half-width so the [min, max] span
    covers real (weekly) expiries instead of a single impossible day."""
    center = int(round(center_val))
    base_hw = 0
    try:
        bmin = action.get("option_dte_min")
        bmax = action.get("option_dte_max")
        if bmin is not None and bmax is not None and bmax > bmin:
            base_hw = int((bmax - bmin) // 2)
    except Exception:  # noqa: BLE001 - defensive: malformed base window -> default hw
        base_hw = 0
    hw = max(base_hw, 7)  # at least +/-7 days so a weekly expiry falls in-window
    action["option_dte_min"] = max(0, center - hw)
    action["option_dte_max"] = center + hw


def _apply_option_strike(action: Dict[str, Any], agenes: Dict[str, Any]) -> None:
    """Write the decoded strike METHOD and the matching strike PARAM onto an option action.

    ``option_strike_param`` (percent OTM) and ``option_strike_delta`` are two different
    quantities on two different scales, and the action carries exactly one
    ``option_strike_param`` field that the selector interprets ACCORDING TO the method. So the
    param that lands on the action must be the one belonging to the EFFECTIVE method -- the
    decoded ``option_strike_method`` gene when there is one, else the action's authored method.
    Writing the percent value under a ``delta`` method targets a 6-delta contract when 6 % OTM
    was meant (deep ITM); writing the delta under ``percent_otm`` targets 0.3 % OTM when a
    0.30 delta was meant (at the money). Both mis-selections are silent.

    ``option_delta`` is the LEGACY gene name for the percent param (it never carried a delta,
    despite the name -- OPT-C3). Accepted so persisted best-params blobs and warm starts from
    older optimizations still decode to what they meant.

    PER-LEG TARGETS. A two-leg builder that aims its legs INDEPENDENTLY (the grid-2
    backspreads: short 0.35-0.50, long 0.15-0.30) declares BOTH ``option_strike_delta`` (the
    SHORT leg) and ``option_strike_delta_long``; the decoded pair is written as the
    ``[long, short]`` sequence ``TradeActions._spread_params`` already destructures -- the
    ordering it has used since it was promoted to the base class, and the ordering
    ``test_backspread_builders``'s ``DELTAS = [0.20, 0.40]`` pins. A single value stays a
    single value, so no existing action's decode moves.
    """
    method = agenes.get("option_strike_method")
    if method is not None:
        action["option_strike_method"] = method
    effective = str(method if method is not None
                    else (action.get("option_strike_method") or "percent_otm"))
    if effective == "delta":
        long_delta = agenes.get("option_strike_delta_long",
                                action.get("option_strike_delta_long"))
        if long_delta is not None:
            short_delta = agenes.get("option_strike_delta",
                                     action.get("option_strike_delta"))
            if short_delta is None:
                raise ValueError(
                    f"option action {action.get('action_type')!r} declares a LONG-leg delta "
                    f"but no short-leg delta; a per-leg pair needs both targets")
            action["option_strike_param"] = [long_delta, short_delta]
            return
        if "option_strike_delta" in agenes:
            action["option_strike_param"] = agenes["option_strike_delta"]
        elif action.get("option_strike_delta") is not None:
            # The method gene chose delta but the delta itself is not searched: use the
            # action's authored delta rather than leaving the percent value in place.
            action["option_strike_param"] = action["option_strike_delta"]
        elif "option_strike_param" in agenes or "option_delta" in agenes:
            raise ValueError(
                f"option action {action.get('action_type')!r} decoded to strike_method="
                f"'delta' but carries no delta to select with; the percent-OTM gene would be "
                f"read as a delta target"
            )
        return
    if "option_strike_param" in agenes:
        action["option_strike_param"] = agenes["option_strike_param"]
    elif "option_delta" in agenes:  # legacy spelling of the percent param
        action["option_strike_param"] = agenes["option_delta"]


def _decode_rule_list(rules, ns: str,
                      rule_genes: Dict[str, Dict[str, Any]],
                      cond_by_id: Dict[str, Dict[str, Any]],
                      optsel_by_half: Optional[Dict[str, Dict[str, Any]]] = None):
    """Deep-copy ONE TradeRule list applying decoded genes: drop toggle-disabled rules,
    substitute per-action values / option params, drop toggle-disabled (non-open) actions,
    apply the shared per-half selection-weight genes, and substitute condition values.

    AUTHORED-OFF RULES (``rule["enabled"] is False`` -- the launcher's
    ``_OPTION_SL_ML_AUTHORED_OFF`` convention) get the OPPOSITE default from every other
    toggleable rule: normal rules are KEPT unless the GA's gene explicitly decodes to 0;
    an authored-off rule is DROPPED unless the gene explicitly decodes to 1. Reviewer finding
    (2026-09-02): the old code kept the AUTHORED ``enabled: False`` key verbatim on a rule the
    GA left untouched (no gene in the genome at all -- the default/unsearched-run case), and
    NOTHING downstream ever consulted that key for a backtest run, so "authored off" was
    genuinely inert for exactly the case it exists to cover. This is the emit-time half of the
    fix (removal, matching ``_option_entry_rule``'s own "REMOVED, not flagged enabled: False"
    idiom for --gates-off); ``rules_convert.live_actions_from_trade_rule`` is the shared
    fail-closed half that also covers a Strategy built WITHOUT ever calling ``decode_params``
    (an unsearched run seeded straight from ``_option_exit_rules()``)."""
    out = []
    for rule in copy.deepcopy(rules or []):
        if not isinstance(rule, dict):
            out.append(rule)
            continue
        rid = _gene_rule_id(rule)
        genes = rule_genes.get(rid or "", {})
        gene_enabled = genes.get("enabled")
        roll_kind = rule.pop(CSP_ROLL_KIND_MARKER, None)
        if roll_kind is not None:
            # A CSP roll rule: its roll_mode gene (absent = off) is its ONLY switch.
            if roll_kind not in ("out", "up"):
                raise ValueError(f"{ns} rule {rule.get('id')!r}: unknown {CSP_ROLL_KIND_MARKER} {roll_kind!r}")
            if roll_kind not in _CSP_ROLL_MODE_KINDS[csp_roll_mode_token(genes.get(CSP_ROLL_MODE_FIELD), rid)]:
                continue
            rule.pop("enabled", None)
        elif rule.get("enabled") is False:
            if gene_enabled != 1:
                continue  # authored OFF, and the GA did not explicitly turn it on
            del rule["enabled"]  # GA turned it ON -- emit it, with no stale enabled key
        elif gene_enabled == 0:
            continue  # whole rule dropped by the GA
        actions = []
        for idx, action in enumerate(a for a in (rule.get("actions") or [])
                                     if isinstance(a, dict)):
            agenes = genes.get(f"a{idx}", {})
            at = str(action.get("action_type") or action.get("action") or "")
            if agenes.get("enabled") == 0 and at not in _UNDROPPABLE_ACTIONS:
                continue  # this action dropped by the GA
            if "action_value" in agenes:
                action["action_value"] = agenes["action_value"]
                action["value"] = agenes["action_value"]
            # STRUCTURE first: the action TYPE decides which builder the rest of the
            # option params are read by, so it must be settled before they are written.
            if "option_structure" in agenes:
                action["action_type"] = agenes["option_structure"]
            _apply_option_strike(action, agenes)
            if "option_dte" in agenes:
                _apply_option_dte(action, agenes["option_dte"])
            if "option_wing_width" in agenes:
                action["option_wing_width_pct"] = agenes["option_wing_width"]
            if "option_sizing" in agenes:
                action["option_sizing"] = agenes["option_sizing"]
            if "option_min_arc" in agenes:
                action["option_min_arc"] = agenes["option_min_arc"]
            if "option_entry_cross" in agenes:
                action["option_entry_cross"] = agenes["option_entry_cross"]
            if "option_roll_min_credit_pct" in agenes:
                action["option_roll_min_credit_pct"] = agenes["option_roll_min_credit_pct"]
            # Shared per-half selection weights: applied to EVERY action stamped with the
            # matching half (that is what "shared" means mechanically); an action with no
            # stamp -- every equity action, and the O_CC/O_PP overlays -- is untouched.
            half = action.get("option_selection_half")
            if optsel_by_half and half in optsel_by_half:
                for w, wval in optsel_by_half[half].items():
                    action[f"option_{w}"] = wval
            actions.append(action)
        rule["actions"] = actions
        if rule.get("conditions"):
            rule["conditions"] = _apply_to_tree(rule["conditions"], cond_by_id)
        # The market-master-gene OPT-IN MARKER (_MARKET_MASTER_GENE_MARKER) is template
        # provenance -- which launcher function built this rule -- not a rule the live/export
        # artifact needs to carry, so it is stripped here exactly like a decoded leaf's
        # mode_optimize/mode_choices (see _apply_mode's docstring: "a decoded leaf is a RULE,
        # not a template").
        rule.pop("market_master_gene", None)
        rule.pop("marketMasterGene", None)
        rule.pop("market_profile_gene", None)
        rule.pop("marketProfileGene", None)
        rule.pop(GENE_RULE_ID_MARKER, None)
        rule.pop("geneRuleId", None)
        out.append(rule)
    return out


def decode_params(strategy, flat_params: Dict[str, Any]) -> Dict[str, Any]:
    """Reconstruct a concrete trial config from a decoded flat params dict.

    The flat dict comes from GeneticOptimizer.decode_individual (namespaced keys — see the
    module docstring). Returns::

      {
        'expert_overrides': {param: value},       # model:* stripped of prefix (incl. RM sizing)
        'screener_overrides': {setting: value},
        'schedule_days': {day: bool}|None,        # None when no schedule:<day> genes were collected
        'schedule_time': 'HH:MM'|None,            # the schedule:time gene's value, else None
        'schedule_entry_time': 'HH:MM'|None,      # the split genes' values (goal2027 2.4), else None
        'schedule_manage_time': 'HH:MM'|None,
        'entry_rules': list,                      # concrete TradeRule lists (genes applied,
        'exit_rules': list,                       #  disabled rules/actions pruned)
      }

    The source Strategy is NEVER mutated (rules are deep-copied).
    """
    cond_by_id: Dict[str, Dict[str, Any]] = {}
    entry_genes: Dict[str, Dict[str, Any]] = {}
    exit_genes: Dict[str, Dict[str, Any]] = {}
    expert_overrides: Dict[str, Any] = {}
    screener_overrides: Dict[str, Any] = {}
    schedule_by_day: Dict[str, Any] = {}
    schedule_time: Optional[str] = None
    schedule_entry_time: Optional[str] = None
    schedule_manage_time: Optional[str] = None
    optsel_by_half: Dict[str, Dict[str, Any]] = {}
    market_enabled: Optional[Any] = None
    market_profile: Optional[Any] = None

    def _rule_gene(store: Dict[str, Dict[str, Any]], rid: str, rest: str, val: Any) -> None:
        genes = store.setdefault(rid, {})
        if rest == "enabled":
            genes["enabled"] = val
        elif rest == CSP_ROLL_MODE_FIELD:
            genes[CSP_ROLL_MODE_FIELD] = val
        elif rest.startswith("a") and ":" in rest:
            aid, field = rest.split(":", 1)
            genes.setdefault(aid, {})[field] = val
        else:
            raise ValueError(f"Unknown rule gene field {rest!r} for rule {rid!r}")

    # Sizing-mode canonicalisation (goal2027 2.1) -- the ONE decode path, so GA, top-N persist, re-run,
    # robustness variant and export all see the same neutralised genome. Identity for any job without the gene.
    flat_params = neutralise_sizing_genes(flat_params)
    # DS factor genes (goal2027 2.8): a section with no usable sub-weights is OFF, never a silent 0.0 score.
    flat_params = neutralise_ds_factor_genes(flat_params)

    for key, val in flat_params.items():
        if key.startswith("model:"):
            expert_overrides[key[len("model:"):]] = val
        elif key.startswith("screener:"):
            screener_overrides[key[len("screener:"):]] = val
        elif key == SCHEDULE_TIME_GENE:
            _hhmm_to_minutes(val)   # the decoded choice VALUE: a non-time here is corruption
            schedule_time = val
        elif key in (SCHEDULE_ENTRY_TIME_GENE, SCHEDULE_MANAGE_TIME_GENE):
            _hhmm_to_minutes(val)
            if key == SCHEDULE_ENTRY_TIME_GENE:
                schedule_entry_time = val
            else:
                schedule_manage_time = val
        elif key.startswith("schedule:"):
            schedule_by_day[key[len("schedule:"):]] = bool(val)
        elif key.startswith("cond:"):
            _, cid, field = key.split(":", 2)
            cond_by_id.setdefault(cid, {})[field] = val
        elif key.startswith("entry:"):
            _, rid, rest = key.split(":", 2)
            _rule_gene(entry_genes, rid, rest, val)
        elif key.startswith("exit:"):
            _, rid, rest = key.split(":", 2)
            _rule_gene(exit_genes, rid, rest, val)
        elif key.startswith("optsel:"):
            _, half, w = key.split(":", 2)
            optsel_by_half.setdefault(half, {})[w] = val
        elif key.startswith("market:"):
            field = key[len("market:"):]
            if field == "enabled":
                market_enabled = val
            elif field == "profile":
                market_profile = val
            else:
                raise ValueError(
                    f"Unknown market gene field {field!r} (only 'market:enabled' and 'market:profile' exist)")
        else:
            raise ValueError(f"Unknown decoded param namespace: {key!r}")

    # MASTER GENE: market:enabled == 0 forces EVERY market-condition entry leaf's mode to 'off'
    # and EVERY market-condition exit rule's toggle to 0, overriding whatever the individual
    # genes decoded to -- byte-identical to a genome that carried those raw values (design
    # requirement: "decode with enabled=0 == decode with every market mode off and every market
    # exit toggle off"). Resolved HERE, once, in the one decode path every consumer shares (GA
    # trial, top-N persist, re-run, robustness variant, deploy export, tools) so the exported/
    # persisted strategy is already the resolved, off-switched shape -- live never needs to know
    # the master gene exists. enabled=1 (or the gene simply absent, e.g. a genome predating it,
    # or a strategy with no market genes at all) leaves every individual gene exactly as decoded.
    if market_enabled is not None and market_profile is not None:
        raise ValueError("a genome carries both market:enabled and market:profile; the profile gene REPLACES the "
                         "on/off master gene, so refusing an ambiguous genome")
    if market_profile is not None:
        # goal2027 2.2: the leaves/rules of every profile NOT selected are forced off, exactly as
        # market:enabled == 0 forces ALL of them (``off`` selects nothing, so it IS that case). A market exit
        # rule reads fields of its profile only, so an unselected profile cannot drive an exit.
        selected = market_profile_selection(market_profile)
        members = market_profile_members(strategy)
        for cid, prof in members["leaf_profile"].items():
            if prof not in selected:
                cond_by_id.setdefault(cid, {})["mode"] = MODE_OFF
        for rid, profs in members["rule_profiles"].items():
            if not profs <= selected:
                entry_genes.setdefault(rid, {})["enabled"] = 0
                exit_genes.setdefault(rid, {})["enabled"] = 0
    if market_enabled is not None and int(market_enabled) == 0:
        market_leaf_ids, market_rule_ids = _market_condition_members(strategy)
        for cid in market_leaf_ids:
            cond_by_id.setdefault(cid, {})["mode"] = MODE_OFF
        for rid in market_rule_ids:
            # A market rule lives in exactly one of entry_rules/exit_rules; setting it in both
            # gene stores is harmless (the OTHER list's _decode_rule_list never sees this rid).
            entry_genes.setdefault(rid, {})["enabled"] = 0
            exit_genes.setdefault(rid, {})["enabled"] = 0

    # None (no unified-model template on this Strategy -- legacy buy_tree/exit_conditions
    # path) is preserved as None, NOT coerced to []: downstream (daily_backtest_handler's
    # _seed_enter/_seed_exit) treats "entry_rules is not None" as "the unified model applies,
    # even if every rule got pruned" vs "not configured, fall back to buy_tree/default". If a
    # real template got pruned down to zero rules by the GA (every branch disabled), that is a
    # genuine decision -- an empty list, not None -- and must NOT collapse into the same
    # signal as "no template" the way `[] or []` truthiness checks would.
    _template_entry = getattr(strategy, "entry_rules", None)
    _template_exit = getattr(strategy, "exit_rules", None)
    entry_rules = (_decode_rule_list(_template_entry, "entry", entry_genes, cond_by_id,
                                     optsel_by_half)
                   if _template_entry else None)
    exit_rules = (_decode_rule_list(_template_exit, "exit", exit_genes, cond_by_id,
                                    optsel_by_half)
                  if _template_exit else None)

    # Repair, don't reject: a dead schedule would never scan for entries (a config the fitness
    # function can't even distinguish from "just unlucky"), so force the first weekday back ON
    # rather than wasting a trial evaluating it. What counts as dead differs by run kind --
    # no WEEKDAY on for an option run, all seven off for an equity run (unchanged) -- see
    # _repair_no_weekday.
    # goal2027 2.4: the single gene and the split pair are mutually exclusive; the pair is all-or-nothing.
    if schedule_time is not None and (schedule_entry_time is not None or schedule_manage_time is not None):
        raise ValueError(f"{SCHEDULE_TIME_GENE} and {SCHEDULE_ENTRY_TIME_GENE} / "
                         f"{SCHEDULE_MANAGE_TIME_GENE} are mutually exclusive")
    if (schedule_entry_time is None) != (schedule_manage_time is None):
        raise ValueError(f"a genome needs both {SCHEDULE_ENTRY_TIME_GENE} and "
                         f"{SCHEDULE_MANAGE_TIME_GENE} or neither")
    schedule_days: Optional[Dict[str, bool]] = None
    if schedule_by_day:
        days = {day: schedule_by_day.get(day, False) for day in SCHEDULE_DAYS}
        # Classify the run ONLY where the two rules disagree -- no weekday on but some weekend
        # day on. Everywhere else they give the same answer, so option_run=False is exact, and
        # an equity decode (every GA trial of S1-S7) never imports the backtest handler.
        option_run = (not any(days[day] for day in _WEEKDAYS)
                      and any(days.values())
                      and _strategy_is_option_run(strategy))
        schedule_days = _repair_no_weekday(days, option_run=option_run)

    return {
        "expert_overrides": expert_overrides,
        "screener_overrides": screener_overrides,
        "schedule_days": schedule_days,
        "schedule_time": schedule_time,
        "schedule_entry_time": schedule_entry_time,
        "schedule_manage_time": schedule_manage_time,
        "entry_rules": entry_rules,
        "exit_rules": exit_rules,
    }


#: Settings that never took effect in any run on record, pinned OFF so they still don't.
#:
#: Both are bool-declared, and the GA passes genes as integers. The old settings writer stored a
#: bool as ``json.dumps(value)``, so ON became the JSON string ``"1"`` -- which the reader tested
#: against ``'true'`` and read as False. Every historical run therefore executed with the ATR
#: stop-leg disabled and the regime overlay off, whatever its genome said.
#:
#: ``coerce_bool`` fixed the encoding, which means those stored genes would START working. That
#: is right long-term and wrong as a side effect: it would silently make every new result
#: incomparable with every result on record, and would change what a SAVED backtest reproduces.
#:
#: ``use_atr_stop`` must be pinned rather than merely dropped from the search: it declares
#: ``default: True``, so absence alone would enable it.
#:
#: Mirrored by ``ba2test_launcher._INERT_RM_TOGGLES`` (the run-level half, for settings assembled
#: before any decoding); the two are pinned equal by
#: testplatform/backend/tests/backtest/test_inert_rm_toggles_stay_off.py.
INERT_RM_TOGGLES = {"use_atr_stop": False, "regime_overlay_enabled": False}

#: The ONLY keys a run-level policy may unpin:
#:
#: * ``use_atr_stop`` -- ``--rm-toggle-policy atr-searched`` (the 2027 ATR grid, see
#:   docs/strategy_research/atr_grid/atr_grid_2027_design.md §3.2) and ``atr-regime-searched``.
#: * ``regime_overlay_enabled`` -- ``atr-regime-searched`` ONLY (goal2027, user decision
#:   2026-11-03, reversing design D3 for that grid): the SPY-stress overlay is searched 0/1 with
#:   its three scale genes, so the GA can test stress-scaled size/stop/TP.
#:
#: Nothing else, and never without a persisted run policy: a run with no ``rm_toggles_unpinned``
#: keeps both pinned exactly as every run on record.
ALLOWED_RM_TOGGLES_UNPINNED = frozenset({"use_atr_stop", "regime_overlay_enabled"})


def pinned_rm_toggles(rm_toggles_unpinned=None) -> Dict[str, bool]:
    """``INERT_RM_TOGGLES`` minus the keys a persisted run policy unpinned.

    ``rm_toggles_unpinned`` comes straight off the run's own config
    (``optimization_config['backtest']['rm_toggles_unpinned']``), never an env var, so every path
    that rebuilds a trial from a persisted config -- GA trials, top-N persist, re-run, robustness
    variants, the recovery/rerun tools -- sees the SAME policy the run was launched under.

    Refuses (raises) any key outside ``ALLOWED_RM_TOGGLES_UNPINNED``. The INERT_RM_TOGGLES
    constant itself never changes; this is the only sanctioned way to relax it.

    ``None``/``[]`` (the default -- every run before this policy existed, and every run launched
    under ``--rm-toggle-policy pinned``) returns ``INERT_RM_TOGGLES`` unchanged, so the pinned
    policy stays byte-identical to today.
    """
    unpinned = list(rm_toggles_unpinned or [])
    bad = [k for k in unpinned if k not in ALLOWED_RM_TOGGLES_UNPINNED]
    if bad:
        raise ValueError(
            f"rm_toggles_unpinned may only unpin {sorted(ALLOWED_RM_TOGGLES_UNPINNED)}; "
            f"refusing to unpin {bad}")
    return {k: v for k, v in INERT_RM_TOGGLES.items() if k not in unpinned}


# ---------------------------------------------------------------------------------------------
# AUTHORED GENOME (stage-2 seeding, plan 2026-11-04 T4)
# ---------------------------------------------------------------------------------------------
#: Gene namespaces a template can answer. model:/schedule:/screener:/market: are run-level, not
#: authored by a strategy template, so they are absent from the result (never an error).
_AUTHORED_NAMESPACES = ("cond", "entry", "exit", "optsel")

_OP_TO_MODE = {">": "above", ">=": "above", "<": "below", "<=": "below"}


def _snap_authored(key: str, value: Any, cfg: Dict[str, Any], anchor: str) -> Any:
    """A template value as a numeric gene value the DECODER can reproduce: ``snap_to_lattice(clip(v))``.

    A value more than one step outside ``[min, max]`` is a template bug, not a lattice artefact."""
    from app.services.genetic import snap_to_lattice

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"authored genome: {key!r}: template value {value!r} is not a number")
    step = cfg.get("step") or (1 if cfg["type"] == "int" else 0.01)
    tol = 1e-9 * max(1.0, abs(step))
    if value < cfg["min"] - step - tol or value > cfg["max"] + step + tol:
        raise ValueError(f"authored genome: {key!r}: template value {value!r} is more than one step "
                         f"({step}) outside [{cfg['min']}, {cfg['max']}]")
    clipped = min(max(value, cfg["min"]), cfg["max"])
    return snap_to_lattice(clipped, cfg, anchor)


def _authored_mode(leaf: Dict[str, Any], cid: str, choices: list) -> str:
    """The ``cond:<id>:mode`` choice a template leaf stands for.

    * a leaf already carrying a resolved ``mode`` token: that token;
    * a numeric (threshold) leaf: its operator (``>``/``>=`` -> above, ``<``/``<=`` -> below);
    * a categorical leaf with a ``value``: the choice whose registry code equals it;
    * a categorical leaf with NO value (every template one: the model forbids a threshold on an
      undecoded categorical leaf, so the SPY regime gates and the categorical market gates
      author no value): ``off`` -- the gate is not applied, which is what the leaf means undecoded."""
    tok = leaf.get("mode")
    if tok is not None:
        if tok not in choices:
            raise ValueError(f"authored genome: cond:{cid}:mode: template mode {tok!r} not in {choices!r}")
        return tok
    kind = leaf_mode_kind(leaf)
    if kind == "numeric":
        op = leaf.get("comparison") or leaf.get("op") or leaf.get("operator")
        if op not in _OP_TO_MODE:
            raise ValueError(f"authored genome: cond:{cid}:mode: numeric mode leaf has operator {op!r}, "
                             f"which maps to no mode (expected one of {sorted(_OP_TO_MODE)})")
        return _OP_TO_MODE[op]
    value = leaf.get("value")
    if value is None:
        return MODE_OFF
    for token, code in field_codes(leaf["field"]).items():
        if float(code) == float(value):
            if token not in choices:
                raise ValueError(f"authored genome: cond:{cid}:mode: {token!r} not in {choices!r}")
            return token
    raise ValueError(f"authored genome: cond:{cid}:mode: value {value!r} is no registered code of "
                     f"{leaf['field']!r}")


def authored_genome(strategy, space: Dict[str, Any], *, lattice_anchor: str = "zero") -> Dict[str, Any]:
    """The template's own value for every ``cond:``/``entry:``/``exit:``/``optsel:`` gene of ``space``.

    The inverse of ``decode_params`` at the template: decoding this genome reproduces the template's
    thresholds, operators, toggles and option parameters (up to the lattice snap, see below).
    ``model:`` / ``schedule:`` / ``screener:`` / ``market:`` genes are NOT authored here (absent, no error).

    Which genes a node declares is decided by the collector's OWN functions (``_walk_condition_nodes`` /
    ``_collect_action_genes`` run on that one node), so the two cannot drift. Numeric values are returned
    SNAPPED to the decode image (``snap_to_lattice(clip(v, min, max), cfg, lattice_anchor)``), so every
    result passes ``GeneticOptimizer.encode_params_strict`` under the same anchor; a template value more
    than one step outside ``[min, max]`` raises. Any gene of the strategy namespaces the template cannot
    answer raises ValueError naming the key.

    Mapping notes (where the template has no literal value):
      * ``<ns>:<rid>:roll_mode`` (a CSP roll rule) is ``off``: the rules are authored off;
      * ``<ns>:<rid>:enabled`` is 0 iff the rule is authored ``enabled: False``, else 1; ``cond:<id>:enabled``
        and ``...:a<i>:enabled`` are 1 (a present node is on);
      * ``option_dte`` is the window centre ``(option_dte_min + option_dte_max) // 2``, the inverse of
        ``_apply_option_dte`` (exact for a symmetric window at least 14 days wide; a narrower window is
        widened by the decoder, and no gene can undo that);
      * ``option_strike_param`` is the action's percent-OTM param (refused when the method is delta, or the
        param is a per-leg list); ``option_strike_delta`` / ``_long`` the action's own delta keys;
      * a ``value_offset_from`` leaf's gene is its WIDTH: authored value minus its base's effective value
        (the base's snapped gene when it has one);
      * ``optsel:<half>:<w>`` is the action's ``option_<w>``, ``0.0`` when it carries none (the
        SelectionPolicy default, i.e. no re-ranking);
      * a categorical mode leaf (SPY regime, categorical market gates) has no authored value -> ``off``."""
    wanted = {k for k in space if k.split(":", 1)[0] in _AUTHORED_NAMESPACES}
    out: Dict[str, Any] = {}
    origin: Dict[str, str] = {}

    def put(key: str, value: Any, where: str) -> None:
        if key not in wanted:
            return
        cfg = space[key]
        if cfg["type"] == "choice":
            if value not in cfg["choices"]:
                raise ValueError(f"authored genome: {key!r}: template value {value!r} is not one of "
                                 f"{cfg['choices']!r} ({where})")
            v = value
        else:
            v = _snap_authored(key, value, cfg, lattice_anchor)
        if key in out and out[key] != v:
            raise ValueError(f"authored genome: {key!r} is declared by two template nodes with different "
                             f"authored values ({out[key]!r} at {origin[key]}, {v!r} at {where})")
        out[key] = v
        origin[key] = where

    for ns, attr in (("entry", "entry_rules"), ("exit", "exit_rules")):
        rules = [r for r in (getattr(strategy, attr, None) or []) if isinstance(r, dict)]
        for rule in rules:
            rid = _gene_rule_id(rule)
            tree = rule.get("conditions")
            authored_abs: Dict[str, Any] = {}
            _collect_authored_values(tree, authored_abs)
            if rid and rule.get("toggle_optimize"):
                put(f"{ns}:{rid}:enabled", 0 if rule.get("enabled") is False else 1, f"{ns} rule {rid}")
            if rid and rule.get(CSP_ROLL_KIND_MARKER):
                put(f"{ns}:{rid}:{CSP_ROLL_MODE_FIELD}", "off", f"{ns} rule {rid}")
            if rid:
                for idx, action in enumerate(a for a in (rule.get("actions") or []) if isinstance(a, dict)):
                    _author_action(ns, rid, idx, action, put)
            _author_tree(tree, authored_abs, space, lattice_anchor, put, f"{ns} rule {rid}")

    missing = sorted(wanted - set(out))
    if missing:
        raise ValueError(f"authored genome: the template cannot answer gene(s) {missing}")
    return {k: out[k] for k in space if k in out}


def _author_tree(node, authored_abs, space, anchor, put, where) -> None:
    if not isinstance(node, dict):
        return
    for child in (node.get("conditions") or []):
        _author_tree(child, authored_abs, space, anchor, put, where)
    cid = node.get("id")
    if not cid:
        return
    shallow = {k: v for k, v in node.items() if k != "conditions"}
    declared: Dict[str, Any] = {}
    _walk_condition_nodes(shallow, declared)
    for key, cfg in declared.items():
        field = key.rsplit(":", 1)[1]
        loc = f"{where} leaf {cid}"
        if field == "value":
            if node.get("value") is None:
                raise ValueError(f"authored genome: {key!r}: the template leaf carries no value ({loc})")
            value = float(node["value"])
            base_id = node.get("value_offset_from")
            if base_id is not None:
                bkey = f"cond:{base_id}:value"
                if bkey in space and space[bkey]["type"] != "choice":
                    base = _snap_authored(bkey, authored_abs[base_id], space[bkey], anchor)
                elif base_id in authored_abs:
                    base = authored_abs[base_id]
                else:
                    raise ValueError(f"authored genome: {key!r}: value_offset_from {base_id!r} has no value")
                value = value - float(base)
            put(key, value, loc)
        elif field == "confirmation_bars":
            if node.get("confirmation_bars") is None:
                raise ValueError(f"authored genome: {key!r}: the template leaf carries no "
                                 f"confirmation_bars ({loc})")
            put(key, node["confirmation_bars"], loc)
        elif field == "enabled":
            put(key, 1, loc)
        elif field == "mode":
            put(key, _authored_mode(node, cid, list(cfg["choices"])), loc)
        elif field == "field":
            if node.get("field") not in cfg["choices"]:
                raise ValueError(f"authored genome: {key!r}: template field {node.get('field')!r} "
                                 f"not in {list(cfg['choices'])!r} ({loc})")
            put(key, node["field"], loc)
        else:
            raise ValueError(f"authored genome: cannot answer {key!r} ({loc})")


def _author_action(ns, rid, idx, action, put) -> None:
    prefix = f"{ns}:{rid}:a{idx}"
    declared: Dict[str, Any] = {}
    _collect_action_genes(ns, rid, idx, action, declared)
    loc = f"{ns} rule {rid} action {idx}"
    method = str(action.get("option_strike_method") or "percent_otm")

    for key in declared:
        if key.startswith("optsel:"):
            w = key.split(":", 2)[2]
            put(key, action.get(f"option_{w}", 0.0), loc)
            continue
        field = key[len(prefix) + 1:]

        def need(name: str, key=key):
            if action.get(name) is None:
                raise ValueError(f"authored genome: {key!r}: the template action carries no {name!r} ({loc})")
            return action[name]

        if field == "enabled":
            value = 1
        elif field == "action_value":
            value = action["action_value"] if action.get("action_value") is not None else need("value")
        elif field == "option_strike_param":
            value = need("option_strike_param")
            if method != "percent_otm" or isinstance(value, (list, tuple, dict)):
                raise ValueError(f"authored genome: {key!r}: the template strike param {value!r} is not a "
                                 f"percent-OTM scalar (method {method!r}) ({loc})")
        elif field == "option_strike_method":
            value = method
        elif field == "option_strike_delta":
            value = need("option_strike_delta")
        elif field == "option_strike_delta_long":
            value = need("option_strike_delta_long")
        elif field == "option_structure":
            value = need("action_type")
        elif field == "option_dte":
            value = (int(need("option_dte_min")) + int(need("option_dte_max"))) // 2
        elif field == "option_wing_width":
            value = need("option_wing_width_pct")
        elif field in ("option_sizing", "option_min_arc", "option_entry_cross",
                       "option_roll_min_credit_pct"):
            value = need(field)
        else:
            raise ValueError(f"authored genome: cannot answer {key!r} ({loc})")
        put(key, value, loc)

"""Portfolio Allocation page — manually traded accounts only.

Shows the account's current allocation, grouped by the instrument labels the user
chose to manage, and IS WHERE THE TARGETS ARE SET. Every decision this page makes
lives in the pure, unit-tested module
``ba2_trade_platform/ui/utils/portfolio_allocation_view.py``; this file only does
IO (broker + DB) and draws widgets.

EVERY TARGET IS SET HERE, AND THAT IS THE POINT
===============================================
Each label's PORTFOLIO target, each symbol's SHARE OF ITS LABEL, the account's
cash RESERVE, the per-row ``last`` target and P&L, and the six buttons over them:
``Even split`` / ``Load last`` across the labels, and ``Fill 100%`` /
``Even split`` / ``Fill rest`` / ``Load last`` / ``Wipe`` within one label. All of
it used to be reachable only from inside the Allocate wizard's step 1 and step 2,
which meant that on an account nobody had run the wizard on every label sat at
``target_pct = 0`` while the symbol table cheerfully printed a 20% share --
``get_symbol_weights``'s even-split default -- resolving to a target value of
$0.00, because 20% of a 0% label is nothing. The page showed a plausible number
that meant nothing.

The main toolbar button is still here, and it is now purely for EXECUTING against
the saved targets: it opens the dry run DIRECTLY -- precheck, review, submit. It is
called ``Review and Submit`` (``REVIEW_BUTTON_LABEL``) rather than ``Allocate``
because that is now literally what it does: nothing is ordered until Submit is
pressed inside the gate. There is no target step in front of it any more, because a second place to type a target is
a second answer to "what am I aiming at", and the two screens derived every one of
those figures independently. ``_load_flow_inputs`` re-reads the stored rows at the
moment the dry run opens, so a fresh inline edit is what the plan is solved with.

The one control that stays at the gate is ``allow fractional shares``: it changes
WHICH ORDERS are produced rather than what is being aimed at, and toggling it
re-solves the plan.

TWO DIFFERENT THINGS CALLED "TARGET"
====================================
A label's target is its share of the PORTFOLIO; a symbol's is its share of THAT
LABEL. Both numbers were right and neither said its denominator, which is why
"target 0.0%" over a column of 20s looked like a bug. The column is now
"Share of label %", the header says "portfolio target", and the ⓘ beside each
label reconciles the two.

Everything persists ON CHANGE, not behind a Save button: switching the global
account calls ``ui.run_javascript('window.location.reload()')``
(``ui/layout.py``), so the page never gets a chance to flush a pending edit. A
REFUSED edit is put back to the stored value rather than left on screen -- a
number the database does not have is the defect this feature exists to remove.
Symbols can be added to or removed from a label whether or not they have an open
position (but they do have to exist at the broker — ``symbols_exist``, or a typo
becomes a permanent global ``Instrument`` row), and a symbol carrying two managed
labels is allowed — it just gets a warning icon.

The over-100 rule is enforced HERE, without a dry run, exactly as the wizard's
step 1 always has: an inline label target that would take the set past 100 is
refused (``validate_label_target_edit``, on the engine's own tolerance and in the
engine's own words), and a running advisory plus a totals footer report the set as
it stands.

Eager persistence has ONE exception, and it is deliberate: unmanaging a label
DESTROYS its target, its comment and every per-symbol weight and comment under it,
with no undo, so a removal is confirmed first (``_confirm_unmanage``). Additions
still save immediately. For the same reason the picker's options are the UNION of
the selectable labels and the ones already managed: NiceGUI's ``Select`` silently
drops any selected value that is not an option, so a managed label missing from
the list would be reported as deselected the instant the picker was touched.

Two house rules are load-bearing here:

* ``get_positions()`` returning ``None`` means the broker fetch FAILED, while
  ``[]`` means genuinely flat. ``positions_by_symbol`` raises
  ``PositionFetchFailed`` on ``None`` and this page shows an error banner instead
  of pretending the account is empty.
* Prices come from ``get_instrument_current_price`` in ONE bulk, cached call, and
  work for symbols with no position. Alpaca's default feed is ``delayed_sip``
  (15 minutes delayed), which the page states next to the data.

WHAT A SYMBOL IS, WITHOUT LEAVING THE PAGE
==========================================
Two entry points into ``ui/components/symbol_info_panel.py`` (holdings,
dividends, total return, chart): the ⓘ on each symbol row, and Compare over the
rows ticked in one label's table. Both go through ``_open_symbol_info``, so the
FMP-key and empty-selection refusals exist once, and the panel is built ON CLICK
-- never at render -- because it fetches over the network.

The chart icon on each label's header opens the label GROWTH SIMULATOR
(``label_growth_dialog.py``): what an amount put into the label YTD / 1 / 3 / 5
years ago, split by its current effective shares, would be worth today. Read-only,
fetched on click. The rebalance icon beside it, and the "Rebalance tester" button
under the label list (whole account), open the REBALANCE TESTER
(``rebalance_tester_dialog.py``): would rebalancing to target every 1 / 3 / 6 / 12
months have beaten holding. Read-only, same data path; it places no orders.
The "Rebalance label" button among an expanded label's buttons is NOT read-only: it rebalances THAT LABEL ONLY
(``ALLOCATION_MODE_REBALANCE_LABEL``, engine ``compute_label_rebalance``) through the
same dry run and Submit as Review and Submit. The money is what the label's positions
are worth now, re-split by its symbol shares; its portfolio target, the reserve and
every other label are untouched. A label sharing a symbol with another managed label
is refused (``label_rebalance_block``).

Above the label list, the "REBALANCE DUE" reminder (``ui/utils/rebalance_reminder.py``,
store ``core/allocator_rebalance_reminder.py``): due when the last completed REBALANCE
run is older than the account's interval (default 3 months), or when there is none.
Its button is the toolbar's own Review and Submit handler, so it opens the same dry
run and nothing is ordered before Submit there. It schedules nothing.

This repo uses no ``ui.refreshable`` / ``ui.stepper`` / ``ui.aggrid``: refresh is
``container.clear()`` followed by rebuilding inside ``with container:``. Blocking
broker work goes through ``asyncio.to_thread``.

``...core.utils`` is imported INSIDE the functions that need it, never at module
scope: it is the split shim whose live half pulls the expert/LLM registries
(langchain_core, openai, torch, transformers — ~5s and ~10 heavy roots). That does
NOT make this module cheap to import — ``ui/pages/__init__.py`` imports
``overview``/``settings`` and pulls the same stack before this file's body even
runs, which is exactly why the pure logic lives in ``ui/utils/`` instead. It only
keeps the registries out of THIS module's own graph, so the deferral survives if
the package ``__init__`` is ever trimmed.
"""
from ..components.refresh_button import refresh_button
from ..utils.responsive import (
    ACTIONS_CLASS, BAR_TRACK_CLASS, GENERIC_PHONE_CSS, TIER_DETAIL, TIER_HEAD,
    TIER_PRIMARY, TIER_WIDE, WRAP_ROW_CLASS, CardColumn, PhoneTableRegistry,
    check_card_columns, install_phone_listener, phone_grid_prop, phone_media,
)
import asyncio
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from nicegui import ui
from sqlmodel import select

from ...config import get_app_setting
from ...core import allocator_csv
from ...core import allocator_exclusion as exclusion_store
from ...core import allocator_freeze as freeze_store
from ...core import allocator_keep_losers as loss_guard
from ...core import allocator_protection_service as protect_svc
from ...core import portfolio_allocation_service as svc
from ...core.db import get_db
from ...core.instrument_enrichment import enrich_instruments
from ...core.models import ExpertInstance
from ba2_common.core.symbol_facts import load_symbol_facts, save_symbol_facts
from ba2_common.core.symbol_stats import load_symbol_stats
from ...core.portfolio_allocation import (
    ALLOCATION_MODE_INVEST_LABEL, ALLOCATION_MODE_REBALANCE, ALLOCATION_MODE_REBALANCE_LABEL,
    VALUATION_MODE_COST, VALUATION_MODE_MARKET,
    LabelTarget, SymbolTarget, blocking_messages, build_base_snapshot,
    compute_allocation,
    cash_dividends_by_symbol, compute_base_notional, compute_label_investment,
    compute_label_rebalance, label_rebalance_block,
    current_value, format_unrealised_pnl, is_blocking_message, split_unrealised_pnl,
    unconsumed_income_notice, validate_symbol_weights,
)
from ...core.portfolio_allocation_store import (
    add_symbols_to_label, get_allocation_config, get_managed_labels, get_symbol_comments,
    get_previous_symbol_weights, get_symbol_rows, get_symbol_weights,
    remove_symbols_from_label, replace_managed_labels, save_allocation_targets,
    set_allocation_config, set_managed_label, set_symbol_weight,
)
from ...logger import logger
from ...services import portfolio as portfolio_svc
from ...services.load_timing import LoadBreakdown
from ..account_filter_context import get_selected_account_id
# The MODULE, deliberately: the panel is absent from ``ui/components/__init__.py``
# (same convention as ``symbol_chart_data`` and ``echart_theme``) so importing it
# does not grow the eager import graph every page already pays for.
from ..components.symbol_info_panel import open_symbol_info
from ..utils.portfolio_allocation_view import (
    BASIS_LEGEND, DEFAULT_LABEL_ICON_COLOR, DEFAULT_MACHINE_LABEL_FAMILIES,
    GATE_NO_ACCOUNT,
    LABEL_COLOR_PALETTE, LABEL_STATUS_CLASSES, LABEL_TARGET_CAPTION,
    LABEL_TOOLTIP_STYLE, label_column_width_ch, label_status_color,
    MARKET_SOURCE_UNAVAILABLE,
    NEUTRAL_TEXT_COLOR,
    NO_LABEL_COLOR, RESERVE_BASIS_NOTE,
    GateResult, ManagedLabel,
    PositionFetchFailed, account_value_from_snapshot,
    build_label_bars, build_label_views, summary_figures,
    collect_managed_symbols, diff_managed_labels,
    describe_label_color,
    evaluate_gate, evaluate_market_gate,
    even_split_symbol_shares, expert_shortname_families,
    fill_label_to_100, fill_rest_symbol_shares,
    format_allocation_footer, format_label_header,
    format_label_target_tooltip,
    delta_color,
    emitted_value,
    format_base_composition,
    format_delta,
    format_reserve_caption,
    format_reserve_row, label_color_contrast_warning,
    ALLOCATION_BAR_LEGEND, allocation_bar, band_color, RESERVE_SELL_WARNING,
    SHARE_DEFAULT_NOTE, symbol_total_bar, SYMBOL_TOTAL_BAR_CAPTION,
    LABEL_TOTAL_BAR_CAPTION, LABEL_TOTAL_BAR_LEGEND, LABEL_TOTAL_CLASSES,
    LABEL_TOTAL_COLORS, LABEL_TOTAL_TOOLTIP, ZERO_SHARE_BADGE_TOOLTIP_FMT,
    SYMBOL_COUNT_BADGE_TOOLTIP_FMT,
    class_color_style, count_zero_share_symbols,
    fractionable_badge, leverage_badge,
    label_total_readout,
    load_current_symbol_shares, load_last_symbol_shares, managed_total_value,
    important_color_style,
    SUBMIT_FAILED_FMT, format_pnl_caption_parts, missing_quote_symbols, managed_symbol_count_text,
    picker_options, pnl_classes,
    pnl_color, pnl_div_classes, pnl_div_color, pnl_div_delta_color,
    submit_summary_line,
    positions_by_symbol,
    resolve_label_icon_color, resolve_symbol_weights,
    sort_label_views, store_color_value,
    symbol_delta,
    symbol_target_quantity, label_local_target_values,
    symbol_target_values,
    validate_label_target_edit, validate_reserve_edit, validate_symbol_weight_edit,
    wipe_symbol_shares, working_orders_notice,
)
from ..utils import allocator_protection_view as protect_view
from ..utils.allocator_protection_view import label_badge_segments, label_extras_text
from ..utils.portfolio_allocation_view import effective_symbol_weights
from .allocator_protection_dialog import open_protection_dialog
from .label_growth_dialog import open_label_growth, outside_split_text
from .rebalance_tester_dialog import ACCOUNT_SCOPE as REBALANCE_ACCOUNT_SCOPE, open_rebalance_tester
from ...core.allocator_rebalance_reminder import (
    MAX_REMINDER_MONTHS, get_reminder_months, last_rebalance_run_at, set_reminder_months)
from ..utils.rebalance_reminder import RebalanceReminder, rebalance_reminder
from .portfolio_allocation_wizard import (
    notify_outcomes, open_allocation_wizard, open_invest_scope, render_income_panel,
    phone_card_css as wizard_phone_card_css,
)

#: The toolbar's main button. It was called ``Allocate``, and that name outlived
#: what it does: the three-step wizard behind it was the TARGET EDITOR, so pressing
#: it really was the act of allocating. Every one of those steps is on this page
#: now and the button opens the dry run -- a review-and-commit gate where nothing
#: is written until Submit. "Allocate" promised an action the button no longer
#: takes, which is the worst thing a button caption can do on a page that spends
#: real money.
REVIEW_BUTTON_LABEL = 'Review and Submit'

#: Quasar debounce (ms) for the comment inputs. Every keystroke used to run a
#: SELECT + UPDATE + commit + refresh on the NiceGUI event loop; the page's own
#: convention is that blocking work goes through ``asyncio.to_thread``, and this
#: keeps the number of those round trips down to one per pause in typing.
COMMENT_DEBOUNCE_MS = 600

#: Same, for the inline TARGET % boxes -- and here it does more than save round
#: trips. A rejected edit is put BACK (see ``_revert_symbol_cell``), and without a
#: debounce the "1" on the way to "15" would be judged, accepted and persisted as
#: 1% before the user finished the number.
TARGET_DEBOUNCE_MS = 600


# ---------------------------------------------------------------------------
# Blocking IO (always called through asyncio.to_thread)
# ---------------------------------------------------------------------------

def _enabled_expert_names(account_id: int) -> List[str]:
    """Display names of the account's ENABLED experts; empty list when there are none."""
    return portfolio_svc.enabled_expert_names(account_id)


def _load_gate(account_id: Optional[int]) -> GateResult:
    """Resolve the three gate inputs (``services.portfolio``)."""
    return portfolio_svc.load_gate(account_id)

def _load_view_payload(account_id: int, valuation_mode: str,
                       base_override: Optional[float] = None) -> Dict[str, Any]:
    """One render's worth of data: managed labels, membership, positions, prices (``services.portfolio``).

    The page refreshes the broker facts as part of the load; the API twin passes ``read_only=True``.

    Raises:
        PositionFetchFailed: the broker position fetch failed (NOT a flat account).
        RuntimeError: the account could not be instantiated.
    """
    return portfolio_svc.load_view_payload(account_id, valuation_mode, base_override)

def _load_protection_payload(account, account_id: int, positions) -> Dict[str, Any]:
    """The TP/SL layer's share of one render (``services.portfolio``). Display only."""
    return portfolio_svc.load_protection_payload(account, account_id, positions)

def refresh_symbol_facts(account, account_id: int, symbols):
    """Re-ask the broker what it knows about ``symbols``, store it, return it (``services.portfolio``)."""
    return portfolio_svc.refresh_symbol_facts(account, account_id, symbols)


def _is_unmeasurable_holding(state, valuation_mode: str) -> bool:
    """Held, but with no price -- so its value cannot be measured AT ALL.

    The page's own copy of this lives inside ``build_label_views`` (which is handed
    a separate price map rather than priced states); this one is for the SOLVE
    path, where ``build_position_states`` has already stamped the quote onto the
    state. Both answer the same question the same way, and both matter: an
    unmeasurable holding has no knowable share of its label, and 0% is not the
    answer -- 0% means sell it all.

    MARKET mode only. In COST mode the value IS the cost basis, which the broker
    always publishes. A FLAT symbol is measurable too: it is worth exactly nothing.
    """
    if valuation_mode != VALUATION_MODE_MARKET or state is None:
        return False
    return bool(state.quantity) and state.price is None


def _load_valuation_mode(account_id: int) -> str:
    """The account's stored valuation mode, creating the config row on first use."""
    return portfolio_svc.load_valuation_mode(account_id)


def _load_flow_inputs(account_id: int, valuation_mode: str):
    """Everything the flow needs to solve, in one thread hop. Blocking.

    Returns:
        Tuple: ``(base, labels, allow_fractional, unallocated_pct)`` -- the frozen
        base snapshot, the managed labels with their symbol weights AND the
        previous generation of both, the account's remembered fractional choice,
        and the stored cash reserve the plan is solved against.

        It used to hand back two more maps -- ``symbol_values`` and ``positions``
        -- purely so the wizard's step-1/step-2 captions could draw a "now" figure
        and an unrealised P&L. Those captions are on the PAGE now, built from
        ``_load_view_payload``'s own read, so the two maps had no consumer left. A
        display-only value threaded through a solve path is exactly the kind of
        passenger that later gets mistaken for an input.

        THE STORED ROWS ARE RE-READ HERE, at the moment the dry run opens. That is
        what makes a fresh inline edit the thing the plan is solved against: the
        page persists on change, and this reads the same columns back.

    Raises:
        PositionFetchFailed: the broker's position fetch failed. NOT a flat account,
            and the wizard must not open on the difference.
        RuntimeError: the account could not be instantiated.
        ValueError: the broker published no buying power (``build_base_snapshot``).
    """
    from ...core.utils import get_account_instance_from_id, get_symbols_by_label

    account = get_account_instance_from_id(account_id)
    if account is None:
        raise RuntimeError(f"Account {account_id} could not be instantiated")
    managed = get_managed_labels(account_id)
    symbols_by_label = get_symbols_by_label([row.label for row in managed])
    all_symbols = collect_managed_symbols(symbols_by_label)
    # THE OPERATOR'S EXCLUSIONS. An excluded symbol never reaches the engine: it is not in a
    # label's symbols, not in ``current`` and not in the base -- it is an unmanaged holding as far
    # as the plan is concerned (and ``run_allocation`` strips it again at the boundary that writes).
    excluded = exclusion_store.excluded_symbols(account_id)
    symbols = exclusion_store.split_included(all_symbols, excluded)

    # THE BOOK FIRST: the solve path resolves an unsaved share the same way the
    # page displays it -- saved wins, else the symbol's ACTUAL share of its label
    # -- and that needs the positions and their prices, so they are read before
    # the labels rather than after. Read for EVERY managed symbol (the default share of an
    # excluded one is part of the label's stored total) and then narrowed to the enabled ones.
    current_all = svc.build_position_states(account, all_symbols)
    current = {sym: state for sym, state in current_all.items() if sym not in excluded}

    labels = []
    for row in managed:
        members_all = symbols_by_label.get(row.label, [])
        members = exclusion_store.split_included(members_all, excluded)
        saved = {symbol: float(stored.weight_pct)
                 for symbol, stored in get_symbol_rows(account_id, row.label).items()
                 if symbol in members_all}
        # THE SAME resolver the page's table is built from, so the number on
        # screen and the number the plan solves against cannot be two different
        # defaults. ``fair_share`` is the last resort and only reachable for an
        # UNMEASURABLE symbol -- see below.
        resolved = resolve_symbol_weights(
            members_all, saved=saved,
            values={s: current_value(current_all.get(s), valuation_mode) for s in members_all},
            unmeasurable=[s for s in members_all
                          if _is_unmeasurable_holding(current_all.get(s), valuation_mode)])
        # ``SymbolTarget.weight_pct`` is a float and the engine reads 0 as "hold
        # none of this", so an UNKNOWN share may not travel as 0 -- that would sell
        # the position out. It falls back to the historical fair share instead,
        # which is what this path did for every unsaved symbol until now; and the
        # only way to reach it is a held symbol with no price, which
        # ``held_no_price_block`` already refuses to SUBMIT against.
        fair_share = get_symbol_weights(account_id, row.label, members_all)
        # NULL stays None all the way to the dialog: "there is no last" is what
        # disables the Load-last button, and it is a different fact from 0.0.
        previous_weights = get_previous_symbol_weights(account_id, row.label, members)
        # The STORED share of every symbol (excluded ones included); the enabled ones are then
        # SCALED over the excluded ones' (``effective_symbol_weights``), so the label's target
        # money applies to the enabled symbols only -- and a share a TP/SL fill freed stays freed.
        stored_shares = {s: (float(fair_share.get(s, 0.0)) if resolved[s].weight_pct is None
                             else float(resolved[s].weight_pct)) for s in members_all}
        solved_shares = effective_symbol_weights(stored_shares, excluded)
        labels.append(LabelTarget(
            label=row.label, target_pct=float(row.target_pct or 0.0),
            symbols=[SymbolTarget(
                symbol=s,
                weight_pct=solved_shares[s],
                previous_weight_pct=previous_weights.get(s)) for s in members],
            comment=row.comment,
            previous_target_pct=row.previous_target_pct))

    base = build_base_snapshot(account.get_account_snapshot(), current, symbols,
                               valuation_mode=valuation_mode)
    config = get_allocation_config(account_id)
    return (base, labels, bool(config.allow_fractional),
            float(config.unallocated_pct or 0.0))


def labels_for_persist(account_id: int, labels):
    """The labels to hand ``save_allocation_targets``: for a label that holds an EXCLUDED symbol the
    solved shares are SCALED (the excluded share spread over the rest) and persisting those would
    rewrite the stored shares -- re-including the symbol would then total over 100%. So such a
    label is written with its STORED shares only (read back from the DB); a symbol with no stored
    row is left unstored rather than persisted at a scaled number. Other labels pass through.
    Pure over the store reads; one call per run.
    """
    from dataclasses import replace
    excluded = exclusion_store.excluded_symbols(account_id)
    if not excluded or not labels:
        return labels
    from ...core.utils import get_symbols_by_label
    members_all = get_symbols_by_label([lt.label for lt in labels])
    out = []
    for lt in labels:
        if not any(sym in excluded for sym in members_all.get(lt.label, [])):
            out.append(lt)
            continue
        stored = get_symbol_rows(account_id, lt.label)
        out.append(replace(lt, symbols=[
            SymbolTarget(symbol=st.symbol, weight_pct=float(stored[st.symbol].weight_pct),
                         previous_weight_pct=st.previous_weight_pct)
            for st in lt.symbols if st.symbol in stored]))
    return out


def _solve_plan(account_id: int, *, mode: str, labels, scope_label, amount: float,
                allow_fractional: bool, valuation_mode: str,
                unallocated_pct: float = 0.0,
                force_market_refresh: bool = False, on_progress=None,
                keep_losers: bool = False, dividend_cache: Optional[Dict[str, Any]] = None):
    """Solve one dry run against FRESH positions, prices and margin info. Blocking.

    ``keep_losers`` is the dry run's "Don't sell at a loss" checkbox (``allocator_keep_losers``), per run and
    never stored. Off, the solve is exactly what it always was. On, a would-be seller whose total result (price
    P/L plus cash dividends) is negative is kept through the freeze seam, re-solving until no loser is sold;
    the plan then carries ``keep_losers`` (its record) and says what was kept. Refused for an invest run, which
    never sells. ``dividend_cache`` (a dict the flow keeps for the dialog's life) holds the dividends read for
    the first such solve, so a re-solve reuses them instead of reading the broker again.

    Re-reads everything rather than reusing the open dialog's snapshot: Refresh
    exists precisely because the numbers move, and a plan solved against a stale
    price is a plan submitted at the wrong size.

    ``unallocated_pct`` is the cash reserve, and it reaches the REBALANCE branch
    only. The invest branch deploys a specific amount the user named, so there is
    no base for a share of it to be taken from -- see ``compute_label_investment``,
    which deliberately has no such parameter.

    ``force_market_refresh`` drops the account's cached market-hours answer first.
    ``get_market_hours`` caches for ``min(TTL, next session boundary)``, which is
    right for the several reads one render makes and wrong for a user who pressed
    Refresh *because* they believe the market has opened. Only the wizard's Refresh
    passes it: the first solve of a flow has nothing to invalidate, and clearing on
    every solve would turn the de-duplicator into a broker call per read.

    Returns:
        Tuple: ``(base, plan, current, hours)``. ``hours`` is the broker's
        ``MarketHours`` or ``None``; ONE read feeds both the banner and the gate.
    """
    from ...core.utils import get_account_instance_from_id

    account = get_account_instance_from_id(account_id)
    if account is None:
        raise RuntimeError(f"Account {account_id} could not be instantiated")
    if force_market_refresh:
        svc.clear_market_hours_cache(account)
    symbols = collect_managed_symbols(
        {lt.label: [st.symbol for st in lt.symbols] for lt in labels})
    current = svc.build_position_states(account, symbols)
    margin = svc.fetch_margin_info(account, symbols)
    base = build_base_snapshot(account.get_account_snapshot(), current, symbols,
                               valuation_mode=valuation_mode)
    scope = None
    if mode in (ALLOCATION_MODE_INVEST_LABEL, ALLOCATION_MODE_REBALANCE_LABEL):
        scope = next((lt for lt in labels if lt.label == scope_label), None)
        if scope is None:
            raise ValueError(f"Label {scope_label!r} is no longer managed")
    if keep_losers and mode == ALLOCATION_MODE_INVEST_LABEL:
        raise ValueError(loss_guard.KEEP_LOSERS_INVEST_REFUSED)
    if mode == ALLOCATION_MODE_REBALANCE_LABEL:
        # ONE label, on the money its own positions are worth now: no account base, no reserve, no
        # other label. Re-checked on every solve (Refresh, Retry), like the freeze below.
        block = label_rebalance_block(scope, labels, current)
        if block is not None:
            raise ValueError(block)

    def _solve(frozen_symbols):
        """One engine solve with ``frozen_symbols`` -- the operator's freezes, plus (with "Don't sell at a
        loss") the kept losers of this run."""
        if mode == ALLOCATION_MODE_REBALANCE_LABEL:
            return compute_label_rebalance(
                scope, current, margin,
                available_buying_power=base.available_buying_power,
                allow_fractional=allow_fractional, default_bp_factor=base.default_bp_factor,
                valuation_mode=valuation_mode,
                frozen_symbols=frozen_symbols)
        if mode == ALLOCATION_MODE_INVEST_LABEL:
            return compute_label_investment(
                scope, float(amount), current, margin,
                available_buying_power=base.available_buying_power,
                allow_fractional=allow_fractional, default_bp_factor=base.default_bp_factor,
                valuation_mode=valuation_mode,
                frozen_symbols=frozen_symbols)
        # ``unsellable_symbols`` is deliberately NOT populated from untracked broker
        # holdings: those are sold directly as closing orders (ACTION_SELL_UNTRACKED),
        # so their proceeds are real and must keep funding the plan. The parameter
        # remains for a sale that genuinely has no route.
        return compute_allocation(
            base.base_notional, base.available_buying_power, labels, current, margin,
            allow_fractional=allow_fractional,
            default_bp_factor=base.default_bp_factor, valuation_mode=valuation_mode,
            unallocated_pct=unallocated_pct,
            frozen_symbols=frozen_symbols)

    # THE FREEZE: read from the DB at solve time (like the exclusions), so a freeze set after
    # the dialog opened still applies to the Refresh re-solve.
    frozen = freeze_store.frozen_symbols(account_id)
    if keep_losers:
        dividends = dividend_cache.get('facts') if dividend_cache is not None else None
        if dividends is None:
            dividends = portfolio_svc.dividends_for_loss_test(account_id, account)
            if dividend_cache is not None:
                dividend_cache['facts'] = dividends
        plan = loss_guard.solve_keeping_losers(
            _solve, current, dividends, operator_frozen=frozen, valuation_mode=valuation_mode,
            # An excluded symbol still in cached labels belongs to the exclusion handling, never to the option.
            excluded=exclusion_store.excluded_symbols(account_id))
    else:
        plan = _solve(frozen)
    # ``margin`` is REQUIRED and is the SAME dict the plan above was solved with:
    # the precheck may re-solve, and a re-solve without it rebuilds a bare
    # MarginInfo per fractional row and rounds on the default 4dp grid, losing
    # min_trade_increment / min_order_size / min_fractional_notional.
    plan = svc.precheck_plan(account, plan,
                             available_buying_power=base.available_buying_power,
                             margin=margin, on_progress=on_progress)
    # ALLOCATOR TP/SL: a symbol held after a protective fill is shown SKIPPED (the run itself
    # enforces it again at the boundary that writes).
    plan = svc.mark_excluded_rows_skipped(account, plan)
    return base, plan, current, svc.fetch_market_hours(account)


def _submit_plan(account_id: int, plan, current, base, *, mode: str, scope_label,
                 on_outcome=None):
    """Submit a reviewed plan. Blocking. The service re-checks the market gate."""
    from ...core.utils import get_account_instance_from_id

    account = get_account_instance_from_id(account_id)
    if account is None:
        raise RuntimeError(f"Account {account_id} could not be instantiated")
    return svc.run_allocation(account, plan, current, base, mode=mode,
                              scope_label=scope_label, on_outcome=on_outcome)


def _load_income_panel(account_id: int):
    """Sync the ledger from the broker, read it back, say what is still owed (``services.portfolio``).

    Blocking; always called through ``asyncio.to_thread``. Returns ``(events, open_total, working_note)``."""
    return portfolio_svc.load_income_panel(account_id)

def _expert_label_families() -> frozenset:
    """The machine-tag families the CURRENT expert registry can generate.

    ``InstrumentAutoAdder`` stamps ``MarketExpertInterface.shortname`` --
    ``f"{cls.__name__.lower()}-{id}"`` -- onto every instrument an expert picks, so
    the families are exactly the registry's lower-cased class names. Deriving them
    means a newly registered expert is hidden from the picker on the day it ships
    instead of leaking until someone remembers to edit a literal.

    The registry import is LOCAL: it pulls TradingAgents and with it the LLM stack.
    A registry that cannot be loaded falls back to the built-in floor rather than
    failing the picker -- worst case a tag is offered, which is recoverable; the
    picker not opening is not.
    """
    try:
        from ...modules.experts import experts as expert_classes
    except Exception as e:
        logger.warning(f"Could not read the expert registry for the label filter: {e}")
        return DEFAULT_MACHINE_LABEL_FAMILIES
    return frozenset(expert_shortname_families(expert_classes)
                     | DEFAULT_MACHINE_LABEL_FAMILIES)


def _load_picker_data(account_id: int) -> Dict[str, Any]:
    """Current managed labels, every label in use, and the machine-tag families."""
    from ...core.utils import get_all_instrument_labels

    managed = get_managed_labels(account_id)
    return {
        'current': [row.label for row in managed],
        # NULL stays None: "no colour chosen" is a different fact from a stored
        # default, and it is what makes the picker's "No colour" entry truthful.
        'colors': {row.label: row.color for row in managed},
        'all_labels': get_all_instrument_labels(),
        'machine_families': _expert_label_families(),
    }


def _stored_symbol_counts(account_id: int, labels) -> Dict[str, int]:
    """How many per-symbol weight/comment rows each label would take with it."""
    return {label: len(get_symbol_rows(account_id, label)) for label in labels}


def _validate_symbols(account_id: int, symbols: List[str]):
    """Split ``symbols`` into ``(known, unknown)`` per the broker's own list.

    Instrument rows are GLOBAL, so an unchecked "add symbol" turns any typo --
    'APPL', or the empty string left by a trailing comma -- into a permanent
    ``Instrument`` row that every account and every label picker then sees. The
    broker already knows which tickers exist; ask it.

    Raises:
        RuntimeError: the account could not be instantiated. Refusing the add is
        the right answer -- guessing would write the phantom row.
    """
    from ...core.utils import get_account_instance_from_id

    account = get_account_instance_from_id(account_id)
    if account is None:
        raise RuntimeError(f"Account {account_id} could not be instantiated")
    existence = account.symbols_exist(symbols)
    known = [s for s in symbols if existence.get(s)]
    unknown = [s for s in symbols if not existence.get(s)]
    return known, unknown


# ---------------------------------------------------------------------------
# Eager persistence handlers (no Save button -- switching the global account
# hard-reloads the document, so a pending edit would be lost)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# The live figure registry
#
# Inline editing is only worth having if the CONSEQUENCE of an edit is on screen
# immediately, and this page rebuilds by ``container.clear()`` -- which would tear
# down the very ``ui.number`` the change event came from. So one render's widgets
# and their inputs are registered here and the derived figures are rewritten IN
# PLACE. Every number in it is produced by a pure function in
# ``ui/utils/portfolio_allocation_view.py``; nothing below does arithmetic.
#
# Three edits, three blast radii, and all three have to work:
#   * a SYMBOL weight  -> that label's table only (but ALL its rows -- the unstored
#                         siblings share whatever is left of 100, so storing one
#                         weight moves what the others resolve to);
#   * a LABEL target   -> that label's header AND every row beneath it;
#   * the RESERVE      -> the reserve line, every header and every row on the page.
# ---------------------------------------------------------------------------

#: Severity -> stylesheet classes for the totals footer. Red the moment the label
#: targets pass 100, which is the existing validation surfaced BEFORE the user
#: presses Allocate rather than inside the dry run.
#:
#: The COLOUR comes from ``LABEL_TOTAL_COLORS``, not from these class names --
#: neither ``.text-orange-400`` nor ``.text-red-400`` exists on this build, so the
#: footer's whole warning has been rendering in ordinary white. The classes stay:
#: they are what the DOM reads as and what the tests locate this line by.
FOOTER_CLASSES = {
    'ok': 'text-xs text-secondary-custom',
    'warning': 'text-xs text-orange-400',
    'negative': 'text-xs text-red-400 font-bold',
}

#: Money and percentages line up column-to-column only if the digits are the same
#: width. Applied to every figure on the label rows, so 39.5% and 1.4% put their
#: decimal points in the same place.
TABULAR_NUMS = 'font-variant-numeric: tabular-nums;'

#: NiceGUI markers on the mini-bar's two positioned divs. Their entire content is
#: an inline style -- the geometry IS the information -- so a test needs a handle
#: on each that does not depend on document order.
MARKER_BAR_FILL = 'pf-bar-fill'
MARKER_BAR_NOTCH = 'pf-bar-notch'
#: The per-label SYMBOL-SHARE total bar and the UNALLOCATED bar. Same track, same
#: fill, same notch, same builder as the label header bar above -- three markers
#: only because a test has to be able to say WHICH bar it is reading.
MARKER_SYMBOL_BAR_ROW = 'pf-symbol-bar-row'
MARKER_SYMBOL_BAR_FILL = 'pf-symbol-bar-fill'
MARKER_SYMBOL_BAR_NOTCH = 'pf-symbol-bar-notch'
#: The reserve card's ALLOCATION bar -- it fills with what is allocated and
#: leaves the reserve as the gap at the right-hand end. Named for the card it
#: lives in rather than for the fill, because the card is what a test looks for.
MARKER_RESERVE_BAR_ROW = 'pf-reserve-bar-row'
MARKER_RESERVE_BAR_FILL = 'pf-reserve-bar-fill'
MARKER_RESERVE_BAR_NOTCH = 'pf-reserve-bar-notch'
#: The whole label header row, so a test can assert on the row rather than on a
#: count of everything that happens to share a style.
MARKER_BAR_ROW = 'pf-bar-row'
#: The label row's "last N%" and unrealised-P&L captions, migrated off the Allocate
#: wizard's step 1. By marker: both are bare percentages/money on a row that
#: already carries four of each, so a text search could not say which cell it
#: found. They are SEPARATE elements rather than one caption because the P&L is the
#: only figure on the line whose sign carries a verdict -- so it is the only one
#: that can be coloured, and NiceGUI colours whole elements.
MARKER_LABEL_LAST = 'pf-label-last'
#: The toolbar's own CSS scope, and the height every control in it is pinned to.
#: 40px because that is what a `dense outlined` Quasar field wants once its
#: bottom-space reservation is gone -- pinning to the BUTTON's smaller natural height
#: instead would clip the select's floating label.
TOOLBAR_CLASS = 'pf-alloc-toolbar'
TOOLBAR_CONTROL_PX = 40

#: The Review button's own progress bar. Marked so a test can assert it exists, is
#: hidden at rest, and is the SAME element the latch drives.
MARKER_REVIEW_PROGRESS = 'pf-review-progress'
MARKER_LABEL_PNL = 'pf-label-pnl'
#: The fixed-width CELL holding the P&L caption. The caption is two elements now
#: -- the money with its price return, then the dividend-adjusted return -- because
#: the two carry OPPOSITE signs on exactly the rows worth reading (an income sleeve
#: down on price and up on total return) and one colour cannot say so.
#: MARKER_LABEL_PNL stays on the first, which is what every reader of "the P&L
#: text" means, and the cell keeps the width.
MARKER_LABEL_PNL_CELL = 'pf-label-pnl-cell'
MARKER_LABEL_PNL_DIV = 'pf-label-pnl-div'
#: The tag icon LEFT OF THE LABEL NAME. Marked because it is one ``ui.icon`` among
#: several on the row and its whole content is an inline colour -- and because the
#: user's complaint was precisely that it disagreed with the bar beside it.
MARKER_LABEL_ICON = 'pf-label-icon'
#: The chart icon among the header's controls (pencil, chart, info): opens the label growth simulator.
MARKER_LABEL_GROWTH_SIM = 'pf-label-growth-sim'
LABEL_GROWTH_SIM_TOOLTIP = ('Growth simulator: what an amount (default $10,000) put into this label YTD, 1, 3 or '
                            '5 years ago, split by its current shares, would be worth today')
#: The rebalance icon beside it, and the whole-account button under the label list: the rebalance tester.
MARKER_LABEL_REBAL_TEST = 'pf-label-rebal-test'
MARKER_ACCOUNT_REBAL_TEST = 'pf-account-rebal-test'
LABEL_REBAL_TEST_TOOLTIP = ('Rebalance tester: would rebalancing this label to its shares every 1, 3, 6 or 12 '
                            'months have beaten holding? A what-if; places no orders')
ACCOUNT_REBAL_TEST_LABEL = 'Rebalance tester'
#: Among an expanded label's controls: which money the symbol table's Target value / Target qty (and the change
#: under them) are measured against. Display only; kept per label for the page's life (``local_change``).
MARKER_CHANGE_SCOPE = 'pf-change-scope'
CHANGE_SCOPE_GLOBAL = 'global'
CHANGE_SCOPE_LOCAL = 'local'
CHANGE_SCOPE_OPTIONS = {CHANGE_SCOPE_GLOBAL: 'Global', CHANGE_SCOPE_LOCAL: 'Local'}
CHANGE_SCOPE_CAPTION = 'Change:'
CHANGE_SCOPE_TOOLTIP = ('Which money Target value, Target qty and the change under them are measured against. '
                        'Global: this label’s portfolio target — what Review and Submit would do. '
                        'Local: the money this label holds now, split by its shares — what Rebalance label '
                        'would do. Display only')
#: Among an expanded label's own buttons: rebalance THIS label only -- real orders, through the same dry run as
#: Review and Submit.
MARKER_LABEL_RUN = 'pf-label-run'
LABEL_RUN_BUTTON_LABEL = 'Rebalance label'
LABEL_RUN_TOOLTIP = ('Rebalance this label only: the money held in it now is re-split by its symbol shares. '
                     'Its portfolio target and the other labels are not touched. Opens the same order preview as '
                     'Review and Submit; nothing is ordered until you press Submit there')
LABEL_RUN_TITLE_FMT = "Rebalance label '{label}' only - dry run"
LABEL_RUN_GONE_FMT = "Label '{label}' is no longer managed - refresh the page"
ACCOUNT_REBAL_TEST_TOOLTIP = ('Would rebalancing the whole account (or one label) back to target every 1, 3, 6 or 12 '
                              'months have beaten holding? A what-if; places no orders')
#: The orange count beside that icon: symbols in the label whose share is 0% or
#: unset. Marked because its text is a bare integer that repeats all over the row.
MARKER_LABEL_ZERO_BADGE = 'pf-label-zero-badge'
#: The plain count AFTER the label's name: how many symbols the label holds.
#: Marked for the same reason as the badge above -- a bare integer on a row full
#: of them -- and kept apart from it because the two count different things and
#: only one of them is a complaint.
MARKER_LABEL_COUNT_BADGE = 'pf-label-count-badge'
#: The warning triangle beside it: this label's symbol weights do not total
#: 100% -- either short (advisory) or over (the same thing that blocks Submit).
#: A separate icon rather than folded into the zero-share badge because the two
#: questions are different ("which symbols get nothing" vs "does this label's
#: split even add up") and a label can have either without the other.
MARKER_LABEL_WEIGHT_WARNING = 'pf-label-weight-warning'
#: One preset colour chip. Bare divs whose entire content is a background colour.
MARKER_COLOR_SWATCH = 'pf-color-swatch'
#: The "no colour" chip, which is NOT a colour and therefore not one of the above.
MARKER_COLOR_CLEAR = 'pf-color-clear'
#: The custom-colour input.
MARKER_COLOR_CUSTOM = 'pf-color-custom'
#: The simulation control in the money card, and the banner it raises. Marked
#: separately: the switch can be ON with the banner missing only if the payload and
#: the control have gone out of step, which is the one failure that would let a
#: what-if page pass for the real one.
MARKER_SIM_TOGGLE = 'pf-sim-toggle'
MARKER_SIM_INPUT = 'pf-sim-input'
MARKER_SIM_BANNER = 'pf-sim-banner'
#: Deliberately loud, and it names BOTH halves: what is simulated and what is not.
SIM_BANNER_FMT = ('SIMULATION — base set to ${base:,.2f} instead of the measured '
                  # ``{real}`` arrives ALREADY formatted, because it is either money or
                  # the word "unknown" and only the caller knows which.
                  '{real}. The extra is simulated CASH: your positions are real '
                  'quantities at real prices and cannot be what-if\'d, so free buying '
                  'power is the figure that moves with the base. Review is disabled '
                  'until you switch this off.')
SIM_BANNER_NO_REAL = 'unknown'
SIM_TOGGLE_LABEL = 'Simulate base'
SIM_TOGGLE_TOOLTIP = ('Try an arbitrary account base and see how every target and '
                      'percentage would look. Display only — nothing is saved and no '
                      'order can be placed while it is on.')
SIM_REVIEW_BLOCKED = ('Review is disabled while the base is simulated: the plan would '
                      'solve against your REAL money while the page shows what-if '
                      'percentages.')
#: The summary stat-card row, and the reserve card that no longer sits inside it.
MARKER_SUMMARY_ROW = 'pf-summary-row'
MARKER_RESERVE_CARD = 'pf-reserve-card'
#: The MERGED money card -- managed value, account value and free buying power --
#: and each of its three figures. Marked because the card must be provable to exist
#: whatever the broker answered, and because "$0.00" and "unknown" both appear
#: elsewhere on the page, so a text search cannot say which line it found. Rendered
#: in the order ``summary_figures`` returns, which is the order they are read in.
MARKER_MONEY_CARD = 'pf-money-card'
MARKER_MONEY_FIGURE = 'pf-money-figure'
#: The label-total readout: a FILL BAR inside the "Managed labels" card, under the
#: count, so one card answers "how many labels" and "how much of the pool" at
#: once. It was briefly a card of its own beside that one. The DETAIL is marked
#: separately because its whole signal is its colour, which a text search cannot
#: read.
MARKER_TOTAL_BAR_ROW = 'pf-total-bar-row'
MARKER_TOTAL_BAR_FILL = 'pf-total-bar-fill'
MARKER_TOTAL_BAR_NOTCH = 'pf-total-bar-notch'
MARKER_TOTAL_BAR_DETAIL = 'pf-total-bar-detail'
#: The totals footer under the label list. Marked because the card above it now
#: opens with the same three words -- "Label targets total" -- so a text search
#: finds whichever the renderer drew first, which is the card.
MARKER_ALLOCATION_FOOTER = 'pf-allocation-footer'

# ---- the migrated button groups --------------------------------------------
#
# Located by MARKER and never by caption. "Even split" and "Load last" exist at
# BOTH scopes now -- once over the labels, once per label over its symbols -- so a
# caption match would find whichever the renderer happened to draw first, which is
# precisely the mis-aimed-write bug these markers make testable.

#: The per-label group, in the row that already held Fill 100% and Compare.
#:
#: There is no LABEL-LEVEL group any more. It carried Even split and Load last
#: over every label's target at once; the user asked for both to be per label
#: ("we don't need to have this globally"), so the row is gone. What went with it
#: is stated in ``even_split_label_targets``' docstring, which is kept for it.
MARKER_FILL_100 = 'pf-fill-100'
MARKER_EVEN_SPLIT_SYMBOLS = 'pf-even-split-symbols'
MARKER_FILL_REST_SYMBOLS = 'pf-fill-rest-symbols'
MARKER_LOAD_LAST_SYMBOLS = 'pf-load-last-symbols'
MARKER_LOAD_CURRENT_SYMBOLS = 'pf-load-current-symbols'
MARKER_WIPE_SYMBOLS = 'pf-wipe-symbols'
MARKER_FETCH_STATS = 'pf-fetch-stats'

#: The mini-bar track. Height and radius only -- the FILL's colour comes from the
#: label's own palette entry, which is what makes the bars tell labels apart.
BAR_TRACK_STYLE = ('position:relative;height:10px;border-radius:3px;'
                   'background:rgba(255,255,255,0.08);')
#: The target notch. White and 2px, i.e. deliberately not one of the palette hues:
#: it has to read against every fill colour, including the pale yellow.
BAR_NOTCH_STYLE = ('position:absolute;top:-3px;bottom:-3px;width:2px;'
                   'background:#FFFFFF;opacity:0.85;')

#: One preset colour chip. A circle of the colour ITSELF -- "Make a color picker
#: then": naming a colour is not showing it, and "Bluish green" beside "Vermillion"
#: told the user nothing about what either would look like.
COLOR_SWATCH_STYLE = ('width:20px;height:20px;border-radius:50%;cursor:pointer;'
                      'border:1px solid rgba(255,255,255,0.35);')
#: Quasar debounce (ms) on the custom-colour input. A colour picker emits a model
#: value on every pixel of a drag; without this each one is a SELECT + UPDATE +
#: commit on the event loop.
COLOR_DEBOUNCE_MS = 400


#: Layout classes for the cells a REPAINT re-classes, kept here because
#: ``element.classes(replace=...)`` replaces the WHOLE class list. The delta and
#: P&L cells were rendered with a width and then re-classed on every redraw with
#: colour classes only, which dropped the width on the first repaint; from then on
#: each cell was as wide as its own sentence ("on target" vs "under by 32.4pp
#: ($2,711.66)"), the row's fixed part differed per row, and the growing bar beside
#: it got a different share of what was left. That is why the tracks came out
#: ragged. Every repaint site now prefixes these, so the width survives.
#:
#: ``truncate`` is not decoration: a flex item's default ``min-width:auto`` lets it
#: grow past its own ``w-*`` to fit its content, and only a non-visible overflow
#: pins it. Without it the width class is advisory.
DELTA_CELL_CLASSES = 'w-56 shrink-0 truncate pf-b-delta '
#: Wide enough for the dividend clause: "P&L -50.20 (-4.27%, w/ div: +1.20%)"
#: is ~35 characters, and a truncated P&L would hide the half of the sentence
#: that was added because the other half misreads a distribution-paying holding.
PNL_CELL_CLASSES = 'w-72 shrink-0 truncate '
SYMBOL_DELTA_CELL_CLASSES = 'w-44 shrink-0 truncate '
RESERVE_DELTA_CELL_CLASSES = 'w-52 shrink-0 truncate '
#: The label header's bar. It GROWS -- the tracks stay equal because everything to
#: their right is pinned above, not because the bar itself is nailed down.
LABEL_BAR_CLASSES = 'flex-1 min-w-[120px] pf-b-bar'


def _render_mini_bar(*, fill_marker: str, notch_marker: str,
                     classes: str = 'flex-grow min-w-[80px]') -> Dict[str, Any]:
    """Draw ONE bar track and hand back its two positioned divs.

    THE bar component. Every bar on this page -- the label header's, the per-label
    symbol-share total, the unallocated row's -- is this function and is painted by
    ``_paint_mini_bar``, so they cannot drift into three visual languages. The two
    divs carry no content at all: the geometry IS the information, which is why
    they are marked rather than found by text.
    """
    with ui.element('div').classes(f'{classes} {BAR_TRACK_CLASS}').style(BAR_TRACK_STYLE):
        fill = ui.element('div').mark(fill_marker)
        notch = ui.element('div').mark(notch_marker)
    return {'fill': fill, 'notch': notch}


def _paint_mini_bar(widgets: Dict[str, Any], *, fraction: float,
                    notch_fraction: Optional[float], color: str) -> None:
    """Put one bar's geometry on screen. In place. THE only writer.

    A notch with nowhere to be is HIDDEN rather than parked at zero: a notch at 0%
    is a target of zero, which is a statement, and "there is no target to place"
    is not one.
    """
    widgets['fill'].style(replace=(
        f'position:absolute;left:0;top:0;bottom:0;border-radius:3px;'
        f'width:{fraction * 100.0:.2f}%;background:{color};'))
    if notch_fraction is None:
        widgets['notch'].set_visibility(False)
    else:
        widgets['notch'].set_visibility(True)
        widgets['notch'].style(
            replace=BAR_NOTCH_STYLE + f'left:{notch_fraction * 100.0:.2f}%;')


def _new_live_state(*, base_notional: Optional[float] = None,
                    available_buying_power: Optional[float] = None,
                    unallocated_pct: float = 0.0,
                    symbol_facts: Optional[Dict[str, Any]] = None,
                    symbol_stats: Optional[Dict[str, Any]] = None,
                    protection: Optional[Dict[str, Any]] = None,
                    exclusions: Optional[Dict[str, Any]] = None,
                    frozen: Optional[Dict[str, Any]] = None,
                    dividends_as_of: Optional[datetime] = None) -> Dict[str, Any]:
    """One render's mutable view of what is on screen. Not persisted anywhere.

    ``views`` is the ORDERED ``LabelView`` list and is the single source for every
    per-label number; an accepted edit mutates the view in place and the redraw
    reads it back. Keeping a parallel ``{label: target}`` dict beside it was the
    obvious alternative and is exactly how the header and the bar would come to
    disagree.
    """
    return {
        'base_notional': base_notional,
        'available_buying_power': available_buying_power,
        'unallocated_pct': float(unallocated_pct or 0.0),
        # {symbol: AccountSymbolFacts} for the ⓘ chips. A symbol the broker has never
        # described is ABSENT, and its row then draws no chips at all.
        'symbol_facts': symbol_facts or {},
        # {symbol: SymbolMarketStats} for the ⓘ tooltip; absent until the
        # background refresh has reached that symbol.
        'symbol_stats': symbol_stats or {},
        # The allocator TP/SL layer (see ``_load_protection_payload``).
        'protection': protection or {'supported': False, 'items': {}, 'quantities': {}},
        # {SYMBOL: AllocatorExclusion}: the operator's manual disables.
        'exclusions': {(k or '').strip().upper(): v for k, v in (exclusions or {}).items()},
        # {SYMBOL: AllocatorFrozen}: the operator's freezes (no orders, value fixed outside the maths).
        'frozen': {(k or '').strip().upper(): v for k, v in (frozen or {}).items()},
        # When the "w/ div" figures come from the STORED dividend copy, its fetch time (the P&L header says so);
        # None for a live read.
        'dividends_as_of': dividends_as_of,
        'views': [],            # ordered LabelView list, MUTATED on an accepted edit
        'view_by_label': {},
        'weights': {},          # label -> {symbol: effective weight %}
        'tables': {},           # label -> ui.table
        'captions': {},         # label -> [elements whose text IS the header line]
        'label_inputs': {},     # label -> the label's target ui.number
        'expansions': {},       # label -> ui.expansion
        'bars': {},             # label -> the mini-bar row's mutable elements
        'symbol_bars': {},      # label -> the symbol-share total bar's elements
        'reserve_bar': None,    # the unallocated row's bar
        'reserve_row': None,    # the "Unallocated (free buying power)" line
        'reserve_caption': None,
        'reserve_number': None,
        'reserve_slider': None,
        'total_bar': None,      # the label-total fill bar's mutable elements
        'footer': None,         # the totals line under the list
        # Labels whose symbol table shows the LOCAL change (``_apply_change_scope``). The page owns the
        # set and hands the same one to every redraw; a caller that passes none gets a fresh, empty one.
        'local_change': set(),
    }


def _register_view(live: Dict[str, Any], view) -> None:
    """Put one label's view into the registry, preserving render order."""
    if view.label not in live['view_by_label']:
        live['views'].append(view)
    live['view_by_label'][view.label] = view


def _label_targets(live: Dict[str, Any]) -> Dict[str, float]:
    """``{label: target_pct}`` as it stands right now. Derived, never stored twice."""
    return {v.label: float(v.target_pct or 0.0) for v in live['views']}


def _write_row_deltas(row: Dict[str, Any]) -> None:
    """Stamp one table row with its three live deltas, formatted and coloured. In place.

    ONE writer, called from the initial row build AND from every recalculation, so a
    delta can never be left describing a figure that has since moved. Formatting happens
    here rather than in the Quasar template because "which of these is unmeasurable" is
    a decision, and decisions do not belong in a cell slot -- the template only picks a
    colour and prints a string.

    The TARGET QUANTITY is written here too, for exactly that reason: it moves with
    the target value on every share edit, and the quantity delta printed under it is
    that same figure minus the held shares. Computing it anywhere else would be a
    second writer for a number this one already has to derive.
    """
    if row.get('excluded'):
        # OUTSIDE the managed money: nothing to move, so no change to print.
        for key in ('share_delta', 'value_delta', 'qty_delta'):
            row[key] = ''
        for key in ('share_delta_color', 'value_delta_color', 'qty_delta_color'):
            row[key] = delta_color(None)
        row['target_quantity'] = None
        return
    effective = row.get('eff_weight_pct')
    delta = symbol_delta(weight_pct=(row.get('weight_pct') if effective is None else effective),
                         pct_of_label=row.get('pct_of_label'),
                         target_value=row.get('target_value'),
                         current_value=row.get('current_value'),
                         quantity=row.get('quantity'),
                         price=row.get('price'),
                         cost_valued=row['cost_valued'])
    row['share_delta'] = format_delta(delta.share, suffix='pp')
    row['share_delta_color'] = delta_color(delta.share)
    row['value_delta'] = format_delta(delta.value)
    row['value_delta_color'] = delta_color(delta.value)
    # 4dp on the quantity: these are fractional-share accounts (the screenshot's own
    # rows hold 25.4595 and 3.7515), and 2dp would round a real change to +0.00.
    row['qty_delta'] = format_delta(delta.quantity, places=4)
    row['qty_delta_color'] = delta_color(delta.quantity)
    # The shares that target buys. ``None`` stays None all the way to the cell --
    # an unpriced row prints nothing rather than a 0 that claims a target of none.
    target_qty = symbol_target_quantity(target_value=row.get('target_value'),
                                        price=row.get('price'),
                                        current_value=row.get('current_value'),
                                        quantity=row.get('quantity'),
                                        cost_valued=row['cost_valued'])
    row['target_quantity'] = None if target_qty is None else round(target_qty, 4)


def _apply_change_scope(live: Dict[str, Any], label: str) -> None:
    """Point one label's Target value / Target qty, and the change under them, at GLOBAL or LOCAL money. In place.

    GLOBAL is ``row['target_value_global']``: the label's portfolio-target money times the share, the figure the
    row was built with and every recalculation refreshes. LOCAL is ``label_local_target_values``: the money the
    label HOLDS now times the share, i.e. what "Rebalance label" solves. Only ``target_value`` is swapped;
    ``_write_row_deltas`` then derives the quantity and both changes from it, as it does for every other writer.
    """
    table = live['tables'].get(label)
    if table is None:
        return
    local = label in live['local_change']
    values: Dict[str, Optional[float]] = {}
    if local:
        enabled = [row for row in table.rows if not row.get('excluded')]
        solved = effective_symbol_weights(live['weights'].get(label) or {}, live['exclusions'])
        values = label_local_target_values(
            {row['symbol']: solved.get(row['symbol']) for row in enabled if row['symbol'] in solved},
            {row['symbol']: row.get('current_value') for row in enabled},
            frozen={row['symbol'] for row in enabled if row.get('frozen')})
    for row in table.rows:
        if row.get('excluded'):
            continue
        if local:
            value = values.get(row['symbol'])
            row['target_value'] = None if value is None else round(value, 2)
        else:
            row['target_value'] = row.get('target_value_global')
        _write_row_deltas(row)
    table.update()


def _set_change_scope(live: Dict[str, Any], label: str, scope: Any) -> None:
    """The toggle's handler: remember the label's choice (in the page-owned set) and redraw its figures."""
    if scope == CHANGE_SCOPE_LOCAL:
        live['local_change'].add(label)
    else:
        live['local_change'].discard(label)
    _apply_change_scope(live, label)


def _apply_symbol_figures(live: Dict[str, Any], label: str) -> None:
    """Rewrite one label's Share-of-label % and Target value cells. In place.

    It walks every row, and after the no-recalc change that is not the same thing as
    MOVING every row. The cells are written from ``live['weights'][label]``, and an
    accepted symbol edit now mutates exactly the one key it edited -- so a sibling's
    cell is rewritten with the number it already had. What still legitimately moves
    all of them is a LABEL TARGET or the RESERVE, which re-bases every row's money;
    those two come through here as well, and that is why the loop is over the set
    rather than over the edited symbol.
    """
    table = live['tables'].get(label)
    if table is None:
        return
    view = live['view_by_label'].get(label)
    weights = live['weights'].get(label) or {}
    # The stored shares are what the boxes hold; the SOLVED shares are the enabled symbols' ones
    # scaled over the excluded symbols' (see ``effective_symbol_weights``).
    effective = effective_symbol_weights(weights, live['exclusions'])
    values = symbol_target_values(
        effective, label_target_pct=(float(view.target_pct or 0.0) if view else 0.0),
        base_notional=live['base_notional'], unallocated_pct=live['unallocated_pct'])
    for row in table.rows:
        symbol = row['symbol']
        if symbol not in weights:
            continue
        row['weight_pct'] = round(float(weights[symbol]), 2)
        scaled = effective.get(symbol)
        row['eff_weight_pct'] = (None if (scaled is None or abs(scaled - weights[symbol]) < 0.005)
                                 else scaled)
        row['eff_weight'] = protect_view.effective_weight_text(weights[symbol], row['eff_weight_pct'])
        value = values.get(symbol)
        row['target_value'] = None if value is None else round(value, 2)
        # Kept beside it: what the Global / Local toggle switches BACK to.
        row['target_value_global'] = row['target_value']
        # The live deltas, recomputed from the SAME two numbers the cells above were
        # just written from, so the figure and the change beside it cannot disagree.
        _write_row_deltas(row)
    if label in live['local_change']:
        # The label is showing its LOCAL change: the shares just moved, so its local targets did too.
        _apply_change_scope(live, label)
    table.update()
    # The label's own share-of-100 bar, from the SAME map the cells were written
    # from -- so the picture and the column cannot disagree about the total.
    _apply_symbol_bar(live, label)
    # ...and the count of symbols left at zero, which IS moved by a symbol edit
    # even though nothing else on the label header is. Its own writer, so this
    # path and ``_apply_bars`` cannot drift apart.
    _apply_zero_badge(live, label)
    # ...and whether the split still adds to 100% at all -- the other thing a
    # symbol edit changes that the label bars do not.
    _apply_symbol_weight_warning(live, label)


#: What a second press is told while the first is still solving. An 'info', not a
#: warning: the user did nothing wrong, the answer is simply not back yet.
REVIEW_BUSY_NOTICE = 'Still solving the plan against the broker — one moment'


class ClickLatch:
    """ONE in-flight run of a button's handler, and the button that shows it.

    The dry-run solve is a broker round trip -- positions, bulk quotes, per-symbol
    margin, a precheck order per buy -- and NiceGUI dispatches every click as its
    own task (``nicegui/events.py``: ``handle_event`` schedules the coroutine and
    returns at once). So a slow solve left the button live and a second press
    started a SECOND flow: two dry runs stacked, each with its own Submit, and the
    one underneath solved against positions the one on top was about to change.
    Reported from live use -- "clicking review here is not instant. So I click
    twice then screens opens twice".

    TWO defences, because either alone leaves a hole. The button is DISABLED and
    shows Quasar's spinner, which is also the honest answer to "is anything
    happening?"; and the flag refuses a call that arrives anyway -- a queued
    click, a keyboard activation, a stale client. The flag is what makes the
    refusal true rather than merely unlikely.

    Released in a ``finally``: a latch a failure does not release is a button that
    never works again. Deliberately NOT one-shot, unlike the dry run's own submit
    latch -- that one guards orders already sent, this one guards a solve that
    ordered nothing, and the user must be able to press it again.

    ``progress`` is an optional bar shown for the run's duration. It is
    INDETERMINATE and that is not a shortcut: the solve is a broker round trip whose
    length is set by how many buys need prechecking, and a bar that invented a
    percentage would be a lie told smoothly. What the user asked for is the answer to
    "is it doing something" -- the spinner inside the button says that but sits where
    the label was, so it reads as the button having gone blank.
    """

    def __init__(self, busy_notice: str, button=None, progress=None):
        self.busy_notice = busy_notice
        self.button = button
        self.progress = progress
        self.busy = False

    async def run(self, factory) -> bool:
        """Await ``factory()`` unless a run is already in flight. Returns whether
        this call ran -- so a caller can tell "done" from "refused"."""
        if self.busy:
            logger.debug(f"ClickLatch: refused a re-entrant press ({self.busy_notice})")
            ui.notify(self.busy_notice, type='info')
            return False
        self.busy = True
        if self.button is not None:
            self.button.set_enabled(False)
            # `loading` REPLACES the button's content with a spinner -- label, icon and
            # any child it holds. With a progress bar living inside the button that
            # swallowed the bar whole, which is why the button showed a spinner and no
            # progress at all. Where there IS a bar the bar is the better affordance
            # anyway: it keeps the label readable and says how far along the work is,
            # which a spinner cannot. The spinner stays for a latch with no bar.
            if self.progress is None:
                self.button.props('loading')
        if self.progress is not None:
            # Back to empty AND back to sweeping: a bar that opens at the last run's
            # 100% reads as "already finished", and one left determinate at 0 draws
            # nothing at all until the first symbol lands.
            self.progress.set_value(0.0)
            self.progress.props('indeterminate')
            self.progress.set_visibility(True)
        try:
            await factory()
        finally:
            # Both restored in the finally, for the same reason the latch is: a bar
            # left running after a failed solve says the page is still working on
            # something it abandoned.
            self.busy = False
            if self.progress is not None:
                self.progress.set_visibility(False)
            if self.button is not None:
                if self.progress is None:
                    self.button.props(remove='loading')
                self.button.set_enabled(True)
        return True


def _apply_zero_badge(live: Dict[str, Any], label: str) -> None:
    """Restate one label's zero-share badge: how many of its symbols get NOTHING.

    ONE writer, called from two places on purpose. ``_apply_bars`` covers every
    change that moves the label rows (a target, the reserve, a reload); a SYMBOL
    share edit deliberately does not go through there -- the label bars must not
    move for it -- and the badge is the one thing on the row that such an edit
    does change. Typing 0 into the last funded symbol has to raise the badge
    without a reload, or the row goes on looking healthy while the plan sells the
    position out.

    Read from ``live['weights']``, the SAME map the Share-of-label column is
    written from, so the badge and the column cannot disagree about which rows sit
    at zero. Hidden rather than zeroed when every symbol has a share: an orange 0
    beside a healthy label is the noise that makes a real badge easy to miss.
    """
    widgets = live['bars'].get(label)
    if not widgets:
        return
    badge = widgets.get('zero_badge')
    if badge is None:
        return
    view = live['view_by_label'].get(label)
    members = [row.symbol for row in view.rows] if view is not None else []
    zeroes = count_zero_share_symbols(members, live['weights'].get(label))
    badge.set_text(str(zeroes))
    badge.set_visibility(zeroes > 0)
    tooltip = widgets.get('zero_tooltip')
    if tooltip is not None:
        tooltip.set_text(ZERO_SHARE_BADGE_TOOLTIP_FMT.format(
            count=zeroes, total=len(members), label=label))


def _apply_symbol_weight_warning(live: Dict[str, Any], label: str) -> None:
    """Restate one label's weight-total warning icon: does the symbol split add
    to 100%?

    Same dual-call-site reasoning as ``_apply_zero_badge`` right above -- a
    symbol-share edit changes this label's TOTAL just as much as it changes
    which symbols sit at zero, and the label bars still must not move for it.

    Reuses the engine's OWN ``validate_symbol_weights`` rather than
    re-deriving the 100% check here, so the icon's tooltip can never drift from
    what the submit gate (``AllocationWizard._target_block`` /
    ``run_allocation``) actually enforces: an OVER split still blocks Submit
    (``ERROR_SYMBOL_OVER_FMT``) and an UNDER split is advisory only
    (``WARNING_SYMBOL_UNDER_FMT``, 2026-09-05) -- a shortfall just leaves part
    of THIS label's own money undeployed, which is worth showing and not worth
    refusing Submit over. Both render the SAME icon here: the icon says "look at
    this", the tooltip -- in the engine's own words -- says whether Submit will
    actually be refused.

    A symbol with no live weight at all (unmeasurable, or genuinely not in the
    map yet) is silently excluded, exactly as ``symbol_total_bar`` already
    excludes it from the SAME sum inside the expanded body -- the two indicators
    must read the same total or one of them is lying.
    """
    widgets = live['bars'].get(label)
    if not widgets:
        return
    icon = widgets.get('weight_warning')
    if icon is None:
        return
    weights = live['weights'].get(label) or {}
    target = LabelTarget(label=label, target_pct=0.0,
                         symbols=[SymbolTarget(symbol=s, weight_pct=w)
                                 for s, w in weights.items()])
    messages = validate_symbol_weights(target)
    icon.set_visibility(bool(messages))
    tooltip = widgets.get('weight_warning_tooltip')
    if tooltip is not None:
        tooltip.set_text(' '.join(messages))


def _apply_bars(live: Dict[str, Any]) -> None:
    """Redraw every mini-bar, header line and status word. In place.

    ALL of them, on any change, because the track's scale spans the whole page: one
    label's target rising can move the notch and the fill of every other row. A
    per-row update would leave the rest measured against a scale that no longer
    exists, which is the same class of defect as a notch drawn on its own scale.
    """
    bars = build_label_bars(live['views'], base_notional=live['base_notional'],
                            unallocated_pct=live['unallocated_pct'])
    for bar in bars:
        widgets = live['bars'].get(bar.label)
        if widgets is None:
            continue
        _paint_mini_bar(widgets, fraction=bar.bar_fraction,
                        notch_fraction=bar.notch_fraction, color=bar.color)
        # The tag icon is retinted HERE, in the same loop and from the same
        # ``bar.color``, rather than at render time from ``view.color``. That is
        # what makes "the label icon left to the title" and the bar incapable of
        # disagreeing: there is one value and one writer, so a recolour cannot
        # reach one of them and miss the other.
        icon = widgets.get('icon')
        if icon is not None:
            # INLINE ``!important``, and it is load-bearing rather than habit.
            # ``styles.css`` carries ``.q-expansion-item .q-icon { color: #a0aec0
            # !important }``; this icon sits in the expansion HEADER, and a
            # stylesheet ``!important`` beats a plain inline style. Without this
            # the icon renders grey beside a correctly coloured bar -- reported
            # twice, and invisible to every Python test because the element
            # carried the right value the whole time.
            icon.style(replace=important_color_style(bar.color))
        _apply_zero_badge(live, bar.label)
        _apply_symbol_weight_warning(live, bar.label)
        widgets['value'].set_text(f'${bar.current_value:,.2f}')
        # Every string below is the PURE layer's, not this module's: the
        # denominator rule, the "(real N%)" parenthetical and the over/under
        # sentence are decisions, and decisions do not live in the renderer.
        widgets['pct'].set_text(bar.current_text)
        widgets['target'].set_text(bar.target_text)
        widgets['delta'].set_text(bar.delta_text)
        # The CLASS stays -- it is what the DOM reads as and what several tests
        # locate this by -- but the inline colour is what paints. Orange for
        # "over by" at any distance and for an "under by" that has left the target
        # band; the figures are handed over so ``label_status_color`` can ask the
        # BAR's own predicate rather than carry a second copy of the threshold.
        widgets['delta'].classes(
            replace=DELTA_CELL_CLASSES + 'text-xs ' + LABEL_STATUS_CLASSES[bar.status])
        widgets['delta'].style(replace=important_color_style(
            label_status_color(bar.status, value_pct=bar.current_pct,
                               target_pct=bar.target_pct)))
        # Neither of these moves on a keystroke -- the previous generation only
        # advances on a run, and the P&L is measured off the positions and quotes
        # this render opened with. They are rewritten in the same loop anyway, so
        # nothing has to remember which of the row's figures are live.
        widgets['last'].set_text(bar.last_text)
        # head + dividend + tail is EXACTLY ``bar.pnl_text``; the engine's
        # ``split_unrealised_pnl`` guarantees it, so only the COLOURING is split.
        head, dividend, tail = format_pnl_caption_parts(bar.pnl)
        widgets['pnl'].set_text(head)
        # 'truncate', not PNL_CELL_CLASSES: the w-72 now lives on the CELL around
        # both halves. Left on this label it would fill the cell by itself and
        # push the dividend half out of sight -- which is the whole point of the
        # split, silently undone.
        widgets['pnl'].classes(replace='truncate ' + pnl_classes(bar.pnl))
        # Green up, red down, neutral inside the epsilon band -- and painted, not
        # merely classed, for the reason above.
        widgets['pnl'].style(replace=important_color_style(pnl_color(bar.pnl)))
        # The dividend half by ITS OWN sign. Blank and unstyled when there is none, so
        # a row with no dividend figure draws exactly what it drew before.
        widgets['pnl_div'].set_text('' if dividend is None else dividend + tail)
        widgets['pnl_div'].classes(
            replace='truncate ' + ('' if dividend is None else pnl_div_classes(bar.pnl)))
        widgets['pnl_div'].style(
            replace='' if dividend is None else important_color_style(pnl_div_color(bar.pnl)))
        widgets['tooltip'].set_text(format_label_target_tooltip(
            target_pct=bar.target_pct, base_notional=live['base_notional'],
            unallocated_pct=live['unallocated_pct']))
        for element in live['captions'].get(bar.label, []):
            element.set_text(format_label_header(
                label=bar.label,
                current_value=live['view_by_label'][bar.label].current_value,
                target_pct=bar.target_pct,
                pct_of_investable=bar.current_pct,
                pct_of_total=live['view_by_label'][bar.label].pct_of_total,
                delta_text=bar.delta_text,
                unallocated_pct=live['unallocated_pct']))


def _apply_symbol_bar(live: Dict[str, Any], label: str) -> None:
    """Redraw ONE label's symbol-share total bar. In place.

    Scoped to the label, and that scope is the whole point: this is the sum of the
    shares INSIDE it, against their own 100. Summing across labels, or reading the
    label's share of the portfolio here, would be answering the question the panel
    header above already answers -- on a different denominator.

    Like every other live figure on this page it only REDRAWS. It moves no share
    and it solves nothing.
    """
    widgets = live['symbol_bars'].get(label)
    if widgets is None:
        return
    bar = symbol_total_bar(live['weights'].get(label) or {})
    _paint_mini_bar(widgets, fraction=bar.fraction,
                    notch_fraction=bar.notch_fraction, color=widgets['color'])
    widgets['pct'].set_text(bar.current_text)
    widgets['delta'].set_text(bar.delta_text)
    widgets['delta'].classes(
        replace=SYMBOL_DELTA_CELL_CLASSES + 'text-xs ' + LABEL_STATUS_CLASSES[bar.status])
    # PAINTED, like the label row's delta and the reserve row's -- and this one was
    # the odd bar out: it wore the status class and nothing painted it, so its
    # verdict rendered in plain white while the two identical readouts either side
    # of it were coloured.
    widgets['delta'].style(replace=important_color_style(
        label_status_color(bar.status, value_pct=bar.current_pct,
                           target_pct=bar.target_pct)))


def _apply_reserve_row(live: Dict[str, Any]) -> None:
    """The reserve card's money line. In place.

    ``format_reserve_row`` returns ``None`` when there is no base to divide by --
    a brand-new or fully-withdrawn account -- and the line is then left empty
    rather than filled with a share of a number nobody has.
    """
    if live['reserve_row'] is None:
        return
    text = format_reserve_row(base_notional=live['base_notional'],
                              available_buying_power=live['available_buying_power'],
                              unallocated_pct=live['unallocated_pct'])
    live['reserve_row'].set_text(text or '')


def _apply_reserve_bar(live: Dict[str, Any]) -> None:
    """Redraw the unallocated row's bar. In place.

    It fills with what is ALLOCATED and leaves the reserve as the gap at the right
    -- and the target tick is inverted with it, so a 10% reserve target sits at 90%
    along. Both come off ``allocation_bar``, which reads the same
    ``unallocated_row`` the sentence beside it prints, so the picture and the words
    cannot disagree.
    """
    widgets = live['reserve_bar']
    if widgets is None:
        return
    bar = allocation_bar(base_notional=live['base_notional'],
                         available_buying_power=live['available_buying_power'],
                         unallocated_pct=live['unallocated_pct'])
    if bar is None:
        return
    # GREEN inside the band, YELLOW out -- the same ``band_color`` the label-total
    # bar asks, against this bar's own target. "Above target, or more than 20
    # points below it" is one rule at two scopes; two copies would drift, and
    # these two bars sit on one screen where that would be unexplainable.
    _paint_mini_bar(widgets, fraction=bar.fraction,
                    notch_fraction=bar.notch_fraction,
                    color=band_color(bar.current_pct, bar.target_pct))
    widgets['pct'].set_text(bar.current_text)
    widgets['target'].set_text(bar.target_text)
    widgets['delta'].set_text(bar.delta_text)
    widgets['delta'].classes(
        replace=RESERVE_DELTA_CELL_CLASSES + 'text-xs ' + LABEL_STATUS_CLASSES[bar.status])
    # The SAME two figures the fill above was just coloured from, so the sentence
    # and the bar cannot disagree: this text goes orange in the same step the
    # track goes yellow.
    widgets['delta'].style(replace=important_color_style(
        label_status_color(bar.status, value_pct=bar.current_pct,
                           target_pct=bar.target_pct)))


def _apply_total_notice(live: Dict[str, Any]) -> None:
    """Refresh the label-total CARD and the totals footer.

    This is the page's own over/under-100 check -- no dry run needed, exactly as in
    the wizard's step 1. Both readouts come from the same targets through the same
    ``judge_label_total``, so they cannot say different things.

    REAL TIME, and only that. It rewrites what is DISPLAYED; it moves no target, it
    solves nothing and it writes nothing. Auto-recalculation was rejected outright
    earlier in this project and a redraw that quietly rebalanced the siblings to
    make the total come out at 100 would be exactly it, wearing a card.
    """
    targets = _label_targets(live)
    widgets = live['total_bar']
    if widgets is not None:
        decided = label_total_readout(targets)
        # The SAME band rule as the reserve bar, against a target of 100: green
        # from 80 to 100 inclusive, yellow outside. ``decided.severity`` is driven
        # by that same predicate, so the bar's colour and the sentence under it
        # cannot disagree.
        _paint_mini_bar(widgets, fraction=decided.bar.fraction,
                        notch_fraction=decided.bar.notch_fraction,
                        color=band_color(decided.bar.current_pct,
                                         decided.bar.target_pct))
        widgets['value'].set_text(decided.text)
        widgets['detail'].set_text(decided.detail)
        widgets['detail'].classes(replace=LABEL_TOTAL_CLASSES[decided.severity])
        widgets['detail'].style(replace=important_color_style(
            LABEL_TOTAL_COLORS[decided.severity]))
    footer = live['footer']
    if footer is not None:
        text, severity = format_allocation_footer(targets, live['unallocated_pct'])
        footer.set_text(text)
        footer.classes(replace=FOOTER_CLASSES[severity])
        # ADDED, not ``replace=``: the footer also carries ``TABULAR_NUMS``, and
        # wiping that would unalign the percentages it exists to line up. Every
        # severity has a colour (including 'ok') precisely because this is
        # rewritten in place -- an omitted declaration would leave the previous
        # severity's orange behind when the total comes back to 100.
        footer.style(important_color_style(LABEL_TOTAL_COLORS[severity]))


def _apply_page_figures(live: Dict[str, Any]) -> None:
    """Everything derived, redrawn: bars, headers, every table, both totals.

    ONE entry point for the two edits whose blast radius is the whole page -- a
    label target (it moves the shared bar scale and both totals) and the reserve
    (it re-bases every target). A symbol weight is the cheap case and keeps its own
    ``_apply_symbol_figures``.
    """
    _apply_bars(live)
    for label in list(live['view_by_label']):
        _apply_symbol_figures(live, label)
    _apply_total_notice(live)


def _apply_reserve(live: Dict[str, Any]) -> None:
    """The reserve moved: redraw its own two lines and EVERYTHING it re-bases.

    Raising the reserve shrinks ``investable_notional``, so every label's target
    money, every symbol's share of it, every notch and every status word move with
    it. That is the entire reason the control is worth having on this page.
    """
    if live['reserve_caption'] is not None:
        live['reserve_caption'].set_text(
            format_reserve_caption(live['base_notional'], live['unallocated_pct']))
    _apply_reserve_row(live)
    _apply_reserve_bar(live)
    _apply_page_figures(live)


def _revert_symbol_cell(live: Dict[str, Any], label: str, symbol: str) -> None:
    """Put a REFUSED target cell back to the stored number.

    The cell is a Quasar ``q-input`` bound to ``props.value``; leaving the row data
    alone leaves the typed text in the DOM, because Vue's watcher only fires when
    the bound value CHANGES. So the row carries a ``weight_key`` that the template
    uses as the input's ``:key`` -- bumping it remounts the input from the row data.

    A rejected edit must never leave a number on screen the database does not have.
    That is the same defect ("a plausible-looking number that means nothing") this
    whole feature exists to remove.
    """
    table = live['tables'].get(label)
    if table is None:
        return
    for row in table.rows:
        if row['symbol'] == symbol:
            row['weight_key'] = int(row.get('weight_key', 0)) + 1
    table.update()


def _restore_value(widget, value) -> None:
    """Put a plain ``ui.number`` / ``ui.slider`` back, tolerating an absent widget.

    The write-back fires the widget's own change handler; every handler here starts
    with a compare-against-stored and returns on a match, so the echo is a no-op.
    That is the same guard ``_set_mode`` uses for the valuation selector.
    """
    if widget is not None:
        widget.set_value(value)


def _write_symbol_weight(account_id: int, label: str, symbol: str,
                         weight_pct: float) -> bool:
    """Persist ONE symbol's target weight. Blocking; False when it is STALE.

    Returns False -- a refusal -- when the label is no longer managed. A page
    rendered before the label was unmanaged (in the picker, in another tab, by an
    account switch) still has its table on screen, and ``set_symbol_weight`` creates
    rows unconditionally, so typing in it would leave an orphan allocation row under
    a label the account does not manage. Same guard, same reason, as
    ``_write_label_comment``.

    It NO LONGER READS THE LABEL'S MAP BACK, and that is the whole of the no-recalc
    change. ``get_symbol_weights`` shares whatever is left of 100 among the symbols
    with no stored row, so re-reading it after a write moved every sibling on screen
    -- the user edited one number and the rest of the row rearranged itself. The
    caller now patches the one key it changed and the siblings keep the values they
    are showing. "Fill 100%" is the deliberate way to put the set back to 100.

    ``comment`` is deliberately NOT passed: ``None`` leaves it alone, and a ``''``
    here would wipe the symbol's note on every accepted keystroke.
    """
    if label not in {row.label for row in get_managed_labels(account_id)}:
        return False
    set_symbol_weight(account_id, label, symbol, weight_pct=float(weight_pct))
    return True


async def _save_symbol_weight(account_id: int, live: Dict[str, Any], label: str,
                              symbol: str, raw, label_symbols: List[str]) -> None:
    """One TARGET % cell. Validate, persist, then redraw THIS SYMBOL's figures.

    ``label_symbols`` is kept in the signature although the write no longer needs
    it: the table's event wiring passes it, and it is what the caller would need
    again the moment anything here has to reason about the label's whole set.
    """
    edit = validate_symbol_weight_edit(label=label, symbol=symbol, raw=raw)
    if not edit.accepted:
        ui.notify(edit.message, type='warning')
        _revert_symbol_cell(live, label, symbol)
        return
    try:
        saved = await asyncio.to_thread(_write_symbol_weight, account_id, label,
                                        symbol, edit.value)
    except Exception as e:
        logger.error(f"Saving target for {label}/{symbol} failed: {e}", exc_info=True)
        ui.notify(f'Could not save target: {e}', type='negative')
        _revert_symbol_cell(live, label, symbol)
        return
    if not saved:
        logger.warning(f"Target for '{label}'/{symbol} ignored: the label is no longer "
                       f"managed by account {account_id}")
        ui.notify(f"'{label}' is no longer managed — refresh the page", type='warning')
        _revert_symbol_cell(live, label, symbol)
        return
    # ONE key. The live map is the page's only record of what the row is showing,
    # and it is also what "Fill 100%" reads -- so patching exactly the edited symbol
    # is both "do not change other numbers" and the guarantee that the button sees
    # the set the user is actually looking at.
    live['weights'].setdefault(label, {})[symbol] = float(edit.value)
    _apply_symbol_figures(live, label)


def _write_symbol_weights(account_id: int, label: str, weights) -> bool:
    """Persist a whole label's symbol weights. Blocking; False when it is STALE.

    The "Fill 100%" writer, guarded exactly as ``_write_symbol_weight`` is and for
    the same reason. It writes EVERY symbol in the map rather than only the ones
    whose value changed: a fill's whole promise is that the stored set totals 100,
    and leaving a symbol un-stored would leave it resolving to the even-split default
    again -- which is the recalculation this feature exists to remove.
    """
    if label not in {row.label for row in get_managed_labels(account_id)}:
        return False
    for symbol, pct in (weights or {}).items():
        set_symbol_weight(account_id, label, symbol, weight_pct=float(pct))
    return True


def _symbol_values(live: Dict[str, Any], label: str) -> Dict[str, float]:
    """``{symbol: current value}`` for one label, off the rendered view.

    The SAME figures the table's "Current value" column shows, so "Load current"
    cannot load something the user is not looking at.
    """
    view = live['view_by_label'].get(label)
    if view is None:
        return {}
    return {row.symbol: row.current_value for row in view.rows}


def _unmeasurable_symbols(live: Dict[str, Any], label: str) -> List[str]:
    """The label's members whose value could not be measured at all.

    Read off ``SymbolRow.measurable`` and NOT off ``weight_source``. A saved target
    wins over the default, so a saved row whose price is missing reports
    ``WEIGHT_SOURCE_SAVED`` and would look perfectly measurable -- and "Load
    current" would then restate every share in the label against a total nobody
    knows. Measurability is a fact about the HOLDING, not about where its target
    came from.
    """
    view = live['view_by_label'].get(label)
    if view is None:
        return []
    return [row.symbol for row in view.rows if not row.measurable]


def _previous_symbol_weights(live: Dict[str, Any], label: str):
    """``{symbol: previous_weight_pct}`` for one label -- what "Load last" reads.

    Off the rendered ``LabelView``, which carried it straight from
    ``get_previous_symbol_weights``. That is a SEPARATE read from
    ``get_symbol_weights``: this one leaves an absent row at ``None`` rather than
    filling it with the even-split default, because there is no default for a share
    nobody has ever allocated with.
    """
    view = live['view_by_label'].get(label)
    if view is None:
        return {}
    return {row.symbol: row.previous_weight_pct for row in view.rows}


async def _run_symbol_weights_button(account_id: int, live: Dict[str, Any],
                                     label: str, result, *, what: str) -> None:
    """Persist and draw one decided per-label press. THE handler, for all five.

    ``result`` is a ``WeightsUpdate`` (or the identically shaped ``FillToHundred``)
    from the pure layer, which has already decided what the new set is and what to
    say when there is nothing to do. ``what`` names the action in the log line only.

    The live map is replaced WHOLESALE and ``_apply_symbol_figures`` reads it back,
    so the cells on screen and the rows in the database are written from one value.
    """
    if not result.changed:
        # Said out loud. A button that does nothing when pressed is
        # indistinguishable from a broken one.
        ui.notify(result.message, type='info')
        return
    try:
        saved = await asyncio.to_thread(_write_symbol_weights, account_id, label,
                                        result.weights)
    except Exception as e:
        logger.error(f"{what} for '{label}' failed: {e}", exc_info=True)
        ui.notify(f'Could not save: {e}', type='negative')
        return
    if not saved:
        logger.warning(f"{what} for '{label}' ignored: the label is no longer "
                       f"managed by account {account_id}")
        ui.notify(f"'{label}' is no longer managed — refresh the page", type='warning')
        return
    live['weights'][label] = dict(result.weights)
    _apply_symbol_figures(live, label)
    ui.notify(result.message, type='positive')


async def _fill_label_to_100(account_id: int, live: Dict[str, Any],
                             label: str) -> None:
    """The per-label "Fill 100%" button. Every decision is in the pure layer.

    Reads ``live['weights'][label]`` -- the same map ``_save_symbol_weight`` patches
    one key of -- and never the store. That is what makes the button and the
    no-recalc rule agree about which symbols are empty: they are looking at the same
    numbers the user is.
    """
    await _run_symbol_weights_button(
        account_id, live, label,
        fill_label_to_100(label, live['weights'].get(label) or {}),
        what='Fill 100%')


async def _fetch_label_stats(label: str, symbols, refresh) -> None:
    """Fetch the yield and 1Y/3Y total return for ONE label's symbols, then redraw.

    The page already tops these up in the background on every refresh, but that
    pass is capped at ``STATS_REFRESH_BATCH`` symbols and works through the whole
    account -- so on 76 managed symbols a particular label can read "not fetched
    yet" for several refreshes running. This button asks for the ones actually in
    front of the user, ALL of them, and waits for the answer.

    Off the event loop (``asyncio.to_thread``) because the provider needs several
    REST calls per symbol: run inline, a twenty-symbol label would freeze every
    other browser tab this server is serving.

    It reports what happened in all four cases -- nothing to fetch, fetched,
    partially fetched, and fetched NOTHING although work was due. The last is the
    one worth the noise: ``refresh_symbol_stats`` returns 0 both when there was
    nothing to do and when the provider refused (no API key, a failed call), and a
    button that renders those two identically is a button that lies about a
    misconfiguration.
    """
    from ba2_common.core.symbol_stats import stale_symbols

    wanted = sorted({(sym or '').strip().upper() for sym in (symbols or [])
                     if (sym or '').strip()})
    if not wanted:
        ui.notify(f"'{label}' has no symbols to fetch", type='warning')
        return
    try:
        # WHAT IS DUE, computed here rather than left to the service, so that "all
        # of these were fetched within the last 12 hours" can be SAID instead of
        # being indistinguishable from a failure.
        due = await asyncio.to_thread(stale_symbols, wanted)
    except Exception as e:
        logger.error(f"Could not read the symbol-stats cache for '{label}': {e}",
                     exc_info=True)
        ui.notify(f'Could not read the cached figures: {e}', type='negative')
        return
    if not due:
        ui.notify(f"Every symbol in '{label}' was already fetched within the last "
                  f"12 hours", type='info')
        await refresh()
        return

    ui.notify(f"Fetching yield and total return for {len(due)} symbol(s) in "
              f"'{label}' — this takes a few seconds each")
    try:
        # ``limit`` is the WHOLE label, not the background pass's batch: the user
        # asked for this label, and half of it is not an answer.
        written = await asyncio.to_thread(svc.refresh_symbol_stats, due,
                                          limit=len(due))
    except Exception as e:
        logger.error(f"Symbol stats fetch failed for '{label}': {e}", exc_info=True)
        ui.notify(f'Fetch failed: {e}', type='negative')
        return
    if not written:
        ui.notify(f"Fetched nothing for '{label}' — check the FMP API key and the "
                  f"log", type='negative')
    elif written < len(due):
        ui.notify(f"Fetched {written} of {len(due)} symbol(s) in '{label}'",
                  type='warning')
    else:
        ui.notify(f"Fetched {written} symbol(s) in '{label}'", type='positive')
    await refresh()


# ---------------------------------------------------------------------------
# THE PER-LABEL BUTTON GROUP -- migrated off the wizard's step 2
#
# All four read ``live['weights'][label]``, the SAME map the inline edit patches
# one key of, and never the store: a button blind to the edit the user just made
# would contradict the number they are looking at. All four are scoped to ONE
# label -- ``lbl=view.label`` is captured at the call site -- because the shares
# inside a label divide that label's money and nothing else's.
# ---------------------------------------------------------------------------

async def _even_split_symbols(account_id: int, live: Dict[str, Any],
                              label: str) -> None:
    """Give every symbol in ONE label an equal share of that label's 100%."""
    await _run_symbol_weights_button(
        account_id, live, label,
        even_split_symbol_shares(label, live['weights'].get(label) or {}),
        what='Even split')


async def _fill_rest_symbols(account_id: int, live: Dict[str, Any],
                             label: str) -> None:
    """Share what is left of ONE label's 100% across the symbols still at zero.

    NOT ``Fill 100%``: this one never scales, so a weight the user typed survives
    exactly as typed and an over-allocated label is refused rather than trimmed.
    """
    await _run_symbol_weights_button(
        account_id, live, label,
        fill_rest_symbol_shares(label, live['weights'].get(label) or {}),
        what='Fill rest')


async def _load_last_symbols(account_id: int, live: Dict[str, Any],
                             label: str) -> None:
    """Restore ONE label's shares from the last run. The label's target does not move."""
    await _run_symbol_weights_button(
        account_id, live, label,
        load_last_symbol_shares(label, live['weights'].get(label) or {},
                                _previous_symbol_weights(live, label)),
        what='Load last')


async def _load_current_symbols(account_id: int, live: Dict[str, Any],
                                label: str) -> None:
    """Rewrite ONE label's shares to what is held right now.

    The on-demand form of the default, and it differs from it in one way that is
    the whole point of the button: a SAVED target does not win here. It is
    refused outright when nothing can be measured, because writing 0% there would
    be a price outage instructing the plan to sell.
    """
    await _run_symbol_weights_button(
        account_id, live, label,
        load_current_symbol_shares(label, live['weights'].get(label) or {},
                                   _symbol_values(live, label),
                                   unmeasurable=_unmeasurable_symbols(live, label)),
        what='Load current')


async def _wipe_symbols(account_id: int, live: Dict[str, Any], label: str) -> None:
    """Clear ONE label's shares so the user can start it over.

    NO confirmation, deliberately, and the contrast is with ``_confirm_unmanage``:
    that one destroys stored weights AND comments AND the label's target with no
    undo. This writes zeros over one label's weights, leaves the previous
    generation untouched, and "Load last" beside it puts them straight back.
    """
    await _run_symbol_weights_button(
        account_id, live, label,
        wipe_symbol_shares(label, live['weights'].get(label) or {}),
        what='Wipe')


def _write_label_target(account_id: int, label: str, target_pct: float) -> bool:
    """Save a managed label's target. Blocking; returns False when it is STALE.

    ``set_managed_label`` CREATES the row when it is absent, so without this an
    edit made after the label was unmanaged elsewhere would resurrect it -- and
    resurrect it as a label the user did not choose to manage, holding money.
    """
    if label not in {row.label for row in get_managed_labels(account_id)}:
        return False
    set_managed_label(account_id, label, target_pct=float(target_pct))
    return True


async def _save_label_target(account_id: int, live: Dict[str, Any], label: str,
                             raw) -> None:
    """One label's TARGET % box.

    The over-100 refusal is the wizard's own, moved onto the page with the box:
    ``validate_label_target_edit`` measures the typed value against the OTHER
    labels' stored targets with the engine's tolerance. A refused edit writes
    nothing and the box goes back to the stored number.
    """
    targets = _label_targets(live)
    stored = targets.get(label, 0.0)
    # The WHOLE map, including this label's own entry: ``validate_label_target_edit``
    # drops the entry matching ``label`` itself, and filtering here as well put the
    # same rule in two places -- so a mutation to either survived, because the other
    # covered for it. One guard, in the pure layer, where it is tested.
    edit = validate_label_target_edit(label=label, raw=raw, other_targets=targets)
    if not edit.accepted:
        ui.notify(edit.message, type='warning')
        _restore_value(live['label_inputs'].get(label), stored)
        return
    if edit.value == stored:
        return                      # a no-op, or the echo of a programmatic set
    try:
        saved = await asyncio.to_thread(_write_label_target, account_id, label,
                                        edit.value)
    except Exception as e:
        logger.error(f"Saving target for label '{label}' failed: {e}", exc_info=True)
        ui.notify(f'Could not save target: {e}', type='negative')
        _restore_value(live['label_inputs'].get(label), stored)
        return
    if not saved:
        logger.warning(f"Target for '{label}' ignored: the label is no longer managed "
                       f"by account {account_id}")
        ui.notify(f"'{label}' is no longer managed — refresh the page", type='warning')
        _restore_value(live['label_inputs'].get(label), stored)
        return
    view = live['view_by_label'].get(label)
    if view is not None:
        view.target_pct = edit.value
    _apply_page_figures(live)


async def _save_reserve(account_id: int, live: Dict[str, Any], raw, *, echo_to) -> None:
    """The cash-reserve slider and its bound number box.

    ONE stored field (``unallocated_pct``), two controls: whichever moved writes it
    and then mirrors the other, and the mirror's echo is absorbed by the
    compare-against-stored above. The dollar figure beside them is DERIVED and is
    deliberately not a second input -- see ``format_reserve_caption``.
    """
    edit = validate_reserve_edit(raw)
    if not edit.accepted:
        ui.notify(edit.message, type='warning')
        _restore_value(live['reserve_number'], live['unallocated_pct'])
        _restore_value(live['reserve_slider'], live['unallocated_pct'])
        return
    if edit.value == live['unallocated_pct']:
        return                      # a no-op, or the echo of the mirrored control
    try:
        await asyncio.to_thread(set_allocation_config, account_id,
                                unallocated_pct=float(edit.value))
    except Exception as e:
        logger.error(f"Saving the unallocated reserve failed: {e}", exc_info=True)
        ui.notify(f'Could not save the reserve: {e}', type='negative')
        _restore_value(live['reserve_number'], live['unallocated_pct'])
        _restore_value(live['reserve_slider'], live['unallocated_pct'])
        return
    live['unallocated_pct'] = edit.value
    _restore_value(echo_to, edit.value)
    _apply_reserve(live)


def _focus_label_target(live: Dict[str, Any], label: str) -> None:
    """The pencil beside the chevron: OPEN the label and put the cursor in its box.

    ``value = True``, never a toggle: this is "edit this label", and a pencil that
    closed an already-open section would be doing the chevron's job badly. The
    listener is registered as ``click.stop`` and the expansion carries
    ``expand-icon-toggle``, so neither propagation nor Quasar's default
    click-anywhere-on-the-header can fold it as a side effect.
    """
    expansion = live['expansions'].get(label)
    if expansion is not None:
        expansion.value = True
    number = live['label_inputs'].get(label)
    if number is not None:
        number.run_method('focus')


def _write_label_comment(account_id: int, label: str, value: str) -> bool:
    """Save a managed label's comment. Blocking; returns False when it is STALE.

    ``set_managed_label`` CREATES the row when it is absent, at ``target_pct=0``.
    A page rendered before the label was unmanaged (in the picker, in another tab,
    by an account switch) still has its comment box on screen, and typing in it
    would silently resurrect the label with a zero target -- which the allocation
    engine reads as "hold none of this". So the row has to already exist.
    """
    if label not in {row.label for row in get_managed_labels(account_id)}:
        return False
    set_managed_label(account_id, label, comment=value or "")
    return True


async def _save_label_comment(account_id: int, label: str, value: str) -> None:
    """Comment-box handler: the DB round trip goes to a thread, never the loop."""
    try:
        saved = await asyncio.to_thread(_write_label_comment, account_id, label, value)
    except Exception as e:
        logger.error(f"Saving comment for label '{label}' failed: {e}", exc_info=True)
        ui.notify(f'Could not save comment: {e}', type='negative')
        return
    if not saved:
        logger.warning(f"Comment for '{label}' ignored: the label is no longer managed "
                       f"by account {account_id}")
        ui.notify(f"'{label}' is no longer managed — refresh the page", type='warning')


def _write_symbol_comment(account_id: int, label: str, symbol: str, value: str,
                          label_symbols: List[str], *,
                          displayed_weight: Optional[float] = None) -> None:
    """Persist a symbol's comment WITHOUT moving its allocation. Blocking.

    ``set_symbol_weight`` is the one writer for this row, and creating a row makes
    the weight EXPLICIT — a bare ``comment=`` write would create it at the model
    default of 0.0 and the engine reads 0 as "hold none of this", so the next
    rebalance would sell a position the user only wrote a note about. So the
    symbol's current EFFECTIVE weight is passed alongside the comment, which pins
    it at exactly the number it already had. ``weight_pct == 0.0`` deliberately
    stays a legitimate explicit zero and is never re-read as "unstored" — doing
    that would re-introduce drift from the engine's ``build_symbol_targets``.

    ``displayed_weight`` -- THE FIX (2026-09-04). It used to be read back from
    ``get_symbol_weights`` (the STORE's own default, an EVEN split of whatever is
    left of 100% among the unstored symbols), while the table's Weight column
    shows ``resolve_symbol_weights`` (the VIEW's default: each unstored symbol's
    share of the label's HELD VALUE). The two defaults are different algorithms
    and disagree whenever a label's holdings are uneven and unsaved: on a 90/10
    market-value split the table showed 90%, a comment on that row silently wrote
    50% (the even split of two symbols) -- invisible until reload, and the next
    rebalance sold most of the position toward a target the user never typed.
    Passing what the page is ACTUALLY SHOWING closes that gap; the two
    computations no longer need to agree because only one of them is ever
    written.

    ``label_symbols`` is the fallback path's input (the label's FULL symbol
    list, so its even-split default is only wrong when the caller has no live
    figure at all to hand over -- normally never reached from the page).
    """
    weight = displayed_weight
    if weight is None:
        effective = get_symbol_weights(account_id, label, label_symbols)
        weight = effective.get(symbol)
    set_symbol_weight(account_id, label, symbol, weight_pct=weight, comment=value or "")


async def _save_symbol_comment(account_id: int, live: Dict[str, Any], label: str,
                               symbol: str, value: str,
                               label_symbols: List[str]) -> None:
    """Comment-cell handler: two DB round trips, both off the event loop.

    ``live['weights']`` is read on the EVENT LOOP, before the thread hop -- it is
    the same in-memory registry ``_save_symbol_weight`` patches after every
    accepted edit, so this reads exactly what the cell beside the comment box is
    showing at the moment the debounce fires, not a value that might change while
    the write is in flight.
    """
    displayed = (live.get('weights', {}).get(label) or {}).get(symbol)
    try:
        await asyncio.to_thread(_write_symbol_comment, account_id, label, symbol, value,
                                label_symbols, displayed_weight=displayed)
    except Exception as e:
        logger.error(f"Saving comment for {label}/{symbol} failed: {e}", exc_info=True)
        ui.notify(f'Could not save comment: {e}', type='negative')


async def _add_symbols_from_input(account_id: int, label: str, raw: str,
                                  on_success) -> None:
    """Parse the typed list, CHECK IT AT THE BROKER, then label what survives.

    ``add_label_to_instruments`` creates an ``Instrument`` row for anything it is
    handed, and instrument rows are GLOBAL: a typo'd 'APPL', or the empty entry a
    trailing comma leaves behind, used to become a permanent row that every account
    and every label picker then saw. ``symbols_exist`` already answers this, so ask
    it, name what was rejected, and add the rest.

    An unusable account is a refusal, not a fallback -- guessing writes the phantom
    row this exists to prevent. ``on_success`` (close the dialog, refresh) runs only
    when something was actually added.
    """
    symbols = [s.strip().upper() for s in (raw or '').split(',') if s.strip()]
    if not symbols:
        ui.notify('Enter at least one symbol', type='warning')
        return
    try:
        known, unknown = await asyncio.to_thread(_validate_symbols, account_id, symbols)
    except Exception as e:
        logger.error(f"Checking {symbols} against the broker failed: {e}", exc_info=True)
        ui.notify(f'Could not check the symbols: {e}', type='negative')
        return
    if unknown:
        logger.warning(f"Account {account_id}: refusing to label unknown symbol(s) "
                       f"{unknown} — no Instrument row is created for them")
        ui.notify(f"Unknown at the broker, not added: {', '.join(unknown)}",
                  type='warning')
    if not known:
        return
    try:
        added = await asyncio.to_thread(add_symbols_to_label, account_id, label, known)
    except Exception as e:
        logger.error(f"Adding {known} to '{label}' failed: {e}", exc_info=True)
        ui.notify(f'Could not add: {e}', type='negative')
        return
    ui.notify(f"Added {added} symbol(s) to '{label}'", type='positive')
    # ENRICH WHAT WE JUST CREATED. ``add_symbols_to_label`` is a pure DB helper with no
    # provider to ask -- correctly, since it must not turn a database write into a
    # network call -- so a symbol added here arrived with no company name, no sector and
    # no type, and stayed that way until someone pressed a button on the Settings page.
    # Done AFTER the success notice and on a worker thread: the row exists and the label
    # is correct whether or not the provider answers, so a slow or dead feed must not
    # hold the dialog open or make the add look like it failed.
    try:
        await asyncio.to_thread(enrich_instruments, known)
    except Exception as e:  # noqa: BLE001 -- the add SUCCEEDED; this is decoration
        logger.warning(f"Could not fetch info for {known}: {e}")
    await on_success()


def _open_add_symbol_dialog(account_id: int, label: str, refresh) -> None:
    with ui.dialog() as dialog, ui.card().classes('min-w-[420px]'):
        ui.label(f"Add symbols to '{label}'").classes('text-h6')
        ui.label('Comma-separated. A symbol does not need an open position, but it '
                 'does have to exist at the broker.').classes('text-xs text-secondary-custom')
        entry = ui.input('Symbols', placeholder='AAPL, MSFT').classes('w-full')

        async def _done() -> None:
            dialog.close()
            await refresh()

        with ui.row().classes('w-full justify-end gap-2 mt-4'):
            ui.button('Cancel', on_click=dialog.close).props('flat')
            ui.button('Add', on_click=lambda: _add_symbols_from_input(
                account_id, label, entry.value, _done)).props('color=primary')
    dialog.open()


def _confirm_unmanage(labels: List[str], counts: Dict[str, int],
                      on_confirm, on_cancel) -> None:
    """Ask before an unmanage, because an unmanage DESTROYS stored configuration.

    ``replace_managed_labels`` deletes the label row and every
    ``PortfolioAllocationSymbol`` beneath it -- the target percentage, the label
    comment, and each symbol's weight and comment. There is no undo and no audit
    row. A picker fires on every change event, so one mis-aimed click on a chip's
    ✕ used to be enough.
    """
    with ui.dialog() as dialog, ui.card().classes('min-w-[460px]'):
        ui.label('Stop managing these labels?').classes('text-h6')
        for label in labels:
            stored = counts.get(label, 0)
            ui.label(f"• {label} — deletes its target %, its comment"
                     + (f" and {stored} stored symbol weight/comment row(s)"
                        if stored else "")).classes('text-sm')
        ui.label('This cannot be undone.').classes('text-xs text-secondary-custom')

        async def _yes() -> None:
            dialog.close()
            await on_confirm()

        def _no() -> None:
            dialog.close()
            on_cancel()

        with ui.row().classes('w-full justify-end gap-2 mt-4'):
            ui.button('Cancel', on_click=_no).props('flat')
            ui.button('Unmanage', on_click=_yes).props('color=negative')
    dialog.open()


def _write_label_color(account_id: int, label: str, value: str) -> bool:
    """Save a managed label's swatch. Blocking; returns False when it is STALE.

    Guarded exactly as ``_write_label_comment`` is, and for the same reason:
    ``set_managed_label`` CREATES the row, so recolouring a label that was unmanaged
    in another tab would resurrect it at ``target_pct=0`` -- which the engine reads
    as "hold none of this".

    ``store_color_value`` is what turns the picker's "No colour" into the ``''`` the
    store maps to NULL. Handing the store the ``None`` that
    ``normalise_label_color`` returns would mean LEAVE UNCHANGED, and the swatch
    would be impossible to remove.
    """
    if label not in {row.label for row in get_managed_labels(account_id)}:
        return False
    set_managed_label(account_id, label, color=store_color_value(value))
    return True


async def _save_label_color(account_id: int, label: str, value: str,
                            on_saved=None) -> None:
    """THE colour writer. One of them, for the dialog and for the label row alike.

    ``on_saved`` is handed ``(resolved_hex, stored_value)`` -- never the raw widget
    value. The first is ``resolve_label_icon_color``'s answer, i.e. exactly what the
    next render will draw, so a swatch cannot start lying the moment it is clicked.
    The second is what went into the database (``''`` for no colour), which is the
    only thing that distinguishes "cleared" from "the user chose a grey that happens
    to equal the fallback".

    Three things happen in order and the order matters. The value is PARSED first,
    so a string that is not a colour is refused with a message instead of raising
    inside a worker thread. It is then written. Only then is its CONTRAST reported,
    as a warning rather than a refusal: the user read the palette argument and asked
    for a picker anyway, and it is their UI.
    """
    try:
        normalised = store_color_value(value)
    except ValueError as e:
        # The parse refusal, and the only one. This is the guard that keeps a CSS
        # ``style`` attribute from being handed something that is not a colour.
        ui.notify(str(e), type='warning')
        return
    try:
        saved = await asyncio.to_thread(_write_label_color, account_id, label,
                                        normalised)
    except Exception as e:
        logger.error(f"Saving the colour for label '{label}' failed: {e}", exc_info=True)
        ui.notify(f'Could not save the colour: {e}', type='negative')
        return
    if not saved:
        logger.warning(f"Colour for '{label}' ignored: the label is no longer managed "
                       f"by account {account_id}")
        ui.notify(f"'{label}' is no longer managed — refresh the page", type='warning')
        return
    warning = label_color_contrast_warning(normalised)
    if warning:
        ui.notify(warning, type='warning')
    if on_saved is not None:
        on_saved(resolve_label_icon_color(normalised), normalised)


def _render_color_choices(account_id: int, label: str, current, on_saved, *,
                          inline: bool = False) -> None:
    """The colour chooser: seven preset SWATCHES, a clear, and a custom picker.

    Drawn by BOTH the Manage-labels dialog and the tag icon on the label row, which
    is the point -- "the colour picker already exists in Manage labels, the user
    simply could not find it" was answered by making it reachable from the row, not
    by building a second one. Everything here funnels into ``_save_label_color``.

    SWATCHES, not names. The old control was a ``ui.select`` of "Orange" / "Sky
    blue" / "Bluish green" / "Vermillion", and you cannot see what any of those look
    like -- which was the actual complaint behind "Make a color picker then". The
    seven are still the Okabe & Ito colour-universal-design set; the REASONING for
    that lives in the comments here and on ``LABEL_COLOR_PALETTE``, and no longer
    on screen. It was a five-line paragraph rendered once PER LABEL, so a dozen
    managed labels made the dialog mostly that paragraph -- and the behaviour it
    described (a hard-to-see custom colour is flagged, not refused) is self-evident
    the moment the flag appears.

    ``inline`` lays the swatch row and the Custom field on ONE line instead of
    stacking them under a caption. The dialog uses it so that every label's block
    -- name, swatches, clear, Custom -- sits on one grid; the menu on the label row
    keeps the stacked form, where it hangs under an icon and has no siblings to
    line up with.
    """
    container = (ui.row().classes(f'items-center gap-3 no-wrap {WRAP_ROW_CLASS}') if inline
                 else ui.column().classes('gap-2 p-2'))
    with container:
        if not inline:
            ui.label('Label colour').classes('text-xs text-secondary-custom')
        with ui.row().classes(f'items-center gap-2 no-wrap {WRAP_ROW_CLASS}'):
            for name, hex_value in LABEL_COLOR_PALETTE:
                # ``hx=hex_value`` on the handler: without the default-argument
                # capture every chip would save the last colour in the tuple.
                ui.element('div').classes('pf-swatch').mark(MARKER_COLOR_SWATCH).style(
                    COLOR_SWATCH_STYLE + f'background:{resolve_label_icon_color(hex_value)};'
                ).tooltip(name).on(
                    'click.stop',
                    lambda _e=None, hx=hex_value: _save_label_color(
                        account_id, label, hx, on_saved))
            # The way BACK. A palette with no exit means a colour, once set, can
            # never be removed -- and "no colour" is a different fact from black.
            ui.icon('format_color_reset').mark(MARKER_COLOR_CLEAR).classes(
                'cursor-pointer text-secondary-custom').tooltip('No colour').on(
                'click.stop',
                lambda _e=None: _save_label_color(account_id, label,
                                                  NO_LABEL_COLOR, on_saved))
        # ``w-44`` and NOT shrinking: the field shows a live ``#RRGGBB`` beside its
        # preview swatch, and a flex row that squeezed it would clip exactly the
        # six characters the control exists to show.
        ui.color_input(
            label='Custom', value=(current or ''), preview=True,
            on_change=lambda e: _save_label_color(account_id, label, e.value, on_saved)
        ).props(f'dense outlined debounce={COLOR_DEBOUNCE_MS}') \
            .classes('w-44 shrink-0').mark(MARKER_COLOR_CUSTOM)


async def _persist_managed_labels(account_id: int, current: List[str],
                                  selected: List[str], restore) -> None:
    """Apply one picker change: additions immediately, removals only once confirmed.

    ``current`` is the picker's last SAVED selection and is updated in place on a
    successful write. ``restore`` puts the widget back to it -- used when the user
    cancels the confirmation and when the write fails, so the chips on screen never
    claim a state the database does not have.
    """
    to_add, to_remove = diff_managed_labels(current, selected)
    if not to_add and not to_remove:
        return

    async def _write() -> None:
        try:
            await asyncio.to_thread(replace_managed_labels, account_id, selected)
        except Exception as exc:
            logger.error(f"Saving managed labels for account {account_id} failed: {exc}",
                         exc_info=True)
            ui.notify(f'Could not save: {exc}', type='negative')
            restore()
            return
        current[:] = list(selected)
        ui.notify(f'Managed labels updated (+{len(to_add)} / -{len(to_remove)})',
                  type='positive')

    if not to_remove:
        await _write()
        return

    try:
        counts = await asyncio.to_thread(_stored_symbol_counts, account_id, to_remove)
    except Exception as exc:
        logger.error(f"Counting stored weights for {to_remove} failed: {exc}", exc_info=True)
        counts = {}
    _confirm_unmanage(to_remove, counts, _write, restore)


def _export_allocation_csv(account_id: int) -> None:
    """Download the account's labels, symbols and percentages as CSV."""
    try:
        text = allocator_csv.export_allocation_csv(account_id)
    except Exception as e:
        logger.error(f"Allocator CSV export for account {account_id} failed: {e}", exc_info=True)
        ui.notify(f'Export failed: {e}', type='negative')
        return
    ui.download(text.encode('utf-8'), filename=f'allocator_account_{account_id}.csv')


def _open_import_dialog(account_id: int, refresh) -> None:
    """Pick a CSV, confirm, and REPLACE the account's labels, symbols and percentages."""
    state: Dict[str, Any] = {'text': None}
    with ui.dialog() as dialog, ui.card().classes('min-w-[420px]'):
        ui.label('Import allocator CSV').classes('text-h6')
        ui.label('Replaces the managed labels of this account, their symbols and percentages '
                 'with the file. Labels and symbols not in the file are removed (instrument '
                 'labels are shared with other accounts). This cannot be undone.'
                 ).classes('text-sm')
        status = ui.label('').classes('text-sm')

        async def _on_upload(e) -> None:
            raw = await e.file.read()
            try:
                text = raw.decode('utf-8-sig')
                parsed = allocator_csv.parse_allocation_csv(text)
            except Exception as ex:
                state['text'] = None
                status.set_text(f'Rejected: {ex}')
                status.classes(replace='text-sm text-negative')
                return
            state['text'] = text
            n_sym = sum(len(x['symbols']) for x in parsed)
            status.set_text(f'{len(parsed)} label(s), {n_sym} symbol(s) ready to import.')
            status.classes(replace='text-sm')

        (ui.upload(label='CSV file', on_upload=_on_upload, auto_upload=True)
            .props('accept=.csv flat bordered').classes('w-full'))

        async def _go() -> None:
            if state['text'] is None:
                ui.notify('Choose a valid CSV first', type='warning')
                return
            try:
                summary = allocator_csv.import_allocation_csv(account_id, state['text'])
            except Exception as ex:
                logger.error(f"Allocator CSV import for account {account_id} failed: {ex}",
                             exc_info=True)
                ui.notify(f'Import failed: {ex}', type='negative')
                return
            dialog.close()
            ui.notify(f"Imported {summary['labels']} label(s); "
                      f"{summary['symbols_added']} symbol(s) labelled, "
                      f"{summary['symbols_removed']} unlabelled", type='positive')
            await refresh()

        with ui.row().classes('w-full justify-end gap-2 mt-4'):
            ui.button('Cancel', on_click=dialog.close).props('flat')
            ui.button('Replace', on_click=_go).props('color=negative')
    dialog.open()


def _open_label_picker(account_id: int, refresh) -> None:
    """Pick which labels this account manages. Additions persist on change."""
    try:
        data = _load_picker_data(account_id)
    except Exception as e:
        logger.error(f"Loading labels for account {account_id} failed: {e}", exc_info=True)
        ui.notify(f'Could not load labels: {e}', type='negative')
        return

    current = list(data['current'])
    colors = dict(data['colors'])
    all_labels = data['all_labels']
    families = data['machine_families']

    # WIDE ENOUGH FOR ITS CONTENT. At 520px the name column, seven swatches, the
    # clear toggle and the Custom field did not fit on one line, so each label's
    # block wrapped by a different amount depending on how long its name was --
    # which is what made the swatch rows start at different x-offsets and read as
    # broken. ``max-w-[95vw]`` so the wider dialog still fits a laptop.
    name_width = label_column_width_ch(current)
    with ui.dialog() as dialog, \
            ui.card().classes('min-w-[860px] max-w-[95vw]'):
        ui.label('Managed labels').classes('text-h6')
        ui.label('Machine tags (auto_added, expert_selected, ai_selected, not_found and '
                 'the per-expert <name>-N families) are hidden — a label this account '
                 'already manages is always listed, whatever it is called.'
                 ).classes('text-xs text-secondary-custom')

        def _restore() -> None:
            picker.set_value(list(current))

        picker = ui.select(picker_options(all_labels, current, machine_families=families),
                           value=list(current), multiple=True, label='Labels',
                           on_change=lambda e: _persist_managed_labels(
                               account_id, current, list(e.value or []), _restore)
                           ).props('dense outlined use-chips').classes('w-full')

        ui.switch('Show all labels (including machine tags)',
                  on_change=lambda e: picker.set_options(
                      picker_options(all_labels, current, show_all=bool(e.value),
                                     machine_families=families),
                      value=picker.value))

        if current:
            ui.label('Colours').classes('text-sm font-bold mt-3')
            ui.label('The same chooser sits on the tag icon of every label row, so '
                     'it no longer has to be found in here.'
                     ).classes('text-xs text-secondary-custom')
        for label in current:
            with ui.row().classes(f'w-full items-center gap-3 no-wrap {WRAP_ROW_CLASS}'):
                # ``lbl=label`` on BOTH the swatch and the handler: without the
                # default-argument capture every row would recolour the last label.
                #
                # ONE resolution, TWO consumers: the icon and the tooltip below are
                # written from the same ``resolved``, exactly as the label row's
                # icon and bar are both written from ``LabelBar.color``. Two lookups
                # of one stored value is how a yellow bar ends up beside a grey
                # icon with no way to tell which is right.
                resolved = resolve_label_icon_color(colors.get(label))
                swatch = ui.icon('label').classes('shrink-0') \
                    .style(important_color_style(resolved))
                swatch.tooltip(describe_label_color(colors.get(label)))
                # A FIXED column, so every block below starts at the same x. See
                # ``label_column_width_ch``: floored so two short names still line
                # up, capped so one absurd one cannot push the swatches off screen.
                ui.label(label).classes('truncate shrink-0') \
                    .style(f'width: {name_width}ch')
                # ONE chooser, shared with the label row. ``resolve_label_icon_color``
                # is the only thing that answers "what colour is this label", here
                # and on the row and in the bar.
                _render_color_choices(
                    account_id, label, colors.get(label),
                    lambda hexed, stored, sw=swatch: sw.style(
                        replace=important_color_style(hexed)),
                    inline=True)

        async def _close() -> None:
            dialog.close()
            await refresh()

        with ui.row().classes('w-full justify-end gap-2 mt-4'):
            ui.button('Close', on_click=_close).props('color=primary')
    dialog.open()


# ---------------------------------------------------------------------------
# The symbol info panel (``ui/components/symbol_info_panel.py``)
#
# Two ways in -- the ⓘ on a symbol row, and Compare over a ticked selection --
# and ONE function behind both, so the guards below exist exactly once.
# ---------------------------------------------------------------------------

def _selected_symbols(table) -> List[str]:
    """The symbols TICKED in one label's table, in the order the table reports them.

    The symbol table has carried ``selection='multiple'`` since it was built and
    "Remove selected from label" has always read ``table.selected``; this is that
    same read, named once, so Compare and Remove cannot come to disagree about what
    "selected" means. A second selection mechanism beside a working one is how a
    button ends up acting on rows the user did not tick.

    Order is preserved deliberately: the comparison lays its columns out left to
    right in exactly the order it is handed.
    """
    return [row['symbol'] for row in (table.selected or [])]


def _open_symbol_info(symbols) -> None:
    """Open the symbol-info dialog for ``symbols``. THE entry point, for both callers.

    Neither guard is cosmetic:

    * Every figure the panel draws comes from FMP, so with no key there is nothing
      to show. An empty dialog would read as a failed fetch rather than as
      unfinished configuration, and doing nothing at all would read as a broken
      button -- so it says which setting is missing and where it lives.
    * An empty selection would open a dialog titled "Symbol info — " over an empty
      comparison, which tells the same lie.

    The clock is passed EXPLICITLY. The panel has no clock of its own by design, so
    that nothing can quietly compare two symbols as of two different days.

    Not a coroutine: NiceGUI runs a sync click handler ON the event loop, which is
    the running loop ``open_symbol_info`` needs for the task it starts. The fetch
    itself is the panel's own ``asyncio.to_thread``, so nothing blocks here.
    """
    api_key = get_app_setting('FMP_API_KEY')
    if not api_key:
        ui.notify('FMP API key not configured. Please set FMP_API_KEY in '
                  'Settings > App Settings.', type='warning')
        return
    if not symbols:
        ui.notify('Select at least one symbol first', type='warning')
        return
    open_symbol_info(symbols, api_key=api_key, as_of=date.today(),
                     display_names=_display_names_for(symbols))


def label_growth_split(live: Dict[str, Any], label: str):
    """``(shares, excluded, unset)`` of one label AS THE TABLE SHOWS IT NOW: ``shares`` is the effective share of the
    label per symbol (``effective_symbol_weights`` over the live, possibly just-edited weights -- defaults and even
    splits included, excluded symbols out and their share spread over the rest), ``excluded`` / ``unset`` the label's
    symbols that are not in it. Reads ``live`` only."""
    view = live['view_by_label'][label]
    weights = live['weights'][label] if label in live['weights'] else {}
    shares = effective_symbol_weights(weights, live['exclusions'])
    symbols = [(r.symbol or '').strip().upper() for r in view.rows]
    stored = {(k or '').strip().upper() for k in weights}
    excluded = [s for s in symbols if s in live['exclusions']]
    unset = [s for s in symbols if s not in stored and s not in live['exclusions']]
    return shares, excluded, unset


def _open_label_growth(account_id: int, live: Dict[str, Any], label: str) -> None:
    """The chart icon on a label's header: open the growth simulator on the label's CURRENT effective split.

    Read-only. Not a coroutine, like ``_open_symbol_info``: the dialog starts its own fetch task on the running loop,
    and the fetch itself runs in ``asyncio.to_thread``. The distributions come from FMP, so with no key it says
    which setting is missing instead of opening an empty dialog."""
    api_key = get_app_setting('FMP_API_KEY')
    if not api_key:
        ui.notify('FMP API key not configured. Please set FMP_API_KEY in '
                  'Settings > App Settings.', type='warning')
        return
    shares, excluded, unset = label_growth_split(live, label)
    open_label_growth(account_id, label, shares, api_key=api_key, as_of=date.today(),
                      excluded=excluded, unset=unset)


def rebalance_tester_inputs(live: Dict[str, Any]):
    """``(label_shares, label_targets, outside)`` for the rebalance tester, AS THE PAGE SHOWS IT NOW: every label's
    effective split (``label_growth_split``, the growth simulator's), the live label targets, and per label the
    sentence naming the symbols outside its split. Reads ``live`` only."""
    label_shares, outside = {}, {}
    for view in live['views']:
        shares, excluded, unset = label_growth_split(live, view.label)
        label_shares[view.label] = shares
        outside[view.label] = outside_split_text(excluded, unset)
    return label_shares, _label_targets(live), outside


def _open_rebalance_tester(account_id: int, live: Dict[str, Any], scope: str) -> None:
    """The rebalance icon on a label's header (``scope`` = the label) and the account button under the list
    (``scope`` = ``REBALANCE_ACCOUNT_SCOPE``). Read-only what-if, fetched on click like the growth simulator; the
    distributions come from FMP, so with no key it says which setting is missing."""
    api_key = get_app_setting('FMP_API_KEY')
    if not api_key:
        ui.notify('FMP API key not configured. Please set FMP_API_KEY in '
                  'Settings > App Settings.', type='warning')
        return
    label_shares, targets, outside = rebalance_tester_inputs(live)
    open_rebalance_tester(account_id, label_shares, targets, scope=scope, api_key=api_key,
                          as_of=date.today(), outside=outside)


#: The "rebalance due" reminder above the label list (see ``_render_rebalance_reminder``).
MARKER_REBAL_REMINDER = 'pf-rebal-reminder'
MARKER_REBAL_REMINDER_REVIEW = 'pf-rebal-reminder-review'
MARKER_REBAL_REMINDER_INTERVAL = 'pf-rebal-reminder-interval'
REBAL_REMINDER_REVIEW_TOOLTIP = ('The same Review and Submit as the toolbar: solves the plan on the current '
                                 'targets and opens the order preview. Nothing is ordered until you press '
                                 'Submit there.')


def _load_rebalance_reminder(account_id: int):
    """``(last completed rebalance run time or None, interval months)``. DB reads only; blocking."""
    return last_rebalance_run_at(account_id), get_reminder_months(account_id)


def _render_rebalance_reminder(reminder: RebalanceReminder, *, on_review, on_interval) -> None:
    """The reminder. DUE (or no run on record): a warning banner with the dates and a Review and Submit button that
    calls ``on_review`` -- the page passes the toolbar's own handler, deferred into the never-cleared dialog host, so
    the same dry run and the same Submit. Not due: one muted line. Either way the interval box, which writes only the
    reminder's own setting, and only on blur or Enter: saving per keystroke would store the "1" of a "12" being typed,
    and the redraw that follows a save would rebuild the box under the cursor."""
    due = reminder.due
    with ui.element('div').classes(f"alert-banner {'warning' if due else 'info'} w-full p-2") \
            .mark(MARKER_REBAL_REMINDER):
        with ui.row().classes('w-full items-center gap-3 flex-wrap'):
            ui.label(reminder.text).classes('text-sm' if due else 'text-xs text-secondary-custom')
            if due:
                ui.button(REVIEW_BUTTON_LABEL, icon='fact_check', on_click=on_review) \
                    .props('color=primary dense').mark(MARKER_REBAL_REMINDER_REVIEW) \
                    .tooltip(REBAL_REMINDER_REVIEW_TOOLTIP)
            box = ui.number(label='Remind every (months)', value=reminder.interval_months, min=1,
                            max=MAX_REMINDER_MONTHS, step=1, format='%.0f') \
                .props('dense outlined hide-bottom-space').classes('w-44') \
                .mark(MARKER_REBAL_REMINDER_INTERVAL)

            def _commit(_e=None, box=box):
                # Unchanged (a plain focus-and-leave) writes nothing.
                if box.value is not None and float(box.value) == float(reminder.interval_months):
                    return None
                return on_interval(box.value)

            box.on('blur', _commit)
            box.on('keydown.enter', _commit)


def _display_names_for(symbols) -> Dict[str, str]:
    """``{SYMBOL: company name}`` for the info panel, fetching what is not on file.

    Reads the instrument table first, and only reaches a provider for the symbols it
    could not name -- which, after ``enrich_instruments`` runs on add, should be none.
    The fetch is a NETWORK call on the click path, so it is bounded to the handful of
    symbols in the dialog and its failure is swallowed: an unnamed symbol shows its
    ticker alone, which is what the panel did for every symbol before this existed.
    """
    # Local import, matching the other call site: ``core.utils`` reaches back into the
    # live registries and importing it at module scope here is circular.
    from ...core.utils import get_company_names
    try:
        known = get_company_names(symbols)
    except Exception as e:  # noqa: BLE001 -- a label is never worth failing the dialog
        logger.warning(f"Could not read company names for {symbols}: {e}")
        return {}
    missing = [s for s in symbols if s not in known]
    if not missing:
        return known
    try:
        # Stores as well as returns, so the next open is a database read.
        enrich_instruments(missing)
        known.update(get_company_names(missing))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not fetch company names for {missing}: {e}")
    return known


# ---------------------------------------------------------------------------
# Rendering (eyeball-only; all decisions already made above)
# ---------------------------------------------------------------------------

def _render_gate_blocked(gate: GateResult) -> None:
    with ui.card().classes('w-full'):
        with ui.row().classes('items-center gap-2'):
            ui.icon('block').classes('text-accent')
            ui.label('Portfolio Allocation is not available for this selection').classes('text-h6')
        ui.label(gate.message).classes('text-secondary-custom')
        if gate.reason_code != GATE_NO_ACCOUNT:
            with ui.row().classes('mt-2'):
                ui.button('Open Settings', icon='settings',
                          on_click=lambda: ui.navigate.to('/settings')).props('outline')


#: Shown in the ⓘ tooltip while the background refresh has not reached this symbol
#: yet. NOT a blank line and NOT a zero: "we have not looked" is a third state beside
#: "0.00%" (a real non-payer) and a figure.
STAT_PENDING = 'yield / returns: not fetched yet'


def _fmt_stat_pct(value) -> str:
    """A percent for the tooltip, or ``-`` when it is genuinely unknown.

    ``0.0`` is a MEASURED value and prints as 0.00%: a fund that pays nothing really
    does yield zero, and rendering that as ``-`` would invent a missing fact.
    """
    return '-' if value is None else f"{float(value):+.2f}%"


def _symbol_stat_fields(stats) -> Dict[str, Any]:
    """The ⓘ tooltip's income/return lines, pre-resolved into flat row fields.

    Resolved in Python for the same reason the fact chips are: '' is the ONLY thing
    the Quasar template treats as "draw nothing", and a ``v-if`` on a raw None would
    render "not fetched" and "the provider said zero" identically.
    """
    if stats is None:
        return {'stat_line': '', 'stat_pending': STAT_PENDING, 'stat_error': ''}
    if getattr(stats, 'error', None):
        return {'stat_line': '', 'stat_pending': '',
                'stat_error': f"could not be fetched: {stats.error}"}
    y = getattr(stats, 'dividend_yield_pct', None)
    return {
        # Yield is unsigned (a negative yield is not a thing); the returns are signed
        # because their direction is the whole point.
        'stat_line': (f"Yield {'-' if y is None else f'{float(y):.2f}%'}"
                      f"  ·  1Y {_fmt_stat_pct(getattr(stats, 'total_return_1y_pct', None))}"
                      f"  ·  3Y {_fmt_stat_pct(getattr(stats, 'total_return_3y_pct', None))}"),
        'stat_pending': '',
        'stat_error': '',
    }


def _symbol_fact_fields(facts) -> Dict[str, Any]:
    """The ⓘ chips for one symbol, as flat row fields the Quasar template can print.

    Resolved in Python, not in the template: every field here is '' when the broker
    has not answered, and '' is the ONLY thing the template treats as "draw nothing".
    A ``v-if`` on the raw tri-state would render ``None`` and ``False`` identically,
    which is exactly the conflation the whole chain from ``MarginInfo`` down exists
    to prevent -- "the broker did not say" is not "the broker said no".
    """
    frac = fractionable_badge(getattr(facts, 'fractionable', None))
    lev = leverage_badge(getattr(facts, 'initial_margin_rate', None))
    return {
        'frac_badge': frac[0] if frac else '',
        'frac_tip': frac[1] if frac else '',
        #: True only for an explicit broker "no", so the chip can be struck through.
        'frac_strike': getattr(facts, 'fractionable', None) is False,
        'lev_badge': lev[0] if lev else '',
        'lev_tip': lev[1] if lev else '',
    }


#: The ⓘ button and the two broker-fact chips of a symbol row, as one Vue fragment.
#: Shared by the desktop table's ``info`` cell and the phone card's header, so a
#: change to the chips reaches both. Reads ``props.row`` only.
SYMBOL_CHIPS_TEMPLATE = r'''
            <div class="row items-center no-wrap justify-center pf-icons" style="gap:4px">
                <q-btn dense flat round size="sm" icon="info" color="grey-5"
                       @click="() => $parent.$emit('symbolInfo', props.row.symbol)">
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem">
                        <div class="text-weight-bold">{{ props.row.symbol }}</div>
                        <div v-if="props.row.company_name">{{ props.row.company_name }}</div>
                        <!-- Income and total return, from the cached provider stats.
                             Exactly one of these three lines is ever non-empty: the
                             figures, "not fetched yet", or the fetch error. -->
                        <div v-if="props.row.stat_line" class="text-weight-medium"
                             style="margin-top:4px">{{ props.row.stat_line }}</div>
                        <div v-if="props.row.stat_pending" style="opacity:0.7">
                            {{ props.row.stat_pending }}</div>
                        <div v-if="props.row.stat_error" style="opacity:0.7">
                            {{ props.row.stat_error }}</div>
                        <div style="margin-top:4px">Click for holdings, dividends and total return</div>
                    </q-tooltip>
                </q-btn>
                <span v-if="props.row.frac_badge"
                      class="text-caption text-weight-bold"
                      style="width:0.9rem;text-align:center"
                      :style="props.row.frac_strike
                              ? 'color:#94a3b8;text-decoration:line-through'
                              : 'color:#4ade80'">
                    {{ props.row.frac_badge }}
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem">
                        {{ props.row.frac_tip }}
                    </q-tooltip>
                </span>
                <span v-if="props.row.lev_badge"
                      class="text-caption"
                      style="color:#cbd5e1;background:rgba(148,163,184,0.18);
                             border-radius:4px;padding:0 4px;line-height:1.25;
                             font-variant-numeric:tabular-nums;white-space:nowrap">
                    {{ props.row.lev_badge }}
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem">
                        {{ props.row.lev_tip }}
                    </q-tooltip>
                </span>
                <!-- THE TP/SL SHIELD and the EXCLUDE EYE: icons only, the same size as the (i). The colour
                     and the tooltip carry the whole status; there is no text and no column of their own. -->
                <q-btn v-if="props.row.prot_on" dense flat round size="sm" icon="shield" aria-label="TP/SL protection"
                       class="pf-prot-icon" :style="{ color: props.row.prot_hex }"
                       @click="() => $parent.$emit('protectClick', props.row.symbol)">
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem;white-space:pre-line">{{ props.row.prot_tip }}</q-tooltip>
                </q-btn>
                <q-btn dense flat round size="sm" :icon="props.row.excl_icon" class="pf-excl-icon"
                       :aria-label="props.row.excluded ? 'Include in allocation' : 'Exclude from allocation'"
                       :style="{ color: props.row.excl_hex }"
                       @click="() => $parent.$emit('excludeToggle', props.row.symbol)">
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem">{{ props.row.excl_tip }}</q-tooltip>
                </q-btn>
                <q-btn dense flat round size="sm" :icon="props.row.frz_icon" class="pf-frz-icon"
                       :aria-label="props.row.frozen ? 'Unfreeze' : 'Freeze'"
                       :style="{ color: props.row.frz_hex }"
                       @click="() => $parent.$emit('freezeToggle', props.row.symbol)">
                    <q-tooltip class="text-body2" style="font-size:0.95rem;max-width:22rem">{{ props.row.frz_tip }}</q-tooltip>
                </q-btn>
                <span v-if="props.row.frozen_badge" class="text-caption text-weight-bold pf-frozen-badge"
                      style="color:#38bdf8;background:rgba(56,189,248,0.15);border-radius:4px;padding:0 4px;
                             line-height:1.25;white-space:nowrap">{{ props.row.frozen_badge }}</span>
            </div>
'''


MARKER_PROTECT_ALERT = 'pf-protect-alert'
PROTECT_CHECK_LABEL = 'Check and repair TP/SL'
PROTECT_CHECK_CONFIRM = (
    'This reads every protective order at the broker and can ACT on what it finds:\n'
    '- cancel and re-place (resize) orders whose size no longer matches the position,\n'
    '- place protection for shares nobody covers (growth),\n'
    '- renew orders close to their expiry, and record fills.\n'
    'It never re-places an order you cancelled on the broker\'s site. Continue?')
MARKER_PROTECT_CHECK = 'pf-protect-check'
MARKER_EXCLUDE_TOGGLE = 'pf-exclude-toggle'
MARKER_FREEZE_TOGGLE = 'pf-freeze-toggle'
MARKER_LABEL_EXTRAS = 'pf-label-extras'
MARKER_LABEL_SEGMENTS = 'pf-label-segments'
MARKER_SEGMENT_PREFIX = 'pf-label-seg-'

#: WHAT EACH SYMBOL-TABLE COLUMN BECOMES ON A PHONE (``<= 639px``), in reading order.
#:
#: Sixteen columns cannot share 390px, and scrolling them sideways leaves the symbol
#: and the money it is held at in different screens. On a phone the SAME ``ui.table``
#: switches to Quasar's card mode (``grid``): one card per row, drawn from the SAME
#: row dicts the table is -- so every figure, every inline write path
#: (``weightChange``, ``commentChange``, ``symbolInfo``) and the selection that
#: Compare / Remove read are shared, not re-implemented.
#:   * header: the multi-label flag, the SYMBOL, the ⓘ and the broker chips;
#:   * the Share-of-label % box first (it is the thing this page exists to edit), on
#:     its own full-width line with a numeric keyboard;
#:   * always visible, captioned, two to a line: cost basis, qty, target value,
#:     target qty, Last %;
#:   * P&L and the comment on their own lines;
#:   * folded behind "Details": the two percentages-of-label/total, price
#:     and market value.
#: ``check_card_columns`` pins that this accounts for exactly the table's columns.
SYMBOL_CARD = (
    CardColumn('flag', '', TIER_HEAD),
    CardColumn('symbol', 'Symbol', TIER_HEAD),
    CardColumn('info', '', TIER_HEAD),
    CardColumn('weight_pct', 'Share of label %', TIER_WIDE),
    CardColumn('cost_basis', 'Cost basis', TIER_PRIMARY),
    CardColumn('quantity', 'Qty', TIER_PRIMARY),
    CardColumn('target_value', 'Target value', TIER_PRIMARY),
    CardColumn('target_quantity', 'Target qty', TIER_PRIMARY),
    CardColumn('previous_weight_pct', 'Last %', TIER_PRIMARY),
    CardColumn('pct_of_total', '% of total', TIER_PRIMARY),
    CardColumn('pnl', 'P&L', TIER_WIDE),
    CardColumn('comment', 'Comment', TIER_WIDE),
    CardColumn('pct_of_label_target', '% of label tgt', TIER_DETAIL),
    CardColumn('price', 'Price', TIER_DETAIL),
    CardColumn('market_value', 'Market value', TIER_DETAIL),
)

#: The weight box, as a Vue fragment, for the card. Same ``:key`` (a refused edit puts
#: the typed text back), same debounce, same emit as the desktop cell. ``inputmode``
#: asks a phone for the DECIMAL keypad: ``type="number"`` alone gives iOS a keypad
#: with no decimal point on some versions.
CARD_WEIGHT_INPUT_TEMPLATE = r"""
    <q-input :key="props.row.weight_key" :model-value="props.row.weight_pct"
             type="number" step="any" inputmode="decimal" dense outlined
             label="Share of label %" input-class="text-right" class="full-width"
             debounce="__DEBOUNCE__"
             @update:model-value="(val) => $parent.$emit('weightChange', props.row.symbol, val)">
        <template v-slot:hint>
            <div class="text-right"
                 :class="'text-' + props.row.share_delta_color">{{ props.row.share_delta }}</div>
            <div v-if="props.row.eff_weight" class="text-right text-caption"
                 style="color:#94a3b8">{{ props.row.eff_weight }}</div>
        </template>
    </q-input>
"""

CARD_COMMENT_INPUT_TEMPLATE = r"""
    <q-input :model-value="props.row.comment" dense outlined label="Comment"
             class="full-width" debounce="__DEBOUNCE__"
             @update:model-value="(val) => $parent.$emit('commentChange', props.row.symbol, val)" />
"""

#: A change's colour as an INLINE style (a Vue expression over a Quasar colour name).
#: Not ``text-negative``: Quasar's class is a dark red (#C10015) that is close to
#: unreadable on this dark card, and the stylesheet's own ``span {{ color: white }}`` beats
#: an inherited class colour on any inner element -- an inline style needs neither fight.
_TONE = ("{{ color: ({{ positive: '#4ade80', negative: '#f87171' }})[{v}] || '#94a3b8' }}")


def card_tone_style(color_field: str) -> str:
    """The ``:style`` expression for a field coloured by a Quasar colour name. Pure."""
    return _TONE.format(v=f'props.row.{color_field}')


#: P&L as its own tile. The money figure is the value (16px, coloured); the rest of the
#: sentence -- "(+1.68%, w/ div: +12.05%)" -- is a second, smaller line, so it can never
#: wrap in the middle of a token and run into the figure. ``pnl_head`` carries
#: "<money> (<pct>, w/ div: " and ``pnl_div`` / ``pnl_tail`` the rest (see the row
#: builder); the split here is on the first " (" and touches no data.
CARD_PNL_TEMPLATE = (
    r"""
    <div class="pf-tile-v" :style="__PNL__">{{
        ((h) => { const i = h.indexOf(' ('); return i < 0 ? h : h.slice(0, i); })(props.row.pnl_head || '')
    }}</div>
    <div class="pf-tile-sub pf-pnl-rest"><span :style="__PNL__">{{
        ((h) => { const i = h.indexOf(' ('); return i < 0 ? '' : h.slice(i + 1); })(props.row.pnl_head || '')
    }}</span><span v-if="props.row.pnl_div" :style="__DIV__">{{
        props.row.pnl_div }}</span><span :style="__PNL__">{{
        props.row.pnl_tail }}</span></div>
"""
    .replace('__PNL__', card_tone_style('pnl_color'))
    .replace('__DIV__', card_tone_style('pnl_div_color')))

#: A coloured arrow for a change: down for a negative one. The sign stays in the text.
_ARROW = "String({v}).charAt(0) === '-' ? '\u25BC' : '\u25B2'"


def _sub_template(delta_field: str, color_field: str) -> str:
    return (
        '<div v-if="props.row.' + delta_field + '" class="pf-tile-sub">'
        '<span :style="' + card_tone_style(color_field) + '">{{ '
        + _ARROW.format(v='props.row.' + delta_field) + ' }} {{ props.row.'
        + delta_field + ' }}</span> <span class="pf-sub-k">to target</span></div>')


#: A tile's SUB-LINE for the two figures that carry a live change: the change sits INSIDE
#: its tile, with an arrow and the words "to target", and says which figure it belongs to
#: by being under it -- never a lone red number between two rows.
CARD_SUB_TEMPLATES = {
    'target_value': _sub_template('value_delta', 'value_delta_color'),
    'target_quantity': _sub_template('qty_delta', 'qty_delta_color'),
}


def card_tile_html(caption: str, value_html: str, *, sub_html: str = '',
                   wide: bool = False, field: str = '') -> str:
    """One TILE of the symbol card: a small muted caption on top, the value below, and
    an optional sub-line (a change, a second sentence). Pure.

    Every read-only figure on the card is one of these, so the grid is regular by
    construction: same caption size, same value size, same padding, equal heights.
    """
    extra = ' pf-tile--wide' if wide else ''
    data = f' data-field="{field}"' if field else ''
    return (f'<div class="pf-tile{extra}"{data}><div class="pf-tile-k">{caption}</div>'
            f'<div class="pf-tile-v">{value_html}</div>{sub_html}</div>')


def _card_tile(column: CardColumn, *, wide: bool = False) -> str:
    return card_tile_html(column.caption, '{{ props.row.' + column.name + ' }}',
                          sub_html=CARD_SUB_TEMPLATES.get(column.name, ''),
                          wide=wide, field=column.name)


def symbol_card_template(card_columns=SYMBOL_CARD) -> str:
    """The Vue ``item`` slot of the symbol table's card mode. Pure.

    Built FROM the spec: head columns into the header, ``wide`` columns one per line
    in spec order, ``primary`` runs into captioned two-column grids, ``detail`` into
    one fold at the end. ``props.selected`` is the row's tick box (Compare / Remove
    read the table's selection), and a card tap is not needed -- the fold is a
    Quasar expansion item.
    """
    wide = {
        'weight_pct': ('<div class="pf-field">'
                       + CARD_WEIGHT_INPUT_TEMPLATE.replace('__DEBOUNCE__',
                                                            str(TARGET_DEBOUNCE_MS))
                       + '</div>'),
        'comment': ('<div class="pf-field">'
                    + CARD_COMMENT_INPUT_TEMPLATE.replace('__DEBOUNCE__',
                                                          str(COMMENT_DEBOUNCE_MS))
                    + '</div>'),
        'pnl': ('<div class="pf-tiles"><div class="pf-tile pf-tile--wide" data-field="pnl">'
                '<div class="pf-tile-k">P&amp;L</div>' + CARD_PNL_TEMPLATE + '</div></div>'),
    }
    parts: List[str] = []
    grid: List[str] = []
    details: List[str] = []

    def flush() -> None:
        if grid:
            parts.append('<div class="pf-tiles">' + ''.join(grid) + '</div>')
            grid.clear()

    for column in card_columns:
        if column.tier == TIER_HEAD:
            continue
        if column.tier == TIER_PRIMARY:
            grid.append(_card_tile(column))
        elif column.tier == TIER_DETAIL:
            details.append(column)
        else:
            flush()
            parts.append(wide[column.name])
    flush()
    if details:
        # An odd number of folded tiles: the last one spans the row, so the fold has no ragged half-row.
        tiles = [_card_tile(c, wide=(i == len(details) - 1 and len(details) % 2 == 1))
                 for i, c in enumerate(details)]
        parts.append('<q-expansion-item dense dense-toggle label="Details" '
                     'class="pf-fold" header-class="pf-sym-more"><div class="pf-tiles">'
                     + ''.join(tiles) + '</div></q-expansion-item>')
    return (
        '<div class="col-12" style="width:100%">'
        '<div class="pf-sym-card" :class="{\'pf-sym-card--sel\': props.selected, '
        '\'pf-sym-card--excl\': props.row.excluded, \'pf-sym-card--frozen\': props.row.frozen}">'
        '<div class="pf-sym-head">'
        '<q-checkbox v-model="props.selected" />'
        '<span v-if="props.row.flag" :title="\'Also in: \' + props.row.labels" '
        'style="color:#f6ad55;font-weight:600">{{ props.row.flag }}</span>'
        '<span class="pf-sym-name">{{ props.row.symbol }}</span>'
        + SYMBOL_CHIPS_TEMPLATE +
        '</div>' + ''.join(parts) + '</div></div>')


#: The label header's cells, tagged so the phone layout can address them. The tag
#: is on the ELEMENT; the repaints that ``classes(replace=...)`` keep it by
#: prefixing it (see ``DELTA_CELL_CLASSES``).
BAR_CELL_PREFIX = 'pf-b-'
BAR_ROW_CLASS = 'pf-bar-row'

LABEL_BAR_PHONE_CSS = phone_media(r"""
    /* THE LABEL HEADER, on a phone. Eleven cells on one no-wrap line become three:
       identity (tag, badges, name, count, edit, info), the money and the bar, then
       the sentences that explain them. Widths the desktop pins per cell would each
       be a whole line here, so they go. */
    .pf-bar-row.pf-bar-row { flex-wrap: wrap !important; row-gap: 4px;
        align-items: center; }
    /* THE LABEL IS A CARD TOO: its own background, a 1px line, a 12px gap to the next. */
    .q-expansion-item:has(.pf-bar-row) { border: 1px solid rgba(255,255,255,0.16);
        border-radius: 12px; background: #232a3d !important; margin-bottom: 12px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.35); }
    /* a divider between the identity line and the figures under it */
    .pf-bar-row.pf-bar-row::before { content: ""; order: 9; flex: 0 0 100%;
        height: 1px; background: rgba(255,255,255,0.22); margin: 2px 0 4px; }
    .pf-bar-row.pf-bar-row > * { width: auto !important; min-width: 0 !important;
        max-width: 100% !important; }
    .pf-bar-row > .pf-b-icon, .pf-bar-row > .pf-b-edit, .pf-bar-row > .pf-b-sim,
    .pf-bar-row > .pf-b-info {
        padding: 8px; box-sizing: content-box; font-size: 24px; }
    /* ONE CARD, not a box in a box: the expansion's header row and its container each
       painted their own translucent panel and padding inside the card above. */
    .q-expansion-item:has(.pf-bar-row) > .q-expansion-item__container {
        background: transparent !important; }
    .q-expansion-item:has(.pf-bar-row) .q-item { background: transparent !important;
        padding: 8px 6px 8px 10px !important; }
    /* LINE 1: the FULL label name, bold, wrapping allowed (never an ellipsis).
       LINE 2: colour tag, badges, symbol count, edit, simulator, info -- 40px tap targets. */
    .pf-bar-row.pf-bar-row > .pf-b-name { order: 1; flex: 1 1 100% !important;
        font-size: 1.1rem; font-weight: 700 !important; line-height: 1.25;
        white-space: normal !important; overflow: visible !important;
        text-overflow: clip !important; overflow-wrap: anywhere; }
    .pf-bar-row > .pf-b-icon { order: 2; }
    .pf-bar-row > .pf-b-zero { order: 2; }
    .pf-bar-row > .pf-b-warn { order: 2; }
    .pf-bar-row > .pf-b-count { order: 3; }
    .pf-bar-row > .pf-b-edit { order: 4; margin-left: auto; }
    .pf-bar-row > .pf-b-sim { order: 4; }
    .pf-bar-row > .pf-b-info { order: 5; }
    .pf-bar-row.pf-bar-row > .pf-b-value { order: 10; flex: 1 1 auto !important;
        text-align: left; font-size: 1rem; font-weight: 600; }
    .pf-bar-row > .pf-b-pct { order: 11; font-size: 0.95rem; }
    .pf-bar-row.pf-bar-row > .pf-b-bar { order: 12; flex: 1 1 100% !important; }
    .pf-bar-row.pf-bar-row > .pf-b-target, .pf-bar-row.pf-bar-row > .pf-b-delta,
    .pf-bar-row.pf-bar-row > .pf-b-last, .pf-bar-row.pf-bar-row > .pf-b-pnl,
    .pf-bar-row.pf-bar-row > .pf-b-pnl > * {
        white-space: normal !important; overflow: visible !important;
        text-overflow: clip !important; font-size: 0.875rem !important;
        text-align: left; }
    .pf-bar-row.pf-bar-row > .pf-b-target { order: 13; flex: 1 1 100% !important; }
    .pf-bar-row.pf-bar-row > .pf-b-delta { order: 14; flex: 1 1 auto !important; }
    .pf-bar-row.pf-bar-row > .pf-b-last { order: 15; }
    .pf-bar-row.pf-bar-row > .pf-b-pnl { order: 16; flex: 1 1 100% !important;
        flex-wrap: wrap !important; }
""")

#: The symbol card's own look (card mode is only ever on at phone width, so this is
#: not media-gated -- a desktop never renders these classes).
SYMBOL_CARD_CSS = r"""
    /* THE SYMBOL CARD: a distinct card (its own background, a 1px line, a 12px gap to the
       next one), a header row, a strict two-column grid of equal TILES, two outlined
       inputs of one height, and a full-width Details fold. One value size (16px) and one
       caption size (11px) throughout. */
    .pf-sym-card { border: 1px solid rgba(255,255,255,0.16); border-radius: 12px;
        padding: 10px 12px 12px; margin: 0 0 12px; width: 100%;
        background: #232a3d; box-shadow: 0 1px 3px rgba(0,0,0,0.35); }
    .pf-sym-card--sel { border-color: #00d4aa; }
    .pf-sym-head { display: flex; align-items: center; gap: 8px; padding-bottom: 8px;
        margin-bottom: 10px; border-bottom: 1px solid rgba(255,255,255,0.10); }
    .pf-sym-name { font-size: 1.2rem; font-weight: 700; line-height: 1.1; }
    .pf-sym-head > .row { margin-left: auto; flex-wrap: nowrap !important;
        justify-content: flex-end !important; gap: 2px !important; }
    .pf-sym-head .q-btn { min-width: 32px; min-height: 32px; }
    .pf-tiles { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px; margin: 10px 0; }
    .pf-tile { display: flex; flex-direction: column; min-width: 0; min-height: 4rem;
        padding: 8px 10px; border-radius: 8px; background: rgba(255,255,255,0.04); }
    .pf-tile--wide { grid-column: 1 / -1; min-height: 0; }
    .pf-tile-k { font-size: 11px; line-height: 1.2; letter-spacing: 0.05em;
        text-transform: uppercase; color: #94a3b8; }
    .pf-tile-v { font-size: 16px; line-height: 1.3; margin-top: 3px; font-weight: 600;
        font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
    .pf-tile-sub { font-size: 12px; line-height: 1.3; margin-top: 2px;
        font-variant-numeric: tabular-nums; }
    .pf-sub-k { color: #94a3b8; }
    .pf-pnl-rest { word-break: keep-all; }
    .pf-sym-card .text-negative { color: #f87171 !important; }
    .pf-sym-card .text-positive { color: #4ade80 !important; }
    .pf-field { margin: 10px 0; }
    .pf-sym-card .q-field__control { min-height: 44px; height: 44px; }
    .pf-sym-card .q-field--outlined .q-field__control:before { border-color: rgba(255,255,255,0.35); }
    .pf-sym-card .q-field__native, .pf-sym-card .q-field__input { min-height: 44px; font-size: 16px; }
    .pf-fold { margin-top: 10px; border: 1px solid rgba(255,255,255,0.14);
        border-radius: 8px; background: rgba(255,255,255,0.03); }
    .pf-sym-more { min-height: 44px; color: #cbd5e1; font-size: 0.95rem; }
    .pf-fold .pf-tiles { margin: 0; padding: 0 8px 10px; }
    .q-table__grid-content { padding: 0 !important; }
"""

PROTECT_CSS = r"""
    /* THE TP/SL SHIELD AND THE EXCLUDE EYE sit in the symbol cell's icon group, the size of the (i). */
    .pf-icons .q-btn { min-width: 0; }
    /* the take-profit rows' fields may shrink so price + share + delete stay on one desktop line */
    .pf-tp-row .q-field { min-width: 0; }
    /* THE LABEL HEADER'S COUNT PILL: total | profitable | losing | excluded, touching segments. */
    .pf-seg { border-radius: 10px; overflow: hidden; gap: 1px !important; }
    .pf-seg .pf-seg-part { border-radius: 0; padding: 2px 7px; font-weight: 700; }
    /* AN EXCLUDED ROW is greyed (it is outside the managed money); its icon group stays readable. */
    .pf-row-excluded td { opacity: 0.55; }
    .pf-row-excluded td:has(.pf-icons) { opacity: 1; }
    .pf-sym-card--excl .pf-tiles, .pf-sym-card--excl .pf-field { opacity: 0.55; }
    /* A FROZEN ROW keeps its colours (it is still part of the maths) and gets a blue left edge. */
    .pf-row-frozen td:first-child { box-shadow: inset 3px 0 0 #38bdf8; }
    .pf-sym-card--frozen { box-shadow: inset 3px 0 0 #38bdf8; }
"""

PROTECT_PHONE_CSS = phone_media("""
    /* THE TP/SL DIALOG on a phone: each take-profit row is a full-width price over a share box
       and the delete button, never three fields squeezed into 340px. */
    .pf-tp-row.pf-tp-row { flex-wrap: wrap !important; row-gap: 4px; }
    .pf-tp-row.pf-tp-row > .flex-grow { flex: 1 1 100% !important; }
    .pf-tp-row.pf-tp-row > .w-32 { flex: 1 1 auto !important; width: auto !important; }
    .pf-prot-dialog .q-field__control { min-height: 44px; }
    /* the symbol head's icon buttons keep a thumb-sized target (beats .pf-icons .q-btn {min-width:0}) */
    .pf-sym-head .pf-icons .q-btn { min-width: 40px; min-height: 40px; }
    .pf-bar-row > .pf-b-excl { order: 3; }
""")

PHONE_SWATCH_CSS = phone_media("""
    .pf-swatch { width: 36px !important; height: 36px !important; }
""")


#: THE PAGE'S STYLESHEET IS SERVED AS A FILE, not only injected with ``ui.add_css``.
#: On the operator's iPhone the symbol cards arrived with NONE of their rules (no
#: border, no grid, caption and value run together: "Current value390.94") while the
#: global ``styles.css`` -- linked from the head -- applied. ``ui.add_css`` is JavaScript
#: (``addStyle(...)``) run in the page; a plain ``<link>`` is the mechanism that has
#: demonstrably worked on that phone, and it is cacheable. The file is generated from
#: ``page_phone_css()`` (a test pins the two equal) and the URL carries a content hash
#: so a changed sheet is never served stale.
PAGE_CSS_FILENAME = 'portfolio_allocation.css'


def page_css_path():
    from pathlib import Path
    return Path(__file__).resolve().parents[1] / 'static' / PAGE_CSS_FILENAME


def page_css_link_html() -> str:
    """The ``<link>`` that loads the page stylesheet, versioned by content. Pure."""
    import hashlib
    digest = hashlib.md5(page_phone_css().encode('utf-8')).hexdigest()[:10]
    return f'<link rel="stylesheet" href="/static/{PAGE_CSS_FILENAME}?v={digest}">'


def write_page_css() -> None:
    """Regenerate ``static/portfolio_allocation.css`` from ``page_phone_css()``.
    Run ``python -c "from ba2_trade_platform.ui.pages.portfolio_allocation import
    write_page_css; write_page_css()"`` after changing any phone CSS."""
    page_css_path().write_text(page_phone_css(), encoding='utf-8', newline='\n')


def page_phone_css() -> str:
    """Every stylesheet rule this page's phone layout needs, in one string. Pure.

    Added by ``content()`` with the page's other ``ui.add_css``; the wizard's dialog
    is built later and relies on it being there already.
    """
    return '\n'.join((GENERIC_PHONE_CSS, LABEL_BAR_PHONE_CSS, SYMBOL_CARD_CSS,
                      PROTECT_CSS, PROTECT_PHONE_CSS,
                      PHONE_SWATCH_CSS, wizard_phone_card_css()))


_PHONE_REGISTRIES: Dict[Any, PhoneTableRegistry] = {}


def _forget_phone_registry(client) -> None:
    """``client.on_delete`` handler. NiceGUI hands it the CLIENT, so a ``cid=`` default
    argument would be silently overwritten with it and the pop would never match."""
    _PHONE_REGISTRIES.pop(client.id, None)


def _phone_tables() -> PhoneTableRegistry:
    """This client's registry of card-mode tables. One per browser tab: the breakpoint
    event is scoped to the client that emitted it, and a table must be re-pinned by
    ITS OWN tab's viewport. Weakly-held tables, so a refresh frees the old ones;
    the registries themselves are dropped with the client."""
    client = ui.context.client
    registry = _PHONE_REGISTRIES.get(client.id)
    if registry is None:
        registry = _PHONE_REGISTRIES[client.id] = PhoneTableRegistry()
        client.on_delete(_forget_phone_registry)
    return registry


def dividends_as_of_text(as_of: datetime, now: Optional[datetime] = None) -> str:
    """When a STORED dividend copy was fetched, in local time: ``HH:MM`` today, ``YYYY-MM-DD HH:MM`` on an
    earlier day (so yesterday's 18:02 cannot read as today's)."""
    local = as_of.astimezone()
    today = (now or datetime.now().astimezone()).astimezone().date()
    return local.strftime('%H:%M') if local.date() == today else local.strftime('%Y-%m-%d %H:%M')


def symbol_table_columns(dividends_as_of: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The symbol table's column definitions. ONE list, read by the table and by
    the phone card spec check (``SYMBOL_CARD``).

    ``dividends_as_of``: when the "w/ div" half of the P&L cells comes from the STORED dividend copy
    (``services.portfolio``), its fetch time -- the P&L header then says so. None (a live read): plain "P&L"."""
    # The LABELS column is gone. Every row inside a label's own section repeated the
    # same value, and the section header already says which label this is; the one
    # case where the value differs -- a symbol carrying two managed labels -- is
    # named by the ⚠ cell's tooltip, which is why ``labels`` stays in the row DATA.
    # The table is built here and nowhere else (no cross-label or "all symbols" view
    # reuses it), so there is nothing to make the column conditional for.
    columns = [
        {'name': 'flag', 'label': '', 'field': 'flag', 'align': 'center'},
        {'name': 'symbol', 'label': 'Symbol', 'field': 'symbol', 'sortable': True, 'align': 'left'},
        # The ⓘ, beside the symbol it describes rather than at the far end of
        # eleven columns. ``field`` is required by Quasar and is never printed --
        # the slot below draws a button over it.
        {'name': 'info', 'label': '', 'field': 'symbol', 'align': 'center'},
        # No "Current value" column (2026-12-01): it always duplicated another one -- the cost basis in ``cost``
        # valuation mode, quantity x price (the market value) in ``market`` mode. ``current_value`` stays in the
        # row DATA: the two percentage columns and "Load current" are measured with it.
        # THE HELD SHARES, beside the held money they are the other half of. This
        # column already existed, out past ``Target value`` and wearing the buy/sell
        # change as its caption -- which reads as a target column, and had the
        # operator asking for the current quantity to be "added". It was never
        # added: it moved, and the change moved with the TARGET quantity below,
        # which is the figure it is a change to.
        {'name': 'quantity', 'label': 'Qty', 'field': 'quantity', 'sortable': True, 'align': 'right'},
        # AGAINST THE LABEL'S TARGET MONEY, not against what the label happens to
        # hold (2026-09-05). The old denominator was the label's own held total, so
        # the column summed to exactly 100% on every label whatever its funding --
        # a label holding twice its target read as perfectly balanced. Over 100%
        # here now means over-subscribed and under means under-invested, which is
        # what the reader is looking for. The header names the denominator: an
        # unqualified "% of label" is what made the old figure misread.
        {'name': 'pct_of_label_target', 'label': '% of label tgt',
         'field': 'pct_of_label_target', 'sortable': True, 'align': 'right'},
        {'name': 'pct_of_total', 'label': '% of total', 'field': 'pct_of_total', 'sortable': True, 'align': 'right'},
        # "Share of label %", not "Target %": the label header above prints a target
        # too, and that one is a share of the PORTFOLIO. Two different quantities
        # under one word is what made "target 0.0%" over a column of 20s look wrong.
        # NARROWED. The cell holds a number box, not prose, and at its natural width the
        # header text was setting the column -- pushing the money columns, which the eye
        # actually compares down the page, off to the right.
        {'name': 'weight_pct', 'label': 'Share of label %', 'field': 'weight_pct',
         'sortable': True, 'align': 'right', 'style': 'width: 108px',
         'headerStyle': 'width: 108px; white-space: normal'},
        # "Last %", immediately after the box it is the history OF. Its denominator
        # is the same one -- a share of THIS label -- so it needs no clause of its
        # own; a blank cell means the symbol has never been allocated.
        {'name': 'previous_weight_pct', 'label': 'Last %', 'field': 'previous_weight_pct', 'sortable': True, 'align': 'right'},
        {'name': 'target_value', 'label': 'Target value', 'field': 'target_value', 'sortable': True, 'align': 'right'},
        # The shares that money buys, and under it the change from what is held --
        # the pair the order is actually placed from. Both are written by
        # ``_write_row_deltas``, so a share edit moves the two together or neither.
        {'name': 'target_quantity', 'label': 'Target qty', 'field': 'target_quantity', 'sortable': True, 'align': 'right'},
        {'name': 'cost_basis', 'label': 'Cost basis', 'field': 'cost_basis', 'sortable': True, 'align': 'right'},
        {'name': 'price', 'label': 'Price', 'field': 'price', 'sortable': True, 'align': 'right'},
        {'name': 'market_value', 'label': 'Market value', 'field': 'market_value', 'sortable': True, 'align': 'right'},
        # Unrealised P&L, money and percent in one pre-formatted string. It is a
        # STRING and not two numeric columns because half its values are not
        # numbers at all -- "-", "- (no price)", "no cost basis" -- and rendering
        # those as 0.00 is the failure mode this platform has actually paid for.
        {'name': 'pnl', 'field': 'pnl', 'align': 'right',
         'label': 'P&L' if dividends_as_of is None
         else f'P&L (w/ div as of {dividends_as_of_text(dividends_as_of)})'},
        {'name': 'comment', 'label': 'Comment', 'field': 'comment', 'align': 'left'},
    ]
    return columns


check_card_columns(SYMBOL_CARD, [c['name'] for c in symbol_table_columns()])


async def apply_exclusion_change(account_id: int, symbol: str, currently_excluded: bool,
                                 note: Optional[str], refresh) -> bool:
    """Write the exclude / include decision, tell the operator, redraw. Returns whether it was
    written (a failure is shown and logged, never swallowed)."""
    symbol = symbol.strip().upper()
    try:
        if currently_excluded:
            await asyncio.to_thread(exclusion_store.include_symbol, account_id, symbol)
        else:
            await asyncio.to_thread(exclusion_store.exclude_symbol, account_id, symbol, note=note)
    except Exception as e:  # noqa: BLE001 -- shown, not swallowed
        logger.error(f'Toggling exclusion of {symbol} failed: {e}', exc_info=True)
        ui.notify(f'Could not change {symbol}: {e}', type='negative')
        return False
    ui.notify(f"{symbol} {'included in' if currently_excluded else 'excluded from'} allocation",
              type='positive')
    await refresh()
    return True


async def apply_freeze_change(account_id: int, symbol: str, currently_frozen: bool,
                              note: Optional[str], refresh) -> bool:
    """Write the freeze / unfreeze decision, tell the operator, redraw. Returns whether it was
    written (a failure is shown and logged, never swallowed)."""
    symbol = symbol.strip().upper()
    try:
        if currently_frozen:
            await asyncio.to_thread(freeze_store.unfreeze_symbol, account_id, symbol)
        else:
            await asyncio.to_thread(freeze_store.freeze_symbol, account_id, symbol, note=note)
    except Exception as e:  # noqa: BLE001 -- shown, not swallowed
        logger.error(f'Toggling freeze of {symbol} failed: {e}', exc_info=True)
        ui.notify(f'Could not change {symbol}: {e}', type='negative')
        return False
    ui.notify(f"{symbol} {'unfrozen' if currently_frozen else 'frozen'}", type='positive')
    await refresh()
    return True


def _open_freeze_dialog(account_id: int, symbol: str, frozen: Dict[str, Any], refresh) -> None:
    """Freeze / unfreeze ONE symbol. Always confirmed: it changes what the next rebalance trades.

    Freezing does not touch protective TP/SL orders; unfreezing is explicit."""
    symbol = symbol.strip().upper()
    currently = symbol in frozen
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-[520px]'):
        if currently:
            ui.label(f'Unfreeze {symbol}?').classes('text-h6')
            ui.label('Rebalancing may buy or sell it again and its share counts in the label maths '
                     'as normal at the next rebalance.').classes('text-xs text-secondary-custom')
            note = None
        else:
            ui.label(f'Freeze {symbol}?').classes('text-h6')
            ui.label('A rebalance will place NO order for it (no buy, sell or resize) and protective '
                     'TP/SL orders stay exactly as they are. Its CURRENT value is fixed and taken out of '
                     'the money the other symbols share, in proportion to their shares. Its stored '
                     'share is kept, so unfreezing restores the original targets.'
                     ).classes('text-xs text-secondary-custom')
            note = ui.input('Note (optional)', placeholder='e.g. waiting for earnings') \
                .props('dense outlined').classes('w-full')

        async def _go() -> None:
            done = await apply_freeze_change(
                account_id, symbol, currently,
                (note.value or None) if note is not None else None, refresh)
            if done:
                dialog.close()

        with ui.row().classes('w-full justify-end gap-2 mt-2 pf-actions'):
            ui.button('Cancel', on_click=dialog.close).props('flat')
            ui.button('Unfreeze' if currently else 'Freeze', on_click=_go) \
                .props('color=primary').mark(MARKER_FREEZE_TOGGLE)
    dialog.open()


def _open_exclusion_dialog(account_id: int, symbol: str, exclusions: Dict[str, Any], refresh) -> None:
    """Exclude / include ONE symbol for allocation. Always confirmed: it changes what the next run trades.

    Excluding does not touch protective TP/SL orders (they stay exactly as they are); including is
    explicit."""
    symbol = symbol.strip().upper()
    currently = symbol in exclusions
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-[520px]'):
        if currently:
            ui.label(f'Include {symbol} in allocation again?').classes('text-h6')
            ui.label('It counts in its labels again: rebalancing may buy or sell it and its share '
                     'is part of the label maths.').classes('text-xs text-secondary-custom')
            note = None
            over = labels_over_allocated_by_include(account_id, symbol)
            if over:
                ui.label("WARNING: including it again puts "
                         + "; ".join(f"{lb} at {total:g}%" for lb, total in over)
                         + " of its stored shares, over 100%. Nothing is blocked: the engine scales the "
                           "shares down, but check the label's shares.").classes('text-sm') \
                    .style('color:#f87171')
        else:
            ui.label(f'Exclude {symbol} from allocation?').classes('text-h6')
            ui.label('The allocator will not buy or sell it, its value is outside the label and the '
                     'investable base, and its share is ignored (the other symbols are scaled over '
                     'the enabled ones). It stays visible in its label. Protective TP/SL orders stay '
                     'exactly as they are.').classes('text-xs text-secondary-custom')
            note = ui.input('Note (optional)', placeholder='e.g. bought manually').props('dense outlined') \
                .classes('w-full')
            emptied = labels_left_without_symbols(account_id, symbol)
            if emptied:
                ui.label(f"WARNING: {', '.join(emptied)} would have no enabled symbol left while it has a "
                         f"non-zero target. The allocator refuses such a label and that blocks the WHOLE "
                         f"rebalance until you set its target to 0 or include a symbol."
                         ).classes('text-sm').style('color:#f87171')

        async def _go() -> None:
            done = await apply_exclusion_change(
                account_id, symbol, currently,
                (note.value or None) if note is not None else None, refresh)
            if done:
                dialog.close()

        with ui.row().classes('w-full justify-end gap-2 mt-2 pf-actions'):
            ui.button('Cancel', on_click=dialog.close).props('flat')
            ui.button('Include again' if currently else 'Exclude', on_click=_go) \
                .props('color=primary').mark(MARKER_EXCLUDE_TOGGLE)
    dialog.open()


def check_protection_now(account_id: int):
    """The explicit 'Check TP/SL orders now' action. Blocking (broker reads).

    Runs the same reconcile the account refresh runs (fills, lost orders, resizes) and the GTC
    renewal; the page never does this on load. Returns the ``ReconcileReport``.
    """
    from ...core.utils import get_account_instance_from_id
    account = get_account_instance_from_id(account_id)
    if account is None:
        raise RuntimeError(f"Account {account_id} could not be instantiated")
    report = protect_svc.reconcile_account(account)
    protect_svc.renew_expiring(account)
    return report


async def _check_protection_clicked(account_id) -> None:
    if account_id is None:
        ui.notify('No account selected', type='warning')
        return
    try:
        report = await asyncio.to_thread(check_protection_now, int(account_id))
    except Exception as e:  # noqa: BLE001 -- shown, not swallowed
        logger.error(f'TP/SL check failed for account {account_id}: {e}', exc_info=True)
        ui.notify(f'TP/SL check failed: {e}', type='negative')
        return
    ui.notify(f'TP/SL checked: {report.checked} order(s) read, {len(report.new_fills)} fill(s), '
              f'{len(report.alarms)} alarm(s). Press Refresh to redraw.', type='info')


def labels_left_without_symbols(account_id: int, symbol: str) -> List[str]:
    """Managed labels with a NON-ZERO target that would have NO enabled symbol left if ``symbol``
    were excluded. The engine refuses a funded label with no symbols (ERROR_LABEL_NO_SYMBOLS) and
    that blocks the WHOLE rebalance, so the exclude dialog warns first.
    """
    from ...core.utils import get_symbols_by_label
    symbol = symbol.strip().upper()
    managed = [m for m in get_managed_labels(account_id) if float(m.target_pct or 0.0) > 0.0]
    members = get_symbols_by_label([m.label for m in managed])
    excluded = exclusion_store.excluded_symbols(account_id)
    out = []
    for m in managed:
        syms = [x.strip().upper() for x in members.get(m.label, [])]
        if symbol in syms and not [x for x in syms if x != symbol and x not in excluded]:
            out.append(m.label)
    return out


def labels_over_allocated_by_include(account_id: int, symbol: str) -> List[Tuple[str, float]]:
    """``[(label, stored total %)]`` for the managed labels holding ``symbol`` whose STORED shares, with
    this symbol's included, sum to more than 100%. A warning only (the operator's call, 2026-10-05):
    re-including is never blocked. Pure over the store reads."""
    from ...core.utils import get_symbols_by_label
    symbol = symbol.strip().upper()
    managed = get_managed_labels(account_id)
    members = get_symbols_by_label([m.label for m in managed])
    out = []
    for m in managed:
        syms = [x.strip().upper() for x in members.get(m.label, [])]
        if symbol not in syms:
            continue
        rows = get_symbol_rows(account_id, m.label)
        total = sum(float(rows[s].weight_pct) for s in syms if s in rows)
        if total > 100.0 + 0.005:
            out.append((m.label, round(total, 2)))
    return out


def _protection_fields(protection: Dict[str, Any], symbol: str, quantity: float) -> Dict[str, Any]:
    """The row fields of the Set TP/SL control for one symbol. Pure over its arguments."""
    if not protection['supported']:
        return protect_view.row_fields(False, None)
    entry = protection['items'].get(symbol)
    if entry is None:
        status = protect_svc.status_for(None, quantity)
        note = None
        alert = (None, None)
    else:
        status = protect_svc.status_for(entry[0], quantity, entry[1])
        note = entry[0].last_fill_note
        alert = (entry[0].alert_code, entry[0].alert_message)
    return protect_view.row_fields(True, status, note, alert[0], alert[1])


def _render_label_body(account_id: int, view, refresh, *, live=None) -> None:
    """One managed label's target box, comment box, symbol table and controls.

    ``live`` is the render's figure registry (``_new_live_state``). It is optional
    only so that the body can be drawn in isolation; without it the boxes still
    persist, but there is no base notional to recompute the money against and
    nothing else on the page to keep in step.
    """
    if live is None:
        live = _new_live_state()
    _register_view(live, view)
    label_symbols = [r.symbol for r in view.rows]
    live['weights'][view.label] = {r.symbol: float(r.weight_pct)
                                   for r in view.rows if r.weight_pct is not None}

    with ui.row().classes(f'w-full items-center gap-2 {ACTIONS_CLASS}'):
        # THE label target, on the page at last. It used to be reachable only from
        # inside the Allocate wizard, which is why every label on an untouched
        # account sat at 0 while the table below printed a share of nothing.
        target_input = ui.number(
            label='Portfolio target %', value=view.target_pct, min=0, max=100,
            suffix='%',
            on_change=lambda e, lbl=view.label: _save_label_target(
                account_id, live, lbl, e.value)
        ).props(f'dense outlined step=any debounce={TARGET_DEBOUNCE_MS}').classes('w-44')
        live['label_inputs'][view.label] = target_input
        ui.input('Label comment', value=view.comment or '',
                 on_change=lambda e, lbl=view.label: _save_label_comment(account_id, lbl, e.value)
                 ).props(f'dense outlined debounce={COMMENT_DEBOUNCE_MS}').classes('flex-grow')
        ui.button('Add symbol', icon='add',
                  on_click=lambda lbl=view.label: _open_add_symbol_dialog(account_id, lbl, refresh)
                  ).props('outline dense')
    # The sentence that resolves the collision the user tripped over: the box above
    # is a share of the INVESTABLE POOL, the column below is a share of THIS LABEL.
    # Its first half used to say "of the whole portfolio", which is false whenever a
    # reserve is set -- and the row beside it said so, which is how it was caught.
    ui.label(LABEL_TARGET_CAPTION).classes('text-xs text-secondary-custom')

    rows = [{
        'flag': '⚠' if r.multi_label else '',
        'symbol': r.symbol,
        # '' rather than None: the ⓘ template tests it with ``v-if`` to decide whether
        # there is a second line to draw, and Quasar prints a bare ``null`` if it is
        # handed one. An unnamed instrument shows the symbol alone.
        'company_name': r.company_name or '',
        # KEPT although the Labels COLUMN is gone: the ⚠ cell's tooltip is now the
        # only place a symbol's other managed labels are named, and it reads this.
        'labels': ', '.join(r.labels),
        # The two broker-fact chips beside the ⓘ, PRE-RESOLVED here rather than
        # decided in the Vue template: '' means "no chip", which is what an absent
        # fact must produce, and keeping the tri-state reasoning in Python is what
        # stops a ``v-if`` on a falsy None from quietly reading as "the broker
        # said no". ``frac_strike`` marks the False case, so "whole shares only"
        # is never mistaken for "fractionable" at a glance.
        **_symbol_fact_fields(live['symbol_facts'].get(r.symbol)),
        **_symbol_stat_fields(live['symbol_stats'].get(r.symbol)),
        **_protection_fields(live['protection'], r.symbol, r.quantity),
        # The operator's manual disable: badge, toggle, tooltip. An excluded row is greyed.
        **protect_view.exclusion_fields(live['exclusions'].get(r.symbol)),
        # The operator's freeze: snowflake button + 'frozen' badge. A frozen row's TARGET is its current
        # value and its 'eff.' share its current share of the label (see ``build_label_views(frozen=)``).
        **protect_view.freeze_fields(live['frozen'].get(r.symbol)),
        # The share an ENABLED row is really solved with when its label has an excluded symbol.
        'eff_weight_pct': r.effective_weight_pct,
        'eff_weight': protect_view.effective_weight_text(r.weight_pct, r.effective_weight_pct),
        'current_value': round(r.current_value, 2),
        # BOTH label denominators travel to the browser. ``pct_of_label_target`` is
        # what the "% of label tgt" COLUMN prints -- the label's target money, so an
        # over-subscribed label's rows sum past 100% instead of always landing on it
        # (2026-09-05). ``pct_of_label`` stays because ``_write_row_deltas`` feeds it
        # to ``symbol_delta`` for the share-point hint under the Share-of-label box,
        # which is only meaningful against the label's own composition.
        'pct_of_label': round(r.pct_of_label, 2),
        'pct_of_label_target': round(r.pct_of_label_target, 2),
        'pct_of_total': round(r.pct_of_total, 2),
        # None, never 0.0: a symbol with no stored weight and a page with no base
        # notional have no target, and 0.00 there would be a claim rather than a gap.
        'weight_pct': None if r.weight_pct is None else round(r.weight_pct, 2),
        'target_value': None if r.target_value is None else round(r.target_value, 2),
        # The share the LAST run used, and this row's unrealised profit. Both moved
        # off the Allocate wizard's step 2, which was the only screen that could
        # answer either question -- and which no longer holds the weight boxes.
        # ``None``, never 0.0: a symbol that has never been allocated has no last.
        'previous_weight_pct': (None if r.previous_weight_pct is None
                                else round(r.previous_weight_pct, 2)),
        # The ENGINE's wording, formatted here rather than in the browser: every
        # "may this be shown at all" branch -- blank versus 0.00, a percentage
        # versus "no cost basis" -- is a decision, and decisions are not Quasar's.
        'pnl': format_unrealised_pnl(r.pnl),
        # Coloured from the AMOUNT, never by parsing the rendered string: that string
        # can be "-" (unmeasurable) or carry a "no cost basis" note, and a leading '-'
        # in it is not always a loss. ``delta_color`` is the same function the live
        # deltas use, so the two greens and the two reds are the same two colours.
        'pnl_color': delta_color(r.pnl.amount),
        # THE "w/ div" HALF IS COLOURED BY ITS OWN SIGN, as it already was on the label
        # bar above. The two numbers disagree on exactly the rows worth looking at -- an
        # income sleeve down on price and up on total return -- and painting the whole
        # caption by the FIRST one reports the opposite of what the second says. The row
        # carried one string in one span, so a symbol like BLOX (-0.65% raw, +16.97% with
        # dividends) read entirely red. Operator, 2026-09-07: "keep the raw red, and div
        # green" -- true of the bar since then, and now of the table under it.
        #
        # Split HERE, by the shared splitter, never by a regex in the browser:
        # head + div + tail is exactly ``format_unrealised_pnl`` and a caption that
        # somehow lost its note degrades to one colour instead of raising in a render loop.
        **dict(zip(('pnl_head', 'pnl_div', 'pnl_tail'),
                   (lambda parts: (parts[0], parts[1] or '', parts[2]))(
                       split_unrealised_pnl(r.pnl)))),
        'pnl_div_color': pnl_div_delta_color(r.pnl),
        # Bumped when an edit is REFUSED, and used as the ``:key`` of the cell's
        # input so the refusal actually puts the typed text back -- see
        # ``_revert_symbol_cell``.
        'weight_key': 0,
        'quantity': round(r.quantity, 4),
        'cost_basis': round(r.cost_basis, 2),
        # ``cost`` valuation mode: ``current_value`` above is the cost basis, and the
        # share columns must convert the way the engine does (``symbol_target_quantity``).
        'cost_valued': view.valuation_mode == VALUATION_MODE_COST,
        'price': None if r.price is None else round(r.price, 4),
        'market_value': None if r.market_value is None else round(r.market_value, 2),
        'comment': r.comment or '',
    } for r in view.rows]

    # The deltas, stamped through the SAME writer the edit path uses, so the first
    # render and every later one agree about what a change looks like.
    for row in rows:
        # What the Global / Local toggle switches BACK to (see ``_apply_change_scope``).
        row['target_value_global'] = row['target_value']
        _write_row_deltas(row)

    columns = symbol_table_columns(dividends_as_of=live['dividends_as_of'])

    table = ui.table(columns=columns, rows=rows, row_key='symbol',
                     selection='multiple').classes('w-full dark-pagination')
    # PHONE: the same table in Quasar's card mode (``grid``), one card per row. The
    # ``:grid`` expression reads the viewport once on render; the registry re-pins it
    # when the viewport crosses the breakpoint (a rotated phone). See
    # ``ui/utils/responsive.py`` and ``SYMBOL_CARD``.
    table.props(phone_grid_prop())
    table.add_slot('item', symbol_card_template())
    _phone_tables().register(table)
    live['tables'][view.label] = table
    if view.label in live['local_change']:
        # Left on Local before this redraw: the table comes back on the label's own money.
        _apply_change_scope(live, view.label)
    # WHAT AN UNSET SHARE IS SHOWING. The default used to be the fair share, which
    # would have BOUGHT a newly added symbol; it is the symbol's actual share now,
    # so a symbol the account does not hold sits at 0% and will not be. That is
    # correct and it is surprising, which is exactly the pair that needs a caption.
    ui.label(SHARE_DEFAULT_NOTE).classes('text-xs text-secondary-custom')
    # HOW FAR THE SHARES ABOVE GET TO 100. The same component as the panel header's
    # bar, one denominator down: that one is this label's share of the investable
    # pool, this one is its symbols' shares of the label. The caption on each says
    # which, because two bars two inches apart on two denominators is exactly the
    # collision this page has been unpicking.
    with ui.row().classes(f'w-full items-center gap-3 no-wrap {WRAP_ROW_CLASS}') \
            .style(TABULAR_NUMS).mark(MARKER_SYMBOL_BAR_ROW):
        ui.label(SYMBOL_TOTAL_BAR_CAPTION).classes('w-40 text-xs text-secondary-custom')
        symbol_bar_widgets = _render_mini_bar(
            fill_marker=MARKER_SYMBOL_BAR_FILL, notch_marker=MARKER_SYMBOL_BAR_NOTCH)
        symbol_bar_widgets['pct'] = ui.label('').classes('w-16 shrink-0 text-right')
        symbol_bar_widgets['delta'] = ui.label('').classes(SYMBOL_DELTA_CELL_CLASSES)
        # The LABEL's own colour, resolved through the one helper the icon and the
        # header bar use, so a recolour reaches all three or none.
        symbol_bar_widgets['color'] = resolve_label_icon_color(view.color)
    live['symbol_bars'][view.label] = symbol_bar_widgets
    _apply_symbol_bar(live, view.label)
    table.add_slot('body-cell-flag', r'''
        <q-td :props="props">
            <span v-if="props.value" :title="'Also in: ' + props.row.labels"
                  style="color:#f6ad55;font-weight:600">{{ props.value }}</span>
        </q-td>
    ''')
    # The row's OWN symbol, read off ``props.row`` in the template and carried by
    # the emit. A NiceGUI cell slot is rendered ONCE and reused by Quasar for every
    # row, so a Python ``ui.button`` per row is not available inside a ``ui.table``
    # -- and the identity has to travel with the click or every row opens the same
    # symbol. That is the same wiring ``weightChange`` and ``commentChange`` below
    # use, and it leaves no loop variable for a handler to close over.
    # The two broker-fact chips sit BESIDE the ⓘ, in the same cell. They are facts
    # about the symbol, so they belong next to its identity rather than in columns of
    # their own -- and as fixed-width text they cost no horizontal room in a table
    # that already runs to thirteen columns. Each is drawn only when its string is
    # non-empty (see ``_symbol_fact_fields``): an absent broker answer draws nothing.
    table.add_slot('body-cell-info', r'''
        <q-td :props="props">
            ''' + SYMBOL_CHIPS_TEMPLATE + r'''
        </q-td>
    ''')
    table.on('symbolInfo', lambda e: _open_symbol_info([emitted_value(e)]))
    # THE TP/SL SHIELD AND THE EXCLUDE EYE live in the ``info`` cell beside the (i) (``SYMBOL_CHIPS_TEMPLATE``):
    # icons only, so they cost no column. Like ``symbolInfo`` the row's own symbol travels with the click.
    table.on('excludeToggle',
             lambda e: _open_exclusion_dialog(account_id, str(emitted_value(e)),
                                              live['exclusions'], refresh))
    # An excluded row is greyed (Quasar's ``table-row-class-fn``); its toggle stays readable.
    table.props(':table-row-class-fn="(row) => row.excluded ? \'pf-row-excluded\' : '
                '(row.frozen ? \'pf-row-frozen\' : \'\')"')
    table.on('freezeToggle',
             lambda e: _open_freeze_dialog(account_id, str(emitted_value(e)),
                                           live['frozen'], refresh))
    if live['protection']['supported']:
        table.on('protectClick',
                 lambda e: open_protection_dialog(account_id, str(emitted_value(e)), refresh))
    # THE DELTA IS THE INPUT'S ``hint``, not a sibling div. A sibling right-aligns to
    # the CELL's edge while the input's number right-aligns to the INPUT's content box,
    # and the two are not the same edge -- the delta hung a dozen pixels past the box it
    # describes. Quasar renders a hint inside ``q-field__bottom``, which shares the
    # control's box, so ``text-right`` there lands under the digits. It also reserves
    # its space unconditionally, which keeps every row the same height whether or not
    # that row has a measurable delta.
    #
    # ``:key`` is load-bearing, not decoration: the input is bound to
    # ``props.value``, so Vue's watcher only fires when THAT changes -- and a
    # REFUSED edit leaves it unchanged by definition. Bumping the key remounts the
    # input from the row data, which is how a rejected number gets put back instead
    # of sitting on screen as a value the database does not have.
    table.add_slot('body-cell-weight_pct', r'''
        <q-td :props="props">
            <q-input :key="props.row.weight_key" :model-value="props.value"
                     type="number" step="any" inputmode="decimal" dense borderless input-class="text-right"
                     class="full-width"
                     debounce="''' + str(TARGET_DEBOUNCE_MS) + r'''"
                     @update:model-value="(val) => $parent.$emit('weightChange', props.row.symbol, val)">
                <template v-slot:hint>
                    <div class="text-right"
                         :class="'text-' + props.row.share_delta_color">{{ props.row.share_delta }}</div>
                    <div v-if="props.row.eff_weight" class="text-right text-caption"
                         style="color:#94a3b8">{{ props.row.eff_weight }}</div>
                </template>
            </q-input>
        </q-td>
    ''')
    # THE LIVE CHANGE, beside the figure it applies to rather than in three more
    # columns: this table already carries fourteen and the request that added these
    # also asked for it to get NARROWER. Each delta is precomputed and coloured in
    # Python (``_write_row_deltas``); the template only prints what it is handed, so
    # "unmeasurable versus zero" is decided once, in one place, not in Vue.
    table.add_slot('body-cell-target_value', r'''
        <q-td :props="props">
            <div>{{ props.value }}</div>
            <div v-if="props.row.value_delta" class="text-caption"
                 :class="'text-' + props.row.value_delta_color">{{ props.row.value_delta }}</div>
        </q-td>
    ''')
    # On the TARGET quantity, not the held one. The caption is the distance between
    # the two columns, and it belongs under the end of that journey: printed under
    # the held shares it read as a correction to a broker fact, which is the one
    # number on the row that no edit on this page can move.
    table.add_slot('body-cell-target_quantity', r'''
        <q-td :props="props">
            <div>{{ props.value }}</div>
            <div v-if="props.row.qty_delta" class="text-caption"
                 :class="'text-' + props.row.qty_delta_color">{{ props.row.qty_delta }}</div>
        </q-td>
    ''')
    # P&L in the SAME two colours as the deltas above it. It was plain white, which
    # made the one column that is purely a gain-or-loss the only one not saying so.
    # Three spans, not one: the middle is the "w/ div" figure and it carries its OWN
    # verdict (see the row builder). ``pnl_div`` is '' when there is nothing
    # dividend-adjusted to show, and then this renders exactly the single string it always
    # did -- v-if, so no empty span and no stray spacing.
    table.add_slot('body-cell-pnl', r'''
        <q-td :props="props">
            <span :class="'text-' + props.row.pnl_color">{{ props.row.pnl_head }}</span
            ><span v-if="props.row.pnl_div" :class="'text-' + props.row.pnl_div_color"
              >{{ props.row.pnl_div }}</span
            ><span :class="'text-' + props.row.pnl_color">{{ props.row.pnl_tail }}</span>
        </q-td>
    ''')
    table.on('weightChange',
             lambda e, lbl=view.label, syms=label_symbols: _save_symbol_weight(
                 account_id, live, lbl, e.args[0], e.args[1], syms))
    # ``debounce`` matters here: without it every keystroke fires a round trip that
    # reads the label's whole weight map and writes a row, on the event loop.
    table.add_slot('body-cell-comment', r'''
        <q-td :props="props">
            <q-input :model-value="props.value" dense borderless debounce="''' +
                   str(COMMENT_DEBOUNCE_MS) + r'''"
                     @update:model-value="(val) => $parent.$emit('commentChange', props.row.symbol, val)" />
        </q-td>
    ''')
    table.on('commentChange',
             lambda e, lbl=view.label, syms=label_symbols: _save_symbol_comment(
                 account_id, live, lbl, e.args[0], e.args[1], syms))

    async def _remove_selected() -> None:
        symbols = _selected_symbols(table)
        if not symbols:
            ui.notify('Tick one or more symbols first', type='warning')
            return
        try:
            removed = await asyncio.to_thread(
                remove_symbols_from_label, account_id, view.label, symbols)
        except Exception as e:
            logger.error(f"Removing {symbols} from '{view.label}' failed: {e}", exc_info=True)
            ui.notify(f'Could not remove: {e}', type='negative')
            return
        ui.notify(f"Removed {removed} symbol(s) from '{view.label}'", type='positive')
        await refresh()

    # THE GROUP, now holding what it was sized for. Fill 100% was here first and the
    # wizard's step-2 four -- Even split, Fill rest, Load last, Wipe -- have joined
    # it; Compare closes the constructive run.
    #
    # Constructive first, destructive last, with the ``ui.space()`` between them:
    # everything to its left either writes numbers or only reads the ticked rows,
    # and the single button that deletes something sits alone on the right where a
    # mis-aimed click cannot reach it.
    #
    # ``lbl=view.label`` is load-bearing in EVERY lambda. Without the
    # default-argument capture every button on the page would rewrite the LAST
    # label drawn -- the classic NiceGUI closure bug, and here it would silently
    # empty a basket the user was not looking at.
    #
    # None of them is DISABLED when it has nothing to do. The wizard greyed them
    # out; this page reports the no-op in words instead, which is the convention
    # Fill 100% set and which costs no per-keystroke sweep over every row.
    with ui.row().classes(f'w-full items-center gap-2 mt-2 {ACTIONS_CLASS}'):
        ui.button('Fill 100%', icon='functions',
                  on_click=lambda lbl=view.label: _fill_label_to_100(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_FILL_100) \
            .tooltip('Make these shares total 100%: fill the empty ones if there '
                     'are any, otherwise scale them all proportionally.')
        ui.button('Even split', icon='balance',
                  on_click=lambda lbl=view.label: _even_split_symbols(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_EVEN_SPLIT_SYMBOLS) \
            .tooltip('Give every symbol in this label an equal share of its 100%.')
        ui.button('Fill rest', icon='format_color_fill',
                  on_click=lambda lbl=view.label: _fill_rest_symbols(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_FILL_REST_SYMBOLS) \
            .tooltip('Share what is left of the 100% between the symbols still at '
                     '0%. Unlike "Fill 100%" this never scales — what you typed '
                     'stays exactly as typed.')
        ui.button('Load last', icon='history',
                  on_click=lambda lbl=view.label: _load_last_symbols(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_LOAD_LAST_SYMBOLS) \
            .tooltip('Put back the shares the last allocation run used. A symbol '
                     'that has never run keeps the share it has.')
        ui.button('Load current', icon='sync_alt',
                  on_click=lambda lbl=view.label: _load_current_symbols(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_LOAD_CURRENT_SYMBOLS) \
            .tooltip('Set every share to the symbol\u2019s ACTUAL share of this '
                     'label right now. Unlike the default, this overwrites the '
                     'shares you have already saved.')
        ui.button('Wipe', icon='clear_all',
                  on_click=lambda lbl=view.label: _wipe_symbols(
                      account_id, live, lbl)
                  ).props('outline dense').mark(MARKER_WIPE_SYMBOLS) \
            .tooltip('Clear every share in this label to 0% so it can be redone. '
                     '"Load last" undoes it — the history is not touched.')
        # THE ONLY BUTTON ON THE ROW THAT TALKS TO A PROVIDER, and the only one
        # that takes seconds rather than milliseconds -- which is why it says so in
        # its tooltip and reports what it got.
        ui.button('Fetch data', icon='cloud_download',
                  on_click=lambda lbl=view.label, syms=label_symbols:
                      _fetch_label_stats(lbl, syms, refresh)
                  ).props('outline dense').mark(MARKER_FETCH_STATS) \
            .tooltip('Fetch the dividend yield and 1Y / 3Y total return for every '
                     'symbol in this label, then redraw. A few seconds per symbol '
                     'the first time; cached for 12 hours after that.')
        # LEFT of the space, with the harmless buttons. Compare reads the same
        # ticked rows Remove does, but it only READS them; sitting it against the
        # one button on this row that deletes things is how a mis-aimed click stops
        # being harmless.
        ui.button('Compare', icon='compare_arrows',
                  on_click=lambda t=table: _open_symbol_info(_selected_symbols(t))
                  ).props('outline dense') \
            .tooltip('Holdings, dividends and total return for the ticked '
                     'symbols, side by side.')
        # WHICH MONEY the Target value / Target qty columns and their change are measured against. Display
        # only: it re-points the table above and stores nothing.
        with ui.row().classes('items-center gap-1 no-wrap'):
            ui.label(CHANGE_SCOPE_CAPTION).classes('text-xs text-secondary-custom')
            ui.toggle(CHANGE_SCOPE_OPTIONS,
                      value=(CHANGE_SCOPE_LOCAL if view.label in live['local_change']
                             else CHANGE_SCOPE_GLOBAL),
                      on_change=lambda e, lbl=view.label: _set_change_scope(live, lbl, e.value)
                      ).props('dense no-caps unelevated toggle-color=primary size=sm') \
                .mark(MARKER_CHANGE_SCOPE).tooltip(CHANGE_SCOPE_TOOLTIP)
        # Rebalance THIS label only: real orders, through the same dry run as Review and Submit. LAST of
        # the harmless side, after the share buttons it acts on. Drawn only where the page gave a handler --
        # the handler owns the click latch, the what-if interlock and the never-cleared dialog host that
        # this body (cleared by every refresh) cannot provide.
        on_label_run = (live or {}).get('on_label_run')
        if on_label_run is not None:
            ui.button(LABEL_RUN_BUTTON_LABEL, icon='fact_check',
                      on_click=lambda lbl=view.label: on_label_run(lbl)
                      ).props('outline dense color=primary').mark(MARKER_LABEL_RUN) \
                .tooltip(LABEL_RUN_TOOLTIP)
        ui.space()
        ui.button('Remove selected from label', icon='delete', on_click=_remove_selected
                  ).props('outline color=negative dense')


def _render_reserve_card(account_id: int, live: Dict[str, Any]) -> None:
    """The editable cash reserve: a slider, a bound number box and the money.

    ONE stored field, ``PortfolioAllocationConfig.unallocated_pct``, and two
    controls over it -- whichever moves writes it and mirrors the other. The DOLLAR
    figure beside them is derived and read-only: the user asked for "a field for the
    value we want to keep", but taking one would need ``pct = dollars / base``,
    which is undefined on the accounts that have no base and would silently disagree
    with the slider on the ones that do. Percent stays the single source of truth.

    The slider steps in whole percent because dragging a 10,000-notch track is
    unusable; the box takes two decimals. Quasar's slider does not re-emit a model
    value it was GIVEN, so setting 12.34 on it from the box cannot snap the stored
    figure back to 12.
    """
    with ui.column().classes('stat-card p-3 w-full').mark(MARKER_RESERVE_CARD):
        ui.label('Unallocated reserve').classes('text-xs text-secondary-custom')
        with ui.row().classes(f'items-center gap-3 no-wrap {WRAP_ROW_CLASS}'):
            slider = ui.slider(min=0, max=100, step=1,
                               value=live['unallocated_pct']).classes('w-40')
            number = ui.number(value=live['unallocated_pct'], min=0, max=100,
                               suffix='%').props('dense outlined step=any').classes('w-28') \
                .style(TABULAR_NUMS)
        live['reserve_slider'] = slider
        live['reserve_number'] = number
        slider.on_value_change(lambda e: _save_reserve(account_id, live, e.value,
                                                       echo_to=number))
        number.on_value_change(lambda e: _save_reserve(account_id, live, e.value,
                                                       echo_to=slider))
        # The consequence, kept NEXT TO THE SLIDER that causes it rather than in a
        # caption: it is the one sentence saying that dragging this up is not free.
        # PAINTED, not merely classed: ``.text-orange-400`` is not in
        # ``styles.css`` and nothing on this build generates it, so the one
        # sentence warning that dragging this slider up SELLS has always been
        # rendering in the same white as the captions around it.
        ui.label(RESERVE_SELL_WARNING).classes('text-xs text-orange-400') \
            .style(class_color_style('text-orange-400'))
        # WHAT THE BASE IS, before anything is stated as a percentage of it. Drawn
        # above the caption because it is the addition every other figure on the card
        # divides, and it was the only one never shown.
        base_line = format_base_composition(
            base_notional=live['base_notional'],
            available_buying_power=live['available_buying_power'])
        # ``text-sm``, not ``text-xs``: these two lines are the ones that say what
        # every percentage on the card divides, and at caption size they read as
        # footnotes to the slider rather than as the figures they are.
        live['base_composition'] = ui.label(base_line or '') \
            .classes('text-sm text-secondary-custom').style(TABULAR_NUMS)
        live['reserve_caption'] = ui.label(
            format_reserve_caption(live['base_notional'], live['unallocated_pct'])
        ).classes('text-sm text-secondary-custom').style(TABULAR_NUMS)
        # THE ALLOCATION BAR, folded into the card that already owns the concept --
        # the slider is the TARGET, the row below is the ACTUAL, and the bar is the
        # gap between them. It used to be a separate blue callout under the labels.
        #
        # The card is titled "Unallocated reserve" and this bar fills with
        # ALLOCATED money, which is a contradiction unless the legend says which is
        # which -- so it does.
        live['reserve_row'] = ui.label('').style(TABULAR_NUMS)
        ui.label(ALLOCATION_BAR_LEGEND).classes('text-xs text-secondary-custom')
        with ui.row().classes(f'w-full items-center gap-3 no-wrap {WRAP_ROW_CLASS}') \
                .style(TABULAR_NUMS).mark(MARKER_RESERVE_BAR_ROW):
            reserve_bar_widgets = _render_mini_bar(
                fill_marker=MARKER_RESERVE_BAR_FILL,
                notch_marker=MARKER_RESERVE_BAR_NOTCH)
            reserve_bar_widgets['pct'] = ui.label('').classes('w-16 shrink-0 text-right')
            reserve_bar_widgets['target'] = ui.label('').classes(
                'w-28 shrink-0 text-right')
            reserve_bar_widgets['delta'] = ui.label('').classes(
                RESERVE_DELTA_CELL_CLASSES)
            reserve_bar_widgets['color'] = DEFAULT_LABEL_ICON_COLOR
        live['reserve_bar'] = reserve_bar_widgets
        # The one denominator change on the page, said where the control is.
        ui.label(RESERVE_BASIS_NOTE).classes('text-xs text-secondary-custom')
        _apply_reserve_row(live)
        _apply_reserve_bar(live)


def _recolour_label(live: Dict[str, Any], label: str, stored: str) -> None:
    """A colour was saved from the label row: put it in the registry and redraw.

    It writes ``LabelView.color`` -- the STORED value, so ``''`` becomes the ``None``
    that means "no colour chosen" -- and then lets ``_apply_bars`` do the painting,
    rather than restyling the icon here. That is deliberate: the icon and the bar
    fill are both written from ``LabelBar.color`` inside that one loop, so routing
    through the redraw is what makes it IMPOSSIBLE for the two to end up different.
    That is the exact defect being fixed ("make the label icon left to the title
    same colour as the bar").
    """
    view = live['view_by_label'].get(label)
    if view is None:
        return
    view.color = stored or None
    _apply_bars(live)


def _render_label_bar_row(account_id: int, live: Dict[str, Any], view, refresh) -> None:
    """One label: the mini-bar header row, and the symbol table it folds open.

    ``expand-icon-toggle`` is deliberate. The header now carries a control (the edit
    pencil), and Quasar's default is that a click ANYWHERE on the header folds the
    section -- so the pencil would open the label and the same click would shut it
    again. With this prop only the chevron toggles, and the pencil's own listener is
    registered as ``click.stop`` on top of that. Belt and braces, because the failure
    is invisible in a unit test and infuriating in a browser.
    """
    expansion = ui.expansion('').classes('w-full').props('expand-icon-toggle')
    live['expansions'][view.label] = expansion
    widgets: Dict[str, Any] = {}
    live['bars'][view.label] = widgets

    with expansion.add_slot('header'):
        with ui.row().classes(f'w-full items-center gap-3 no-wrap {BAR_ROW_CLASS}') \
                .style(TABULAR_NUMS).mark(MARKER_BAR_ROW):
            # THE tag icon, drawn UNCOLOURED. ``_apply_bars`` paints it from
            # ``bar.color``, in the same loop and from the same value as the fill
            # below -- the two used to be set in different places and the user
            # watched a yellow bar sit beside a grey icon. Tinting it here as well
            # would put the rule in two places, and the second copy would be
            # unfalsifiable: the redraw at the end of ``_render_labels`` overwrites
            # it before anything can read it, so a wrong colour here is invisible.
            # ONE WRITER, and it is the loop.
            #
            # The icon is also the way IN to the colour chooser: clicking it opens
            # the same widget the Manage-labels dialog draws, which is the smallest
            # thing that makes the feature findable.
            # DRAWN UNCOLOURED, and tinted by ``_apply_bars`` from ``bar.color`` --
            # the SAME value the fill below is painted with, in the same loop. The
            # tooltip names which of the three colour states it is in, because "no
            # colour chosen" and "the stored value is not a colour I will render"
            # both resolve to the same neutral grey and only the second is
            # something the user can put right.
            with ui.icon('label').mark(MARKER_LABEL_ICON) \
                    .classes('cursor-pointer pf-b-icon') as icon:
                ui.tooltip(describe_label_color(view.color))
                with ui.menu().props('auto-close'):
                    _render_color_choices(
                        account_id, view.label, view.color,
                        lambda hexed, stored, lbl=view.label: _recolour_label(
                        live, lbl, stored))
            widgets['icon'] = icon
            # HOW MANY SYMBOLS IN THIS LABEL GET NOTHING -- a 0% share or none set
            # at all. Beside the tag icon because that is where the eye lands on a
            # collapsed row, and the whole point is to see it WITHOUT opening the
            # label. Drawn empty and filled in by ``_apply_bars`` from the live
            # weights, so it follows a share the user types rather than describing
            # the page as it loaded; ``_apply_bars`` also hides it when every
            # symbol has a share, because a badge reading 0 is noise.
            zero_badge = ui.badge('').props('color=orange') \
                .classes('shrink-0 pf-b-zero').mark(MARKER_LABEL_ZERO_BADGE)
            with zero_badge:
                widgets['zero_tooltip'] = ui.tooltip('')
            widgets['zero_badge'] = zero_badge
            # THIS LABEL'S OWN SPLIT DOES NOT ADD TO 100% -- a plain triangle, not
            # a count: there is exactly one fact to flag, not a number of them.
            # Hidden, not zeroed, when the split is exactly 100% -- same reasoning
            # as the zero-share badge. An OVER split is also what blocks Submit
            # (ERROR_SYMBOL_OVER_FMT); an UNDER split is advisory only
            # (WARNING_SYMBOL_UNDER_FMT) -- the tooltip says which, using the
            # engine's own wording so the two can never disagree.
            weight_warning = ui.icon('warning').props('color=orange size=xs') \
                .classes('shrink-0 cursor-help pf-b-warn').mark(MARKER_LABEL_WEIGHT_WARNING)
            with weight_warning:
                widgets['weight_warning_tooltip'] = ui.tooltip('')
            widgets['weight_warning'] = weight_warning
            ui.label(view.label).classes('w-48 truncate font-medium pf-b-name')
            # HOW MANY SYMBOLS THE LABEL HOLDS, beside the name it is a size of.
            # Static: membership is changed by adding or removing symbols, and both
            # paths reload the page -- unlike the orange badge above, which counts
            # something a share EDIT moves and therefore needs a live writer.
            #
            # Always drawn, including at 0. The zero-share badge hides itself
            # because an orange 0 beside a healthy label is noise; this one is not a
            # warning, and "this label has nothing in it" is the single state of the
            # count most worth seeing without opening the fold.
            # ONE segmented pill of symbol counts: grey = total, green = profitable, red = losing, orange =
            # excluded (zero segments are omitted except the total). Replaces the grey count badge and the
            # '+$X excluded' text. Static, like the count it replaces: membership changes reload the page.
            segments = label_badge_segments(view.rows, view.excluded_value)
            legend = '\n'.join(seg['tooltip'] for seg in segments[1:])
            # THE PILL SITS IN A FIXED-WIDTH SLOT (room for all four segments): its own width depends on how
            # many segments the label has, and everything to its right (value, bar) would otherwise start at
            # a different x on every row.
            with ui.row().classes('items-center no-wrap shrink-0 pf-b-count').style('min-width:7.5rem'):
                with ui.row().classes('items-center no-wrap gap-0 pf-seg').mark(MARKER_LABEL_SEGMENTS):
                    count_badge = ui.badge(str(len(view.rows))).props('color=grey-7') \
                        .classes('pf-seg-part').mark(MARKER_LABEL_COUNT_BADGE)
                    with count_badge:
                        ui.tooltip(SYMBOL_COUNT_BADGE_TOOLTIP_FMT.format(
                            count=len(view.rows), label=view.label)
                            + ('\n' + legend if legend else '')
                            + (f"\n{segments[0]['unmeasured']} with no measurable P&L"
                               if segments[0].get('unmeasured') else '')).style('white-space:pre-line')
                    for seg in segments[1:]:
                        part = ui.badge(str(seg['count'])).props(f"color={seg['color']}") \
                            .classes('pf-seg-part').mark(MARKER_SEGMENT_PREFIX + seg['key'])
                        with part:
                            ui.tooltip(seg['tooltip'])
            widgets['count_badge'] = count_badge
            # 'freed Y% from TP/SL fills' (a share a protective fill released and left unallocated).
            extras = label_extras_text(view.excluded_value, view.excluded_count, view.freed_pct)
            if extras:
                excl_label = ui.label(extras).classes('text-xs shrink-0 pf-b-excl').style('color:#fbbf24') \
                    .mark(MARKER_LABEL_EXTRAS)
                with excl_label:
                    ui.tooltip('A share a TP/SL fill released stays unallocated until you reassign it.')
            widgets['value'] = ui.label('').classes('w-28 text-right pf-b-value')
            # THE bar component, shared with the per-label symbol-share total and
            # the unallocated row so the three read as one visual language.
            # IT GROWS, and every track still comes out the same length, because
            # every cell to its right is pinned by a ``*_CELL_CLASSES`` width that a
            # repaint can no longer drop and its own text can no longer widen. The
            # bars are read by COMPARING their fills down the column, so equal
            # tracks are the whole requirement -- but pinning the BAR instead
            # (``w-96 shrink-0``) bought that equality by fixing the one element on
            # the row whose LENGTH is the information, and left a third of a wide
            # row empty. Pin the text, grow the bar.
            widgets.update(_render_mini_bar(
                fill_marker=MARKER_BAR_FILL, notch_marker=MARKER_BAR_NOTCH,
                classes=LABEL_BAR_CLASSES))
            widgets['pct'] = ui.label('').classes('w-16 shrink-0 text-right pf-b-pct')
            # WIDE ENOUGH FOR THE MONEY, NOWRAP, and LEFT-aligned. The cell carries
            # "tgt 18.0% (real 16.2% — $1,357.00)" since the money was added
            # (2026-09-05) -- ~33 characters, which wrapped at the old w-36 and made
            # every row taller. Fixed width so the column starts at the same x down
            # the page; left-aligned so the gap lands AFTER the sentence rather than
            # between the bar and its own label. The bar absorbs whatever is left,
            # which is what keeps a wide screen from opening a hole in the row.
            widgets['target'] = ui.label('').classes(
                'w-72 shrink-0 truncate text-left pf-b-target')
            # THE number that says what to do. It replaced the bare status word --
            # "over" beside a bar already sitting past its notch said nothing the
            # geometry had not -- and it keeps that word's COLOUR, so the row still
            # scans at a glance without printing the same fact three times.
            widgets['delta'] = ui.label('').classes(DELTA_CELL_CLASSES)
            # The wizard's step-1 caption, minus its denominator clause. "last" is
            # the target the previous RUN used, and it is already on the investable
            # basis (it is a stored target), so unlike the wizard's "% of base"
            # wording it needs no restating -- see ``LAST_TARGET_FMT``.
            widgets['last'] = ui.label('') \
                .classes('w-28 shrink-0 truncate text-xs text-secondary-custom pf-b-last') \
                .mark(MARKER_LABEL_LAST)
            # TWO spans in ONE fixed-width cell. ``gap-0`` because the split is
            # invisible: the halves must read as the one sentence they were before,
            # and the engine guarantees head + dividend + tail is that sentence.
            with ui.row().classes(PNL_CELL_CLASSES + 'gap-0 flex-nowrap items-baseline pf-b-pnl') \
                    .mark(MARKER_LABEL_PNL_CELL):
                widgets['pnl'] = ui.label('').classes('truncate') \
                    .mark(MARKER_LABEL_PNL)
                widgets['pnl_div'] = ui.label('').classes('truncate') \
                    .mark(MARKER_LABEL_PNL_DIV)
            # The pencil. It OPENS the label and focuses its target box; it never
            # closes one, because "edit this" is not a toggle.
            ui.icon('edit').classes('cursor-pointer text-secondary-custom pf-b-edit') \
                .on('click.stop',
                    lambda _e=None, lbl=view.label: _focus_label_target(live, lbl)) \
                .tooltip('Edit this label’s portfolio target')
            # The growth simulator. ``click.stop`` like the pencil: it must not fold the label.
            ui.icon('show_chart').classes('cursor-pointer text-secondary-custom pf-b-sim') \
                .mark(MARKER_LABEL_GROWTH_SIM) \
                .on('click.stop',
                    lambda _e=None, lbl=view.label: _open_label_growth(account_id, live, lbl)) \
                .tooltip(LABEL_GROWTH_SIM_TOOLTIP)
            # The rebalance tester, beside it. ``pf-b-sim`` too: it takes the simulator icon's phone sizing and slot.
            ui.icon('autorenew').classes('cursor-pointer text-secondary-custom pf-b-sim') \
                .mark(MARKER_LABEL_REBAL_TEST) \
                .on('click.stop',
                    lambda _e=None, lbl=view.label: _open_rebalance_tester(account_id, live, lbl)) \
                .tooltip(LABEL_REBAL_TEST_TOOLTIP)
            # The ⓘ that took the long clause off the header line. Its tooltip is
            # created ONCE and re-texted on every redraw: calling ``.tooltip()``
            # again would add a second tooltip element, and by the tenth keystroke
            # there would be ten of them stacked on one icon.
            with ui.icon('info_outline').classes('text-secondary-custom pf-b-info') as info:
                # ``LABEL_TOOLTIP_STYLE`` is the expert cards' own
                # ``DETAIL_TOOLTIP_STYLE`` plus a legible size: "The info text is too
                # small", and a tooltip is HTML, so without the max-width the
                # sentence renders as one line wider than the viewport.
                widgets['tooltip'] = ui.tooltip('').style(LABEL_TOOLTIP_STYLE)
            widgets['info'] = info
    # The expansion's own ``label`` prop is kept in step with the header slot: it is
    # what a screen reader and a collapsed-state tooltip read, and it is the one
    # place the whole sentence still exists.
    live['captions'][view.label] = [expansion]

    with expansion:
        _render_label_body(account_id, view, refresh, live=live)


def _render_sim_banner(payload: Dict[str, Any]) -> None:
    """The what-if warning. Drawn from the PAYLOAD, never from the switch.

    The switch says what the user asked for; the payload says what the numbers on
    screen were actually computed with. Reading the payload is what makes it
    impossible for a simulated page to render without saying so -- a toggle that had
    not yet reached a refresh would otherwise leave real numbers under a warning, or
    worse, simulated ones without.
    """
    if not payload.get('simulated_base'):
        return
    real = payload.get('real_base_notional')
    with ui.element('div').classes('alert-banner warning w-full p-3').mark(MARKER_SIM_BANNER):
        ui.label(SIM_BANNER_FMT.format(
            base=float(payload.get('base_notional') or 0.0),
            real=f"${float(real):,.2f}" if real is not None else SIM_BANNER_NO_REAL))


def _render_protection_banner(payload: Dict[str, Any]) -> None:
    """The red TP/SL ALERT banner above the label list.

    An unprotected, partly protected or unverifiable position must be impossible to miss, and
    it must not depend on which label the symbol sits in or whether that label is expanded.
    Drawn from the SAME statuses the rows use. Nothing is drawn on a broker without the
    feature, or when there is nothing to say.
    """
    protection = payload.get('protection') or {}
    if not protection.get('supported'):
        return
    quantities = protection.get('quantities') or {}
    entries = [(p, protect_svc.status_for(p, quantities.get(p.symbol, 0.0), slices))
               for p, slices in protection['items'].values()]
    alerts = protect_view.banner_lines(entries)
    def _ask_check() -> None:
        with ui.dialog() as sure, ui.card():
            ui.label(PROTECT_CHECK_CONFIRM).classes('text-body2').style('white-space:pre-line')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=sure.close).props('flat')

                async def _yes() -> None:
                    sure.close()
                    await _check_protection_clicked(payload.get('account_id'))
                ui.button('Check and repair', on_click=_yes).props('color=primary')
        sure.open()
    ui.button(PROTECT_CHECK_LABEL, icon='fact_check', on_click=_ask_check
              ).props('outline dense').classes('self-start').mark(MARKER_PROTECT_CHECK)
    if alerts:
        with ui.element('div').classes('alert-banner danger w-full p-3').mark(MARKER_PROTECT_ALERT):
            ui.label(f'TP/SL ALERT: {len(alerts)} position(s) are not fully protected').classes('text-weight-bold')
            for line in alerts:
                ui.label(line).classes('text-sm')


def _render_labels(account_id: int, payload: Dict[str, Any], refresh, *, on_label_run=None,
                   local_change: Optional[set] = None) -> None:
    """The label section. ``on_label_run(label)`` is the page's "rebalance this label only" handler; without
    one its button is not drawn in the label's body (a caller with no dry-run flow behind it gets no dead control).
    ``local_change`` is the page-owned set of labels whose table shows the LOCAL change (the Global / Local
    toggle); it is mutated in place, so handing the same set to every redraw is what makes the choice survive one."""
    # Biggest holding first. The 39.5% row used to sit between two 1-5% rows,
    # because the order was whatever ``sort_order`` happened to be.
    # BEFORE the empty-label early return: an account with no labels can still be
    # simulating, and the warning must not depend on there being a table under it.
    _render_sim_banner(payload)
    _render_protection_banner(payload)

    views = sort_label_views(payload['views'])
    if not views:
        with ui.element('div').classes('alert-banner info w-full p-3'):
            ui.label('No labels are managed for this account yet — click "Manage labels".')
        return

    mode = payload['valuation_mode']
    base_notional = payload['base_notional']
    buying_power = payload['available_buying_power']
    live = _new_live_state(base_notional=base_notional,
                           available_buying_power=buying_power,
                           unallocated_pct=payload['unallocated_pct'],
                           symbol_facts=payload.get('symbol_facts') or {},
                           symbol_stats=payload.get('symbol_stats') or {},
                           protection=payload.get('protection'),
                           exclusions=payload.get('exclusions'),
                           frozen=payload.get('frozen'),
                           dividends_as_of=payload['dividends_as_of'])
    live['on_label_run'] = on_label_run
    if local_change is not None:
        live['local_change'] = local_change
    # NOT sum(v.current_value ...): that counts a symbol once per managed label,
    # while every pct_of_total below was divided by the DISTINCT total.
    total = managed_total_value(views)
    # THE THREE MONEY FIGURES, decided together in the pure module: which snapshot
    # field, what an unknown reads as, whether the leverage clause can be stated,
    # and -- new -- that there are always exactly three of them. The loop below has
    # no branch that can skip one.
    figures = summary_figures(managed_value=total,
                              account_value=payload['account_value'],
                              available_buying_power=buying_power)
    # TWO cards now, EQUAL HEIGHT, and they WRAP.
    #
    # ``items-stretch`` rather than ``items-start``: the money card carries a
    # leverage caption and the reserve card carried a slider, so the row rendered as
    # a ragged set of different-height boxes rather than as one row of cards.
    # ``flex-wrap`` with ``flex-1 min-w-[11rem]`` on each: five cards no longer fit
    # at this width and the last one was CLIPPED at the edge of the viewport. A card
    # that runs off the screen is worse than a card on the next line.
    #
    # ``justify-between`` inside each card so that, once the boxes are the same
    # height, the figures still sit on the same baseline instead of floating.
    card_classes = 'stat-card p-3 flex-1 min-w-[11rem] justify-between'
    with ui.row().classes('w-full gap-4 items-stretch flex-wrap') \
            .mark(MARKER_SUMMARY_ROW):
        # ONE CARD FOR THE MONEY. Managed value, account value and free buying
        # power were three boxes; each sized itself to its own caption, so the
        # three figures a reader compares left to right sat at three different
        # heights. Worse, the buying-power box was drawn inside an ``if`` and
        # DISAPPEARED when the broker would not answer -- unknown-as-zero in the
        # form the user cannot even notice, because there is nothing on screen to
        # notice. This card is unconditional and so is every line in it.
        with ui.column().classes(card_classes).mark(MARKER_MONEY_CARD):
            for figure in figures:
                # EACH FIGURE IN ITS OWN TIGHT GROUP. The card carries
                # ``justify-between`` (that is what keeps the row of cards on one
                # baseline), and without this the three captions would be pushed
                # away from the three figures they name -- a caption belongs to the
                # number under it, not to the whitespace.
                with ui.column().classes('gap-0'):
                    ui.label(figure.title).classes('text-xs text-secondary-custom')
                    # UNKNOWN is drawn in the same neutral grey the captions use
                    # rather than in the money's white: "no answer" is not a
                    # number, and setting it in the numeral style invites the eye
                    # to read it as one. Painted with ``important_color_style``
                    # because ``styles.css`` has eaten plain inline colour on this
                    # page before -- three separate "fixes" looked right in Python
                    # and never reached the screen.
                    value = ui.label(figure.text).classes('text-lg font-bold') \
                        .style(TABULAR_NUMS).mark(MARKER_MONEY_FIGURE)
                    if not figure.available:
                        value.style(add=important_color_style(NEUTRAL_TEXT_COLOR))
                    if figure.detail:
                        ui.label(figure.detail).classes(
                            'text-xs text-secondary-custom')
        # ONE CARD, BOTH HALVES OF ONE QUESTION: how many labels, and how much of
        # the investable pool they add up to. The running total was a conditional
        # sentence under this row -- present only when the set was WRONG, so
        # missing at exactly the moment the user was typing towards 100 -- and then
        # briefly a card of its own. It is a fill bar under the count now, on the
        # SAME ``build_share_bar`` and the same track as the per-label symbol-share
        # bar and the unallocated bar: three scopes of one idea.
        with ui.column().classes(card_classes) as labels_card:
            ui.label('Managed labels').classes('text-xs text-secondary-custom')
            ui.label(str(len(views))).classes('text-lg font-bold')
            # How many symbols those labels cover (a symbol in two labels counts once).
            ui.label(managed_symbol_count_text(views)).classes('text-xs text-secondary-custom')
            # WHAT THE BAR IS. The card is titled "Managed labels" and shows a
            # COUNT, so a bar under it with no name is a rectangle to be guessed
            # at -- the same objection the reserve card's legend answers.
            ui.label(LABEL_TOTAL_BAR_LEGEND).classes('text-xs text-secondary-custom')
            with ui.row().classes('w-full items-center gap-2 no-wrap') \
                    .style(TABULAR_NUMS).mark(MARKER_TOTAL_BAR_ROW):
                total_widgets = _render_mini_bar(
                    fill_marker=MARKER_TOTAL_BAR_FILL,
                    notch_marker=MARKER_TOTAL_BAR_NOTCH)
                total_widgets['value'] = ui.label('').classes('text-xs text-right')
            # The denominator, said out loud: this page carries three of these bars
            # and they divide three different things.
            ui.label(LABEL_TOTAL_BAR_CAPTION).classes('text-xs text-secondary-custom')
            total_widgets['detail'] = ui.label('').mark(MARKER_TOTAL_BAR_DETAIL)
            total_widgets['color'] = DEFAULT_LABEL_ICON_COLOR
            # At EVERY state, because the "use the Unallocated box" guidance rides
            # inside the SHORTFALL sentence and vanishes the moment the set is
            # right -- which is exactly when a user decides to leave a gap.
            labels_card.tooltip(LABEL_TOTAL_TOOLTIP)
        live['total_bar'] = total_widgets

    # DANGER, not warning, since market became the default (W1). This is no longer
    # "your percentages are slightly off": those positions contribute 0 to the
    # allocatable base, so every label's target is understated by its share of the
    # missing money, and both the wizard and ``run_allocation`` now REFUSE to
    # submit against such a base (``held_no_price_block``). The banner has to look
    # like the refusal it is, or the user reads past it and presses Allocate.
    unpriced = missing_quote_symbols(views)
    if unpriced and mode == VALUATION_MODE_MARKET:
        with ui.element('div').classes('alert-banner danger w-full p-3'):
            ui.label(f"No quote for {len(unpriced)} held symbol(s): "
                     f"{', '.join(unpriced)}")
            ui.label('They are valued at $0.00 in market mode, which is NOT the same '
                     'as being flat — switch to cost basis, or retry the quote.'
                     ).classes('text-xs text-secondary-custom')
            ui.label('Allocate is blocked while this is true: those positions are '
                     'missing from the allocatable base, so every target below is '
                     'smaller than it should be.').classes('text-xs')

    ui.label('Prices are the broker feed (Alpaca defaults to delayed_sip — 15 minutes '
             'delayed). Only symbols carrying a managed label are listed. Short '
             'positions carry a negative quantity, cost basis and value.'
             ).classes('text-xs text-secondary-custom')

    # The UNALLOCATED group, FIRST and not expandable: it is the row that says how
    # much of the book is even in play, and below the labels it reads as a footnote.
    # Its target is the STORED reserve, edited in the card directly above it and
    # validated there. Omitted entirely when there is no base: better a missing row
    # than one measured against a guess.
    #
    # ``not base_notional``, NOT ``base_notional is None``. A base of exactly 0.0
    # is a real state -- a brand-new or fully-withdrawn account -- and it is not a
    # denominator, so ``unallocated_row`` reports ``pct_of_base=None`` for it just
    # as ``build_label_views`` treats a 0 base as absent. The old ``is not None``
    # guard let that one value through and the ``:.1f`` below raised on the None,
    # 500-ing the entire page. ``buying_power`` keeps ``is not None``: 0.00 of free
    # buying power is a fact worth drawing, and only None means "unknown".
    # THE RESERVE, on its own line and NOT in the card row above.
    #
    # It was the fifth card in the summary row and it did not belong: it is the
    # only CONTROL among four read-only stats, it is the widest thing there (a
    # slider, an input, a live dollar caption and now a bar), and it was the one
    # being clipped. Here it sits directly above the list it governs -- the labels
    # divide what it leaves -- which is also where a reader looks when they wonder
    # why the targets moved.
    #
    # It carries the WHOLE reserve story now: the slider is the target, the money
    # line is the actual, the bar is the gap, and the two notes are the
    # denominator and the consequence. There is no separate blue callout under the
    # labels any anymore -- one widget owning one concept.
    _render_reserve_card(account_id, live)

    for view in views:
        # Registered by ``_render_label_body`` inside the row, not here: two calls
        # to ``_register_view`` for one view made its idempotence guard the only
        # thing standing between the page and a doubled bar list, and a guard whose
        # removal changes nothing observable is a guard no test can hold.
        _render_label_bar_row(account_id, live, view, refresh)

    with ui.row().classes('w-full items-center gap-3'):
        live['footer'] = ui.label('').style(TABULAR_NUMS) \
            .mark(MARKER_ALLOCATION_FOOTER)
        ui.label('███ current    ╎ target notch').classes('text-xs text-secondary-custom')
        ui.button(ACCOUNT_REBAL_TEST_LABEL, icon='autorenew',
                  on_click=lambda: _open_rebalance_tester(account_id, live, REBALANCE_ACCOUNT_SCOPE)) \
            .props('outline dense').mark(MARKER_ACCOUNT_REBAL_TEST).tooltip(ACCOUNT_REBAL_TEST_TOOLTIP)
    # The denominators, named ONCE for the whole page. The rows are terse
    # ("tgt 15.0% (real 13.5%)") precisely because this line exists; spelling them
    # out per row is what made the old header a hundred characters long.
    ui.label(BASIS_LEGEND).classes('text-xs text-secondary-custom')

    # Everything derived, drawn once through the SAME path an edit uses -- so the
    # first paint and every keystroke after it cannot land on different numbers.
    _apply_page_figures(live)


def _market_gate_for(hours):
    """Build the banner's gate from a MarketHours. The ONLY legal caller mapping.

    An UNAVAILABLE answer carries ``is_open=False`` so the money path fails closed,
    but ``is_known`` is False, so the UI must say "unknown" rather than "closed" --
    they have different fixes. ``now`` is passed explicitly; the pure function has no
    clock of its own.
    """
    is_open = None if (hours is None or not hours.is_known) else hours.is_open
    source = hours.source if hours is not None else MARKET_SOURCE_UNAVAILABLE
    return evaluate_market_gate(is_open=is_open,
                                next_open=(hours.next_open if hours is not None else None),
                                source=source, now=datetime.now(timezone.utc))


async def _open_allocation_flow(account_id: int, valuation_mode: str,
                                refresh, *, mode: str = ALLOCATION_MODE_REBALANCE,
                                invest_amount: float = 0.0,
                                on_progress=None, scope_label: Optional[str] = None) -> None:
    """The Review-and-Submit button: the dry run, then Submit. NO target step any more.

    A REBALANCE goes STRAIGHT to the dry run. The three-step dialog it used to open
    first was the target editor, and the targets are typed on this page now -- a
    second place to type them is a second answer to "what am I aiming at".
    ``_load_flow_inputs`` re-reads the stored rows at this moment, so what the dry
    run solves against is exactly what the page last persisted.

    An INVEST run still opens ``open_invest_scope`` first, and that is not a target
    editor: it spends a specific amount on a single label, so the run has to be told
    which label and how much, and neither is a stored target of anything.

    A REBALANCE_LABEL run (the "Rebalance label" button of an expanded label, ``scope_label`` = it) is the
    REBALANCE flow on ONE label: straight to the same dry run, solved on the money the label holds
    now (``compute_label_rebalance``). It never writes a label's portfolio target or the reserve.

    Every blocking call is dispatched through ``asyncio.to_thread``: broker IO on the
    event loop freezes the app for every connected client.
    """
    try:
        base, labels, allow_fractional, unallocated_pct = await asyncio.to_thread(
            _load_flow_inputs, account_id, valuation_mode)
    except PositionFetchFailed as e:
        logger.error(f"Portfolio allocation: position fetch failed: {e}")
        ui.notify(f'Broker position fetch FAILED: {e} - nothing is planned against a '
                  f'guess', type='negative')
        return
    except Exception as e:
        logger.error(f"Could not open the allocation wizard: {e}", exc_info=True)
        ui.notify(f'Could not open the allocation wizard: {e}', type='negative')
        return
    if not labels:
        ui.notify('No managed labels yet - use "Manage labels" first', type='warning')
        return
    if mode == ALLOCATION_MODE_REBALANCE_LABEL:
        # Refused HERE, with the reason, before a broker round trip is spent on a run that
        # ``_solve_plan`` would refuse anyway (it checks again on every solve).
        scope = next((lt for lt in labels if lt.label == scope_label), None)
        if scope is None:
            ui.notify(LABEL_RUN_GONE_FMT.format(label=scope_label), type='warning')
            return
        block = label_rebalance_block(scope, labels)
        if block is not None:
            ui.notify(block[:1].upper() + block[1:], type='warning', multi_line=True,
                      close_button=True, classes='break-words')
            return

    state = {'mode': mode, 'scope_label': scope_label, 'amount': float(invest_amount or 0.0),
             'labels': labels, 'allow_fractional': allow_fractional,
             'unallocated_pct': unallocated_pct,
             'base': base, 'current': {},
             # "Don't sell at a loss": OFF on every flow that opens, never stored. The dry run's checkbox
             # sets it (``_on_refresh``) and a Retry re-solves with what the box SHOWS, since a Retry is the
             # same rebalance. Its dividends are read once for the flow and reused (``dividend_cache``).
             'keep_losers': False, 'dividend_cache': {}}

    def _persist_choices(mode: str, labels, allow_fractional: bool,
                         unallocated_pct: float) -> None:
        """Write what this run was launched with. Blocking; one thread hop.

        All three writes happen when the DRY RUN is opened, not on Submit, and that
        is what "last" means here: the numbers the user last chose to allocate with,
        whether or not they went through with the orders. The fractional switch has
        been persisted from exactly this point since it shipped
        (``remember_fractional_choice``); the targets and the reserve follow it.

        On a REBALANCE the page has already persisted every one of these inline, so
        this is normally a re-write of what is already stored -- and
        ``save_allocation_targets`` shifts the previous generation only on a CHANGE,
        so a run that changes nothing does not consume a generation. What it still
        earns is the symbol rows: a symbol silently taking the even-split default
        gets an explicit one, because the user has just allocated real money with
        that number.

        An INVEST_LABEL run passes ``save_label_targets=False`` and does NOT touch
        the reserve: it spends an explicit amount on one label, so that label's
        percentage played no part, and its ``unallocated_pct`` is a hard 0 that
        would ZERO a reserve the user set on the rebalance side. Its symbol weights
        DID split the money, so they are still saved.

        A REBALANCE_LABEL run is on the same side of that line: it splits one label's own
        money, so no label percentage and no reserve played a part and neither is written.
        Only ITS label's symbol weights are saved -- the other labels split nothing.
        """
        svc.remember_fractional_choice(account_id, bool(allow_fractional))
        full_rebalance = mode == ALLOCATION_MODE_REBALANCE
        if full_rebalance:
            set_allocation_config(account_id, unallocated_pct=float(unallocated_pct))
        if mode == ALLOCATION_MODE_REBALANCE_LABEL:
            labels = [lt for lt in labels if lt.label == state['scope_label']]
        return save_allocation_targets(
            account_id, labels_for_persist(account_id, labels),
            save_label_targets=full_rebalance)

    async def _save_choices(mode: str, labels, allow_fractional: bool,
                            unallocated_pct: float) -> None:
        try:
            written = await asyncio.to_thread(_persist_choices, mode, labels,
                                              bool(allow_fractional),
                                              float(unallocated_pct))
        except Exception as e:
            # Reported, then out of the way. Persisting is a convenience; SOLVING is
            # what the user pressed Continue for, and refusing to open the dry run
            # over a failed write would be a much worse trade.
            logger.error(f"Saving allocation targets for account {account_id} failed: {e}",
                         exc_info=True)
            ui.notify(f'Targets could not be saved: {e}', type='negative')
            return
        if written['skipped_labels']:
            # Silently dropping these is how a user comes back tomorrow to numbers
            # they did not choose.
            ui.notify(f"{written['skipped_labels']} label(s) are no longer managed "
                      f"and their targets were not saved — refresh the page",
                      type='warning')

    async def _run_dry_run(*, progress=None, before_open=None) -> bool:
        """Solve and open the dry run. ``True`` when it opened; ``False`` when the solve
        failed (already reported to the user).

        ``progress`` replaces the flow's own ``on_progress`` sink for this one solve, and
        ``before_open()`` runs once the plan is solved, right before the dialog is built:
        the Retry uses both, to report into the dry run that is still open and to close it
        at the moment its replacement exists.
        """
        # Persist BEFORE solving. This is the Continue action, and Continue is what
        # "last" means: the numbers the user last chose to allocate with, whether or
        # not they then went through with the orders.
        await _save_choices(state['mode'], state['labels'], state['allow_fractional'],
                            state['unallocated_pct'])
        try:
            new_base, plan, current, hours = await asyncio.to_thread(
                _solve_plan, account_id, on_progress=progress or on_progress,
                mode=state['mode'], labels=state['labels'],
                scope_label=state['scope_label'], amount=state['amount'],
                allow_fractional=state['allow_fractional'],
                valuation_mode=valuation_mode,
                unallocated_pct=state['unallocated_pct'],
                keep_losers=state['keep_losers'], dividend_cache=state['dividend_cache'])
        except PositionFetchFailed as e:
            logger.error(f"Portfolio allocation dry run: position fetch failed: {e}")
            ui.notify(f'Broker position fetch FAILED: {e}', type='negative')
            return False
        except Exception as e:
            logger.error(f"Allocation dry run failed: {e}", exc_info=True)
            ui.notify(f'Dry run failed: {e}', type='negative')
            return False
        state['base'] = new_base
        state['current'] = current

        def _on_refresh(allow_fractional: bool, keep_losers: Optional[bool] = None):
            """Called from the wizard (sync): re-solve, and hand back the CLOCK too.

            ``keep_losers`` is the dry run's "Don't sell at a loss" checkbox; ``None`` (a wizard that does not
            offer it) keeps the flow's current choice.

            The market hours are part of the same solve -- ``_solve_plan`` reads
            them once so the banner and the gate cannot describe different instants
            -- and they used to be thrown away here into ``_``, which left the
            wizard's gate frozen at whatever it was when the dialog opened. The
            broker's cached answer is dropped first: a user pressing Refresh at
            09:31 is asking exactly the question the cache is holding an old answer
            to.
            """
            state['allow_fractional'] = bool(allow_fractional)
            svc.remember_fractional_choice(account_id, bool(allow_fractional))
            wanted_keep = state['keep_losers'] if keep_losers is None else bool(keep_losers)
            fresh_base, fresh_plan, fresh_current, fresh_hours = _solve_plan(
                account_id, mode=state['mode'], labels=state['labels'],
                scope_label=state['scope_label'], amount=state['amount'],
                allow_fractional=bool(allow_fractional), valuation_mode=valuation_mode,
                # The reserve the dialog was CONTINUED with, not a re-read: Refresh
                # re-prices the book, it does not re-open the question.
                unallocated_pct=state['unallocated_pct'],
                force_market_refresh=True, keep_losers=wanted_keep,
                dividend_cache=state['dividend_cache'])
            # Only once the solve SUCCEEDED: a failed refresh leaves the dialog on its old plan, and the
            # flow's choice must keep describing that plan (a Retry re-solves with it).
            state['keep_losers'] = wanted_keep
            state['base'] = fresh_base
            state['current'] = fresh_current
            return fresh_plan, _market_gate_for(fresh_hours)

        def _on_submit(selected_plan) -> None:
            ui.timer(0.1, lambda: _do_submit(selected_plan), once=True)

        def _on_validate(selected_plan):
            """Called from the wizard (sync): test the ticked orders, send nothing.

            Broker IO on the event loop, like ``_on_refresh`` beside it and for
            the same reason -- the wizard's buttons are sync handlers and NiceGUI
            dispatches them directly. It is one margin re-read plus at most one
            preview per buy, and it happens while the user waits for an answer
            they asked for.
            """
            from ...core.utils import get_account_instance_from_id
            return svc.validate_plan(get_account_instance_from_id(account_id),
                                     selected_plan)

        # HELD, because the dialog no longer closes on Submit: the run reports each
        # row's outcome back into this table while it is still on screen.
        scoped = {}
        if state['mode'] == ALLOCATION_MODE_REBALANCE_LABEL:
            scoped = {'title': LABEL_RUN_TITLE_FMT.format(label=state['scope_label']),
                      'scope_label': state['scope_label']}
        if before_open is not None:
            before_open()
        # "Don't sell at a loss" is offered on a REBALANCE (whole account or one label) only: an invest run never
        # sells, so ``None`` there draws no checkbox at all.
        keep_offer = None if state['mode'] == ALLOCATION_MODE_INVEST_LABEL else bool(state['keep_losers'])
        state['wizard'] = open_allocation_wizard(
            new_base, plan, market=_market_gate_for(hours),
            on_refresh=_on_refresh, on_submit=_on_submit, on_validate=_on_validate,
            keep_losers=keep_offer, **scoped)
        return True

    async def _do_submit(selected_plan) -> None:
        # THE WORKER RECORDS, THE TIMER PAINTS -- the same split the Review bar uses,
        # and for the same reason: run_allocation executes in asyncio.to_thread, where
        # a NiceGUI element has no client context.
        wizard = state.get('wizard')
        landed: List[Any] = []
        painted = 0

        def _record(outcome) -> None:
            landed.append(outcome)

        def _paint() -> None:
            nonlocal painted
            if wizard is None:
                return
            while painted < len(landed):
                outcome = landed[painted]
                painted += 1
                # Text, icon and (for a failure) the marking of the whole row.
                wizard.set_row_outcome(outcome)

        # Only when there is somewhere to paint. A caller without a wizard -- the
        # invest-scope path, and every test that drives _do_submit directly -- has no
        # rows to mark, and a timer serving nothing is a timer to leak.
        painter = ui.timer(0.2, _paint) if wizard is not None else None
        try:
            result = await asyncio.to_thread(
                _submit_plan, account_id, selected_plan, state['current'],
                state['base'], mode=state['mode'], scope_label=state['scope_label'],
                on_outcome=_record)
        except Exception as e:
            logger.error(f"Allocation submission failed: {e}", exc_info=True)
            ui.notify(f'Submission failed: {e}', type='negative')
            if wizard is not None:
                # Paint what the worker had already recorded FIRST: a row that landed in
                # the last 200 ms before the exception has a real outcome, and marking
                # it "unknown - check the broker" before painting it would leave the
                # amber mark winning over a FAILED the details view then contradicts.
                _paint()
                wizard.finish_submit(SUBMIT_FAILED_FMT.format(error=e), interrupted=True)
            return
        finally:
            # One last pass BEFORE the timer stops, or the rows that landed in the
            # final 200ms never get painted at all.
            _paint()
            if painter is not None:
                painter.deactivate()
        if result['blocked']:
            # The service re-checked the gate on its own, freshly: this dialog can
            # sit open across 16:00 and the banner it was built with is now stale.
            ui.notify(result['blocked_reason'], type='warning')
            if wizard is not None:
                wizard.finish_submit(result['blocked_reason'])
            return
        def _on_retry(symbols) -> None:
            """"Retry the N that failed": re-solve and open a FRESH dry run.

            Deliberately a full re-solve rather than a replay of the rows that
            failed. The positions have moved -- what filled is now held, so the
            new plan does not ask for it again, while what failed is still off
            target and comes back in. ``symbols`` is carried for the log only: the
            new plan is the whole account's, and the user re-ticks in the dry run
            exactly as they would on any other run.

            THE DRY RUN THAT WAS RETRIED STAYS OPEN until the fresh one is ready. The
            re-solve previews every buy with the broker (one round trip each) and the
            dialog used to be closed before it started: 28 seconds of a blank page on prod
            (2026-11-23), reported as "it closed the popup". The worker thread only
            RECORDS the preview count; a timer paints it into the open dialog, the same
            split the Review bar uses.
            """
            logger.info(f"Allocation retry requested for {len(symbols)} failed "
                        f"row(s) on account {account_id}: {', '.join(symbols)}")
            sink = {'done': 0, 'total': 0}

            def _record(done, total, symbol) -> None:
                sink['done'], sink['total'] = done, total

            async def _resolve() -> None:
                # "Don't sell at a loss": the Retry solves with what the box SHOWS (the last toggle), not with
                # whichever solve happened to finish last.
                shown = getattr(wizard, 'keep_losers', None)
                if shown is not None:
                    state['keep_losers'] = bool(shown)
                painter = ui.timer(
                    0.2, lambda: wizard.retry_progress(sink['done'], sink['total']))
                try:
                    opened = await _run_dry_run(progress=_record,
                                                before_open=wizard.close_for_retry)
                except Exception as e:
                    # A stuck "Re-solving..." is the blank page again. Say it, and give
                    # the Retry button back.
                    logger.error(f"Allocation retry failed: {e}", exc_info=True)
                    ui.notify(f'Retry failed: {e}', type='negative')
                    opened = False
                finally:
                    painter.deactivate()
                if not opened:
                    wizard.retry_failed()

            ui.timer(0.1, _resolve, once=True)

        # NO second dialog: the dry-run table is the result. The summary line, the
        # Retry button (only when something failed) and the per-row icons are all in it.
        if wizard is not None:
            wizard.finish_submit(submit_summary_line(result['outcomes'],
                                                     run_id=result['run_id']),
                                 run_id=result['run_id'], outcomes=result['outcomes'],
                                 on_retry=_on_retry)
        notify_outcomes(result['outcomes'])
        note = working_orders_notice(settled=result['settled'],
                                     working_order_ids=result['working_order_ids'],
                                     refresh_failed=result['refresh_failed'])
        if note is not None:
            ui.notify(note[0], type=note[1])
        await refresh()

    def _on_dry_run(*, mode: str, labels, scope_label, amount: float,
                    allow_fractional: bool, unallocated_pct: float) -> None:
        """Called by the invest-scope dialog (sync). Records the choices, then solves.

        The write itself is in ``_run_dry_run``, off the event loop -- unlike the
        fractional switch this is N labels and M symbols, and the page's own rule
        is that blocking work goes through ``asyncio.to_thread``.
        """
        state.update({'mode': mode, 'labels': labels, 'scope_label': scope_label,
                      'amount': float(amount or 0.0),
                      'allow_fractional': bool(allow_fractional),
                      'unallocated_pct': float(unallocated_pct or 0.0)})
        ui.timer(0.1, _run_dry_run, once=True)

    if mode == ALLOCATION_MODE_INVEST_LABEL:
        open_invest_scope(base, labels, on_dry_run=_on_dry_run,
                          allow_fractional=allow_fractional,
                          invest_amount=state['amount'])
        return
    # A REBALANCE opens NO dialog first. The targets, the shares and the reserve
    # were all typed on this page and are already stored; ``_load_flow_inputs``
    # read them back a few lines above, so there is nothing left to ask.
    await _run_dry_run()


async def _open_invest_flow(account_id: int, valuation_mode: str, amount: float,
                            refresh) -> None:
    """The income panel's Invest button: the same flow, opened in INVEST_LABEL mode
    and pre-filled with the unallocated income."""
    await _open_allocation_flow(account_id, valuation_mode, refresh,
                                mode=ALLOCATION_MODE_INVEST_LABEL,
                                invest_amount=amount)


def _install_page_styles() -> None:
    """Every stylesheet this page needs, installed BEFORE ``content()``'s first await.

    NiceGUI sends the page HTML once the page builder yields; until the websocket
    connects, ``ui.add_css`` / ``ui.add_head_html`` only append to the client's head
    buffer, which has already been rendered -- so anything added in that window is
    silently dropped (the phone cards and this toolbar rendered unstyled on prod,
    2026-10-03). Called first thing in ``content()``, before ``_load_gate``'s await,
    these land in the initial HTML.
    """
    # ONE HEIGHT FOR EVERY CONTROL, set in CSS because no combination of props gets
    # there. A Quasar field and a Quasar button are different components with
    # different internal padding: `dense` and `hide-bottom-space` narrow the gap and
    # leave the select a few pixels taller than the buttons, which is exactly the
    # misalignment that keeps being reported. `items-center` then centres two boxes
    # of different heights -- correctly, and still looking wrong.
    #
    # Scoped to this toolbar (`pf-toolbar`) rather than global: the same fields
    # elsewhere on the page sit in forms where their natural height is right.
    # `!important` throughout, and that is not laziness. Quasar sets these heights
    # from `.q-field--outlined .q-field__control`, which has the SAME specificity as
    # anything scoped to this toolbar by one class -- so the winner is decided by
    # stylesheet ORDER, and Quasar's loads after NiceGUI's add_css. The first
    # attempt at this had no effect whatsoever for that reason.
    #
    # The field's own top padding is what makes the box taller than a button even
    # once the control is pinned, so it is zeroed here too.
    ui.add_css(f'''
        .{TOOLBAR_CLASS} .q-field__control {{
            min-height: {TOOLBAR_CONTROL_PX}px !important;
            height: {TOOLBAR_CONTROL_PX}px !important; }}
        .{TOOLBAR_CLASS} .q-field__marginal {{
            height: {TOOLBAR_CONTROL_PX}px !important; }}
        .{TOOLBAR_CLASS} .q-field--outlined .q-field__control {{
            padding-top: 0 !important; padding-bottom: 0 !important; }}
        .{TOOLBAR_CLASS} .q-field__native, .{TOOLBAR_CLASS} .q-field__input {{
            padding-top: 0 !important; padding-bottom: 0 !important; }}
        .{TOOLBAR_CLASS} .q-btn {{
            min-height: {TOOLBAR_CONTROL_PX}px !important;
            height: {TOOLBAR_CONTROL_PX}px !important; }}

        /* The Review button's own bar: WHITE on the button's green.
           Not `color=white track-color=green-8`, which is what it was: Quasar's
           palette props resolve to its theme colours and land a dark green track
           under a white sweep on a mid-green button -- three greens, and the bar
           reads as a shadow. The moving part and the track are addressed directly
           so the contrast is a decision rather than whatever the palette gives.
           `__model` covers BOTH renderings: determinate uses one, indeterminate
           two, and both carry that class. */
        .{TOOLBAR_CLASS} .q-linear-progress__model {{
            background: #ffffff !important; opacity: 1 !important; }}
        .{TOOLBAR_CLASS} .q-linear-progress__track {{
            background: rgba(255, 255, 255, 0.35) !important; opacity: 1 !important; }}
    ''')
    # THE PHONE LAYER for this page's own widgets (label headers, symbol cards, the
    # dry-run dialog's card rows, dialogs) -- see ``page_phone_css``. Then the
    # breakpoint listener: it re-pins every symbol table's card mode when the
    # viewport crosses 639px, because the ``:grid`` expression is read once.
    ui.add_head_html(page_css_link_html())
    ui.add_css(page_phone_css())
    install_phone_listener(_phone_tables(), ui.add_head_html, ui.on)


async def content() -> None:
    """Entry point for the /portfolioallocation route."""
    account_id = get_selected_account_id()
    logger.debug(f"[PAGE] portfolio_allocation.content() account_id={account_id}")

    with ui.column().classes('w-full gap-4'):
        with ui.row().classes('w-full items-center justify-between'):
            ui.label('📊 Portfolio Allocation').classes('text-h6')
            ui.label('Manually traded accounts only').classes('text-xs text-secondary-custom')

        # Styles FIRST: anything added to the head after the await below is dropped.
        _install_page_styles()

        # Both loaders touch the DB. Unguarded, a DB error here escapes the route
        # handler and NiceGUI answers 500 with nothing on the page to explain it.
        try:
            gate = await asyncio.to_thread(_load_gate, account_id)
        except Exception as e:
            logger.error(f"Portfolio allocation gate failed for account {account_id}: {e}",
                         exc_info=True)
            with ui.element('div').classes('alert-banner danger w-full p-3'):
                ui.label(f'Could not load this account: {e}')
            return
        if not gate.allowed:
            _render_gate_blocked(gate)
            return

        toolbar = ui.row().classes(f'w-full items-center gap-2 {TOOLBAR_CLASS} {ACTIONS_CLASS}')
        # The "rebalance due" reminder, redrawn by every refresh (a Submit ends with one).
        reminder_host = ui.column().classes('w-full gap-1')
        body = ui.column().classes('w-full gap-3')
        # THE INCOME PANEL'S OWN HOME, cleared and refilled by ``_refresh``. It used to
        # be drawn into whatever slot happened to be running ``_refresh``: the Refresh
        # button's row, a timer's parent, and -- after a Submit, whose ``_do_submit``
        # runs in the Submit button's slot -- the dry-run DIALOG's footer. Every refresh
        # also appended another copy, because nothing ever cleared the old one.
        income_host = ui.column().classes('w-full gap-3')
        # THE HOME OF EVERY TIMER-CREATED DIALOG. A NiceGUI element is a child of the
        # slot that is current when it is built, and a timer built inside the income
        # panel's Invest button would put the whole invest-scope dialog -- and the dry run
        # opened from it -- INSIDE the income panel, which ``_refresh`` clears. The
        # refresh that ends every Submit would then delete the dry-run table the user is
        # reading its results in. Nothing in this container is ever cleared.
        dialog_host = ui.element('div')

        def _defer(callback) -> None:
            with dialog_host:
                ui.timer(0.1, callback, once=True)
        try:
            mode_state = {'value': await asyncio.to_thread(_load_valuation_mode, account_id)}
            # SESSION-ONLY, deliberately not persisted: a what-if that survived a
            # reload would be indistinguishable from the real page the next time it
            # was opened, which is the one way this feature could mislead.
            sim_state: Dict[str, Any] = {'on': False, 'base': None}
            # Labels left on the LOCAL change view. Session-only like the what-if: a display choice, and
            # one set for the page's life so a refresh does not flip every label back to Global.
            local_change: set = set()
        except Exception as e:
            logger.error(f"Portfolio allocation: valuation mode unreadable for account "
                         f"{account_id}: {e}", exc_info=True)
            with ui.element('div').classes('alert-banner danger w-full p-3'):
                ui.label(f'Could not load the valuation mode: {e}')
            return

        async def _refresh() -> None:
            # ONE "[PERF:page:load] AllocatorPage(...)" log line per refresh: the wait for the payload thread,
            # the table build, the reminder, the income panel (services.load_timing). The payload's own reads
            # are on its "AllocatorPayload" line. Server time only.
            timing = LoadBreakdown('AllocatorPage', f'account={account_id}')
            try:
                await _refresh_timed(timing)
            finally:
                timing.log()

        async def _refresh_timed(timing) -> None:
            body.clear()
            income_host.clear()
            with body:
                ui.spinner(size='lg').classes('self-center')
            try:
                with timing.step('payload'):
                    payload = await asyncio.to_thread(
                        _load_view_payload, account_id, mode_state['value'],
                        sim_state['base'] if sim_state['on'] else None)
            except PositionFetchFailed as e:
                logger.error(f"Portfolio allocation: position fetch failed: {e}")
                body.clear()
                with body:
                    with ui.element('div').classes('alert-banner danger w-full p-3'):
                        ui.label(f'Broker position fetch FAILED: {e}')
                        ui.label('Nothing is shown until the broker answers — a failed '
                                 'fetch and a flat account are not the same thing.'
                                 ).classes('text-xs text-secondary-custom')
                return
            except Exception as e:
                logger.error(f"Portfolio allocation refresh failed: {e}", exc_info=True)
                body.clear()
                with body:
                    with ui.element('div').classes('alert-banner danger w-full p-3'):
                        ui.label(f'Could not load allocation: {e}')
                return
            body.clear()
            with body, timing.step('render labels'):
                # THROUGH ``_defer``: the button lives in ``body``, which this very function clears -- including on
                # the refresh that ends a Submit -- so the dry run is started from the never-cleared dialog host.
                _render_labels(account_id, payload, _refresh,
                               on_label_run=lambda label: _defer(lambda: _review_scope(label)),
                               local_change=local_change)
            with timing.step('reminder'):
                await _draw_reminder()
            # Top up the STORED dividend rows the "w/ div" figures were drawn from (when they are older than 15
            # minutes; a live read is not topped up), off the render path and never joined here, like the stats
            # top-up below: the next refresh draws the new rows. A daemon thread running portfolio_svc.refresh_stored_dividends, started
            # through the service so the tests can join it. The loader never starts it (see the stats note).
            if payload['dividends_stale']:
                portfolio_svc.start_dividends_refresh(account_id)
            # Top up the ⓘ tooltip's cached yield / 1Y / 3Y for next time, off the
            # render path and never joined: a slow provider must not hold the page,
            # and a failed top-up costs a tooltip line rather than the table.
            managed = [r.symbol for view in payload['views'] for r in view.rows]
            if managed:
                # Started through the service's tracked starter (like the dividends top-up) so the tests can
                # join it; ``svc.refresh_symbol_stats`` is looked up here, at the call.
                portfolio_svc.start_tracked_refresh(svc.refresh_symbol_stats, managed, name='symbol-stats-refresh')
                try:
                    with timing.step('income panel'):
                        events, open_total, working_note = await asyncio.to_thread(
                            _load_income_panel, account_id)
                    load_error = None
                except Exception as e:
                    logger.error(f"Income panel failed to load: {e}", exc_info=True)
                    events, open_total, working_note = [], 0.0, None
                    load_error = e
                # CLEARED HERE, right before drawing, and not only at the top of the
                # refresh: two refreshes can overlap (a double tap on Sync, the
                # toolbar Refresh during the one that ends a Submit), each reaches this
                # point after its own awaits, and each used to append its own copy.
                # Nothing below awaits, so clear-and-draw is atomic.
                income_host.clear()
                if load_error is not None:
                    with income_host:
                        ui.label(f'Income could not be loaded: {load_error}') \
                            .classes('text-xs text-orange-400') \
                            .style(class_color_style('text-orange-400'))
                with income_host:
                    render_income_panel(
                        events, open_total, working_note=working_note,
                        on_sync=lambda: _defer(_refresh),
                        on_invest=lambda amount: _defer(
                            lambda: _open_invest_flow(
                                account_id, mode_state['value'], amount, _refresh)))

        async def _set_mode(event) -> None:
            """Persist the mode EAGERLY and RE-COMPUTE -- never reinterpret silently."""
            chosen = event.value
            if not chosen or chosen == mode_state['value']:
                return
            try:
                await asyncio.to_thread(set_allocation_config, account_id,
                                        valuation_mode=chosen)
            except Exception as e:
                logger.error(f"Saving valuation mode failed: {e}", exc_info=True)
                ui.notify(f'Could not save valuation mode: {e}', type='negative')
                return
            mode_state['value'] = chosen
            ui.notify(f'Valuation mode: {chosen}', type='info')
            await _refresh()

        review_latch = ClickLatch(REVIEW_BUSY_NOTICE)

        async def _review() -> None:
            """The Review button: ONE dry run per press, however many times it is
            pressed. See ``ClickLatch``."""
            await _review_scope(None)

        async def _review_scope(scope_label: Optional[str]) -> None:
            """``_review`` for the whole account (``None``) or for ONE label (its "Rebalance label" button).
            ONE latch for both: a label run and a full run are two plans over the same positions, and two dry
            runs open at once is the double-submit the latch exists to prevent."""
            # THE INTERLOCK, re-checked at press time and not only by disabling the
            # button. The dry run solves against the broker's REAL base -- it has to,
            # it is going to place real orders -- so reviewing while the page shows
            # what-if percentages would put two different sets of numbers in front of
            # the user under one heading. Disabling is the affordance; this is the
            # guarantee.
            if sim_state['on']:
                ui.notify(SIM_REVIEW_BLOCKED, type='warning', multi_line=True,
                          close_button=True, classes='break-words')
                return
            # The worker thread only RECORDS; this timer paints. A NiceGUI element
            # touched from inside asyncio.to_thread has no client context, so the
            # solve hands over plain numbers and the UI reads them at its own pace.
            sink = {'done': 0, 'total': 0, 'determinate': False}

            def _record(done, total, symbol):
                sink['done'], sink['total'] = done, total

            def _paint():
                # TWO PHASES, and the switch between them is the honest part. Until the
                # precheck reports there is no denominator -- the bulk positions/quotes/
                # margin calls are one round trip each and cannot be counted -- so the
                # bar sweeps. From the first report on it shows the real fraction.
                bar = review_latch.progress
                if bar is None:
                    return
                if not sink['total']:
                    return
                if not sink['determinate']:
                    sink['determinate'] = True
                    bar.props(remove='indeterminate')
                bar.set_value(min(1.0, sink['done'] / sink['total']))

            painter = ui.timer(0.2, _paint)
            try:
                scoped = ({} if scope_label is None
                          else {'mode': ALLOCATION_MODE_REBALANCE_LABEL, 'scope_label': scope_label})
                await review_latch.run(
                    lambda: _open_allocation_flow(account_id, mode_state['value'],
                                                  _refresh, on_progress=_record, **scoped))
            finally:
                painter.deactivate()

        async def _draw_reminder() -> None:
            """The "rebalance due" reminder. Its button runs ``_review`` -- the toolbar's Review and Submit, latch,
            what-if interlock and all -- so it opens the same dry run and nothing goes out before Submit.

            THROUGH ``_defer``, never directly: a click handler builds its elements in the clicked button's slot,
            and this button lives in ``reminder_host``, which every refresh CLEARS -- including the refresh that ends
            a Submit. Called directly, the order preview would be a child of the reminder and be deleted under the
            user. ``_defer`` starts it from a timer in ``dialog_host``, which is never cleared (the same hop the
            income panel's Invest uses). Dates: UTC on both sides (``rebalance_reminder`` docstring)."""
            try:
                last_at, months = await asyncio.to_thread(_load_rebalance_reminder, account_id)
                reminder = rebalance_reminder(last_at, months, datetime.now(timezone.utc).date())
            except Exception as e:
                logger.error(f"Rebalance reminder for account {account_id} could not be loaded: {e}",
                             exc_info=True)
                reminder_host.clear()
                with reminder_host:
                    ui.label(f'Rebalance reminder could not be loaded: {e}') \
                        .classes('text-xs text-orange-400').style(class_color_style('text-orange-400'))
                return
            reminder_host.clear()          # right before drawing: overlapping refreshes draw one reminder
            with reminder_host:
                _render_rebalance_reminder(reminder, on_review=lambda: _defer(_review),
                                           on_interval=_set_reminder_interval)

        async def _set_reminder_interval(value) -> None:
            try:
                await asyncio.to_thread(set_reminder_months, account_id, value)
            except ValueError as e:
                ui.notify(str(e), type='warning')
                return
            except Exception as e:
                logger.error(f"Saving the rebalance reminder interval failed: {e}", exc_info=True)
                ui.notify(f'Could not save the reminder interval: {e}', type='negative')
                return
            await _draw_reminder()

        async def _apply_simulation() -> None:
            """Re-render on the simulated base, and lock Review while it is on."""
            if sim_state['on'] and not sim_state['base']:
                ui.notify('Enter a base to simulate first.', type='warning')
                return
            button = review_latch.button
            if button is not None:
                (button.disable if sim_state['on'] else button.enable)()
            await _refresh()

        async def _toggle_simulation(event) -> None:
            sim_state['on'] = bool(event.value)
            await _apply_simulation()

        async def _set_simulated_base(event) -> None:
            raw = event.value
            try:
                value = float(raw) if raw not in (None, '') else None
            except (TypeError, ValueError):
                return
            # A non-positive base is not a simulation, it is a division by zero
            # waiting to happen in every percentage on the page.
            sim_state['base'] = value if value and value > 0 else None
            if sim_state['on']:
                await _apply_simulation()

        with toolbar:
            review_latch.button = ui.button(
                REVIEW_BUTTON_LABEL, icon='fact_check', on_click=_review) \
                .props('color=primary').classes('relative overflow-hidden') \
                .tooltip('Solve the plan against the broker and show it for review. '
                         'Nothing is ordered until you press Submit in the dry run.')
            # INSIDE the button, absolutely positioned along its bottom edge. It was a
            # sibling in a column, which made the button+bar unit taller than every
            # other control and left `items-center` centring THAT -- so the fix for the
            # misaligned dropdown was itself misaligning the row. Absolute positioning
            # takes the bar out of the flow entirely: the button's box is exactly the
            # size it was, and the toolbar cannot move whether the bar shows or not.
            with review_latch.button:
                # The TRACK is visible on purpose: it is what makes the bar readable
                # at 0% and it is where the indeterminate sweep is seen. `transparent`
                # here meant the control drew nothing until it was already half full.
                review_latch.progress = ui.linear_progress(
                    value=0.0, show_value=False, size='5px') \
                    .props('rounded indeterminate') \
                    .classes('absolute bottom-0 left-0 w-full z-10') \
                    .mark(MARKER_REVIEW_PROGRESS)
                review_latch.progress.set_visibility(False)
            # ``hide-bottom-space`` is what LINES THESE UP. A Quasar field reserves a
            # row under itself for the error/hint text it may one day show, so a
            # labelled select is ~20px taller than a button and the toolbar's
            # ``items-center`` centres that extra space instead of the box the user
            # sees. Removing the reservation makes the control as tall as it looks.
            ui.select({VALUATION_MODE_COST: 'Cost basis',
                       VALUATION_MODE_MARKET: 'Market value'},
                      value=mode_state['value'], label='Valuation',
                      on_change=_set_mode) \
                .props('dense outlined hide-bottom-space').classes('w-44')
            ui.button('Manage labels', icon='pie_chart',
                      on_click=lambda: _open_label_picker(account_id, _refresh)).props('outline')
            ui.button('Export CSV', icon='download',
                      on_click=lambda: _export_allocation_csv(account_id)).props('outline')
            ui.button('Import CSV', icon='upload',
                      on_click=lambda: _open_import_dialog(account_id, _refresh)).props('outline')
            refresh_button(_refresh)
            # The what-if control sits in the TOOLBAR, beside Valuation: both change
            # how every number below is computed, and neither is a number itself.
            ui.switch(SIM_TOGGLE_LABEL, on_change=_toggle_simulation) \
                .props('dense').tooltip(SIM_TOGGLE_TOOLTIP).mark(MARKER_SIM_TOGGLE)
            ui.number(label='Simulated base', format='%.2f', min=0,
                      on_change=_set_simulated_base) \
                .props('dense outlined hide-bottom-space prefix=$') \
                .classes('w-40').mark(MARKER_SIM_INPUT)

        await _refresh()

import asyncio

from nicegui import ui
from typing import Any, Dict, Optional, List
from sqlmodel import select


from ...core.models import AccountDefinition, AccountSetting, AppSetting, Instrument, ExpertInstance, ExpertSetting, EventAction, Ruleset
from ...logger import logger
from ...core.db import (get_db, get_all_instances, delete_instance, add_instance,
                        update_instance, get_instance, ruleset_event_actions,
                        rulesets_for_event_action)
from ...core.instrument_enrichment import enrich_instruments
from ...core.account_creation_guard import FmpKeyRequired, require_fmp_key_for_account_creation
from ba2_common.core.instrument_info import needs_instrument_info
from ...modules.accounts import providers
from ...core.interfaces import AccountInterface
from ...core.utils import get_account_instance_from_id, get_expert_instance_from_id, normalize_symbol, parse_instrument_symbol_list
from ba2_common.core.option_selection_policy import WIRED_WEIGHT_BANDS
from ba2_common.core.schedule_genes import schedule_refusal_message, schedule_weekday_for_display
from ...core.types import InstrumentType, ExpertEventRuleType, ExpertEventType, ExpertActionType, ReferenceValue, is_adjustment_action, is_share_adjustment_action, is_option_action, uses_wing_width, uses_short_dte_window, uses_arc_floor, uses_min_one_contract, honours_strike_method, AnalysisUseCase, MarketAnalysisStatus, get_action_type_display_label
from ...core.cleanup import (
    preview_cleanup, execute_cleanup, get_cleanup_statistics,
    preview_trade_action_result_retention, execute_trade_action_result_retention,
    resolve_trade_action_result_blank_days, resolve_trade_action_result_delete_days,
)
from yahooquery import Ticker, search as yq_search
from nicegui.events import UploadEventArguments
from ...modules.experts import experts
from ..components.InstrumentSelector import InstrumentSelector
from ..components.ModelSelector import ModelSelectorInput
from concurrent.futures import ThreadPoolExecutor, as_completed
from ...core.rules_export_import import RulesExportImportUI
from ba2_common.core.market_condition_rules import (
    PROFILE_SETTING as MARKET_CONDITION_PROFILE_SETTING,
    PROFILE_SETTING_OFF as MARKET_CONDITION_PROFILE_OFF,
    assert_fields_served,
    assert_market_rule_actions_live,
    market_condition_fields,
    parse_profile_setting,
)
from ba2_common.core.trigger_catalog import (
    CATEGORIES as TRIGGER_CATEGORIES,
    categorical_codes_for,
    category_counts,
    operator_options_for,
    search_triggers,
    trigger_catalog,
)
from functools import partial
from ..components.refresh_button import refresh_button
from ba2_common.core.replay import retention as replay_retention
from ..utils import phone_sections as _phone_sections
from ..utils.secret_mask import SECRET_INPUT_CLASS, is_secret_setting
from ..utils.phone_sections import (expert_card_template,
                                    check_card_covers_table, phone_css, DIALOG_CLASS, TABS_CLASS,
                                    FOOT_CLASS, LIST_CLASS, LIST_TOP_CLASS)
from ..utils.responsive import PhoneTableRegistry, install_phone_listener, phone_grid_prop


#: Keep browsers and password managers from autofilling/saving a credential field: an autofill
#: into an empty secret input would be written by Save.
SECRET_INPUT_PROPS = 'autocomplete=new-password data-1p-ignore data-lpignore=true data-bwignore'


def _secret_input(label, value=''):
    """A credential input: hidden by default, eye icon to reveal (never pre-revealed).

    ``password=True`` only changes how the browser DRAWS the field; ``.value`` is the real
    text, so what the form records and what Save compares/writes is unchanged.
    """
    return ui.input(label=label, value=value, password=True,
                    password_toggle_button=True).classes(SECRET_INPUT_CLASS).props(SECRET_INPUT_PROPS)


def phone_section(title, **kwargs):
    """A section that folds on a phone (see utils/phone_sections.py), built with THIS module's
    ``ui`` -- looked up at call time, so a test that swaps ``ui`` swaps it for the sections too."""
    return _phone_sections.phone_section(title, ui=ui, **kwargs)


def dialog_tab(name, icon):
    return _phone_sections.dialog_tab(name, icon, ui=ui)



class TriggerTypePicker:
    """The rule editor's Trigger Type control: a button that opens a categorised modal.

    WHAT IT REPLACES, and why each replacement is not a loosening.

    * ``_authorable_trigger_types`` filtered the fifteen market-condition field names out of
      the menu, because a gate authored with no profile behind it reads ``no_context`` and
      never passes. The cure removed the feature from the UI entirely: an operator could not
      author a gate for an expert whose profile IS set, could not READ one a deployed expert
      was already running, and had no way to learn the vocabulary existed. The fields are
      offered here like any other trigger, each carrying the name of the profile the expert
      needs -- a message the operator can act on instead of an absence they cannot see. The
      refusals are untouched: ``_refuse_market_gates_on_exit_rule`` and
      ``_refuse_market_gates_on_exit_ruleset`` still refuse a gate on an exit rule beyond
      close/reduce/adjust TP-SL (plan 2026-09-24 B2); the deploy importer checks every leaf.
    * ``_trigger_type_options`` existed only because NiceGUI refuses a select value outside
      its options (``choice_element``: ``ValueError: Invalid value: ...``) and
      ``show_rule_dialog`` wraps nothing, so a persisted trigger the menu did not offer raised
      mid-build and left a half-rendered dialog -- the rule became impossible even to LOOK at.
      A button has no options list to be outside of, so the workaround has nothing left to work
      around; a key this platform's catalog does not know renders as itself, and says so.

    The modal has no Save and no Cancel: picking IS the action, and Escape or the backdrop
    cancels (which is why the dialog must NOT be ``persistent``). It opens on a category that
    holds the current value, so the rows beside it are its alternatives.
    """

    MARKER_BUTTON = 'trigger-picker-button'
    MARKER_VALUE_NAME = 'trigger-picker-value-name'
    MARKER_VALUE_KEY = 'trigger-picker-value-key'
    MARKER_UNKNOWN = 'trigger-picker-unknown'
    MARKER_PROFILE = 'trigger-picker-profile'
    MARKER_DIALOG = 'trigger-picker-dialog'
    MARKER_SEARCH = 'trigger-picker-search'
    MARKER_CHIP = 'trigger-picker-chip'
    MARKER_ENTRY = 'trigger-picker-entry'
    MARKER_ENTRY_NAME = 'trigger-picker-entry-name'
    MARKER_ENTRY_KEY = 'trigger-picker-entry-key'
    MARKER_ENTRY_KIND = 'trigger-picker-entry-kind'
    MARKER_ENTRY_PROFILE = 'trigger-picker-entry-profile'

    #: Said of a market field, in the picker and on the button. It names the SETTING that makes
    #: the gate work, because "be careful" is not something an operator can do anything with.
    PROFILE_NOTE = '⚠ Needs the {profile} market-condition profile on the expert'
    #: Said of a key no catalog entry claims -- a rule deployed from a newer platform, or one
    #: whose trigger has since been retired. Shown, never hidden and never repaired.
    UNKNOWN_NOTE = 'not in this platform\'s catalog'

    def __init__(self, value, on_change=None, rule_subtype=None):
        self._value = value
        self._on_change = on_change
        # A CALLABLE returning the rule's current Subtype (an AnalysisUseCase value), read at
        # every render so switching the Subtype re-filters the next open. It narrows what is
        # OFFERED (trigger_catalog.trigger_offered_for: e.g. no ``entry_tag`` on an entry rule,
        # where it could never match); a persisted value still renders as itself. None = offer
        # everything.
        self._rule_subtype = rule_subtype
        self._category = 'all'

        self.root = ui.column().classes('flex-1 gap-1')
        with self.root:
            self.button = (ui.button(on_click=self.open)
                           .props('outline no-caps align=left dense')
                           .classes('w-full').mark(self.MARKER_BUTTON))
        self._render_face()

        # The dialog SHELL is built here, in the trigger row's own slot, and never rebuilt.
        # Building it inside the click handler would leak a full dialog tree into the page on
        # every open, and a rule under construction is clicked over and over; the expensive
        # part -- eighty entry rows -- is rendered into ``_results`` on open instead.
        with self.root:
            with ui.dialog().props('full-width').mark(self.MARKER_DIALOG) as self.dialog:
                with ui.card().classes('w-full').style('max-width: 720px; max-height: 80vh; '
                                                       'display: flex; flex-direction: column'):
                    ui.label('Choose a trigger').classes('text-subtitle1')
                    self.search = (ui.input(placeholder='Search name, key or description…')
                                   .props('dense outlined clearable autofocus')
                                   .classes('w-full').mark(self.MARKER_SEARCH))
                    self.search.on_value_change(self._on_search)
                    # Chips, not tabs: seven labels with counts wrap at a narrow width, where a
                    # tab bar would either scroll sideways or shrink each label to nothing.
                    self._chip_row = ui.row().classes('w-full gap-1 items-center').style(
                        'flex-wrap: wrap')
                    self._results = ui.column().classes('w-full gap-1').style(
                        'flex: 1; overflow-y: auto')

    # ------------------------------------------------------------------ the value it carries

    @property
    def value(self):
        """The ``event_type`` that will be stored. Unchanged in shape by this control."""
        return self._value

    def open(self, _event=None) -> None:
        self._category = self._category_for(self._value)
        # A query left over from the last open would show a short list that reads as a short
        # CATALOG. The category is re-derived instead of reset, for the same reason.
        self.search.value = ''
        self._render()
        self.dialog.open()

    def pick(self, value, _event=None) -> None:
        if value == self._value:
            # Picking the row that is ALREADY selected is a no-op, and must stay one. ``ui.select``
            # never fired a change event for an unchanged value; this control would have, and
            # ``on_change`` rebuilds the operator/value widgets from the trigger's PERSISTED
            # config -- so re-picking the current trigger threw away whatever the operator had
            # just typed into the value box and silently restored the stored number. Closing is
            # still right: picking is the action, whichever row was clicked.
            self.dialog.close()
            return
        self._value = value
        self._render_face()
        self.dialog.close()
        if self._on_change is not None:
            # The operator/value controls beside the trigger are rebuilt from the new kind. Skip
            # this and a flag keeps the previous trigger's threshold widgets -- and its value.
            self._on_change()

    # ------------------------------------------------------------------------- the drawing

    def _entry(self, value):
        """The catalog entry for ``value``, or None when this platform does not know the key."""
        for entry in trigger_catalog():
            if entry.value == value:
                return entry
        return None

    def _category_for(self, value) -> str:
        """The category the modal opens on: the first one holding ``value``, else All."""
        entry = self._entry(value)
        if entry is None:
            return 'all'
        for category in TRIGGER_CATEGORIES:
            if category in entry.categories:
                return category
        return 'all'

    def _render_face(self) -> None:
        """The button: friendly name over the raw key, in mono.

        BOTH, not either. The name is what a reader understands; the key is what is stored and
        what every log, deploy payload and backtest genome spells, so an operator holding the
        editor against a payload is not translating between two vocabularies.
        """
        entry = self._entry(self._value)
        self.button.clear()
        with self.button:
            with ui.column().classes('items-start gap-0 py-1 w-full'):
                ui.label('Trigger Type').classes(
                    'text-[10px] uppercase tracking-wide text-grey-6 leading-tight')
                ui.label(entry.name if entry is not None else (self._value or '—')).classes(
                    'text-sm font-medium leading-tight').mark(self.MARKER_VALUE_NAME)
                if self._value:
                    ui.label(self._value).classes(
                        'text-xs font-mono text-grey-6 leading-tight').mark(self.MARKER_VALUE_KEY)
                if entry is None and self._value:
                    ui.label(self.UNKNOWN_NOTE).classes(
                        'text-xs text-orange leading-tight').mark(self.MARKER_UNKNOWN)
                elif entry is not None and entry.requires_profile:
                    # Kept on the CHOSEN trigger too, not only in the list: a warning that
                    # disappears at the moment the gate starts existing warns nobody.
                    ui.label(self.PROFILE_NOTE.format(profile=entry.requires_profile)).classes(
                        'text-xs text-orange leading-tight').mark(self.MARKER_PROFILE)

    def _render(self) -> None:
        self._render_chips()
        self._render_results()

    def _subtype(self):
        return self._rule_subtype() if self._rule_subtype is not None else None

    def _render_chips(self) -> None:
        counts = category_counts(self._subtype())
        self._chip_row.clear()
        with self._chip_row:
            for category in TRIGGER_CATEGORIES:
                chip = ui.chip(f'{category.title()} {counts[category]}',
                               selectable=True, selected=(category == self._category),
                               on_click=partial(self._choose_category, category))
                chip.props('dense' if category == self._category else 'dense outline')
                chip.mark(self.MARKER_CHIP, f'{self.MARKER_CHIP}-{category}')

    def _choose_category(self, category, _event=None) -> None:
        self._category = category
        self._render()

    def _on_search(self, _event=None) -> None:
        self._render_results()

    def _render_results(self) -> None:
        # An empty query matches everything, so search and category compose through one call:
        # a second "no query" code path is how a category chip silently stops applying.
        entries = search_triggers(self.search.value or '', self._category, self._subtype())
        self._results.clear()
        with self._results:
            if not entries:
                ui.label('No trigger matches that search.').classes('text-xs text-grey-6 p-2')
            for entry in entries:
                with ui.card().classes(
                        'w-full p-2 gap-0 cursor-pointer hover:bg-white/5').mark(
                        self.MARKER_ENTRY, f'{self.MARKER_ENTRY}-{entry.value}') as row:
                    row.on('click', partial(self.pick, entry.value))
                    with ui.row().classes('w-full items-center justify-between gap-2'):
                        ui.label(entry.name).classes(
                            'text-sm font-medium').mark(self.MARKER_ENTRY_NAME)
                        ui.label(entry.kind).classes(
                            'text-xs text-grey-6').mark(self.MARKER_ENTRY_KIND)
                    ui.label(entry.value).classes(
                        'text-xs font-mono text-grey-6').mark(self.MARKER_ENTRY_KEY)
                    if entry.description:
                        ui.label(entry.description).classes('text-xs text-secondary-custom')
                    if entry.requires_profile:
                        ui.label(self.PROFILE_NOTE.format(profile=entry.requires_profile)).classes(
                            'text-xs text-orange').mark(self.MARKER_ENTRY_PROFILE)
#: Marks on the trigger ROW (not on the picker): the code legend printed beside a categorical
#: trigger's value box, and the note on a persisted operator the engine will not accept.
MARKER_TRIGGER_LEGEND = 'trigger-value-legend'
MARKER_TRIGGER_OPERATOR_REFUSED = 'trigger-operator-refused'

#: Said of an operator that is stored on a rule but outside what the engine accepts for that
#: trigger -- e.g. ``structure_state > 1``, which this editor itself allowed until the operator
#: control started reading the catalog's ``kind``. Shown rather than repaired: silently
#: rewriting it to ``==`` would change the strategy behind the operator's back.
OPERATOR_REFUSED_NOTE = '⚠ The engine refuses {operator} on this trigger; allowed: {allowed}'

from ...core.rules_documentation import get_event_type_documentation, get_action_type_documentation
from ..utils.perf_logger import PerfLogger
from ...core.app_settings import APP_SETTINGS_DEFINITIONS
from ...core.ui_login import UI_LOGIN_KEYS
from ..utils.setting_display import (
    NumericSettingNotSavable, SettingHasNoDisplayValue, ShownValues, display_text,
    has_stored_value, numeric_setting_for_save, resolve_setting_for_display,
    select_value_for_display, unpicked_selects, unpicked_selects_message, unset_bool_message,
    unset_bool_settings,
)

#: The instrument-selection select's value for "no stored method". FactorRanker reads an unset
#: method as "defer to universe_source" while an explicit 'static' forces a static universe, so
#: the dialog must be able to SHOW unset and leave it unset.
INSTRUMENT_METHOD_UNSET = '__unset__'


def _null_setting_keys(setting_model, lookup_field: str, owner_id) -> set:
    """Keys whose row EXISTS but holds no value (every value column NULL / empty / "None").

    The settings loader reads such a bool row as False and a str/float row as None; the dialog
    treats all of them as unset, so a no-edit save leaves the row exactly as it is.
    """
    with get_db() as session:
        rows = session.exec(select(setting_model).filter_by(**{lookup_field: owner_id})).all()
    return {r.key for r in rows
            if r.value_float is None and r.value_str in (None, "None") and r.value_json in (None, {}, "")}


def _show_select_error(key: str, inp, error) -> None:
    """Put ``error`` ON the dropdown (Quasar error state), log it and tell the operator. The
    error clears once a value is picked; the save refuses until then (unpicked_selects)."""
    if not error:
        return
    safe = str(error).replace('"', "'")
    inp.props(f'error error-message="{safe}"')
    inp.on_value_change(lambda e: inp.props(remove='error'))
    logger.error(f"Setting '{key}': {error}")
    ui.notify(f"Setting '{key}': {error}", type='negative', timeout=0, close_button=True)


def selectable_account_providers():
    """The account providers the dialog may offer, and why each other one is not.

    An ABSTRACT provider class (IBKRAccount today lacks 10 methods) can never be built: saving
    it created the AccountDefinition row and then died in ``provider_cls.__new__``, leaving an
    orphan row on every retry. Returns ``(names, {name: reason})``.
    """
    import inspect
    names, unavailable = [], {}
    for name, cls in providers.items():
        missing = sorted(getattr(cls, '__abstractmethods__', ()) or ())
        if inspect.isabstract(cls):
            unavailable[name] = (f"{name} is not implemented yet (missing: {', '.join(missing)})")
        else:
            names.append(name)
    return names, unavailable


def account_settings_error(dynamic_settings: Dict[str, Any]) -> Optional[str]:
    """Why this account settings form must not be saved; None when it may. Pure.

    Shares margin_factor_error with the account's own read path, so the dialog can
    never accept a value the account will later refuse.
    """
    from ba2_common.core.interfaces.ReadOnlyAccountInterface import margin_factor_error
    if "margin_factor" in dynamic_settings:
        problem = margin_factor_error(dynamic_settings["margin_factor"])
        if problem:
            return problem
    if "ohlcv_history_source" in dynamic_settings:
        # unknown value, or alpaca on an account without Alpaca keys: named, nothing saved
        from ba2_trade_platform.core.account_history import validate_account_history_source
        try:
            validate_account_history_source(dynamic_settings)
        except ValueError as e:                      # UnknownHistorySource and HistorySourceNeedsAlpacaKeys
            return f"Not saved: {e}"
    return None


def _strike_param_text(value: Any) -> str:
    """The Strike Param box's text: what the save path parses back.

    ``str()`` showed a float's binary noise (0.35000000000000003) and a per-leg dict in
    Python's single-quoted repr, which the save's ``json.loads`` then refused.
    """
    import json as _json
    if value is None or value == '':
        return ''
    if isinstance(value, dict):
        return _json.dumps({k: (float(f"{v:.10g}") if isinstance(v, float) else v)
                            for k, v in value.items()})
    if isinstance(value, float):
        return f"{value:.10g}"
    return str(value)


def _builtin_default(key: str) -> Any:
    """The DECLARED default of a MarketExpertInterface builtin setting -- the one source.

    The expert dialog's constructor used literals that had drifted from the declaration
    (smart RM max iterations 10 vs 20, model 'nagaai/gpt5' vs the declared model). Explicit
    access: a builtin with no declared default is a KeyError here, not a guess.
    """
    from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
    MarketExpertInterface._ensure_builtin_settings()
    return MarketExpertInterface._builtin_settings[key]["default"]


def _render_reset_default_button(inp, default_value, meta):
    """
    Add a small "reset to default" icon button next to a setting input.
    Returns the button (or None if no default is defined for this setting).
    Must be called inside the parent layout container so the button is placed
    in the current ui slot.
    """
    if default_value is None:
        # Render an empty placeholder so 3-col grids stay aligned
        ui.element('div')
        return None

    setting_type = meta.get("type") if isinstance(meta, dict) else None

    def _do_reset():
        try:
            if setting_type == "bool":
                inp.value = bool(default_value)
            elif setting_type == "int":
                inp.value = str(int(default_value)) if default_value not in (None, "") else "0"
            elif setting_type == "float":
                inp.value = str(float(default_value)) if default_value not in (None, "") else "0.0"
            elif setting_type == "list":
                if isinstance(default_value, list):
                    inp.value = default_value
                else:
                    import json as _json
                    inp.value = _json.dumps(default_value) if default_value else "[]"
            else:
                # str / select / ModelSelectorInput / fallback
                inp.value = default_value
            ui.notify('Reset to default', type='positive', timeout=1500)
        except Exception as e:
            ui.notify(f'Could not reset: {e}', type='negative')

    btn = ui.button(icon='restart_alt', on_click=_do_reset).props(
        'flat dense round size=xs color=grey-7'
    )
    # Tooltip showing the default value (truncated for long text)
    default_preview = str(default_value)
    if len(default_preview) > 200:
        default_preview = default_preview[:200] + '...'
    with btn:
        ui.tooltip(f'Reset to default: {default_preview}').style(
            'font-size: 12px; max-width: 360px; white-space: pre-wrap'
        )
    return btn


# --- InstrumentSettingsTab ---
class InstrumentSettingsTab:
    """
    UI tab for managing instruments (Instrument SQL Model).
    Features: table with filter, fetch info, import, and add instrument.
    """
    def __init__(self):
        logger.debug('Initializing InstrumentSettingsTab')
        self.filter_text = ''
        self.render()

    def render(self):
        logger.debug('Rendering InstrumentSettingsTab UI')
        with ui.card().classes('w-full'):
            ui.label('Instrument Management')
            with ui.row().classes('items-center'):
                filter_input = ui.input(label='Filter') #, on_change=self.on_filter_change)
                self.fetch_info_btn = ui.button('Fetch Info', on_click=self.fetch_info)
                self.fetch_missing_btn = ui.button('Fetch Missing', on_click=self.fetch_missing_info).props('color=warning')
                ui.button('Import', on_click=self.import_instruments)
                ui.button('Add Instrument', on_click=lambda: self.add_instrument_dialog())
            self.table = ui.table(
                columns=[
                    {'name': 'checkbox', 'label': '', 'field': 'checkbox', 'type': 'checkbox', 'sortable': False},
                    {'name': 'id', 'label': 'ID', 'field': 'id'},
                    {'name': 'name', 'label': 'Name', 'field': 'name'},
                    {'name': 'company_name', 'label': 'Company', 'field': 'company_name'},
                    {'name': 'instrument_type', 'label': 'Type', 'field': 'instrument_type'},
                    {'name': 'categories', 'label': 'Categories', 'field': 'categories'},
                    {'name': 'labels', 'label': 'Labels', 'field': 'labels'},
                    {'name': 'actions', 'label': 'Actions', 'field': 'actions'},
                ],
                rows=self._get_all_instruments(),
                row_key='id',
                selection='multiple',
                pagination={'rowsPerPage': 50, 'sortBy': 'name'}
            ).classes('w-full dark-pagination')
            self.table.add_slot('body-cell-actions', """
                <q-td :props="props">
                    <q-btn @click="$parent.$emit('edit', props)" icon="edit" flat dense color='blue'/>
                    <q-btn @click="$parent.$emit('del', props)" icon="delete" flat dense color='red'/>
                </q-td>
            """)
            self.table.on('edit', self._on_table_edit_click)
            self.table.on('del', self._on_table_del_click)
            filter_input.bind_value(self.table, "filter")
        logger.debug('InstrumentSettingsTab UI rendered')

    def _get_all_instruments(self):
        logger.debug('Fetching all instruments for table')
        r = []
        for instrument in get_all_instances(Instrument):
            inst = dict(instrument)
            inst['categories'] = ", ".join(instrument.categories) if instrument.categories else ""
            inst['labels'] = ", ".join(instrument.labels) if instrument.labels else ""
            inst['actions'] = 'actions'
            r.append(inst)
        logger.debug(f'Fetched {len(r)} instruments')
        return r
    
    def _update_table_rows(self):
        logger.debug('Updating instrument table rows')
        if self.table:
            instruments = self._get_all_instruments()
            self.table.rows = instruments
            logger.debug('Instrument table rows updated')



    def _ensure_list_field(self, instrument, field_name):
        """Ensure a field is initialized as a list."""
        current_value = getattr(instrument, field_name)
        if current_value is None:
            setattr(instrument, field_name, [])
            return []
        return current_value
    
    def _add_to_list_field(self, instrument, field_name, value, session):
        """Add a value to a list field if not already present, using SQLModel-compatible approach."""
        current_list = self._ensure_list_field(instrument, field_name)
        if value not in current_list:
            # Create new list to force SQLModel to detect change
            new_list = list(current_list)
            new_list.append(value)
            setattr(instrument, field_name, new_list)
            session.add(instrument)
            return True
        return False

    async def fetch_info(self):
        """Re-fetch company name, sector and TYPE for EVERY instrument.

        Delegates to ``core.instrument_enrichment``, which is the one place that
        knows how to turn a provider's answer into ``Instrument`` fields. This method
        and ``fetch_missing_info`` used to carry near-identical copies of that logic,
        and neither copy ever wrote ``instrument_type`` -- which is why half the table
        rendered a blank Type column that no button could fill.
        """
        logger.debug('Fetching info for all instruments (batch mode)')
        self.fetch_info_btn.props('loading')
        try:
            with get_db() as session:
                symbols = [i.name for i in session.exec(select(Instrument)).all()]
            if not symbols:
                logger.info('No instruments found to fetch info for.')
                ui.notify('No instruments found.', type='warning')
                return
            # only_missing=False: this button's whole purpose is to REFRESH, so it must
            # consider rows that already look complete.
            updated, errors = await asyncio.to_thread(
                enrich_instruments, symbols, only_missing=False)
            logger.info(f'Fetched info for {updated} instruments. Errors: {errors}')
            ui.notify(f'Fetched info for {updated} instruments. Errors: {errors}',
                      type='positive' if errors == 0 else 'warning')
            self._update_table_rows()
        except Exception as e:
            logger.error(f"Error fetching batch info: {e}", exc_info=True)
            ui.notify(f'Error fetching batch info: {e}', type='negative')
        finally:
            self.fetch_info_btn.props(remove='loading')

    async def fetch_missing_info(self):
        """Fetch info only for instruments MISSING company name, categories or TYPE.

        The type counts. The old predicate asked about the name and the categories
        only, so a row that had both but no type -- 35 on the live database, and every
        row a successful fetch had just updated -- reported as complete and could never
        be selected. The blank Type cell was therefore permanent: the only button that
        would have filled it did not consider it missing. ``needs_instrument_info``
        now owns that question.
        """
        logger.debug('Fetching info for instruments with missing data')
        self.fetch_missing_btn.props('loading')
        try:
            with get_db() as session:
                missing = [
                    i.name for i in session.exec(select(Instrument)).all()
                    if needs_instrument_info(company_name=i.company_name,
                                             categories=i.categories,
                                             instrument_type=i.instrument_type)
                ]
            if not missing:
                logger.info('No instruments with missing data found.')
                ui.notify('All instruments already have a name, categories and a type.',
                          type='info')
                return
            logger.info(f'Fetching info for {len(missing)} instruments with missing data')
            updated, errors = await asyncio.to_thread(
                enrich_instruments, missing, only_missing=True)
            ui.notify(f'Fetched info for {updated} of {len(missing)} instruments. '
                      f'Errors: {errors}',
                      type='positive' if errors == 0 else 'warning')
            self._update_table_rows()
        except Exception as e:
            logger.error(f"Error fetching missing info: {e}", exc_info=True)
            ui.notify(f'Error fetching missing info: {e}', type='negative')
        finally:
            self.fetch_missing_btn.props(remove='loading')

    def import_instruments(self):
        logger.debug('Opening import instruments dialog')
        
        if not hasattr(self, 'import_dialog'):
            self.import_dialog = ui.dialog()
        
        self.import_dialog.clear()
        
        with self.import_dialog:
            with ui.card().classes('w-full max-w-lg'):
                ui.label('Import Instruments').classes('text-h6 mb-4')
                
                # Labels input
                self.import_labels_input = ui.input(
                    label='Labels (comma separated)',
                    placeholder='e.g. tech, growth, blue-chip'
                ).classes('w-full mb-4')
                
                ui.label('Select file with instrument symbols (one per line):').classes('mb-2')
                
                async def handle_upload(e: UploadEventArguments):
                    try:
                        # Read content from the uploaded file
                        # NiceGUI 3.0+: e.file is the UploadFile object directly, read() is async
                        content_bytes = await e.file.read()
                        content = content_bytes.decode('utf-8')
                        # instrument.name is UNIQUE: normalise + de-duplicate the file
                        # so an import can never ask for two rows of one instrument.
                        names = parse_instrument_symbol_list(content)
                        
                        # Parse labels
                        labels = []
                        if self.import_labels_input.value:
                            labels = [label.strip() for label in self.import_labels_input.value.split(',') if label.strip()]
                        
                        session = get_db()
                        added = 0
                        updated = 0
                        
                        # Get existing instruments
                        existing_instruments = {normalize_symbol(inst.name): inst for inst in session.exec(select(Instrument)).all()}
                        
                        for name in names:
                            if name in existing_instruments:
                                # Instrument exists, add labels if any specified
                                if labels:
                                    instrument = existing_instruments[name]
                                    existing_labels = instrument.labels or []
                                    
                                    # Add new labels that don't already exist
                                    new_labels = []
                                    for label in labels:
                                        if label not in existing_labels:
                                            new_labels.append(label)
                                    
                                    if new_labels:
                                        # Create a new list to force SQLAlchemy to detect the change
                                        instrument.labels = existing_labels + new_labels
                                        # Mark the field as modified for SQLAlchemy
                                        from sqlalchemy.orm import attributes
                                        attributes.flag_modified(instrument, 'labels')
                                        update_instance(instrument, session)
                                        updated += 1
                                        logger.debug(f'Added labels {new_labels} to existing instrument {name} (total labels: {instrument.labels})')
                            else:
                                # Create new instrument
                                inst = Instrument(
                                    name=name, 
                                    instrument_type='stock', 
                                    categories=[], 
                                    labels=labels.copy()
                                )
                                add_instance(inst, session)
                                added += 1
                                logger.debug(f'Added new instrument {name} with labels {labels}')
                        
                        session.commit()
                        session.close()
                        
                        logger.info(f'Import completed: {added} new instruments added, {updated} existing instruments updated with labels')
                        
                        if added > 0 and updated > 0:
                            ui.notify(f'Import completed: {added} new instruments added, {updated} existing instruments updated with labels', type='positive')
                        elif added > 0:
                            ui.notify(f'Imported {added} new instruments', type='positive')
                        elif updated > 0:
                            ui.notify(f'Updated {updated} existing instruments with new labels', type='positive')
                        else:
                            ui.notify('No changes made - all instruments already exist with specified labels', type='info')
                        
                        self._update_table_rows()
                        self.import_dialog.close()
                        
                    except Exception as e:
                        logger.error(f'Import failed: {e}', exc_info=True)
                        ui.notify(f'Import failed: {e}', type='negative')
                
                # File upload
                ui.upload(
                    label='Upload instrument list (.txt)', 
                    on_upload=handle_upload, 
                    max_files=1, 
                    auto_upload=True
                ).classes('w-full')
                
                # Buttons
                with ui.row().classes('w-full justify-end mt-4'):
                    ui.button('Cancel', on_click=self.import_dialog.close).props('flat')
        
        self.import_dialog.open()

    def add_instrument_dialog(self, instrument=None):
        if not hasattr(self, 'add_dialog'):
            self.add_dialog = ui.dialog()
        self.add_dialog.clear()
        is_edit = instrument is not None
        with self.add_dialog:
            with ui.card():
                name_input = ui.input(label='Instrument Name', value=instrument.name if is_edit else '')
                type_input = ui.select(
                    options=[t.value for t in InstrumentType],
                    label='Instrument Type',
                    value=instrument.instrument_type if is_edit else InstrumentType.STOCK
                ).classes('w-full')
                labels_input = ui.input(label='Labels (comma separated)', value=(', '.join(instrument.labels) if is_edit and hasattr(instrument, 'labels') else ''))
                def save():
                    # Normalise once, then log and store the same value: a log line
                    # saying '  aapl ' next to a row holding 'AAPL' is a debugging trap.
                    name = normalize_symbol(name_input.value)
                    # instrument.name is UNIQUE and normalize_symbol returns '' for
                    # blank input, so a whitespace-only entry would insert name=''
                    # once and then raise IntegrityError in the UI on the next try.
                    # Guarded before the session is opened, so a rejected click costs
                    # nothing and the dialog stays open for the name to be fixed.
                    if not name:
                        logger.warning('Rejected instrument save: name is empty after normalisation')
                        ui.notify('Instrument name is required', type='negative')
                        return
                    session = get_db()
                    labels = [l.strip() for l in labels_input.value.split(',')] if labels_input.value else []
                    if is_edit:
                        logger.debug(f'Editing instrument {instrument.id}: {name}')
                        instrument.name = name
                        instrument.instrument_type = type_input.value
                        instrument.labels = labels
                        update_instance(instrument, session)
                        session.commit()
                        logger.info(f'Instrument {instrument.id} updated')
                        ui.notify('Instrument updated!', type='positive')
                    else:
                        logger.debug(f'Adding new instrument: {name}')
                        inst = Instrument(
                            name=name,
                            instrument_type=type_input.value,
                            categories=[],
                            labels=labels
                        )
                        add_instance(inst, session)
                        session.commit()
                        logger.info(f'Instrument {name} added')
                        ui.notify('Instrument added!', type='positive')
                    self.add_dialog.close()
                    self._update_table_rows()
                ui.button('Save', on_click=save)
        self.add_dialog.open()

    def _on_table_edit_click(self, msg):
        logger.debug(f'Edit instrument table click: {msg}')
        row = msg.args['row']
        instrument_id = row['id']
        instrument = get_instance(Instrument, instrument_id)
        if instrument:
            self.add_instrument_dialog(instrument)
        else:
            logger.warning(f'Instrument with id {instrument_id} not found')
            ui.notify('Instrument not found', type='error')

    def _on_table_del_click(self, msg):
        logger.debug(f'Delete instrument table click: {msg}')
        row = msg.args['row']
        instrument_id = row['id']
        instrument = get_instance(Instrument, instrument_id)
        if instrument:
            try:
                logger.debug(f'Deleting instrument {instrument_id}')
                delete_instance(instrument)
                logger.info(f'Instrument {instrument_id} deleted')
                ui.notify('Instrument deleted', type='positive')
                self._update_table_rows()
            except Exception as e:
                logger.error(f'Error deleting instrument {instrument_id}: {e}', exc_info=True)
                ui.notify(f'Error deleting instrument: {e}', type='negative')
        else:
            logger.warning(f'Instrument with id {instrument_id} not found')
            ui.notify('Instrument not found', type='error')

# --- AppSettingsTab for static settings ---
class AppSettingsTab:
    """
    UI tab for editing and saving static application settings (API Keys, Worker Count, etc.).
    Uses the AppSetting model for persistence. Renders directly in the tab.
    """
    def __init__(self):
        # LLM Provider API Keys
        self.openai_input = None
        self.openai_admin_input = None
        self.naga_ai_input = None
        self.naga_ai_admin_input = None
        self.anthropic_input = None
        self.anthropic_admin_input = None
        self.google_input = None
        self.openrouter_input = None
        self.xai_input = None
        self.moonshot_input = None
        self.deepseek_input = None
        self.aws_access_key_input = None
        self.aws_secret_key_input = None
        self.aws_region_input = None
        
        # Data Provider API Keys
        self.finnhub_input = None
        self.fred_input = None
        self.alpha_vantage_input = None
        self.fmp_input = None
        
        # Broker API Keys
        self.alpaca_key_input = None
        self.alpaca_secret_input = None
        
        # System Settings
        self.worker_count_input = None
        self.account_refresh_interval_input = None
        self.render()

    #: Every app setting the tab edits: key -> input attribute.
    _APP_CONTROLS = {
        'openai_api_key': 'openai_input', 'openai_admin_api_key': 'openai_admin_input',
        'naga_ai_api_key': 'naga_ai_input', 'naga_ai_admin_api_key': 'naga_ai_admin_input',
        'anthropic_api_key': 'anthropic_input', 'anthropic_admin_api_key': 'anthropic_admin_input',
        'google_api_key': 'google_input', 'openrouter_api_key': 'openrouter_input',
        'xai_api_key': 'xai_input', 'xai_admin_api_key': 'xai_admin_input',
        'xai_team_id': 'xai_team_id_input', 'moonshot_api_key': 'moonshot_input',
        'deepseek_api_key': 'deepseek_input', 'aws_access_key_id': 'aws_access_key_input',
        'aws_secret_access_key': 'aws_secret_key_input', 'aws_bedrock_region': 'aws_region_input',
        'finnhub_api_key': 'finnhub_input', 'fred_api_key': 'fred_input',
        'alpha_vantage_api_key': 'alpha_vantage_input', 'FMP_API_KEY': 'fmp_input',
        'alpaca_api_key': 'alpaca_key_input', 'alpaca_api_secret': 'alpaca_secret_input',
        'worker_count': 'worker_count_input',
        'account_refresh_interval': 'account_refresh_interval_input',
        'scheduled_session_guard_enabled': 'session_guard_input',
        'data_provider_estimates': 'estimates_provider_input',
        'iv_live_chain_source': 'iv_chain_source_input',
        'tastytrade_market_client_secret': 'tt_market_secret_input',
        'tastytrade_market_refresh_token': 'tt_market_refresh_input',
        'replay_capture_enabled': 'replay_capture_input',
    }

    def _shown_value(self, key: str):
        """The stored value, else the DECLARED default, else empty ('' for text, None for a
        number). An unparsable stored number is shown empty, loudly."""
        meta = APP_SETTINGS_DEFINITIONS[key]
        stored = getattr(self, '_stored', {})
        if has_stored_value(stored, key):
            raw = stored[key]
            if meta['type'] == 'bool':
                from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
                try:
                    return coerce_bool(raw)
                except ValueError:
                    logger.error(f"App setting '{key}' holds an unreadable boolean {raw!r}")
                    ui.notify(f"App setting '{key}' holds an unreadable boolean ({raw!r}); it is "
                              f"shown at its declared default", type='negative', timeout=0,
                              close_button=True)
                    return meta['default']
            if meta['type'] == 'int':
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    logger.error(f"App setting '{key}' holds an unreadable number {raw!r}")
                    ui.notify(f"App setting '{key}' holds an unreadable number ({raw!r}); it is "
                              f"shown empty -- a save with it empty writes the declared default",
                              type='negative', timeout=0, close_button=True)
                    return None
            return raw
        if 'default' in meta:
            return meta['default']
        return '' if meta['type'] == 'str' else None

    def render(self):
        # Every value comes from the stored row, else the DECLARED default
        # (core.app_settings.APP_SETTINGS_DEFINITIONS -- the default the runtime readers use
        # too), else empty. No literals here: they were second copies of the runtime's own.
        # The UI login's own rows are not settings and are never loaded here.
        with get_db() as session:
            self._stored = {row.key: row.value_str
                            for row in session.exec(select(AppSetting).where(
                                AppSetting.key.not_in(UI_LOGIN_KEYS))).all()}
        
        # LLM Provider API Keys
        
        # Data Provider API Keys
        
        # Broker API Keys
        
        # System Settings
        
        # =================================================================
        # LLM Provider API Keys Section
        # =================================================================
        with ui.card().classes('w-full mb-4'):
            ui.label('🤖 LLM Provider API Keys').classes('text-xl font-bold mb-2')
            ui.label('Configure API keys for AI/LLM providers used by market experts and analysis').classes('text-sm text-gray-500 mb-4')
            
            with ui.expansion('OpenAI', icon='smart_toy').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    self.openai_input = _secret_input(label='OpenAI API Key', value=self._shown_value('openai_api_key')).classes('w-full')
                    with ui.row().classes('w-full items-center gap-2'):
                        self.openai_admin_input = _secret_input(label='OpenAI Admin API Key (for usage data)', value=self._shown_value('openai_admin_api_key')).classes('flex-1')
                        ui.link('Get Admin Key', 'https://platform.openai.com/settings/organization/admin-keys', new_tab=True).classes('text-sm text-blue-600 underline')
            
            with ui.expansion('NagaAI', icon='waves').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.naga_ai_input = _secret_input(label='NagaAI API Key', value=self._shown_value('naga_ai_api_key')).classes('flex-1')
                        ui.link('Get NagaAI Key', 'https://naga.ac/', new_tab=True).classes('text-sm text-blue-600 underline')
                    self.naga_ai_admin_input = _secret_input(label='NagaAI Admin API Key (for usage data)', value=self._shown_value('naga_ai_admin_api_key')).classes('w-full')
            
            with ui.expansion('Anthropic (Claude)', icon='psychology').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.anthropic_input = _secret_input(label='Anthropic API Key', value=self._shown_value('anthropic_api_key')).classes('flex-1')
                        ui.link('Get Anthropic Key', 'https://console.anthropic.com/settings/keys', new_tab=True).classes('text-sm text-blue-600 underline')
                    self.anthropic_admin_input = _secret_input(label='Anthropic Admin API Key (sk-ant-admin..., for spend/usage data)', value=self._shown_value('anthropic_admin_api_key')).classes('w-full')
            
            with ui.expansion('Google (Gemini)', icon='auto_awesome').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.google_input = _secret_input(label='Google API Key', value=self._shown_value('google_api_key')).classes('flex-1')
                        ui.link('Get Google Key', 'https://aistudio.google.com/app/apikey', new_tab=True).classes('text-sm text-blue-600 underline')
            
            with ui.expansion('OpenRouter', icon='route').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.openrouter_input = _secret_input(label='OpenRouter API Key', value=self._shown_value('openrouter_api_key')).classes('flex-1')
                        ui.link('Get OpenRouter Key', 'https://openrouter.ai/keys', new_tab=True).classes('text-sm text-blue-600 underline')
            
            with ui.expansion('xAI (Grok)', icon='bolt').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.xai_input = _secret_input(label='xAI API Key', value=self._shown_value('xai_api_key')).classes('flex-1')
                        ui.link('Get xAI Key', 'https://console.x.ai/', new_tab=True).classes('text-sm text-blue-600 underline')
                    with ui.row().classes('w-full items-center gap-2'):
                        self.xai_admin_input = _secret_input(label='xAI Admin API Key (for billing/usage data)', value=self._shown_value('xai_admin_api_key')).classes('flex-1')
                        ui.link('Management API Docs', 'https://docs.x.ai/docs/key-information/using-management-api', new_tab=True).classes('text-sm text-blue-600 underline')
                    self.xai_team_id_input = ui.input(label='xAI Team ID (e.g., team-xxxxx)', value=self._shown_value('xai_team_id')).classes('w-full')
                    ui.label('Find your Team ID in the xAI console URL or account settings').classes('text-xs text-gray-500')
            
            with ui.expansion('Moonshot (Kimi)', icon='nightlight').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.moonshot_input = _secret_input(label='Moonshot API Key', value=self._shown_value('moonshot_api_key')).classes('flex-1')
                        ui.link('Get Moonshot Key', 'https://platform.moonshot.ai/console/api-keys', new_tab=True).classes('text-sm text-blue-600 underline')
            
            with ui.expansion('DeepSeek', icon='explore').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        self.deepseek_input = _secret_input(label='DeepSeek API Key', value=self._shown_value('deepseek_api_key')).classes('flex-1')
                        ui.link('Get DeepSeek Key', 'https://platform.deepseek.com/api_keys', new_tab=True).classes('text-sm text-blue-600 underline')
            
            with ui.expansion('AWS Bedrock', icon='cloud').classes('w-full mb-2'):
                with ui.column().classes('w-full gap-2'):
                    ui.label('AWS credentials for Amazon Bedrock models (Claude, etc.)').classes('text-sm text-gray-500')
                    with ui.row().classes('w-full items-center gap-2'):
                        self.aws_access_key_input = _secret_input(label='AWS Access Key ID', value=self._shown_value('aws_access_key_id')).classes('flex-1')
                        ui.link('Get AWS Keys', 'https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_access-keys.html', new_tab=True).classes('text-sm text-blue-600 underline')
                    self.aws_secret_key_input = _secret_input(label='AWS Secret Access Key', value=self._shown_value('aws_secret_access_key')).classes('w-full')
                    self.aws_region_input = ui.input(label='AWS Region (e.g., us-east-1)', value=self._shown_value('aws_bedrock_region')).classes('w-full')
        
        # =================================================================
        # Data Provider API Keys Section
        # =================================================================
        with ui.card().classes('w-full mb-4'):
            ui.label('📊 Data Provider API Keys').classes('text-xl font-bold mb-2')
            ui.label('Configure API keys for market data providers').classes('text-sm text-gray-500 mb-4')
            
            self.finnhub_input = _secret_input(label='Finnhub API Key', value=self._shown_value('finnhub_api_key')).classes('w-full')
            self.fred_input = _secret_input(label='FRED API Key', value=self._shown_value('fred_api_key')).classes('w-full')
            self.alpha_vantage_input = _secret_input(label='Alpha Vantage API Key', value=self._shown_value('alpha_vantage_api_key')).classes('w-full')
            self.estimates_provider_input = ui.select(
                APP_SETTINGS_DEFINITIONS['data_provider_estimates']['choices'],
                label='Analyst estimates provider (live)',
                value=self._shown_value('data_provider_estimates')).classes('w-full')
            with ui.row().classes('w-full items-center gap-2 mt-2'):
                self.fmp_input = _secret_input(label='Financial Modeling Prep (FMP) API Key', value=self._shown_value('FMP_API_KEY')).classes('flex-1')
                ui.link('Get FMP Key', 'https://site.financialmodelingprep.com/developer/docs', new_tab=True).classes('text-sm text-blue-600 underline')
            self._render_iv_chain_source()
        
        # =================================================================
        # Broker API Keys Section
        # =================================================================
        with ui.card().classes('w-full mb-4'):
            ui.label('🏦 Broker API Keys').classes('text-xl font-bold mb-2')
            ui.label('Configure API keys for trading brokers').classes('text-sm text-gray-500 mb-4')
            
            with ui.row().classes('w-full items-center gap-2'):
                self.alpaca_key_input = _secret_input(label='Alpaca API Key', value=self._shown_value('alpaca_api_key')).classes('flex-1')
                ui.link('Get Alpaca Keys', 'https://alpaca.markets/docs/trading/getting-started/', new_tab=True).classes('text-sm text-blue-600 underline')
            self.alpaca_secret_input = _secret_input(label='Alpaca API Secret', value=self._shown_value('alpaca_api_secret')).classes('w-full')
            self.tt_market_secret_input = _secret_input(label='TastyTrade market-data OAuth client secret', value=self._shown_value('tastytrade_market_client_secret')).classes('w-full')
            self.tt_market_refresh_input = _secret_input(label='TastyTrade market-data OAuth refresh token', value=self._shown_value('tastytrade_market_refresh_token')).classes('w-full')
            ui.label('Market data only (iv-v1 live IV chain source "tastytrade"): option chains and quotes, never orders. '
                     'A read-only token is enough; may stay empty.').classes('text-xs text-gray-500')
        
        from .api_token_card import render_api_token_card
        from .ui_login_card import render_ui_login_card
        render_ui_login_card()
        render_api_token_card()

        # =================================================================
        # System Settings Section
        # =================================================================
        with ui.card().classes('w-full mb-4'):
            ui.label('⚙️ System Settings').classes('text-xl font-bold mb-2')
            ui.label('Configure system-level settings').classes('text-sm text-gray-500 mb-4')
            
            self.worker_count_input = ui.number(
                label='Worker Count', 
                value=self._shown_value('worker_count'),
                min=1,
                max=20,
                step=1
            ).classes('w-full')
            self.account_refresh_interval_input = ui.number(
                label='Account Refresh Interval (minutes)', 
                value=self._shown_value('account_refresh_interval'),
                min=1,
                max=1440,  # Maximum 24 hours
                step=1
            ).classes('w-full')
            self.session_guard_input = ui.switch(
                'Session guard: skip scheduled passes outside the regular market session',
                value=self._shown_value('scheduled_session_guard_enabled'))
            ui.label('ON (default): an entry / open-positions pass that fires on a holiday, a '
                     'weekend, after an early close or outside 09:30-16:00 New York is skipped '
                     'and logged. Turn OFF only if the guard misbehaves; takes effect on the next '
                     'fire.').classes('text-xs text-gray-500')
            self.replay_capture_input = ui.switch(
                'Record live trading inputs for backtest replay',
                value=self._shown_value('replay_capture_enabled'))
            ui.label('OFF (default). ON records what every expert reads at each live analysis, so the '
                     'backtest engine can replay live trades. Read once at startup: restart the app '
                     'after changing it.').classes('text-xs text-gray-500')
        
        # A NO-EDIT SAVE IS A NO-OP: what every control shows is recorded, and a control
        # that still shows it is not written (stored value or declared default alike).
        self._app_shown_values = ShownValues()
        for key, attr in self._APP_CONTROLS.items():
            self._app_shown_values.record(key, getattr(self, attr).value)

        ui.button('Save All Settings', on_click=self.save_settings, icon='save').classes('mt-4').props('color=primary')

    def _render_iv_chain_source(self):
        labels = {'': 'Not set (active iv gates refuse)', 'alphavantage': 'Alpha Vantage (HISTORICAL_OPTIONS)',
                  'tastytrade': 'TastyTrade market data (credentials under Broker API Keys)'}
        current = self._shown_value('iv_live_chain_source') or ''
        if current not in labels:
            labels[current] = f'{current} (not a valid source)'
        self.iv_chain_source_input = ui.select(labels, label='Live IV chain source (iv-v1 gates)',
                                               value=current).classes('w-full mt-2')
        ui.label('Where live reads the PRIOR session\'s option chain for iv-v1 market-condition gates. '
                 'TastyTrade: captured between the close and the next open with the market-data credentials '
                 '(market data only, never orders). Unset: experts without an iv gate are unaffected, an '
                 'active iv gate refuses every entry. Takes effect after a reload.').classes('text-xs text-gray-500')

    def _save_app_setting(self, session, key: str, value: str):
        """Helper method to save an app setting."""
        setting = session.exec(select(AppSetting).where(AppSetting.key == key)).first()
        if setting:
            setting.value_str = value
            update_instance(setting, session)
        else:
            setting = AppSetting(key=key, value_str=value)
            add_instance(setting, session)

    def save_settings(self):
        try:
            # Validate BEFORE any write.
            admin_key = (self.openai_admin_input.value or '').strip()
            if admin_key and not admin_key.startswith("sk-admin"):
                ui.notify('Invalid admin key format. Admin keys should start with "sk-admin".', type='negative')
                return
            # A NO-EDIT SAVE IS A NO-OP: a control still showing what it was filled with (its
            # stored value or declared default) is not written. A cleared number saves the
            # declared default; an unparsable one is refused by name. Empty text stays allowed.
            tracker = getattr(self, '_app_shown_values', None)
            to_write = {}
            try:
                for key, attr in self._APP_CONTROLS.items():
                    raw = getattr(self, attr).value
                    if tracker is not None and tracker.unedited(key, raw):
                        continue
                    if APP_SETTINGS_DEFINITIONS[key]['type'] == 'int':
                        to_write[key] = str(numeric_setting_for_save(
                            APP_SETTINGS_DEFINITIONS, key, raw, int))
                    elif APP_SETTINGS_DEFINITIONS[key]['type'] == 'bool':
                        to_write[key] = 'true' if raw else 'false'
                    else:
                        to_write[key] = '' if raw is None else raw
            except NumericSettingNotSavable as e:
                ui.notify(f'Not saved: {e}', type='negative')
                logger.warning(f'Refused to save app settings: {e}')
                return

            session = get_db()
            for key, value in to_write.items():
                self._save_app_setting(session, key, value)
            session.commit()
            logger.debug(f'Saved app settings: {sorted(to_write)}')

            # Clear the ModelBillingUsage cache so new API keys take effect
            try:
                from ...core.ModelBillingUsage import ModelBillingUsage
                ModelBillingUsage.clear_cache()
            except Exception as e:
                logger.warning(f"Could not clear ModelBillingUsage cache: {e}")

            # Clear the ModelFactory cache so new API keys take effect
            try:
                from ...core.ModelFactory import ModelFactory
                ModelFactory.clear_cache()
            except Exception as e:
                logger.warning(f"Could not clear ModelFactory cache: {e}")

            ui.notify('Settings saved successfully', type='positive')

            # Notify user that worker count changes require restart
            ui.notify('Worker count changes will take effect after restart', type='info')
            # Notify user that account refresh interval changes require restart
            ui.notify('Account refresh interval changes will take effect after restart', type='info')

        except Exception as e:
            logger.error(f"Error saving settings: {str(e)}", exc_info=True)
            ui.notify('Error saving settings', type='negative')
async def _delete_off_the_loop(delete, row_id: int, what: str) -> bool:
    """Run a ``services.deletion`` call in a worker thread (it waits for locks) and say how it went. True when the
    row is gone."""
    from nicegui import run
    from ...services.errors import Conflict
    try:
        problems = await run.io_bound(delete, row_id)
    except Conflict as e:              # still trading, being processed, or something opened since the dialog
        logger.warning(e.message)
        ui.notify(e.message, type='negative', multi_line=True, timeout=0, close_button=True)
        return False
    except Exception as e:
        logger.error(f'Error deleting {what}: {e}', exc_info=True)
        ui.notify(f'Error deleting {what}: {e}', type='negative')
        return False
    if problems:
        ui.notify(f'{what} deleted, but {"; ".join(problems)}. Restart the app to be sure.', type='warning',
                  multi_line=True, timeout=0, close_button=True)
    else:
        ui.notify(f'{what} deleted', type='positive')
    return True


def _show_deletion_blocked(title: str, blockers: List[str]) -> None:
    """Why an expert / account cannot be deleted now, and what to do about it. No Delete button."""
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-md'):
        with ui.row().classes('items-center mb-2'):
            ui.icon('block', size='md').classes('text-negative mr-2')
            ui.label(title).classes('text-h6')
        ui.label('Close or cancel these first, or disable it instead:').classes('text-body2')
        for reason in blockers:
            ui.label(f'• {reason}').classes('text-body2')
        with ui.row().classes('w-full justify-end'):
            ui.button('Close', on_click=dialog.close).props('flat')
    dialog.open()


class AccountDefinitionsTab:
    def __init__(self):
        logger.debug('Initializing AccountDefinitionsTab')
        self.dialog = ui.dialog()
        self.accounts_table = None
        self.account_settings()

    def _update_table_rows(self):
        if self.accounts_table:
            accounts = list(get_all_instances(AccountDefinition))
            self.accounts_table.rows = [dict(a) for a in accounts]
            #self.accounts_table.refresh()
            logger.info('Accounts table rows updated')
        else:
            logger.warning('Accounts table is not initialized yet')

    def save_account(self, account: Optional[AccountDefinition] = None) -> None:
        """Save or update an account configuration.
        This method handles both creating new accounts and updating existing ones.
        It saves both the basic account information and any provider-specific dynamic settings.
        Args:
            account (Optional[AccountDefinition]): The existing account to update. 
                If None, a new account will be created.
        Returns:
            None
        Raises:
            Exception: If there is an error during the save process.
                The error will be logged and a UI notification will be shown.
        Notes:
            - For existing accounts, it updates the provider, name, and description
            - For new accounts, it creates a new AccountDefinition entry
            - Dynamic settings are saved via the provider's AccountInterface
            - UI dialog is closed and table rows are updated on successful save
        """
        
        try:
            provider = self.type_select.value
            provider_cls = providers.get(provider, None)
            dynamic_settings = {}
            if hasattr(self, 'settings_inputs') and self.settings_inputs:
                for key, inp in self.settings_inputs.items():
                    dynamic_settings[key] = inp.value
            raw_values = dict(dynamic_settings)   # what the controls show, before conversion

            # EVERYTHING is validated HERE, before a single write. The old order committed the
            # AccountDefinition row (new: add_instance; edit: update_instance) and only then
            # met the failures -- an abstract provider (IBKRAccount lacks 10 methods) died in
            # provider_cls.__new__ after add_instance, leaving an orphan row on every retry.
            #
            # ``ui.number`` hands back None when the field is cleared, and
            # margin_factor_error(None) is an error message -- so a cleared factor is refused
            # with a clear message rather than stored as None. That is intended: the 1.8
            # default applies only where the key was NEVER saved, and a stored None is not that.
            _, unavailable = selectable_account_providers()
            load_error = getattr(self, '_account_settings_load_error', None)
            if provider in unavailable:
                problem = f"Not saved: {unavailable[provider]}."
            elif load_error:
                problem = (f"Not saved: the settings of this account could not be loaded "
                           f"({load_error}), so the form shows defaults, not its real settings. "
                           f"Close the dialog and reopen it; see the log.")
            else:
                problem = account_settings_error(dynamic_settings)
            if not problem and provider_cls:
                account_defs = provider_cls.get_merged_settings_definitions()
                unset = unset_bool_settings(dynamic_settings, account_defs)
                unpicked = unpicked_selects(getattr(self, '_select_checks', None) or {})
                if unset:
                    problem = unset_bool_message(unset)
                elif unpicked:
                    problem = unpicked_selects_message(unpicked)
                else:
                    # Numeric fields resolved before any write, exactly as the expert dialog
                    # does: a cleared field saves the DECLARED default, an unparsable one (or
                    # an empty one with no default) is refused by name. Runs after
                    # account_settings_error, so a cleared margin_factor is still refused.
                    try:
                        for key, raw in list(dynamic_settings.items()):
                            kind = account_defs.get(key, {}).get("type")
                            if kind in ("int", "float"):
                                dynamic_settings[key] = numeric_setting_for_save(
                                    account_defs, key, raw, int if kind == "int" else float)
                    except NumericSettingNotSavable as e:
                        problem = f"Not saved: {e}"
            if problem:
                ui.notify(problem, type='negative')
                logger.warning(f"Refused to save account settings: {problem}")
                return

            # ADDING an account needs the FMP key (screeners, prices, market regime); editing
            # an existing account does not. Checked before any write.
            if account is None:
                try:
                    require_fmp_key_for_account_creation()
                except FmpKeyRequired as e:
                    ui.notify(e.message, type='negative')
                    logger.warning(f"Refused to add an account: {e.message}")
                    return

            # A NO-EDIT SAVE IS A NO-OP: an unedited field is not written -- a missing row
            # stays missing, and a stored value (a credential, a native-JSON bool) keeps its
            # exact bytes rather than being rewritten through the shared writer.
            # (Empty str settings, credentials included, stay ALLOWED: user decision 2026-09-26.)
            shown = getattr(self, '_account_shown_values', None)
            to_write = {key: value for key, value in dynamic_settings.items()
                        if not (shown and shown.unedited(key, raw_values[key]))}
            logger.debug(f'Saving account with provider: {provider}, name: {self.name_input.value}, description: {self.desc_input.value}, keys to write: {list(to_write)}')

            if account:
                # SETTINGS FIRST, then the definition row: a settings failure leaves the
                # name/provider/description of the account exactly as they were.
                if provider_cls and to_write:
                    try:
                        temp_acc_iface = provider_cls.__new__(provider_cls)  # Create without calling __init__
                        temp_acc_iface.id = account.id
                        for key, value in to_write.items():
                            temp_acc_iface.save_setting(key, value)
                        logger.info(f"Saved {len(to_write)} settings for account {account.id}")
                    except Exception as settings_error:
                        logger.error(f"Failed to save settings for account {account.id}: {settings_error}", exc_info=True)
                        ui.notify(f"Failed to save account settings: {str(settings_error)}", type="negative")
                        return
                account.provider = provider
                account.name = self.name_input.value
                account.description = self.desc_input.value
                update_instance(account)
                logger.info(f"Updated account: {account.name}")

                # Now try to validate credentials
                if provider_cls and to_write:
                    try:
                        acc_iface = get_account_instance_from_id(account.id, use_cache=False)  # Force new instance to test fresh credentials
                        if acc_iface:
                            logger.info(f"Successfully validated credentials for account {account.id}")
                        else:
                            logger.warning(f"Account {account.id} updated but could not validate credentials")
                            ui.notify(f"Account updated but could not validate credentials", type="warning")
                    except Exception as auth_error:
                        logger.warning(f"Account {account.id} updated but authentication failed: {auth_error}")
                        ui.notify(f"Account updated but authentication failed: {str(auth_error)}", type="warning")
                        # Account is still updated, just with authentication issues
            else:
                new_account = AccountDefinition(
                    provider=provider,
                    name=self.name_input.value,
                    description=self.desc_input.value
                )
                new_account_id = add_instance(new_account)
                logger.info(f"Created new account: {self.name_input.value} with id {new_account_id}")

                # Save dynamic settings FIRST before creating AccountInterface
                # This ensures credentials are in database before AccountInterface tries to use them
                if provider_cls and to_write:
                    try:
                        # Create a temporary AccountInterface instance just for saving settings
                        temp_acc_iface = provider_cls.__new__(provider_cls)  # Create without calling __init__
                        temp_acc_iface.id = new_account_id
                        for key, value in to_write.items():
                            temp_acc_iface.save_setting(key, value)
                        logger.info(f"Saved {len(to_write)} settings for new account {new_account_id}")
                    except Exception as settings_error:
                        # Undo the half-created account (its row and whatever settings were
                        # written), so a retry does not leave an orphan behind.
                        logger.error(f"Failed to save settings for new account {new_account_id}: {settings_error}; "
                                     f"removing the half-created account", exc_info=True)
                        self._remove_half_created_account(new_account_id)
                        ui.notify(f"Failed to save account settings: {str(settings_error)}", type="negative")
                        return

                    # Now try to create the full AccountInterface to validate credentials
                    try:
                        acc_iface = provider_cls(new_account_id)
                        logger.info(f"Successfully validated credentials for account {new_account_id}")
                    except Exception as auth_error:
                        logger.warning(f"Account {new_account_id} created but authentication failed: {auth_error}")
                        ui.notify(f"Account created but authentication failed: {str(auth_error)}", type="warning")
                        # Account is still created, just with authentication issues
            self.dialog.close()
            self._update_table_rows()
        except Exception as e:
            logger.error(f"Error saving account: {str(e)}", exc_info=True)
            ui.notify("Error saving account", type="error")

    def _remove_half_created_account(self, account_id: int) -> None:
        """Delete a just-created AccountDefinition and any settings rows written for it."""
        with get_db() as session:
            for setting in session.exec(
                    select(AccountSetting).where(AccountSetting.account_id == account_id)).all():
                delete_instance(setting, session)
        created = get_instance(AccountDefinition, account_id)
        if created is not None:
            delete_instance(created)

    async def delete_account(self, account: AccountDefinition) -> None:
        """Delete the account; refused (and said why) while it still trades. See ``services.deletion``."""
        from ...services import deletion
        if await _delete_off_the_loop(deletion.delete_account, account.id, f'Account "{account.name}"'):
            self._update_table_rows()

    def show_dialog(self, account: Optional[AccountDefinition] = None) -> None:
        logger.debug(f'Showing account dialog for account: {account.name if account else "new account"}')
        if account is None:
            # Read at click time, so no page reload is needed after the key is entered.
            try:
                require_fmp_key_for_account_creation()
            except FmpKeyRequired as e:
                ui.notify(e.message, type='negative')
                return
        with self.dialog:
            self.dialog.clear()
            # An abstract provider (IBKRAccount today) can never be built: it is not offered
            # for a NEW account, and the reason is shown. An existing account keeps its
            # provider listed so the dialog still opens -- save_account refuses it by name.
            provider_names, unavailable = selectable_account_providers()
            if account is not None and account.provider not in provider_names:
                provider_names = provider_names + [account.provider]
            # WIDE AND COMPACT on purpose. Quasar caps a non-maximized dialog's card at
            # 560px, and one stacked, full-height field per setting made a dozen settings
            # a scrolling column. Dense outlined fields in a two-column grid fit the whole
            # form on one screen; `!max-w-[95vw]` is what lifts Quasar's cap.
            with ui.card().classes('w-[840px] !max-w-[95vw] gap-2 p-4') as card:
                ui.label('New account' if account is None else f'Account: {account.name}') \
                    .classes('text-base font-semibold')
                with ui.grid(columns=3).classes('w-full gap-x-4 gap-y-1'):
                    self.type_select = ui.select(provider_names, label='Account Provider') \
                        .props('dense outlined').classes('w-full')
                    self.name_input = ui.input(label='Account Name').props('dense outlined').classes('w-full')
                    self.desc_input = ui.input(label='Description').props('dense outlined').classes('w-full')
                self.type_select.value = account.provider if account else provider_names[0]
                for reason in unavailable.values():
                    ui.label(f'Not offered: {reason}.').classes('text-caption text-grey-7')
                self.name_input.value = account.name if account else ''
                self.desc_input.value = account.description if account else ''
                ui.separator().classes('my-1')
                self.dynamic_settings_container = ui.grid(columns=2).classes('w-full gap-x-6 gap-y-1 items-center')
                self._render_dynamic_settings(self.type_select.value, account)
                self.type_select.on('update:model-value', lambda e: self._on_provider_change(e, account))
                with ui.row().classes('w-full justify-end gap-2 pt-2'):
                    ui.button('Cancel', on_click=self.dialog.close).props('flat')
                    ui.button('Save', on_click=lambda: self.save_account(account))
        self.dialog.open()

    def _on_provider_change(self, event, account):
        provider = self.type_select.value
        logger.debug(f'Provider changed to: {provider}')
        self.dynamic_settings_container.clear()
        self._render_dynamic_settings(provider, account)

    def _get_account_settings_from_db(self, account_id: int) -> dict:
        """
        Get account settings directly from database without creating AccountInterface.
        This avoids authentication failures when accounts have missing credentials.
        
        Args:
            account_id: The account ID to get settings for
            
        Returns:
            dict: Dictionary of setting key -> value pairs
        """
        from sqlmodel import Session
        import json
        
        settings = {}
        try:
            with Session(get_db().bind) as session:
                statement = select(AccountSetting).where(AccountSetting.account_id == account_id)
                results = session.exec(statement).all()
                
                for setting in results:
                    # Determine value based on what's stored
                    if setting.value_json and setting.value_json != {}:
                        # Handle JSON values (includes booleans stored as JSON)
                        value = setting.value_json
                        # If it's a simple JSON value like {"value": true}, extract the actual value
                        if isinstance(value, dict) and len(value) == 1 and "value" in value:
                            value = value["value"]
                    elif setting.value_float is not None:
                        value = setting.value_float
                    elif setting.value_str is not None:
                        value = setting.value_str
                    else:
                        value = None
                    
                    settings[setting.key] = value
                    
            logger.debug(f"Loaded {len(settings)} settings from database for account {account_id}")
            return settings
            
        except Exception as e:
            # RAISED, not `return {}`: an empty dict renders every field at its DEFAULT, and
            # Save would then write those defaults over the account's real settings.
            logger.error(f"Error loading settings from database for account {account_id}: {e}", exc_info=True)
            raise

    def _render_dynamic_settings(self, provider, account=None):
        # Render provider-specific fields dynamically inside the container
        provider_config = providers.get(provider)
        if not provider_config:
            return
        settings_def = provider_config.get_merged_settings_definitions()
        
        # Get settings directly from database without creating AccountInterface.
        # A read failure leaves the form on DEFAULTS, which Save would write over the real
        # settings: it is shown, and save_account refuses while it stands.
        self._account_settings_load_error = None
        self._account_shown_values = ShownValues()
        self._select_checks = {}
        settings_values = {}
        if account:
            try:
                settings_values = self._get_account_settings_from_db(account.id)
            except Exception as e:
                self._account_settings_load_error = f'{type(e).__name__}: {e}'
                ui.notify(f'Could not load the settings of account {account.id} '
                          f'({self._account_settings_load_error}). The form shows DEFAULTS, not '
                          f'its real settings, and Save is refused for this dialog.',
                          type='negative', timeout=0, close_button=True)

        self.settings_inputs = {}

        def _help(tooltip_text):
            # The help icon sits INLINE after the field, in the same grid cell, so a
            # setting is one row of the two-column grid rather than a title block plus a
            # full-height field. The tooltip is styled as a tooltip, not the icon.
            if not tooltip_text:
                return
            with ui.icon('help_outline', size='xs').classes('text-gray-500 cursor-help shrink-0'):
                ui.tooltip(tooltip_text).classes('text-sm max-w-[350px] leading-snug')

        with self.dynamic_settings_container:
            if settings_def and len(settings_def.keys()) > 0:
                for key, meta in settings_def.items():
                    label = meta.get("description", key)
                    # Stored value, else the DECLARED default (None when there is none);
                    # bools are resolved in their own branch below.
                    value = (None if meta["type"] == "bool"
                             else resolve_setting_for_display(settings_def, settings_values, key))
                    tooltip_text = meta.get("tooltip")
                    valid_values = meta.get("valid_values")

                    # One grid cell per setting: the field (label INSIDE it, Quasar
                    # floating label) grows, the help icon trails it.
                    with ui.row().classes('w-full items-center gap-1 no-wrap min-h-10'):
                        if meta["type"] == "str" and valid_values:
                            # Never the first option as a silent fallback: an invalid stored
                            # value (or none, with no default) is shown EMPTY with an error,
                            # and save_account refuses until one is picked.
                            select_value, select_error = select_value_for_display(valid_values, value)
                            inp = ui.select(
                                label=label,
                                options=list(valid_values),
                                value=select_value
                            ).props('dense outlined').classes('flex-grow')
                            _show_select_error(key, inp, select_error)
                            self._select_checks[key] = (inp, list(valid_values))
                        elif meta["type"] == "str":
                            if is_secret_setting(key, meta):
                                inp = _secret_input(label, value or "").props('dense outlined').classes('flex-grow')
                            else:
                                inp = ui.input(label=label, value=value or "").props('dense outlined').classes('flex-grow')
                        elif meta["type"] == "bool":
                            # Stored value (through coerce_bool), else the DECLARED default --
                            # an unset bool used to show False whatever the definition said.
                            # A bool with neither (AlpacaAccount.paper_account on a new
                            # account) is shown INDETERMINATE: ticking False for it would be a
                            # silent guess at paper-vs-live, and save_account refuses a bool
                            # still left unset, naming it.
                            # A stored spelling coerce_bool cannot read is shown the same way
                            # (and logged) rather than taking the whole dialog down.
                            try:
                                if key in settings_values and settings_values[key] is None:
                                    # A row whose value columns are NULL: the runtime reads it
                                    # as False (the settings loader cannot coerce it), so the
                                    # form shows False -- not the declared default.
                                    bool_value = False
                                else:
                                    bool_value = resolve_setting_for_display(settings_def, settings_values, key)
                            except SettingHasNoDisplayValue:
                                bool_value = None
                            except ValueError as e:
                                logger.error(f"Account setting '{key}' holds an unreadable "
                                             f"boolean ({e}); shown unset -- set it explicitly")
                                ui.notify(f"Account setting '{key}' holds an unreadable value "
                                          f"({e}); it is shown unset -- set it explicitly",
                                          type='negative', timeout=0, close_button=True)
                                bool_value = None
                            inp = ui.checkbox(text=label, value=bool_value).props('dense').classes('flex-grow')
                        elif meta["type"] == "float":
                            inp = ui.number(label=label, value=value).props('dense outlined').classes('flex-grow')
                        elif meta["type"] == "int":
                            # `value or ""` blanked a stored 0 (IBKR client_id 0 is a real id);
                            # only a value that is truly absent shows empty, and the save
                            # refuses an empty int with no declared default by name.
                            inp = ui.input(label=label, value="" if value is None
                                           else display_text(settings_def, key, value)
                                           ).props('dense outlined').classes('flex-grow')
                        elif is_secret_setting(key, meta):
                            inp = _secret_input(label, value or "").props('dense outlined').classes('flex-grow')
                        else:
                            inp = ui.input(label=label, value=value or "").props('dense outlined').classes('flex-grow')
                        _help(tooltip_text)

                    self.settings_inputs[key] = inp
                    if account:
                        # EDIT: an unedited field is never written back (stored value or
                        # declared default alike) -- a no-edit save is byte-for-byte a no-op.
                        self._account_shown_values.record(key, inp.value)
            else:
                ui.label("No provider-specific settings available.").classes('col-span-2 text-sm text-gray-500')

    def _on_table_edit_click(self, msg) -> None:
        logger.debug('Handling edit account from table, data %s', msg)
        row = msg.args['row']
        account_id = row['id']
        account = get_instance(AccountDefinition, account_id)
        if account:
            self.show_dialog(account)
        else:
            ui.notify("Account not found", type="error")
            logger.warning(f"Account with id {account_id} not found")
    
    def _on_table_del_click(self, msg) -> None:
        logger.debug('Handling delete account from table, data %s', msg)
        row = msg.args['row']
        account_id = row['id']
        account = get_instance(AccountDefinition, account_id)
        if account:
            self._show_delete_confirmation_dialog(account)
        else:
            ui.notify("Account not found", type="error")
            logger.warning(f"Account with id {account_id} not found")

    def _show_delete_confirmation_dialog(self, account: AccountDefinition) -> None:
        """Show confirmation dialog before deleting an account."""
        logger.debug(f'Showing delete confirmation dialog for account: {account.name}')
        
        async def confirm_delete():
            logger.info(f'User confirmed deletion of account: {account.name}')
            confirmation_dialog.close()          # first: a second click must not delete twice
            await self.delete_account(account)
        
        def cancel_delete():
            logger.debug(f'User cancelled deletion of account: {account.name}')
            confirmation_dialog.close()
        
        from ...services.deletion import account_blockers
        blockers = account_blockers(account.id)
        if blockers:
            _show_deletion_blocked(f'Account "{account.name}" cannot be deleted now', blockers)
            return

        # Create the confirmation dialog
        confirmation_dialog = ui.dialog()
        with confirmation_dialog:
            with ui.card().classes('w-full max-w-md'):
                with ui.row().classes('w-full items-center mb-4'):
                    ui.icon('warning', size='lg').classes('text-orange-600 mr-3')
                    ui.label('Delete Account').classes('text-h6 text-gray-800')
                
                ui.label(f'Are you sure you want to delete the account "{account.name}" ({account.provider})?').classes('text-body1 mb-2')
                ui.label('This action cannot be undone and will permanently remove:').classes('text-body2 text-gray-600 mb-2')
                
                with ui.column().classes('ml-4 mb-4'):
                    ui.label('• The account settings and credentials').classes('text-body2 text-gray-600')
                    ui.label('• Its allocation labels, weights, income ledger, run history and TP/SL settings').classes('text-body2 text-gray-600')
                    ui.label('Its past orders, transactions and activity log stay in the database. '
                             'Nothing is changed at the broker.').classes('text-body2 text-gray-600')
                
                with ui.row().classes('w-full justify-end gap-2 mt-4'):
                    ui.button('Cancel', on_click=cancel_delete).props('flat').classes('text-gray-600')
                    ui.button('Delete Account', on_click=confirm_delete).props('color=negative')
        
        confirmation_dialog.open()

    def account_settings(self) -> None:
        logger.debug('Loading account settings')
        accounts = list(get_all_instances(AccountDefinition))
        logger.info(f'Loaded {len(accounts)} accounts')


        with ui.card().classes('w-full'):
            ui.button('Add Account', on_click=lambda: self.show_dialog())
            self.accounts_table = ui.table(
                columns=[
                    {'name': 'provider', 'label': 'Provider', 'field': 'provider'},
                    {'name': 'name', 'label': 'Name', 'field': 'name'},
                    {'name': 'description', 'label': 'Description', 'field': 'description'},
                    {'name': 'actions', 'label': 'Actions', 'field': 'actions'}
                ],
                rows=[{**dict(a), 'actions': 'actions'} for a in accounts],
                row_key='id'
            ).classes('w-full')
            self.accounts_table.add_slot(f'body-cell-actions', """
                <q-td :props="props">
                    <q-btn @click="$parent.$emit('edit', props)" icon="edit" flat dense color='blue'/>
                    <q-btn @click="$parent.$emit('del', props)" icon="delete" flat dense color='red'/>
                </q-td>
            """)

            self.accounts_table.on('edit', self._on_table_edit_click)
            self.accounts_table.on('del', self._on_table_del_click)


class ExpertSettingsTab:
    """
    UI tab for managing expert instances (ExpertInstance SQL Model).
    Features: table with experts, add/edit experts with settings and instrument selection.
    
    This tab manages three main categories of settings:
    
    1. **General Settings** (saved as ExpertSetting records):
       - execution_schedule_enter_market (JSON): Schedule configuration for entering market.
         Weekly shape:
           - days: Dict of weekday names (monday, tuesday, etc.) to boolean values
           - times: List of execution times in HH:MM format
         Monthly Nth-weekday shape (e.g. 1st Monday):
           - frequency: "monthly"
           - ordinal: 1, 2 or 3 (1st/2nd/3rd)
           - weekday: lowercase weekday name (monday..sunday)
           - times: List of execution times in HH:MM format
       - enable_buy (bool): Whether the expert can open longs, and so close them with a
         sell (default: True)
       - enable_sell (bool): Whether the expert can open shorts (a sell from flat), and so
         cover them with a buy (default: False)
    
    2. **Expert-Specific Settings** (saved as ExpertSetting records):
       - Settings defined by each expert class's get_settings_definitions() method
       - Automatically detects setting types (str, bool, float, json) and handles valid_values
       - Uses default values when available from settings definitions
    
    3. **Instrument Configuration** (saved as ExpertSetting records):
       - Instrument selection and weight configuration
       - Managed through the InstrumentSelector component
       - Stores enabled instruments with their respective trading weights
    
    All settings are persisted using the ExtendableSettingsInterface save_setting() method
    with appropriate setting_type parameters to ensure proper data type handling.
    """
    
    def __init__(self, phone_tables=None):
        logger.debug('Initializing ExpertSettingsTab')
        self._phone_tables = phone_tables
        self.dialog = ui.dialog()
        # Disallow closing dialog by clicking outside - user must explicitly click Cancel or Save
        self.dialog.props('no-backdrop-dismiss')
        self.experts_table = None
        self.instrument_selector = None
        self.render()
    
    def render(self):
        logger.debug('Rendering ExpertSettingsTab UI')
        with ui.card().classes('w-full'):
            ui.label('Expert Management').classes('text-h6')
            
            ui.button('Add Expert', on_click=lambda: self.show_dialog())
            
            self.experts_table = ui.table(
                columns=[
                    {'name': 'id', 'label': 'Expert ID', 'field': 'id', 'sortable': True},
                    {'name': 'expert', 'label': 'Expert Type', 'field': 'expert', 'sortable': True},
                    {'name': 'alias', 'label': 'Alias', 'field': 'alias', 'sortable': True},
                    {'name': 'enabled', 'label': 'Enabled', 'field': 'enabled', 'align': 'center'},
                    {'name': 'priority', 'label': 'Priority', 'field': 'priority', 'align': 'right', 'sortable': True},
                    {'name': 'virtual_equity_pct', 'label': 'Virtual Equity %', 'field': 'virtual_equity_pct', 'align': 'right'},
                    {'name': 'account_id', 'label': 'Account ID', 'field': 'account_id'},
                    {'name': 'enter_market_ruleset_name', 'label': 'Enter Market Ruleset', 'field': 'enter_market_ruleset_name'},
                    {'name': 'open_positions_ruleset_name', 'label': 'Open Positions Ruleset', 'field': 'open_positions_ruleset_name'},
                    {'name': 'actions', 'label': 'Actions', 'field': 'actions'}
                ],
                rows=self._get_all_expert_instances(),
                row_key='id',
                selection='multiple'
            ).classes('w-full ' + LIST_CLASS)
            self.experts_table.selected = []
            # PHONE: one card per expert (q-table grid mode, same rows, same selection and the
            # same edit/duplicate/del events as the desktop cells). The registry re-pins it when
            # the viewport crosses the breakpoint.
            check_card_covers_table([c['name'] for c in self.experts_table.columns])
            self.experts_table.props(phone_grid_prop())
            self.experts_table.add_slot('item', expert_card_template())
            phone_tables = getattr(self, '_phone_tables', None)
            if phone_tables is not None:
                phone_tables.register(self.experts_table)

            with self.experts_table.add_slot('top-left'):
                with ui.row().classes('items-center gap-4 ' + LIST_TOP_CLASS):
                    ui.button('Export Selected', icon='download',
                              on_click=self._export_selected_experts) \
                        .props('flat') \
                        .bind_enabled_from(self.experts_table, 'selected',
                                           backward=lambda val: bool(val))
                    ui.button('Import Batch', icon='upload',
                              on_click=self._show_batch_import_dialog).props('flat')
                    ui.label().bind_text_from(self.experts_table, 'selected',
                                              backward=lambda val: f'{len(val)} selected' if val else '') \
                        .classes('text-sm text-grey-6')

            self.experts_table.add_slot('body-cell-enabled', '''
                <q-td :props="props">
                    <q-icon :name="props.value ? 'check_circle' : 'cancel'" 
                            :color="props.value ? 'green' : 'red'" />
                </q-td>
            ''')
            
            self.experts_table.add_slot('body-cell-actions', """
                <q-td :props="props">
                    <q-btn @click="$parent.$emit('edit', props)" icon="edit" flat dense color='blue'>
                        <q-tooltip>Edit Expert</q-tooltip>
                    </q-btn>
                    <q-btn @click="$parent.$emit('duplicate', props)" icon="content_copy" flat dense color='green'>
                        <q-tooltip>Duplicate Expert</q-tooltip>
                    </q-btn>
                    <q-btn @click="$parent.$emit('del', props)" icon="delete" flat dense color='red'>
                        <q-tooltip>Delete Expert</q-tooltip>
                    </q-btn>
                </q-td>
            """)
            
            self.experts_table.on('edit', self._on_table_edit_click)
            self.experts_table.on('duplicate', self._on_table_duplicate_click)
            self.experts_table.on('del', self._on_table_del_click)
        
        logger.debug('ExpertSettingsTab UI rendered')
    
    def _get_all_expert_instances(self):
        """Get all expert instances for the table."""
        logger.debug('Fetching all expert instances for table')
        try:
            instances = get_all_instances(ExpertInstance)
            rows = []
            for instance in instances:
                try:
                    row = dict(instance)
                    
                    # Ensure alias is displayed (no truncation needed, max 100 chars)
                    row['alias'] = instance.alias or ''
                    
                    # Check if risk manager is in Smart mode
                    try:
                        expert = get_expert_instance_from_id(instance.id)
                        from ...core.utils import get_risk_manager_mode
                        risk_manager_mode = get_risk_manager_mode(expert.settings) if expert else 'classic'
                        is_smart_mode = risk_manager_mode == 'smart'
                    except Exception as e:
                        logger.warning(f'Error getting risk manager mode for expert {instance.id}: {e}')
                        is_smart_mode = False
                    
                    # Fetch and add ruleset names. A dangling ruleset id (e.g. the referenced
                    # ruleset was deleted) must not drop the whole expert row: get_instance
                    # raises on a missing id, so look up tolerantly and show '(Not found)'.
                    def _ruleset_name(ruleset_id):
                        try:
                            return get_instance(Ruleset, ruleset_id).name
                        except Exception:
                            logger.warning(f'Expert instance {instance.id} references missing ruleset {ruleset_id}')
                            return '(Not found)'

                    if instance.enter_market_ruleset_id:
                        ruleset_name = _ruleset_name(instance.enter_market_ruleset_id)
                        row['enter_market_ruleset_name'] = f"{ruleset_name} (Smart)" if is_smart_mode else ruleset_name
                    else:
                        row['enter_market_ruleset_name'] = 'Smart' if is_smart_mode else '(None)'

                    if instance.open_positions_ruleset_id:
                        ruleset_name = _ruleset_name(instance.open_positions_ruleset_id)
                        row['open_positions_ruleset_name'] = f"{ruleset_name} (Smart)" if is_smart_mode else ruleset_name
                    else:
                        row['open_positions_ruleset_name'] = 'Smart' if is_smart_mode else '(None)'
                    
                    # Add actions field for NiceGUI 3.2 compatibility
                    row['actions'] = 'actions'
                    
                    rows.append(row)
                except Exception as e:
                    logger.error(f'Error processing expert instance {instance.id}: {e}', exc_info=True)
                    # Continue with next instance instead of failing entire list
                    continue
            logger.debug(f'Fetched {len(rows)} expert instances')
            return rows
        except Exception as e:
            logger.error(f'Error fetching expert instances: {e}', exc_info=True)
            return []
    
    def _update_table_rows(self):
        """Update the table with fresh data."""
        if self.experts_table:
            self.experts_table.rows = self._get_all_expert_instances()
            logger.debug('Expert instances table rows updated')

    # ─── batch export / import ──────────────────────────────────────────────
    #
    # The per-expert Import/Export tab inside the edit dialog does ONE expert and records its
    # rulesets by name only. These two do a whole selection and carry the rules themselves, so
    # the file can rebuild them somewhere that has never seen them. Logic lives in
    # core/expert_batch_export_import.py; this is only the screen.

    def _export_selected_experts(self):
        """Download one JSON file describing every ticked expert, rules included."""
        from ...core.expert_batch_export_import import build_batch_export

        selected = list(self.experts_table.selected or [])
        if not selected:
            ui.notify('Tick the experts to export first', type='warning')
            return
        try:
            import json
            from datetime import datetime

            payload = build_batch_export([row['id'] for row in selected])
            filename = f"expert_batch_{len(selected)}_{datetime.now():%Y%m%d_%H%M%S}.json"
            ui.download(json.dumps(payload, indent=2).encode('utf-8'), filename=filename)
            logger.info(f'Exported {len(selected)} expert(s) to {filename}')
            ui.notify(f'Exporting {len(selected)} expert(s)', type='positive')
        except Exception as e:
            logger.error(f'Batch export failed: {e}', exc_info=True)
            ui.notify(f'Export failed: {e}', type='negative')

    def _show_batch_import_dialog(self):
        """Upload a batch file, show what it WOULD do, and only then offer to apply it."""
        from ...core.expert_batch_export_import import parse_batch_payload, plan_batch_import

        dialog = ui.dialog().props('no-backdrop-dismiss')
        with dialog, ui.card().classes('w-[52rem] max-w-full'):
            ui.label('Import Experts').classes('text-h6')
            ui.label('Upload a batch export. Nothing is written until you confirm.') \
                .classes('text-body2 text-grey-6 mb-2')
            preview = ui.column().classes('w-full')

            async def handle_upload(e: UploadEventArguments):
                preview.clear()
                try:
                    # NiceGUI 3.x upload events carry `e.file` (a FileUpload with an ASYNC read),
                    # not the 2.x-style `e.content` file-like. `e.content.read()` raised
                    # AttributeError on every machine and the except below rendered it as a
                    # bogus "could not read that file". Same idiom as the other handlers in
                    # this module (instrument import, expert settings import).
                    payload = parse_batch_payload(await e.file.read())
                    plan = plan_batch_import(payload)
                except Exception as ex:
                    logger.error(f'Could not read batch import file: {ex}', exc_info=True)
                    with preview:
                        ui.label(f'Could not read that file: {ex}').classes('text-negative')
                    return
                self._render_import_plan(preview, plan, dialog)

            ui.upload(label='Batch export file (.json)', on_upload=handle_upload,
                      max_files=1, auto_upload=True).props('accept=.json').classes('w-full')
            with ui.row().classes('w-full justify-end mt-2'):
                ui.button('Close', on_click=dialog.close).props('flat')
        dialog.open()

    def _render_import_plan(self, container, plan, dialog):
        """The preview: one line per expert, then the button that actually writes."""
        with container:
            if not plan.experts:
                ui.label('The file contains no experts.').classes('text-warning')
                return

            for planned in plan.experts:
                colour = {'create': 'text-positive', 'update': 'text-primary',
                          'skip': 'text-negative'}[planned.action]
                with ui.row().classes('items-center gap-2 w-full'):
                    ui.label(planned.action.upper()).classes(f'{colour} font-mono text-sm w-20')
                    ui.label(f"{planned.existing_id if planned.existing_id else '--':>4}") \
                        .classes('font-mono text-sm text-grey-6')
                    ui.label(planned.alias).classes('text-sm')
                    ui.label(f'({planned.expert_type})').classes('text-sm text-grey-6')
                detail = []
                if planned.problem:
                    detail.append(planned.problem)
                else:
                    detail.append(f'{planned.settings_changed} setting(s) changed')
                    if planned.account_change:
                        detail.append('MOVES TO ACCOUNT: '
                                      f'{planned.account_change[0]} -> {planned.account_change[1]}')
                    if planned.ruleset_names:
                        detail.append('rulesets: ' + ', '.join(planned.ruleset_names))
                ui.label('   ' + ' | '.join(detail)).classes('text-xs text-grey-6 mb-1')

            if plan.skips:
                ui.label(f'{len(plan.skips)} entry(ies) will be skipped and left untouched.') \
                    .classes('text-xs text-negative')
            ui.label('Imported experts are never enabled: a new one is created disabled and an '
                     'existing one keeps its current state.').classes('text-xs text-grey-6 mt-2')

            def apply_now():
                from ...core.expert_batch_export_import import apply_batch_import
                try:
                    messages = apply_batch_import(plan)
                except Exception as e:
                    logger.error(f'Batch import failed: {e}', exc_info=True)
                    ui.notify(f'Import failed: {e}', type='negative')
                    return
                for m in messages:
                    logger.info(f'Batch import: {m}')
                failed = [m for m in messages if m.startswith(('FAILED', 'SKIP'))]
                dialog.close()
                self._update_table_rows()
                self.experts_table.selected = []
                if failed:
                    ui.notify(f'Imported with {len(failed)} problem(s) - see the log',
                              type='warning', timeout=8000)
                else:
                    ui.notify(f'Imported {plan.write_count} expert(s)', type='positive')

            with ui.row().classes('w-full justify-end mt-2'):
                ui.button(f'Apply {plan.write_count} change(s)', icon='save', on_click=apply_now) \
                    .props(f'color=primary {"disable" if plan.write_count == 0 else ""}')
    
    def _get_available_expert_types(self):
        """Get list of available expert types."""
        expert_types = []
        for expert_class in experts:
            expert_types.append(expert_class.__name__)
        return expert_types
    
    def _get_available_accounts(self):
        """Get list of available trading accounts (excludes read-only accounts)."""
        from ...modules.accounts import providers
        accounts = get_all_instances(AccountDefinition)
        result = []
        for acc in accounts:
            provider_cls = providers.get(acc.provider)
            if provider_cls and getattr(provider_cls, 'supports_trading', True):
                result.append(f"{acc.name} ({acc.provider})")
        return result
    
    def _get_account_id_from_display_string(self, display_string):
        """Get account ID from display string like 'Account Name (provider)'."""
        if not display_string:
            return None
        
        accounts = get_all_instances(AccountDefinition)
        for acc in accounts:
            if f"{acc.name} ({acc.provider})" == display_string:
                return acc.id
        return None
    
    def _get_rulesets_by_use_case(self, use_case):
        """Get rulesets filtered by AnalysisUseCase subtype.
        
        Args:
            use_case: 'enter_market' or 'open_positions'
            
        Returns:
            Dictionary mapping ruleset display names to IDs, plus None option
        """
        from ...core.types import AnalysisUseCase
        from sqlmodel import select
        
        # Map string to enum
        if use_case == 'enter_market':
            subtype = AnalysisUseCase.ENTER_MARKET
        elif use_case == 'open_positions':
            subtype = AnalysisUseCase.OPEN_POSITIONS
        else:
            return {'(None)': None}
        
        # Get all rulesets with matching subtype or no subtype
        session = get_db()
        statement = select(Ruleset).where(
            (Ruleset.subtype == subtype) | (Ruleset.subtype == None)
        )
        rulesets = session.exec(statement).all()
        session.close()
        
        # Create display dictionary
        result = {'(None)': None}
        for ruleset in rulesets:
            display_name = ruleset.name
            if ruleset.description:
                display_name += f" - {ruleset.description[:50]}"
            result[display_name] = ruleset.id
        
        return result
    
    def _get_rulesets_list_by_use_case(self, use_case):
        """Get rulesets filtered by AnalysisUseCase subtype as a list and mapping.
        
        Args:
            use_case: 'enter_market' or 'open_positions'
            
        Returns:
            Tuple of (list of display names, dict mapping display names to IDs)
        """
        from ...core.types import AnalysisUseCase
        from sqlmodel import select
        
        # Map string to enum
        if use_case == 'enter_market':
            subtype = AnalysisUseCase.ENTER_MARKET
        elif use_case == 'open_positions':
            subtype = AnalysisUseCase.OPEN_POSITIONS
        else:
            return ['(None)'], {'(None)': None}
        
        # Get all rulesets with matching subtype or no subtype
        session = get_db()
        statement = select(Ruleset).where(
            (Ruleset.subtype == subtype) | (Ruleset.subtype == None)
        )
        rulesets = session.exec(statement).all()
        session.close()
        
        # Create display list and mapping
        display_list = ['(None)']
        name_to_id_map = {'(None)': None}
        
        for ruleset in rulesets:
            display_name = ruleset.name
            if ruleset.description:
                display_name += f" - {ruleset.description[:50]}"
            display_list.append(display_name)
            name_to_id_map[display_name] = ruleset.id
        
        return display_list, name_to_id_map
    
    def _get_ruleset_id_by_name(self, ruleset_name: str) -> int | None:
        """Look up a ruleset ID by exact name match.
        
        Args:
            ruleset_name: The exact name of the ruleset to find
            
        Returns:
            The ruleset ID if found, None otherwise
        """
        if not ruleset_name:
            return None
        
        from sqlmodel import select
        session = get_db()
        statement = select(Ruleset).where(Ruleset.name == ruleset_name)
        ruleset = session.exec(statement).first()
        session.close()
        
        return ruleset.id if ruleset else None
    
    def show_dialog(self, expert_instance=None):
        """Show the add/edit expert dialog."""
        logger.debug(f'Showing expert dialog for instance: {expert_instance.id if expert_instance else "new instance"}')
        
        # Store expert_instance for use in other methods
        self.current_expert_instance = expert_instance
        
        # Initialize import attributes
        self._imported_expert_settings = None
        self._general_settings_load_error = None   # set by _load_general_settings on failure
        self._instrument_selection_load_error = None   # set when editing, on a failed read
        self._instrument_method_unset = False           # editing an expert with no stored method
        self._instrument_method_loaded = False          # the stored method was read (an edit)
        self._stored_instrument_method = None
        self._shown_values = ShownValues()          # controls filled from a declared default
        self._save_button = None
        self._imported_symbol_settings = None
        self._imported_enter_market_ruleset_name = None
        self._imported_open_positions_ruleset_name = None
        
        is_edit = expert_instance is not None
        
        with self.dialog:
            self.dialog.clear()
            
            with ui.card().classes('w-full ' + DIALOG_CLASS).style('width: 90vw; max-width: 1400px; height: 95vh; margin: auto; display: flex; flex-direction: column'):
                ui.label('Add Expert' if not is_edit else 'Edit Expert').classes('text-h6')
                
                # Tabs for different settings sections
                # Check if expert class has actions
                expert_actions = []
                if is_edit:
                    try:
                        expert_class = self._get_expert_class(expert_instance.expert)
                        if expert_class:
                            expert_actions = expert_class.get_expert_actions()
                    except Exception:
                        pass

                with ui.tabs().classes(TABS_CLASS) as settings_tabs:
                    dialog_tab('General Settings', 'schedule')
                    dialog_tab('Instruments', 'trending_up')
                    dialog_tab('Expert Settings', 'settings')
                    dialog_tab('Import/Export', 'download')
                    if expert_actions:
                        dialog_tab('Actions', 'play_circle')
                
                with ui.tab_panels(settings_tabs, value='General Settings').classes('w-full').style('flex: 1; overflow-y: auto'):
                    # General Settings tab
                    with ui.tab_panel('General Settings'):
                        # Basic expert information
                        with ui.column().classes('w-full gap-2'):
                            with ui.row().classes('w-full gap-4 bm-stack'):
                                expert_types = self._get_available_expert_types()
                                initial_expert = expert_instance.expert if is_edit else (expert_types[0] if expert_types else None)
                                self.expert_select = ui.select(
                                    expert_types,
                                    label='Expert Type',
                                    value=initial_expert
                                ).classes('flex-1').props('dense')

                                self.alias_input = ui.input(
                                    label='Alias (max 100 chars)',
                                    placeholder='Short display name...'
                                ).props('stack-label maxlength=100 dense').classes('flex-1')

                            self.description_label = ui.label('').classes('text-grey-7 text-xs')

                            self.user_description_textarea = ui.textarea(
                                label='User Notes',
                                placeholder='Add your own notes...'
                            ).props('stack-label dense rows=2').classes('w-full')

                            with ui.row().classes('w-full items-center gap-4'):
                                self.enabled_checkbox = ui.checkbox('Enabled', value=True)
                                self.priority_input = ui.number(
                                    'Priority', value=expert_instance.priority if is_edit else 1,
                                    min=1, step=1, precision=0).props('dense').classes('w-28')
                                self.priority_input.tooltip(
                                    'Higher priority processes trades first for experts scheduled at the same '
                                    'time on this account. Analysis can run in parallel. Default: 1.')
                                self.virtual_equity_input = ui.input(
                                    label='Virtual Equity',
                                    value='100.0'
                                ).props('dense').classes('w-32')

                            with ui.row().classes('w-full gap-4 bm-stack'):
                                accounts = self._get_available_accounts()
                                initial_account = None
                                if is_edit:
                                    account_inst = get_instance(AccountDefinition, expert_instance.account_id)
                                    if account_inst:
                                        initial_account = f"{account_inst.name} ({account_inst.provider})"
                                elif accounts:
                                    initial_account = accounts[0]
                                self.account_select = ui.select(
                                    accounts,
                                    label='Trading Account',
                                    value=initial_account
                                ).classes('flex-1').props('dense')

                        ui.separator().classes('my-2 bm-sec-sep')
                        ui.label('General Expert Configuration:').classes('text-subtitle1 mb-4 bm-sec-title')
                        
                        # Schedule settings - hidden for live experts
                        with ui.column().classes('w-full') as self.execution_schedule_section:
                            with phone_section('Execution Schedules', open_=True):
                                ui.label('Execution Schedules:').classes('text-subtitle2 mb-2 bm-sec-title')
                                ui.label('Configure when the expert should run for different analysis types:').classes('text-body2 mb-2 bm-sec-intro')

                                # Enter Market Analysis Schedule
                                with ui.expansion('📈 Enter Market Analysis Schedule', value=True).classes('w-full mb-4'):
                                    with ui.card().classes('w-full bm-flat'):
                                        ui.label('Schedule for analyzing new market entry opportunities:').classes('text-body2 mb-2')

                                        self._build_schedule_frequency_controls('enter_market')

                                        with ui.row().classes('w-full items-center gap-4 mb-2'):
                                            ui.label('Time basis:').classes('text-body2')
                                            self.enter_market_time_basis = ui.toggle(
                                                ['Local time', 'Market time (NYSE)'], value='Local time',
                                                on_change=lambda e: self._refresh_time_basis_hint('enter_market'),
                                            ).props('no-caps dense')
                                        self.enter_market_local_hint = ui.label('').classes('text-caption text-grey-7 mb-1')

                                        ui.label('Execution times (24-hour format, e.g., 09:30, 15:00):').classes('text-body2 mb-2')
                                        try:
                                            self.enter_market_times_container = ui.column().classes('w-full mb-4')
                                            if self.enter_market_times_container is None:
                                                logger.error("ui.column() returned None for enter_market_times_container")
                                                self.enter_market_times_container = ui.column()  # Try again without classes
                                        except Exception as e:
                                            logger.error(f"Error creating enter_market_times_container: {e}", exc_info=True)
                                            self.enter_market_times_container = None

                                        self.enter_market_execution_times = []

                                        # Verify container was created successfully
                                        if self.enter_market_times_container is None:
                                            logger.error("Failed to create enter_market_times_container, skipping time input setup")
                                        else:
                                            # Add initial time input
                                            self._add_time_input_enter_market('09:30')

                                        # Only create the add time button if we have a valid container
                                        if self.enter_market_times_container is not None:
                                            with ui.row().classes('w-full gap-2 mb-4'):
                                                ui.button('Add Time', on_click=self._add_time_input_enter_market, icon='add_alarm').props('flat')

                                # Open Positions Analysis Schedule
                                # Captured so it can be hidden for experts that rebalance in one batch
                                # run (schedules_open_positions=False), via _update_open_positions_schedule_visibility.
                                with ui.expansion('💼 Open Positions Analysis Schedule', value=False).classes('w-full mb-4') as self.open_positions_schedule_expansion:
                                    with ui.card().classes('w-full bm-flat'):
                                        ui.label('Schedule for analyzing existing open positions:').classes('text-body2 mb-2')

                                        self._build_schedule_frequency_controls('open_positions')

                                        with ui.row().classes('w-full items-center gap-4 mb-2'):
                                            ui.label('Time basis:').classes('text-body2')
                                            self.open_positions_time_basis = ui.toggle(
                                                ['Local time', 'Market time (NYSE)'], value='Local time',
                                                on_change=lambda e: self._refresh_time_basis_hint('open_positions'),
                                            ).props('no-caps dense')
                                        self.open_positions_local_hint = ui.label('').classes('text-caption text-grey-7 mb-1')

                                        ui.label('Execution times (24-hour format, e.g., 09:30, 15:00):').classes('text-body2 mb-2')
                                        try:
                                            self.open_positions_times_container = ui.column().classes('w-full mb-4')
                                            if self.open_positions_times_container is None:
                                                logger.error("ui.column() returned None for open_positions_times_container")
                                                self.open_positions_times_container = ui.column()  # Try again without classes
                                        except Exception as e:
                                            logger.error(f"Error creating open_positions_times_container: {e}", exc_info=True)
                                            self.open_positions_times_container = None

                                        self.open_positions_execution_times = []

                                        # Verify container was created successfully
                                        if self.open_positions_times_container is None:
                                            logger.error("Failed to create open_positions_times_container, skipping time input setup")
                                        else:
                                            # Add initial time inputs (more frequent for position monitoring)
                                            for time in ['09:30', '10:30', '11:30', '12:30', '13:30', '14:30', '15:30']:
                                                self._add_time_input_open_positions(time)

                                        # Only create the add time button if we have a valid container
                                        if self.open_positions_times_container is not None:
                                            with ui.row().classes('w-full gap-2 mb-4'):
                                                ui.button('Add Time', on_click=self._add_time_input_open_positions, icon='add_alarm').props('flat')
                        
                        ui.separator().classes('my-4 bm-sec-sep')
                        
                        # Trading direction settings
                        with phone_section('Trading Permissions'):
                            ui.label('Trading Permissions:').classes('text-subtitle2 mb-2 bm-sec-title')
                            ui.label('Select which trading actions this expert can perform:').classes('text-body2 mb-2 bm-sec-intro')
                        
                            with ui.row().classes('w-full gap-4'):
                                # Initial values are the DECLARED defaults (a new expert shows and
                                # saves exactly those); editing overwrites them in _load_general_settings.
                                self.enable_buy_checkbox = ui.checkbox('Enable BUY orders', value=_builtin_default('enable_buy'))
                                self.enable_sell_checkbox = ui.checkbox('Enable SELL orders', value=_builtin_default('enable_sell'))
                            ui.label('BUY opens longs; SELL opens shorts (a sell from flat). Closing a '
                                     'position needs the permission that opened it: a sell closing a long '
                                     'needs BUY, a buy covering a short needs SELL.').classes('text-body2 text-grey-7 ml-6')
                            ui.label('An order opposite to an open position only reduces or closes it; '
                                     'a new position in the other direction opens only from flat').classes('text-body2 text-grey-7 ml-6')
                        
                        ui.separator().classes('my-4 bm-sec-sep')
                        
                        # Automatic trading settings
                        with phone_section('Automatic Trading'):
                            ui.label('Automatic Trading:').classes('text-subtitle2 mb-2 bm-sec-title')
                            ui.label('Configure automatic trading permissions for this expert:').classes('text-body2 mb-2 bm-sec-intro')
                        
                            with ui.column().classes('w-full gap-2'):
                                self.allow_automated_trade_opening_checkbox = ui.checkbox(
                                    'Allow automated trade opening', 
                                    value=_builtin_default('allow_automated_trade_opening')
                                )
                                ui.label('Allows the expert to automatically open new trading positions').classes('text-body2 text-grey-7 ml-6')
                            
                                self.allow_automated_trade_modification_checkbox = ui.checkbox(
                                    'Allow automated trade modification/closing', 
                                    value=_builtin_default('allow_automated_trade_modification')
                                )
                                ui.label('Allows the expert to automatically modify or close existing positions').classes('text-body2 text-grey-7 ml-6')
                        
                        # Position sizing section - always visible for all experts
                        with ui.column().classes('w-full'):
                            ui.separator().classes('my-4 bm-sec-sep')

                            with phone_section('Position Sizing'):
                                ui.label('Position Sizing:').classes('text-subtitle2 mb-2 bm-sec-title')
                                ui.label('Configure position sizing parameters for this expert:').classes('text-body2 mb-2 bm-sec-intro')

                                with ui.column().classes('w-full gap-2'):
                                    # Max Virtual Equity Per Instrument
                                    with ui.row().classes('items-center gap-2'):
                                        ui.label('Max equity per instrument (%):').classes('text-sm font-medium')
                                        self.max_virtual_equity_per_instrument_input = ui.input(
                                            value=str(_builtin_default('max_virtual_equity_per_instrument_percent')),
                                            placeholder=str(_builtin_default('max_virtual_equity_per_instrument_percent'))
                                        ).classes('w-20')
                                        ui.label('%').classes('text-sm')
                                    ui.label('Maximum percentage of virtual trading balance that can be allocated to a single instrument. Recommended: 5-15%.').classes('text-body2 text-grey-7 ml-2')

                                    # Min Available Balance Percentage
                                    with ui.row().classes('items-center gap-2 mt-2'):
                                        ui.label('Min balance for new positions (%):').classes('text-sm font-medium')
                                        self.min_available_balance_pct_input = ui.input(
                                            value=str(_builtin_default('min_available_balance_pct')),
                                            placeholder=str(_builtin_default('min_available_balance_pct'))
                                        ).classes('w-20')
                                        ui.label('%').classes('text-sm')
                                    ui.label('Minimum available balance percentage required to enter new market positions. Lower values (5-10%) allow more aggressive trading, higher values (15-25%) provide more conservative risk management.').classes('text-body2 text-grey-7 ml-2')

                                    # Fractional shares (builtin, default off)
                                    self.allow_fractional_shares_checkbox = ui.checkbox(
                                        'Allow fractional shares',
                                        value=_builtin_default('allow_fractional_shares')
                                    ).classes('mt-2')
                                    ui.label('Size in fractional shares for symbols the broker marks fractionable. '
                                             'Ignored (with a log warning) whenever the expert arms protective '
                                             'orders, because brokers do not accept a fractional OCO/TP/SL: the '
                                             'classic risk manager always attaches a stop, so it always sizes '
                                             'whole shares; FactorRanker applies it only when risk per trade is 0 '
                                             '(its resting stop off).').classes('text-body2 text-grey-7 ml-2')

                                    # Risk-based (ATR) sizing builtins - visible/editable for every expert.
                                    # Pull defaults/descriptions/valid_values from the builtin definitions.
                                    from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
                                    MarketExpertInterface._ensure_builtin_settings()

                                    sizing_mode_def = MarketExpertInterface._builtin_settings.get('sizing_mode', {})
                                    sizing_mode_default = _builtin_default('sizing_mode')
                                    sizing_mode_values = sizing_mode_def.get('valid_values', ['notional', 'risk_atr'])

                                    risk_per_trade_pct_default = _builtin_default('risk_per_trade_pct')

                                    atr_multiplier_default = _builtin_default('atr_multiplier')

                                    atr_period_default = _builtin_default('atr_period')

                                    min_stop_loss_pct_default = _builtin_default('min_stop_loss_pct')

                                    # Sizing mode select - always shown
                                    with ui.row().classes('items-center gap-2 mt-2'):
                                        ui.label('Sizing mode:').classes('text-sm font-medium')
                                        self.sizing_mode_select = ui.select(
                                            options={v: v for v in sizing_mode_values},
                                            value=sizing_mode_default,
                                            on_change=lambda e: self.risk_atr_settings_container.set_visibility(e.value == 'risk_atr')
                                        ).classes('w-40')
                                    ui.label(sizing_mode_def.get('description', 'How position size is computed')).classes('text-body2 text-grey-7 ml-2')

                                    # risk_atr knobs - only visible when sizing_mode == risk_atr
                                    with ui.column().classes('w-full gap-2') as self.risk_atr_settings_container:
                                        with ui.row().classes('items-center gap-2 mt-2'):
                                            ui.label('Risk per trade (%):').classes('text-sm font-medium')
                                            self.risk_per_trade_pct_input = ui.input(
                                                value=str(risk_per_trade_pct_default),
                                                placeholder=str(risk_per_trade_pct_default)
                                            ).classes('w-20')
                                            ui.label('%').classes('text-sm')

                                        with ui.row().classes('items-center gap-2 mt-2'):
                                            ui.label('ATR multiplier:').classes('text-sm font-medium')
                                            self.atr_multiplier_input = ui.input(
                                                value=str(atr_multiplier_default),
                                                placeholder=str(atr_multiplier_default)
                                            ).classes('w-20')

                                        with ui.row().classes('items-center gap-2 mt-2'):
                                            ui.label('ATR period (bars):').classes('text-sm font-medium')
                                            self.atr_period_input = ui.input(
                                                value=str(atr_period_default),
                                                placeholder=str(atr_period_default)
                                            ).classes('w-20')

                                        with ui.row().classes('items-center gap-2 mt-2'):
                                            ui.label('Min stop loss (%):').classes('text-sm font-medium')
                                            self.min_stop_loss_pct_input = ui.input(
                                                value=str(min_stop_loss_pct_default),
                                                placeholder=str(min_stop_loss_pct_default)
                                            ).classes('w-20')
                                            ui.label('%').classes('text-sm')

                                        ui.label('Risk-based sizing: quantity = (equity × risk_per_trade_pct%) ÷ stop-distance-per-share. risk_per_trade_pct is the $ budget (max % of EQUITY to lose per trade). The stop distance is |entry − stop| when an SL is known, else atr_multiplier × ATR. min_stop_loss_pct floors the stop distance (as % of price) so a tiny ATR can\'t oversize the lot. Only used when sizing_mode = risk_atr.').classes('text-body2 text-grey-7 ml-2')

                                    # Set initial visibility based on the default; load handler updates it when editing.
                                    self.risk_atr_settings_container.set_visibility(sizing_mode_default == 'risk_atr')

                        # Risk manager section - hidden for experts that manage their own risk
                        with ui.column().classes('w-full') as self.risk_manager_section:
                            ui.separator().classes('my-4 bm-sec-sep')

                            # AI Model Settings
                            with phone_section('AI Model Settings'):
                                ui.label('AI Model Settings:').classes('text-subtitle2 mb-2 bm-sec-title')
                                ui.label('Configure AI models used by this expert for various tasks:').classes('text-body2 mb-2 bm-sec-intro')

                                # Get model options from builtin settings definitions for defaults/descriptions
                                from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
                                MarketExpertInterface._ensure_builtin_settings()

                                risk_manager_model_def = MarketExpertInterface._builtin_settings.get('risk_manager_model', {})
                                risk_manager_model_default = _builtin_default('risk_manager_model')
                                risk_manager_model_help = risk_manager_model_def.get('description', 'AI model used for risk management analysis and decision-making')

                                dynamic_model_def = MarketExpertInterface._builtin_settings.get('dynamic_instrument_selection_model', {})
                                dynamic_model_default = _builtin_default('dynamic_instrument_selection_model')
                                dynamic_model_help = dynamic_model_def.get('description', 'AI model used for dynamically selecting trading instruments based on market conditions')

                                # Import the ModelSelectorInput component and labels
                                from ..components.ModelSelector import ModelSelectorInput
                                from ...core.models_registry import LABEL_WEBSEARCH

                                with ui.column().classes('w-full gap-2'):
                                    # Risk Manager Model - using ModelSelectorInput
                                    self.risk_manager_model_input = ModelSelectorInput(
                                        label='Risk Manager Model',
                                        value=risk_manager_model_default,
                                        default_provider='nagaai',
                                        help_text=risk_manager_model_help
                                    )
                                    self.risk_manager_model_input.render()

                                    # Dynamic Instrument Selection Model - REQUIRES web search capability
                                    self.dynamic_instrument_selection_model_input = ModelSelectorInput(
                                        label='Dynamic Instrument Selection Model',
                                        value=dynamic_model_default,
                                        default_provider='nagaai',
                                        help_text=dynamic_model_help + ' (Only models with web search capability are shown)',
                                        required_labels=[LABEL_WEBSEARCH]  # Only show models with websearch label
                                    )
                                    self.dynamic_instrument_selection_model_input.render()

                            ui.separator().classes('my-4 bm-sec-sep')

                            # Risk Manager Mode
                            with phone_section('Risk Manager Mode'):
                                ui.label('Risk Manager Mode:').classes('text-subtitle2 mb-2 bm-sec-title')
                                ui.label('Select how risk management decisions are made:').classes('text-body2 mb-2 bm-sec-intro')

                                with ui.column().classes('w-full gap-2'):
                                    # Options = the DECLARED modes (a hand list lacked classic_options,
                                    # which then showed blank and silent).
                                    _rm_labels = {'classic': 'Classic (Rules)', 'smart': 'Smart (Agentic)'}
                                    self.risk_manager_mode_select = ui.select(
                                        options={mode: _rm_labels.get(mode, mode.replace('_', ' ').title())
                                                 for mode in MarketExpertInterface._builtin_settings[
                                                     'risk_manager_mode']['valid_values']},
                                        label='Risk Management Mode',
                                        value=_builtin_default('risk_manager_mode')
                                    ).classes('w-full')
                                    ui.label('Classic: Rule-based risk management using automation rulesets. Smart: AI-powered agentic risk management.').classes('text-body2 text-grey-7 ml-2')

                                    # Smart Risk Manager User Instructions
                                    ui.label('Smart Risk Manager User Instructions:').classes('text-sm font-medium mt-2')
                                    self.smart_risk_manager_user_instructions_input = ui.textarea(
                                        label='Instructions for Smart Risk Manager',
                                        value=_builtin_default('smart_risk_manager_user_instructions'),
                                        placeholder='Enter your risk management strategy instructions...'
                                    ).props('stack-label rows=3').classes('w-full')
                                    ui.label('Provide high-level instructions to guide the smart risk manager when in Smart mode (e.g., focus areas, risk tolerance, time horizon)').classes('text-body2 text-grey-7 ml-2')

                                    # Smart Risk Manager Max Iterations
                                    ui.label('Smart Risk Manager Max Iterations:').classes('text-sm font-medium mt-2')
                                    self.smart_risk_manager_max_iterations_input = ui.number(
                                        label='Maximum Iterations',
                                        value=_builtin_default('smart_risk_manager_max_iterations'),
                                        min=1,
                                        max=50,
                                        step=1
                                    ).classes('w-full')
                                    ui.label('Maximum number of analysis cycles the smart risk manager can perform. Higher values allow more thorough analysis but take longer. Recommended: 5-15.').classes('text-body2 text-grey-7 ml-2')

                                    # Smart Risk Manager Analysis Window (hours)
                                    ui.label('Analysis Window (hours):').classes('text-sm font-medium mt-2')
                                    self.smart_risk_manager_analysis_window_hours_input = ui.number(
                                        label='Analysis Discovery Window (hours)',
                                        value=_builtin_default('smart_risk_manager_analysis_window_hours'),
                                        min=1,
                                        max=168,
                                        step=1
                                    ).classes('w-full')
                                    ui.label('How far back the risk manager looks for analyses when deciding which symbols are tradable to OPEN. Lower it for a more frequent/intraday trader. The agent can still pull older analyses for context. (Screener experts keep a 24h execution floor.)').classes('text-body2 text-grey-7 ml-2')

                            ui.separator().classes('my-4 bm-sec-sep')
                        
                        # Ruleset assignment settings
                        with phone_section('Automation Rulesets'):
                            ui.label('Automation Rulesets:').classes('text-subtitle2 mb-2 bm-sec-title')
                            ui.label('Assign rulesets to control automated trading behavior:').classes('text-body2 mb-2 bm-sec-intro')
                        
                            with ui.column().classes('w-full gap-2'):
                                # Enter Market Ruleset
                                enter_market_rulesets_list, self.enter_market_ruleset_map = self._get_rulesets_list_by_use_case('enter_market')
                                self.enter_market_ruleset_select = ui.select(
                                    options=enter_market_rulesets_list,
                                    label='Enter Market Ruleset',
                                    with_input=True,
                                    clearable=True
                                ).classes('w-full')
                                ui.label('Ruleset to evaluate when creating new positions from expert recommendations').classes('text-body2 text-grey-7 ml-2')
                            
                                # Open Positions Ruleset
                                open_positions_rulesets_list, self.open_positions_ruleset_map = self._get_rulesets_list_by_use_case('open_positions')
                                self.open_positions_ruleset_select = ui.select(
                                    options=open_positions_rulesets_list,
                                    label='Open Positions Ruleset',
                                    with_input=True,
                                    clearable=True
                                ).classes('w-full')
                                ui.label('Ruleset to evaluate when managing existing open positions').classes('text-body2 text-grey-7 ml-2')

                                # MARKET-CONDITION PROFILE. Rendered HERE, with the rulesets, because
                                # it is the data supply for the enter-market ruleset's market gates --
                                # the two are one strategy and saving them apart is what
                                # _refuse_unserved_market_gates below refuses. It is a BUILTIN setting
                                # (MarketExpertInterface), and this dialog's Expert Settings tab
                                # renders only expert-SPECIFIC definitions, so it needs its own widget.
                                # MULTI-select: the setting is a comma list and a strategy may gate on
                                # fields from several profiles at once (e.g. ohlcv-v1 + ta-structure-v1).
                                # Nothing selected = MARKET_CONDITION_PROFILE_OFF (no data served).
                                self.market_condition_profile_select = ui.select(
                                    options=self._market_condition_profile_options(),
                                    label='Market-Condition Profile(s)',
                                    value=[],
                                    multiple=True,
                                    clearable=True,
                                ).classes('w-full').props('use-chips')
                                # A NEW instance has no stored value to read, so the widget IS the
                                # operator's input and is saveable from the start. The edit branch
                                # below clears this if it cannot read what is stored.
                                self._market_condition_profile_loaded = True
                                ui.label('Market-condition profile(s) the enter-market ruleset may gate on. '
                                         'Empty serves no market-condition data: a ruleset with a market '
                                         'gate then cannot enter, and saving that combination is refused.'
                                         ).classes('text-body2 text-grey-7 ml-2')

                    # Instruments tab
                    with ui.tab_panel('Instruments').style('display: flex; flex-direction: column; flex: 1; overflow: hidden'):
                        # Instrument selection method dropdown at top of tab
                        self.instrument_selection_method_select = ui.select(
                            options=["static", "dynamic", "screener"],
                            label='Instrument Selection Method',
                            value="static",
                            on_change=self._on_instrument_selection_method_change
                        ).classes('w-full mb-4').props('dense').tooltip(
                            "Static (manual), Dynamic (AI prompt), Screener (automated stock screener)"
                        )

                        # Container for dynamic instrument UI content
                        self.instruments_content_container = ui.column().classes('w-full').style('flex: 1; overflow-y: auto')

                        # Initialize with static content
                        self._render_instrument_content(expert_instance, is_edit)
                    
                    # Expert-specific settings tab  
                    with ui.tab_panel('Expert Settings'):
                        ui.label('Expert-specific settings:').classes('text-subtitle1 mb-4')
                        self.expert_settings_container = ui.column().classes('w-full')
                        
                        # Render expert-specific settings
                        self._render_expert_settings(expert_instance)
                        
                        # Update settings when expert type changes
                        self.expert_select.on('update:model-value', 
                                            lambda e: self._on_expert_type_change(e, expert_instance))
                    
                    # Import/Export tab
                    with ui.tab_panel('Import/Export'):
                        self._render_import_export_tab(expert_instance)

                    if expert_actions:
                        with ui.tab_panel('Actions'):
                            self._render_actions_tab(expert_instance, expert_actions)

                # Fill values if editing
                if is_edit:
                    self.expert_select.value = expert_instance.expert
                    self.alias_input.value = expert_instance.alias or ''
                    self.user_description_textarea.value = expert_instance.user_description or ''
                    self.enabled_checkbox.value = expert_instance.enabled
                    self.virtual_equity_input.value = str(expert_instance.virtual_equity_pct)

                    account_instance = get_instance(AccountDefinition, expert_instance.account_id)
                    if account_instance:
                        self.account_select.value = f"{account_instance.name} ({account_instance.provider})"

                    self._load_instrument_selection_method(expert_instance)

                    # THE PROFILE IS READ IN ITS OWN TRY, and failing to read it is recorded.
                    # Sharing the handler above meant a failure left the select on its
                    # constructor default ('') while _save_expert_settings wrote that default
                    # back unconditionally -- silently CLEARING a gated expert's profile (or
                    # making it unsaveable with a refusal about leaves the operator never
                    # touched), with one DEBUG line naming the wrong setting as the only trace.
                    self._market_condition_profile_loaded = False
                    try:
                        from ...core.utils import get_expert_instance_from_id
                        expert = get_expert_instance_from_id(expert_instance.id)
                        if expert is None:
                            raise ValueError(f'no live expert instance for id {expert_instance.id}')
                        self._fill_market_condition_profile(
                            expert.settings.get(MARKET_CONDITION_PROFILE_SETTING))
                        self._market_condition_profile_loaded = True
                        self._shown_values_tracker().record(
                            MARKET_CONDITION_PROFILE_SETTING, self._market_condition_profile_value())
                    except Exception as e:
                        logger.error(
                            f'Could not read {MARKET_CONDITION_PROFILE_SETTING} for expert '
                            f'instance {expert_instance.id}: {e}. The field is shown empty and '
                            f'will NOT be saved by this dialog, so the stored value stands.',
                            exc_info=True)
                else:
                    if expert_types:
                        self.expert_select.value = expert_types[0]
                    if accounts:
                        self.account_select.value = accounts[0]

                self.expert_select.on('update:model-value',
                                    lambda e: self._on_expert_type_change_dialog(e, expert_instance))

                self._update_expert_description()
                self._update_instrument_selection_options()
                self._update_schedule_visibility()
                self._update_risk_manager_visibility()

                # Load general settings if editing
                if is_edit:
                    self._load_general_settings(expert_instance)

                # Save button
                with ui.row().classes('w-full justify-end mt-4 ' + FOOT_CLASS):
                    ui.button('Cancel', on_click=self.dialog.close).props('flat')
                    self._save_button = ui.button('Save', on_click=lambda: self._save_expert(expert_instance))
                    self._refresh_save_button()
        
        self.dialog.open()
    
    def _load_expert_instrument_config(self, expert_instance):
        """Load instrument configuration for an existing expert."""
        try:
            # Check if we have imported instrument configs to use instead
            if hasattr(self, '_imported_instrument_configs') and self._imported_instrument_configs:
                if self.instrument_selector:
                    self.instrument_selector.set_selected_instruments(self._imported_instrument_configs)
                    logger.info('Loaded imported instrument configurations')
                return
            
            # Get the expert instance with appropriate class
            from ...core.utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance.id)
            if expert:
                
                # Get enabled instruments configuration
                enabled_config = expert._get_enabled_instruments_config()
                
                # Convert to format expected by InstrumentSelector
                instrument_configs = {}
                for symbol, config in enabled_config.items():
                    # Find the instrument ID by symbol
                    session = get_db()
                    from sqlmodel import select
                    statement = select(Instrument).where(Instrument.name == normalize_symbol(symbol))
                    result = session.exec(statement).first()
                    if result:
                        instrument_configs[result.id] = {
                            'enabled': True,
                            'weight': config.get('weight', 100.0)
                        }
                    session.close()
                
                # Set the configuration in the selector
                if self.instrument_selector:
                    self.instrument_selector.set_selected_instruments(instrument_configs)
                    
        except Exception as e:
            logger.error(f'Error loading expert instrument config: {e}', exc_info=True)
    
    def _get_expert_class(self, expert_type):
        """Get the expert class by type name."""
        from ...modules.experts import get_expert_class
        return get_expert_class(expert_type)
    
    def _update_expert_description(self):
        """Update the description display based on selected expert type."""
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        if expert_type:
            expert_class = self._get_expert_class(expert_type)
            if expert_class:
                try:
                    description = expert_class.description()
                except Exception as e:
                    logger.debug(f'Error getting description for {expert_type}: {e}')
                    description = f'{expert_type} - Trading expert'
                
                self.description_label.text = f"Description: {description}"
            else:
                self.description_label.text = "Description: Unknown expert type"
        else:
            self.description_label.text = "Description: Select an expert type"
    
    def _add_time_input(self, initial_time=''):
        """Add a new time input field to the execution times container."""
        # Guard check to ensure container exists
        logger.debug(f"_add_time_input called with initial_time={initial_time}")
        
        if not hasattr(self, 'execution_times_container'):
            logger.warning("_add_time_input called but execution_times_container attribute doesn't exist")
            return
        
        logger.debug(f"execution_times_container type: {type(self.execution_times_container)}")
        logger.debug(f"execution_times_container value: {self.execution_times_container}")
        
        if self.execution_times_container is None:
            logger.warning("_add_time_input called but execution_times_container is None")
            return
        
        # Additional check - make sure it's a UI element that supports move()
        if not hasattr(self.execution_times_container, '__enter__') or not hasattr(self.execution_times_container, '__exit__'):
            logger.error(f"execution_times_container is not a context manager: {type(self.execution_times_container)}")
            return
            
        try:
            # Create the row and move it to the container
            row = ui.row().classes('w-full gap-2')
            if row is None:
                logger.error("ui.row() returned None")
                return
            
            # Move the row to the container - move() modifies the row in place
            row.move(self.execution_times_container)
            
            # Use the row directly as context manager
            with row:
                time_input = ui.input(
                    label='Time (HH:MM)', 
                    value=initial_time,
                    placeholder='09:30'
                ).classes('flex-grow')
                
                # Validate time format on change
                def validate_time(e):
                    try:
                        time_str = time_input.value  # Get value from the input element directly
                        if time_str and ':' in time_str:
                            hours, minutes = time_str.split(':')
                            if len(hours) == 2 and len(minutes) == 2:
                                int(hours), int(minutes)  # Validate they're numbers
                                if 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59:
                                    time_input.props('error=false')
                                    return
                        time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                    except ValueError:
                        time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                
                time_input.on('blur', validate_time)
                
                # Add remove button
                ui.button(icon='remove', on_click=lambda: self._remove_time_input(time_input)).props('flat round').classes('ml-2')
                
                # Store reference for removal
                if not hasattr(self, 'execution_times'):
                    self.execution_times = []
                self.execution_times.append(time_input)
        except Exception as e:
            logger.error(f"Error creating time input: {e}", exc_info=True)

    def _remove_time_input(self, time_input):
        """Remove a time input field."""
        if len(self.execution_times) <= 1:
            return  # Don't remove the last time input
            
        # Find and remove the input from our list
        if time_input in self.execution_times:
            self.execution_times.remove(time_input)
            
        # Remove the entire row containing the input and button
        parent = time_input.parent_slot.parent
        parent.delete()
        
        # Hide remove buttons if only one input remains
        if len(self.execution_times) == 1:
            for time_inp in self.execution_times:
                parent = time_inp.parent_slot.parent
                for child in parent._props.get('children', []):
                    if hasattr(child, 'props') and 'remove' in str(child.props):
                        child.set_visibility(False)
                        break
    
    def _build_schedule_frequency_controls(self, kind: str):
        """Build Weekly|Monthly frequency controls for a schedule editor section.

        ``kind`` is 'enter_market' or 'open_positions'. Creates these instance
        attributes (so the existing getters/loaders keep working):
          {kind}_frequency         - ui.toggle Weekly|Monthly
          {kind}_weekly_container  - column holding the day checkboxes
          {kind}_schedule_days     - dict day->checkbox (weekly)
          {kind}_monthly_container - column holding ordinal + weekday selects
          {kind}_ordinal_select    - ui.select 1st/2nd/3rd (value is int 1-3)
          {kind}_weekday_select    - ui.select Monday..Sunday (value is lowercase name)
        """
        freq = ui.toggle(
            ['Weekly', 'Monthly'], value='Weekly',
            on_change=lambda e, k=kind: self._apply_schedule_frequency_visibility(k),
        ).props('no-caps').classes('mb-2')
        setattr(self, f'{kind}_frequency', freq)

        # Refusal banner: shown by ``_show_schedule_refusal`` when the STORED schedule is one the live
        # scheduler refuses (an unknown day key). Built here, synchronously, from Quasar's own classes
        # (no page CSS to lose to an await); hidden until a loader finds a refused schedule.
        refusal_label = ui.label('').classes('text-negative text-weight-bold mb-2 w-full')
        refusal_label.set_visibility(False)
        setattr(self, f'{kind}_schedule_refusal_label', refusal_label)

        # Weekly: day checkboxes (unchanged behaviour/output)
        weekly_container = ui.column().classes('w-full')
        setattr(self, f'{kind}_weekly_container', weekly_container)
        with weekly_container:
            ui.label('Select days when the expert should run:').classes('text-body2 mb-2')
            with ui.row().classes('w-full gap-2 mb-2'):
                days_map = {}
                for day in ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']:
                    default_value = day not in ['Saturday', 'Sunday']
                    days_map[day.lower()] = ui.checkbox(day, value=default_value).classes('mb-2')
        setattr(self, f'{kind}_schedule_days', days_map)

        # Monthly: ordinal (1st/2nd/3rd) + weekday
        monthly_container = ui.column().classes('w-full')
        setattr(self, f'{kind}_monthly_container', monthly_container)
        with monthly_container:
            ui.label('Run on the Nth weekday of each month:').classes('text-body2 mb-2')
            with ui.row().classes('w-full gap-4 mb-2'):
                ordinal_select = ui.select(
                    {1: '1st', 2: '2nd', 3: '3rd'}, value=1, label='Which',
                ).classes('w-32')
                weekday_select = ui.select(
                    {
                        'monday': 'Monday', 'tuesday': 'Tuesday', 'wednesday': 'Wednesday',
                        'thursday': 'Thursday', 'friday': 'Friday', 'saturday': 'Saturday',
                        'sunday': 'Sunday',
                    },
                    value='monday', label='Weekday',
                ).classes('w-40')
        setattr(self, f'{kind}_ordinal_select', ordinal_select)
        setattr(self, f'{kind}_weekday_select', weekday_select)

        self._apply_schedule_frequency_visibility(kind)

    def _show_schedule_refusal(self, kind: str, schedule_config):
        """Show (or hide) the "schedule refused" banner for the stored schedule of ``kind``. The
        checkboxes below render the typo'd day at its default and the next Save would silently rewrite
        the seven clean keys, so the operator must be told the LIVE scheduler is not running this
        setting. Same sentence the scheduler logs (``schedule_refusal_message``)."""
        label = getattr(self, f'{kind}_schedule_refusal_label', None)
        if label is None:
            return
        refusal = schedule_refusal_message(schedule_config)
        if refusal:
            label.set_text(f"{refusal}. No job runs for this setting until it is saved with valid days.")
        label.set_visibility(bool(refusal))

    def _apply_schedule_frequency_visibility(self, kind: str):
        """Show the weekly day checkboxes or the monthly Nth-weekday controls."""
        freq = getattr(self, f'{kind}_frequency', None)
        weekly = getattr(self, f'{kind}_weekly_container', None)
        monthly = getattr(self, f'{kind}_monthly_container', None)
        if not (freq and weekly and monthly):
            return
        is_monthly = freq.value == 'Monthly'
        weekly.set_visibility(not is_monthly)
        monthly.set_visibility(is_monthly)

    def _collect_execution_times(self, time_inputs, label=''):
        """Extract validated 'HH:MM' strings from a list of time input widgets."""
        times = []
        for time_input in time_inputs or []:
            try:
                time_value = time_input.value.strip() if time_input.value else ""
                if time_value and ':' in time_value:
                    hours, minutes = time_value.split(':')
                    if 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59:
                        times.append(time_value)
            except (ValueError, AttributeError) as e:
                logger.warning(f"Error parsing {label} time '{getattr(time_input, 'value', None)}': {e}")
        return times

    def _refresh_time_basis_hint(self, kind: str):
        """Show this machine's local-time equivalent of the configured times when the
        schedule's time basis is 'Market time (NYSE)' -- the stored/edited HH:MM values are
        NYSE wall-clock time in that mode (JobManager applies them via an explicit
        America/New_York CronTrigger timezone), which is NOT what this machine's clock shows.
        Cleared when the basis is 'Local time' (the HH:MM values already ARE local then)."""
        toggle = getattr(self, f'{kind}_time_basis', None)
        hint = getattr(self, f'{kind}_local_hint', None)
        if toggle is None or hint is None:
            return
        warnings = self._session_time_warnings(kind, toggle.value == 'Market time (NYSE)')
        if toggle.value != 'Market time (NYSE)':
            hint.text = ' | '.join(warnings)
            return
        from datetime import datetime
        from zoneinfo import ZoneInfo
        ny = ZoneInfo('America/New_York')
        local_tz = datetime.now().astimezone().tzinfo
        times = self._collect_execution_times(getattr(self, f'{kind}_execution_times', []))
        parts = []
        for time_str in times:
            hours, minutes = map(int, time_str.split(':'))
            ny_dt = datetime.now(ny).replace(hour=hours, minute=minutes, second=0, microsecond=0)
            parts.append(f"{time_str} NYSE -> {ny_dt.astimezone(local_tz).strftime('%H:%M')} local")
        hint.text = ' | '.join(([('This machine\'s local time: ' + ', '.join(parts))] if parts else [])
                               + warnings)

    def _session_time_warnings(self, kind: str, market_basis: bool) -> list:
        """The live session guard's consequences for the times being edited: a pass outside the
        regular session is SKIPPED by JobManager, and one too close to the close cannot finish.
        A warning only (``schedule_genes.schedule_time_warnings``)."""
        from datetime import datetime
        from ba2_common.core.schedule_genes import schedule_time_warnings
        try:
            times = self._collect_execution_times(getattr(self, f'{kind}_execution_times', []))
            return schedule_time_warnings(times, 'market' if market_basis else 'local',
                                          datetime.now().astimezone().tzinfo)
        except Exception as e:  # noqa: BLE001 -- a hint must never break the form
            logger.warning(f"could not compute schedule time warnings: {e}")
            return []

    def _update_open_positions_schedule_visibility(self):
        """Hide the open-positions schedule editor for experts that handle exits
        in their enter-market batch run (schedules_open_positions=False)."""
        if not hasattr(self, 'open_positions_schedule_expansion'):
            return
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        show = True
        if expert_type:
            expert_class = self._get_expert_class(expert_type)
            if expert_class is not None:
                try:
                    show = expert_class.get_expert_properties().get('schedules_open_positions', True)
                except Exception:
                    show = True
        self.open_positions_schedule_expansion.set_visibility(bool(show))

    def _get_schedule_config(self):
        """Get the current schedule configuration as a JSON-serializable dict."""
        schedule = {
            'days': {},
            'times': []
        }
        
        # Get selected days
        for day, checkbox in self.schedule_days.items():
            schedule['days'][day] = checkbox.value
        
        # Get execution times
        for time_input in self.execution_times:
            time_value = time_input.value.strip()
            if time_value and ':' in time_value:
                try:
                    hours, minutes = time_value.split(':')
                    hours_int = int(hours)
                    minutes_int = int(minutes)
                    if 0 <= hours_int <= 23 and 0 <= minutes_int <= 59:
                        schedule['times'].append(time_value)
                except ValueError:
                    pass  # Skip invalid times
        
        return schedule
    
    def _get_enter_market_schedule_config(self):
        """Get the current enter market schedule configuration as a JSON-serializable dict."""
        times = self._collect_execution_times(getattr(self, 'enter_market_execution_times', []), 'enter_market')
        toggle = getattr(self, 'enter_market_time_basis', None)
        time_basis = 'market' if toggle is not None and toggle.value == 'Market time (NYSE)' else 'local'

        # Monthly Nth-weekday shape
        freq = getattr(self, 'enter_market_frequency', None)
        if freq is not None and freq.value == 'Monthly':
            from ...core.JobManager import assemble_monthly_schedule
            cfg = assemble_monthly_schedule(
                ordinal=self.enter_market_ordinal_select.value,
                weekday=self.enter_market_weekday_select.value,
                times=times or ['09:30'],
                time_basis=time_basis,
            )
            logger.info(f"Enter market schedule config (monthly): {cfg}")
            return cfg

        # Weekly shape (default)
        schedule = {'days': {}, 'times': times, 'time_basis': time_basis}
        if hasattr(self, 'enter_market_schedule_days'):
            for day, checkbox in self.enter_market_schedule_days.items():
                schedule['days'][day] = checkbox.value
        else:
            logger.warning("No enter_market_schedule_days attribute found")

        logger.info(f"Enter market schedule config: {schedule}")
        return schedule

    def _get_open_positions_schedule_config(self):
        """Get the current open positions schedule configuration as a JSON-serializable dict."""
        times = self._collect_execution_times(getattr(self, 'open_positions_execution_times', []), 'open_positions')
        toggle = getattr(self, 'open_positions_time_basis', None)
        time_basis = 'market' if toggle is not None and toggle.value == 'Market time (NYSE)' else 'local'

        # Monthly Nth-weekday shape
        freq = getattr(self, 'open_positions_frequency', None)
        if freq is not None and freq.value == 'Monthly':
            from ...core.JobManager import assemble_monthly_schedule
            cfg = assemble_monthly_schedule(
                ordinal=self.open_positions_ordinal_select.value,
                weekday=self.open_positions_weekday_select.value,
                times=times or ['09:30'],
                time_basis=time_basis,
            )
            logger.info(f"Open positions schedule config (monthly): {cfg}")
            return cfg

        # Weekly shape (default)
        schedule = {'days': {}, 'times': times, 'time_basis': time_basis}
        if hasattr(self, 'open_positions_schedule_days'):
            for day, checkbox in self.open_positions_schedule_days.items():
                schedule['days'][day] = checkbox.value
        else:
            logger.warning("No open_positions_schedule_days attribute found")

        logger.info(f"Open positions schedule config: {schedule}")
        return schedule
    
    def _load_schedule_config(self, schedule_config):
        """Load schedule configuration from a JSON dict."""
        if not schedule_config:
            return
        
        # Guard check to ensure UI components exist
        if not hasattr(self, 'execution_times_container') or self.execution_times_container is None:
            return
            
        # Load days
        days = schedule_config.get('days', {})
        for day, checkbox in self.schedule_days.items():
            # An absent day: weekdays True, weekends False -- the ONE shared rule the live scheduler
            # and the backtest read too (schedule_genes.schedule_weekday_enabled).
            checkbox.value = schedule_weekday_for_display(days, day)
        
        # Load times
        times = schedule_config.get('times', ['09:30'])
        
        # Clear existing time inputs
        self.execution_times.clear()
        self.execution_times_container.clear()
        
        # Add time inputs for each configured time
        for time_str in times:
            self._add_time_input(time_str)
        
        # If no times were configured, add a default
        if not times:
            self._add_time_input('09:30')
    
    def _load_general_settings(self, expert_instance):
        """Load general settings (schedule and trading permissions) for an existing expert.

        A failure here leaves the form on its NEW-EXPERT defaults; saving that would write
        them over the real settings. So a failure is recorded in
        ``_general_settings_load_error`` (which ``_save_expert`` refuses on), logged with the
        traceback, and shown to the operator as a persistent error.
        """
        self._general_settings_load_error = None
        try:
            from ...core.utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance.id)
            if not expert:
                raise ValueError(f'no live expert instance for id {expert_instance.id}')
            
            # Check if we have imported settings to use instead
            settings_source = self._imported_expert_settings if hasattr(self, '_imported_expert_settings') and self._imported_expert_settings else expert.settings
            logger.info(f'Loading general settings from: {"imported data" if settings_source is self._imported_expert_settings else "database"}')
            
            if settings_source is self._imported_expert_settings:
                logger.info(f'Imported settings keys: {list(settings_source.keys()) if settings_source else "None"}')
            
            # Load execution schedule (entering market)
            enter_market_schedule = settings_source.get('execution_schedule_enter_market')
            logger.info(f'enter_market_schedule from settings_source: {enter_market_schedule}')
            if enter_market_schedule:
                if isinstance(enter_market_schedule, str):
                    import json
                    try:
                        enter_market_schedule = json.loads(enter_market_schedule)
                    except json.JSONDecodeError:
                        logger.error(f"Invalid JSON in execution_schedule_enter_market: {enter_market_schedule}", exc_info=True)
                        enter_market_schedule = None
                
                if enter_market_schedule:
                    self._load_enter_market_schedule_config(enter_market_schedule)
            
            # Load execution schedule (open positions)
            open_positions_schedule = settings_source.get('execution_schedule_open_positions')
            if open_positions_schedule:
                if isinstance(open_positions_schedule, str):
                    import json
                    try:
                        open_positions_schedule = json.loads(open_positions_schedule)
                    except json.JSONDecodeError:
                        logger.error(f"Invalid JSON in execution_schedule_open_positions: {open_positions_schedule}", exc_info=True)
                        open_positions_schedule = None
                
                if open_positions_schedule:
                    self._load_open_positions_schedule_config(open_positions_schedule)
            
            # EVERY displayed value is resolved against the DECLARED default
            # (get_merged_settings_definitions, builtins included) -- never a literal here.
            # settings_source holds every definition key, pre-filled with None when no row
            # exists, so `.get(key, <literal>)` returned None: the checkboxes held None and
            # Save died in coerce_bool(None) (bug report 2026-09-22). See setting_display.
            definitions = type(expert).get_merged_settings_definitions()

            def shown(key):
                return resolve_setting_for_display(definitions, settings_source, key)

            # A NO-EDIT SAVE IS A NO-OP: what every control shows is recorded (stored value or
            # declared default alike), and the save writes only the controls that changed -- a
            # missing row stays missing, a NULL row NULL, a native-JSON bool keeps its bytes.
            tracker = self._shown_values_tracker()

            def show(key, attr, value):
                if hasattr(self, attr):
                    control = getattr(self, attr)
                    control.value = value
                    tracker.record(key, control.value)

            # Schedules: recorded the same way.
            if hasattr(self, 'enter_market_schedule_days') and hasattr(self, 'enter_market_execution_times'):
                tracker.record('execution_schedule_enter_market', self._get_enter_market_schedule_config())
            if hasattr(self, 'open_positions_schedule_days') and hasattr(self, 'open_positions_execution_times'):
                tracker.record('execution_schedule_open_positions', self._get_open_positions_schedule_config())

            # Load trading permissions
            enable_buy = shown('enable_buy')
            enable_sell = shown('enable_sell')
            allow_automated_trade_opening = shown('allow_automated_trade_opening')
            allow_automated_trade_modification = shown('allow_automated_trade_modification')

            # The undeclared legacy `automatic_trading` key is deliberately IGNORED. A migration
            # of it into the two new permissions existed here but could never fire (its
            # `key not in settings_source` test is always false -- every defined key is
            # pre-filled); making it reachable would have switched automated trading ON, on a
            # no-edit save, for any expert with an old automatic_trading=true row, while only
            # the new keys gate trading (review 2026-09-22). The dialog shows the new keys from
            # their stored value or declared default, nothing else.

            for key, attr in self._BUILTIN_BOOL_CONTROLS.items():
                show(key, attr, shown(key))

            # Position sizing (text inputs show str()).
            for key, attr in (
                ('max_virtual_equity_per_instrument_percent', 'max_virtual_equity_per_instrument_input'),
                ('min_available_balance_pct', 'min_available_balance_pct_input'),
                ('risk_per_trade_pct', 'risk_per_trade_pct_input'),
                ('atr_multiplier', 'atr_multiplier_input'),
                ('atr_period', 'atr_period_input'),
                ('min_stop_loss_pct', 'min_stop_loss_pct_input'),
            ):
                show(key, attr, display_text(definitions, key, shown(key)))

            self._select_checks_general = {}

            def show_select(key, attr):
                # A select: an invalid stored value is ONE field in error (shown empty, save
                # refused until picked), not a load error for the whole tab -- and never a
                # silent fallback to the first option.
                if hasattr(self, attr):
                    valid = definitions[key]['valid_values']
                    value, error = select_value_for_display(valid, shown(key))
                    show(key, attr, value)
                    _show_select_error(key, getattr(self, attr), error)
                    self._select_checks_general[key] = (getattr(self, attr), list(valid))

            show_select('sizing_mode', 'sizing_mode_select')
            sizing_mode = getattr(getattr(self, 'sizing_mode_select', None), 'value', None)

            # Set risk_atr container visibility from the loaded sizing_mode so an
            # expert already in risk_atr shows the knobs when the dialog opens.
            if hasattr(self, 'risk_atr_settings_container'):
                self.risk_atr_settings_container.set_visibility(sizing_mode == 'risk_atr')

            # AI model settings, risk manager mode, smart risk manager
            for key, attr in (
                ('risk_manager_model', 'risk_manager_model_input'),
                ('dynamic_instrument_selection_model', 'dynamic_instrument_selection_model_input'),
                ('smart_risk_manager_user_instructions', 'smart_risk_manager_user_instructions_input'),
            ):
                show(key, attr, shown(key))
            show_select('risk_manager_mode', 'risk_manager_mode_select')
            for key, attr in (
                ('smart_risk_manager_max_iterations', 'smart_risk_manager_max_iterations_input'),
                ('smart_risk_manager_analysis_window_hours', 'smart_risk_manager_analysis_window_hours_input'),
            ):
                show(key, attr, int(shown(key)))

            # AI instrument prompt: an undeclared key, shown only when stored (the textarea
            # otherwise holds the generated default prompt); recorded either way.
            ai_instrument_prompt = settings_source.get('ai_instrument_prompt')
            if ai_instrument_prompt and hasattr(self, 'ai_prompt_textarea'):
                self.ai_prompt_textarea.value = ai_instrument_prompt
            if hasattr(self, 'ai_prompt_textarea'):
                tracker.record('ai_instrument_prompt', self.ai_prompt_textarea.value)

            # Load ruleset assignments from ExpertInstance model or imported data
            if hasattr(self, 'enter_market_ruleset_select') and hasattr(self, 'enter_market_ruleset_map'):
                # Check if we have an imported ruleset name
                if hasattr(self, '_imported_enter_market_ruleset_name') and self._imported_enter_market_ruleset_name:
                    self.enter_market_ruleset_select.value = self._imported_enter_market_ruleset_name
                    logger.info(f'Loaded imported enter market ruleset: {self._imported_enter_market_ruleset_name}')
                elif expert_instance.enter_market_ruleset_id:
                    # Find the display name for this ruleset ID
                    for display_name, ruleset_id in self.enter_market_ruleset_map.items():
                        if ruleset_id == expert_instance.enter_market_ruleset_id:
                            self.enter_market_ruleset_select.value = display_name
                            break
                else:
                    self.enter_market_ruleset_select.value = '(None)'
            
            if hasattr(self, 'open_positions_ruleset_select') and hasattr(self, 'open_positions_ruleset_map'):
                # Check if we have an imported ruleset name
                if hasattr(self, '_imported_open_positions_ruleset_name') and self._imported_open_positions_ruleset_name:
                    self.open_positions_ruleset_select.value = self._imported_open_positions_ruleset_name
                    logger.info(f'Loaded imported open positions ruleset: {self._imported_open_positions_ruleset_name}')
                elif expert_instance.open_positions_ruleset_id:
                    # Find the display name for this ruleset ID
                    for display_name, ruleset_id in self.open_positions_ruleset_map.items():
                        if ruleset_id == expert_instance.open_positions_ruleset_id:
                            self.open_positions_ruleset_select.value = display_name
                            break
                else:
                    self.open_positions_ruleset_select.value = '(None)'
                
            logger.debug(f'Loaded general settings for expert {expert_instance.id}: enter_market_schedule={enter_market_schedule}, open_positions_schedule={open_positions_schedule}, buy={enable_buy}, sell={enable_sell}, auto_open={allow_automated_trade_opening}, auto_modify={allow_automated_trade_modification}, enter_market_ruleset_id={expert_instance.enter_market_ruleset_id}, open_positions_ruleset_id={expert_instance.open_positions_ruleset_id}')
            
        except Exception as e:
            self._general_settings_load_error = f'{type(e).__name__}: {e}'
            logger.error(f'Error loading general settings for expert {expert_instance.id}: {e}. '
                         f'Saving this dialog is refused.', exc_info=True)
            ui.notify(f'Could not load the settings of expert {expert_instance.id} '
                      f'({self._general_settings_load_error}). The form shows DEFAULTS, not its '
                      f'real settings, and Save is disabled for this dialog.',
                      type='negative', timeout=0, close_button=True)

    def _add_time_input_enter_market(self, initial_time=''):
        """Add a new time input field to the enter market execution times container."""
        logger.debug(f"_add_time_input_enter_market called with initial_time={initial_time}")
        
        if not hasattr(self, 'enter_market_times_container') or self.enter_market_times_container is None:
            logger.warning("_add_time_input_enter_market called but enter_market_times_container is None")
            return
            
        try:
            with self.enter_market_times_container:
                with ui.row().classes('w-full gap-2'):
                    time_input = ui.input(
                        label='Time (HH:MM)', 
                        value=initial_time,
                        placeholder='09:30'
                    ).classes('flex-grow')
                    
                    def validate_time(e):
                        try:
                            time_str = time_input.value
                            if time_str and ':' in time_str:
                                hours, minutes = time_str.split(':')
                                if len(hours) == 2 and len(minutes) == 2:
                                    int(hours), int(minutes)
                                    if 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59:
                                        time_input.props('error=false')
                                        self._refresh_time_basis_hint('enter_market')
                                        return
                            time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                        except ValueError:
                            time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                        self._refresh_time_basis_hint('enter_market')

                    time_input.on('blur', validate_time)
                    ui.button(icon='remove', on_click=lambda: self._remove_time_input_enter_market(time_input)).props('flat round').classes('ml-2')
                    
                    if not hasattr(self, 'enter_market_execution_times'):
                        self.enter_market_execution_times = []
                    self.enter_market_execution_times.append(time_input)
        except Exception as e:
            logger.error(f"Error creating enter market time input: {e}", exc_info=True)

    def _remove_time_input_enter_market(self, time_input):
        """Remove a time input field from enter market schedule."""
        if len(self.enter_market_execution_times) <= 1:
            return  # Don't remove the last time input
            
        if time_input in self.enter_market_execution_times:
            self.enter_market_execution_times.remove(time_input)
            
        parent = time_input.parent_slot.parent
        parent.delete()

    def _add_time_input_open_positions(self, initial_time=''):
        """Add a new time input field to the open positions execution times container."""
        logger.debug(f"_add_time_input_open_positions called with initial_time={initial_time}")
        
        if not hasattr(self, 'open_positions_times_container') or self.open_positions_times_container is None:
            logger.warning("_add_time_input_open_positions called but open_positions_times_container is None")
            return
            
        try:
            with self.open_positions_times_container:
                with ui.row().classes('w-full gap-2'):
                    time_input = ui.input(
                        label='Time (HH:MM)', 
                        value=initial_time,
                        placeholder='09:30'
                    ).classes('flex-grow')
                    
                    def validate_time(e):
                        try:
                            time_str = time_input.value
                            if time_str and ':' in time_str:
                                hours, minutes = time_str.split(':')
                                if len(hours) == 2 and len(minutes) == 2:
                                    int(hours), int(minutes)
                                    if 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59:
                                        time_input.props('error=false')
                                        self._refresh_time_basis_hint('open_positions')
                                        return
                            time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                        except ValueError:
                            time_input.props('error=true error-message="Invalid time format (use HH:MM)"')
                        self._refresh_time_basis_hint('open_positions')

                    time_input.on('blur', validate_time)
                    ui.button(icon='remove', on_click=lambda: self._remove_time_input_open_positions(time_input)).props('flat round').classes('ml-2')
                    
                    if not hasattr(self, 'open_positions_execution_times'):
                        self.open_positions_execution_times = []
                    self.open_positions_execution_times.append(time_input)
        except Exception as e:
            logger.error(f"Error creating open positions time input: {e}", exc_info=True)

    def _remove_time_input_open_positions(self, time_input):
        """Remove a time input field from open positions schedule."""
        if len(self.open_positions_execution_times) <= 1:
            return  # Don't remove the last time input
            
        if time_input in self.open_positions_execution_times:
            self.open_positions_execution_times.remove(time_input)
            
        parent = time_input.parent_slot.parent
        parent.delete()

    def _load_enter_market_schedule_config(self, schedule_config):
        """Load enter market schedule configuration from a JSON dict."""
        logger.info(f'_load_enter_market_schedule_config called with config: {schedule_config}')
        
        if not schedule_config:
            logger.warning('_load_enter_market_schedule_config: schedule_config is empty')
            return
        
        if not hasattr(self, 'enter_market_times_container') or self.enter_market_times_container is None:
            logger.warning('_load_enter_market_schedule_config: enter_market_times_container not available')
            return

        # Frequency (weekly vs monthly Nth-weekday)
        is_monthly = isinstance(schedule_config, dict) and schedule_config.get('frequency') == 'monthly'
        if hasattr(self, 'enter_market_frequency'):
            self.enter_market_frequency.value = 'Monthly' if is_monthly else 'Weekly'

        if is_monthly:
            if hasattr(self, 'enter_market_ordinal_select'):
                try:
                    self.enter_market_ordinal_select.value = int(schedule_config.get('ordinal', 1))
                except (TypeError, ValueError):
                    self.enter_market_ordinal_select.value = 1
            if hasattr(self, 'enter_market_weekday_select'):
                self.enter_market_weekday_select.value = str(schedule_config.get('weekday', 'monday')).lower()
        else:
            # Load days
            days = schedule_config.get('days', {})
            if hasattr(self, 'enter_market_schedule_days'):
                for day, checkbox in self.enter_market_schedule_days.items():
                    new_value = schedule_weekday_for_display(days, day)
                    checkbox.value = new_value
                    logger.debug(f'Set enter market day {day} to {new_value}')

        self._apply_schedule_frequency_visibility('enter_market')
        self._show_schedule_refusal('enter_market', schedule_config)

        # Load time basis (defaults to 'local' -- absence means legacy/unset config)
        if hasattr(self, 'enter_market_time_basis'):
            self.enter_market_time_basis.value = (
                'Market time (NYSE)' if schedule_config.get('time_basis') == 'market' else 'Local time'
            )

        # Load times
        times = schedule_config.get('times', ['09:30'])
        logger.info(f'Loading enter market times: {times}')

        # Clear existing time inputs
        if hasattr(self, 'enter_market_execution_times'):
            self.enter_market_execution_times.clear()
        self.enter_market_times_container.clear()

        # Add time inputs for each configured time
        for time_str in times:
            self._add_time_input_enter_market(time_str)
            logger.debug(f'Added enter market time input: {time_str}')

        # If no times were configured, add a default
        if not times:
            self._add_time_input_enter_market('09:30')
            logger.debug('Added default enter market time: 09:30')

        self._refresh_time_basis_hint('enter_market')

    def _load_open_positions_schedule_config(self, schedule_config):
        """Load open positions schedule configuration from a JSON dict."""
        logger.info(f'_load_open_positions_schedule_config called with config: {schedule_config}')
        
        if not schedule_config:
            logger.warning('_load_open_positions_schedule_config: schedule_config is empty')
            return
        
        if not hasattr(self, 'open_positions_times_container') or self.open_positions_times_container is None:
            logger.warning('_load_open_positions_schedule_config: open_positions_times_container not available')
            return

        # Frequency (weekly vs monthly Nth-weekday)
        is_monthly = isinstance(schedule_config, dict) and schedule_config.get('frequency') == 'monthly'
        if hasattr(self, 'open_positions_frequency'):
            self.open_positions_frequency.value = 'Monthly' if is_monthly else 'Weekly'

        if is_monthly:
            if hasattr(self, 'open_positions_ordinal_select'):
                try:
                    self.open_positions_ordinal_select.value = int(schedule_config.get('ordinal', 1))
                except (TypeError, ValueError):
                    self.open_positions_ordinal_select.value = 1
            if hasattr(self, 'open_positions_weekday_select'):
                self.open_positions_weekday_select.value = str(schedule_config.get('weekday', 'monday')).lower()
        else:
            # Load days
            days = schedule_config.get('days', {})
            if hasattr(self, 'open_positions_schedule_days'):
                for day, checkbox in self.open_positions_schedule_days.items():
                    new_value = schedule_weekday_for_display(days, day)
                    checkbox.value = new_value
                    logger.debug(f'Set open positions day {day} to {new_value}')

        self._apply_schedule_frequency_visibility('open_positions')
        self._show_schedule_refusal('open_positions', schedule_config)

        # Load time basis (defaults to 'local' -- absence means legacy/unset config)
        if hasattr(self, 'open_positions_time_basis'):
            self.open_positions_time_basis.value = (
                'Market time (NYSE)' if schedule_config.get('time_basis') == 'market' else 'Local time'
            )

        # Load times
        times = schedule_config.get('times', ['15:00'])
        logger.info(f'Loading open positions times: {times}')

        # Clear existing time inputs
        if hasattr(self, 'open_positions_execution_times'):
            self.open_positions_execution_times.clear()
        self.open_positions_times_container.clear()

        # Add time inputs for each configured time
        for time_str in times:
            self._add_time_input_open_positions(time_str)
            logger.debug(f'Added open positions time input: {time_str}')

        # If no times were configured, add defaults
        if not times:
            for time in ['09:30', '10:30', '11:30', '12:30', '13:30', '14:30', '15:30']:
                self._add_time_input_open_positions(time)
            logger.debug('Added default open positions times')

        self._refresh_time_basis_hint('open_positions')
    
    def _on_expert_type_change_dialog(self, event, expert_instance):
        """Handle expert type change in the dialog."""
        logger.debug(f'Expert type changed in dialog to: {event.value if hasattr(event, "value") else event}')
        self._update_expert_description()
        self._update_instrument_selection_options()
        self._render_expert_settings(expert_instance)
        self._update_schedule_visibility()
        self._update_risk_manager_visibility()

    def _update_schedule_visibility(self):
        """Hide execution schedule settings for live experts (LiveExpertInterface subclasses)."""
        if not hasattr(self, 'execution_schedule_section'):
            return
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        if not expert_type:
            self.execution_schedule_section.set_visibility(True)
            return
        expert_class = self._get_expert_class(expert_type)
        if expert_class is None:
            self.execution_schedule_section.set_visibility(True)
            return
        try:
            from ...core.interfaces import LiveExpertInterface
            is_live = issubclass(expert_class, LiveExpertInterface)
        except Exception:
            is_live = False
        self.execution_schedule_section.set_visibility(not is_live)
        # Hide the open-positions editor for experts that rebalance in one batch run
        self._update_open_positions_schedule_visibility()

    def _update_risk_manager_visibility(self):
        """Hide risk manager settings for experts that manage their own risk."""
        if not hasattr(self, 'risk_manager_section'):
            return
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        if not expert_type:
            self.risk_manager_section.set_visibility(True)
            return
        expert_class = self._get_expert_class(expert_type)
        if expert_class is None:
            self.risk_manager_section.set_visibility(True)
            return
        from ...core.utils import expert_uses_risk_manager
        uses_rm = expert_uses_risk_manager(expert_class)
        self.risk_manager_section.set_visibility(bool(uses_rm))
    
    def _update_instrument_selection_options(self):
        """Update instrument selection method options based on selected expert's capabilities."""
        if not hasattr(self, 'instrument_selection_method_select'):
            return
            
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        if not expert_type:
            return
            
        expert_class = self._get_expert_class(expert_type)
        if not expert_class:
            return
            
        try:
            # Get expert properties to check capabilities
            expert_properties = expert_class.get_expert_properties()
            required_method = expert_properties.get('required_instrument_selection_method')

            select_el = self.instrument_selection_method_select
            editing = getattr(self, '_instrument_method_loaded', False)
            stored = getattr(self, '_stored_instrument_method', None)
            self._select_checks_instrument = {}
            if required_method and editing and stored != required_method:
                # EDIT of an expert whose stored method differs from the one its type requires
                # (missing, NULL, or e.g. a Senate 'static' promised to stay static until an
                # operator switches it). Forcing it silently would change job ROUTING on a
                # no-edit save -- an unset method is dormant in JobManager and would be
                # ACTIVATED. Shown in error, naming both; the save is refused until picked.
                select_el.options = [required_method]
                select_el.value = None
                select_el.props(remove='disable')
                stored_text = 'no stored method' if stored is None else f'the stored method {stored!r}'
                _show_select_error('instrument_selection_method', select_el, (
                    f"{stored_text} differs from {required_method!r}, which {expert_type} "
                    f"requires -- pick {required_method!r} to switch it (this changes how its "
                    f"analysis jobs are routed)"))
                self._select_checks_instrument['instrument_selection_method'] = (
                    select_el, [required_method])
            elif required_method:
                # A NEW expert (or an edit already on it): force it and disable the dropdown.
                select_el.options = [required_method]
                select_el.value = required_method
                select_el.props('disable')
                logger.debug(f'Instrument selection forced to "{required_method}" for {expert_type}')
            else:
                # Build available options (no "expert" — only via required_instrument_selection_method);
                # plus UNSET while the edited expert has no stored method.
                options = self._instrument_method_options(["static", "dynamic", "screener"])

                current_value = self.instrument_selection_method_select.value
                self.instrument_selection_method_select.options = options
                self.instrument_selection_method_select.props(remove='disable')

                # A value this expert does not offer: on an EDIT it is the stored method, so it
                # is shown in ERROR and the save refused until one is picked (it used to be
                # reset to 'static' silently); on a new expert nothing is stored -- the form
                # goes back to the declared default.
                if current_value not in options:
                    if editing:
                        self.instrument_selection_method_select.value = None
                        _show_select_error('instrument_selection_method',
                                           self.instrument_selection_method_select, (
                            f"the stored method {current_value!r} is not offered for "
                            f"{expert_type} ({', '.join(o for o in options if o != INSTRUMENT_METHOD_UNSET)})"
                            f" -- pick one"))
                        self._select_checks_instrument['instrument_selection_method'] = (
                            self.instrument_selection_method_select, list(options))
                    else:
                        self.instrument_selection_method_select.value = _builtin_default(
                            'instrument_selection_method')

                logger.debug(f'Updated instrument selection options for {expert_type}: {options}')

        except Exception as e:
            logger.debug(f'Could not update instrument selection options: {e}')

    def _on_instrument_selection_method_change(self, event):
        """Handle instrument selection method change."""
        try:
            selection_method = event.value if hasattr(event, 'value') else event
            logger.debug(f'Instrument selection method changed to: {selection_method}')

            # Update instruments tab content, passing current expert instance so saved
            # values are loaded (instead of defaults) when the dialog opens in screener mode.
            if hasattr(self, 'instruments_content_container'):
                expert_instance = getattr(self, 'current_expert_instance', None)
                is_edit = expert_instance is not None
                self._render_instrument_content(expert_instance, is_edit)

        except Exception as e:
            logger.error(f'Error handling instrument selection method change: {e}', exc_info=True)

    def _render_instrument_content(self, expert_instance, is_edit):
        """Render instrument tab content based on current selection method."""
        if not hasattr(self, 'instruments_content_container'):
            return
        
        # Clear current content
        self.instruments_content_container.clear()
        
        # Get current selection method
        selection_method = self._effective_instrument_method()
        
        # Get expert properties to check capabilities
        expert_type = getattr(self.expert_select, 'value', None) if hasattr(self, 'expert_select') else None
        can_recommend_instruments = False
        if expert_type:
            expert_class = self._get_expert_class(expert_type)
            if expert_class:
                expert_properties = expert_class.get_expert_properties()
                can_recommend_instruments = expert_properties.get('can_recommend_instruments', False)
        
        with self.instruments_content_container:
            if selection_method == 'expert':
                if can_recommend_instruments:
                    # Expert will select instruments - show message
                    with ui.card().classes('w-full p-4 alert-banner info'):
                        with ui.row():
                            ui.icon('auto_awesome').classes('text-[#4dabf7] text-xl mr-3')
                            with ui.column():
                                ui.label('Expert-Driven Instrument Selection').classes('text-lg font-semibold text-[#4dabf7]')
                                ui.label('This expert will automatically select the instruments for analysis. No manual selection required.').classes('text-secondary-custom')
                    self.instrument_selector = None  # No manual selector needed
                else:
                    # Expert doesn't support instrument selection - fall back to static
                    with ui.card().classes('w-full p-4 alert-banner warning'):
                        with ui.row():
                            ui.icon('warning').classes('text-[#ffd93d] text-xl mr-3')
                            with ui.column():
                                ui.label('Expert Selection Not Supported').classes('text-lg font-semibold text-[#ffd93d]')
                                ui.label('This expert does not support automatic instrument selection. Using manual selection instead.').classes('text-secondary-custom')
                    self._render_static_instrument_selector(expert_instance, is_edit)
                    
            elif selection_method == 'dynamic':
                # AI-driven dynamic selection - show prompt input
                with ui.card().classes('w-full p-4 alert-banner success'):
                    with ui.row():
                        ui.icon('psychology').classes('text-[#00d4aa] text-xl mr-3')
                        with ui.column():
                            ui.label('AI-Powered Dynamic Instrument Selection').classes('text-lg font-semibold text-[#00d4aa]')
                            ui.label('Enter a prompt to let AI select instruments based on your criteria.').classes('text-secondary-custom')

                with ui.column().classes('w-full mt-4'):
                    ui.label('AI Selection Prompt:').classes('text-sm font-medium mb-2')
                    
                    # Get default prompt from AIInstrumentSelector (use fallback model for getting default prompt only)
                    from ...core.AIInstrumentSelector import AIInstrumentSelector
                    # Get model from settings or use default
                    model_for_prompt = None
                    if expert_instance:
                        # Get expert interface (not database model) to access settings
                        expert = get_expert_instance_from_id(expert_instance.id)
                        if expert:
                            model_for_prompt = expert.settings.get('dynamic_instrument_selection_model')
                    if not model_for_prompt:
                        # The DECLARED default (no second copy of it here).
                        model_for_prompt = _builtin_default('dynamic_instrument_selection_model')
                    
                    ai_selector = AIInstrumentSelector(model_string=model_for_prompt)
                    default_prompt = ai_selector.get_default_prompt()
                    
                    self.ai_prompt_textarea = ui.textarea(
                        value=default_prompt,
                        placeholder='Enter your prompt for AI instrument selection...'
                    ).classes('w-full').props('rows=6')
                    
                    with ui.row().classes('w-full justify-between mt-2'):
                        ui.button('Reset to Default', on_click=lambda: self.ai_prompt_textarea.set_value(default_prompt), icon='refresh').props('flat')
                        self.test_ai_button = ui.button('Test AI Selection', on_click=self._test_ai_selection, icon='auto_awesome').props('color=positive')

                self.instrument_selector = None  # Will be created after AI selection

            elif selection_method == 'screener':
                # Screener-based selection - show screener settings
                with ui.card().classes('w-full p-4 alert-banner info'):
                    with ui.row():
                        ui.icon('filter_list').classes('text-[#4dabf7] text-xl mr-3')
                        with ui.column():
                            ui.label('Stock Screener Instrument Selection').classes('text-lg font-semibold text-[#4dabf7]')
                            ui.label('Stocks are automatically selected using configurable screening criteria. Set a value to 0 (or None) to disable that filter.').classes('text-secondary-custom')

                self._render_screener_settings(expert_instance)
                self.instrument_selector = None

            else:  # static (default)
                self._render_static_instrument_selector(expert_instance, is_edit)

    def _render_static_instrument_selector(self, expert_instance, is_edit):
        """Render the traditional static instrument selector."""
        self.instrument_selector = InstrumentSelector(
            on_selection_change=self._on_instrument_selection_change
        )
        self.instrument_selector.render()
        
        # Load current instrument configuration if editing
        if is_edit and expert_instance:
            self._load_expert_instrument_config(expert_instance)

    def _render_screener_settings(self, expert_instance):
        """Render screener-specific settings in a compact 2-column grid."""
        from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
        MarketExpertInterface._ensure_builtin_settings()
        builtin = MarketExpertInterface._builtin_settings

        # Load current values if editing
        current_settings = {}
        if expert_instance:
            from ...core.utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance.id)
            if expert:
                current_settings = expert.settings
        tracker = self._shown_values_tracker()
        tracker.forget(getattr(self, 'screener_settings_inputs', None) or ())
        self._select_checks_screener = {}

        self.screener_settings_inputs = {}

        # Screener setting keys in display order
        screener_keys = [
            "screener_provider",
            "screener_market_cap_min", "screener_market_cap_max",
            "screener_volume_min", "screener_volume_max",
            "screener_float_min", "screener_float_max",
            "screener_price_min", "screener_price_max",
            "screener_relative_volume_min",
            "screener_price_drop_pct", "screener_price_drop_days",
            "screener_max_stocks", "screener_sort_metric",
        ]

        with self.instruments_content_container:
            with ui.column().classes('w-full mt-4'):
                for key in screener_keys:
                    meta = builtin.get(key)
                    if not meta:
                        continue

                    label_text = meta.get("description", key)
                    current_value = current_settings.get(key)
                    default_value = meta.get("default")
                    valid_values = meta.get("valid_values")
                    tooltip_text = meta.get("tooltip")

                    # 3-column grid: label / input / reset-default button
                    setting_container = ui.element('div').classes('w-full mb-2 bm-setgrid').style(
                        'display: grid; grid-template-columns: 55% 38% 7%; align-items: center; gap: 8px'
                    )
                    with setting_container:
                        # Label with tooltip
                        if tooltip_text:
                            with ui.row().classes('items-center gap-1'):
                                ui.label(label_text).classes('text-xs')
                                with ui.icon('help_outline', size='xs').classes('text-gray-500 cursor-help'):
                                    ui.tooltip(tooltip_text).style('font-size: 14px; max-width: 400px; line-height: 1.4')
                        else:
                            ui.label(label_text).classes('text-xs')

                        # Input field based on type
                        if meta["type"] == "str" and valid_values:
                            # No silent first-option fallback (see the expert-specific form).
                            select_value, select_error = select_value_for_display(
                                valid_values, resolve_setting_for_display(builtin, current_settings, key))
                            inp = ui.select(
                                options=valid_values,
                                label='',
                                value=select_value
                            ).classes('w-full').props('dense')
                            _show_select_error(key, inp, select_error)
                            self._select_checks_screener[key] = (inp, list(valid_values))
                        elif meta["type"] in ("int", "float"):
                            # As the expert-specific form: stored, else DECLARED default, else
                            # empty (refused by name on save) -- never an invented 0.
                            value = resolve_setting_for_display(builtin, current_settings, key)
                            inp = ui.input(label='', value="" if value is None
                                           else display_text(builtin, key, value)).classes('w-full').props('dense')
                        else:
                            value = current_value if current_value is not None else default_value or ""
                            if is_secret_setting(key, meta):
                                inp = _secret_input('', str(value)).classes('w-full').props('dense')
                            else:
                                inp = ui.input(label='', value=str(value)).classes('w-full').props('dense')

                        _render_reset_default_button(inp, default_value, meta)

                    self.screener_settings_inputs[key] = inp
                    if expert_instance:
                        tracker.record(key, inp.value)

                # Test Screener button + progress bar
                with ui.row().classes('w-full justify-end mt-4'):
                    self.test_screener_button = ui.button(
                        'Test Screener',
                        on_click=self._test_screener,
                        icon='filter_list'
                    ).props('color=positive')

                with ui.column().classes('w-full mt-2 gap-1') as self.screener_progress_container:
                    self.screener_progress_bar = ui.linear_progress(value=0, show_value=False).classes('w-full')
                    self.screener_progress_label = ui.label('').classes('text-xs text-grey-6')
                self.screener_progress_container.set_visibility(False)

    async def _test_screener(self):
        """Test stock screener with current (unsaved) form values."""
        progress_timer = None
        try:
            if hasattr(self, 'test_screener_button'):
                self.test_screener_button.props('loading disable')

            # Show progress bar
            progress_state = {'step': 'Starting...', 'value': 0.0}
            if hasattr(self, 'screener_progress_container'):
                self.screener_progress_bar.set_value(0)
                self.screener_progress_label.set_text('Starting...')
                self.screener_progress_container.set_visibility(True)

            def on_progress(step: str, value: float):
                progress_state['step'] = step
                progress_state['value'] = value

            def poll_progress():
                if hasattr(self, 'screener_progress_bar'):
                    self.screener_progress_bar.set_value(progress_state['value'])
                if hasattr(self, 'screener_progress_label'):
                    self.screener_progress_label.set_text(progress_state['step'])

            progress_timer = ui.timer(0.3, poll_progress)

            # Build settings dict from current form values
            settings = {}
            if hasattr(self, 'screener_settings_inputs'):
                from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
                MarketExpertInterface._ensure_builtin_settings()
                builtin = MarketExpertInterface._builtin_settings

                for key, inp in self.screener_settings_inputs.items():
                    meta = builtin.get(key, {})
                    if meta.get("type") == "int":
                        try:
                            settings[key] = int(inp.value) if inp.value else 0
                        except (ValueError, TypeError):
                            settings[key] = 0
                    elif meta.get("type") == "float":
                        try:
                            settings[key] = float(inp.value) if inp.value else 0.0
                        except (ValueError, TypeError):
                            settings[key] = 0.0
                    else:
                        settings[key] = inp.value

            from ...core.StockScreener import StockScreener
            screener = StockScreener(settings, progress_callback=on_progress)

            import asyncio
            loop = asyncio.get_event_loop()
            screen_data = await loop.run_in_executor(None, screener.screen)

            result = screen_data["results"]
            stats = screen_data.get("stats", {})

            if progress_timer:
                progress_timer.cancel()
            if hasattr(self, 'screener_progress_container'):
                self.screener_progress_container.set_visibility(False)

            if hasattr(self, 'test_screener_button'):
                self.test_screener_button.props(remove='loading disable')

            with ui.dialog() as result_dialog, ui.card().classes('w-full').style('max-width: 900px'):
                ui.label(f'Screener Results ({len(result)} stocks)').classes('text-lg font-semibold mb-2')

                # Filter summary
                candidates = stats.get('screener_candidates', 0)
                stat_items = [f'Screener: {candidates}']
                dropped_rvol = stats.get('dropped_rvol', 0)
                stat_items.append(f'RVOL: -{dropped_rvol}')
                dropped_float = stats.get('dropped_float', 0)
                stat_items.append(f'Float: -{dropped_float}')
                dropped_vol_min = stats.get('dropped_volume_min', 0)
                stat_items.append(f'Vol min: -{dropped_vol_min}')
                dropped_vol = stats.get('dropped_volume_max', 0)
                stat_items.append(f'Vol max: -{dropped_vol}')
                dropped_drop = stats.get('dropped_price_drop', 0)
                drop_checked = stats.get('price_drop_checked', 0)
                if drop_checked > 0:
                    stat_items.append(f'Price drop: -{dropped_drop}/{drop_checked} checked')
                else:
                    stat_items.append(f'Price drop: disabled')
                stat_items.append(f'Result: {len(result)}')

                ui.label(' | '.join(stat_items)).classes('text-body2 text-grey-6 mb-4')

                if result:
                    columns = [
                        {'name': 'symbol', 'label': 'Symbol', 'field': 'symbol', 'align': 'left'},
                        {'name': 'company_name', 'label': 'Company', 'field': 'company_name', 'align': 'left'},
                        {'name': 'price', 'label': 'Price', 'field': 'price', 'align': 'right'},
                        {'name': 'market_cap', 'label': 'Market Cap', 'field': 'market_cap_fmt', 'align': 'right'},
                        {'name': 'volume', 'label': 'Volume', 'field': 'volume_fmt', 'align': 'right'},
                        {'name': 'float_shares', 'label': 'Float', 'field': 'float_fmt', 'align': 'right'},
                        {'name': 'relative_volume', 'label': 'RVOL', 'field': 'rvol_fmt', 'align': 'right'},
                        {'name': 'price_drop_pct', 'label': 'Drop %', 'field': 'drop_fmt', 'align': 'right'},
                    ]

                    def fmt_number(n, suffix=''):
                        if n is None:
                            return '-'
                        if abs(n) >= 1e9:
                            return f'{n/1e9:.1f}B{suffix}'
                        if abs(n) >= 1e6:
                            return f'{n/1e6:.1f}M{suffix}'
                        if abs(n) >= 1e3:
                            return f'{n/1e3:.0f}K{suffix}'
                        return f'{n:.0f}{suffix}'

                    rows = []
                    for s in result:
                        rows.append({
                            'symbol': s.get('symbol', ''),
                            'company_name': (s.get('company_name') or '')[:30],
                            'price': f"${s.get('price', 0):.2f}" if s.get('price') else '-',
                            'market_cap_fmt': fmt_number(s.get('market_cap')),
                            'volume_fmt': fmt_number(s.get('volume')),
                            'float_fmt': fmt_number(s.get('float_shares')),
                            'rvol_fmt': f"{s.get('relative_volume', 0):.1f}x" if s.get('relative_volume') else '-',
                            'drop_fmt': f"{s.get('price_drop_pct', 0):.1f}%" if s.get('price_drop_pct') else '-',
                        })

                    ui.table(columns=columns, rows=rows).classes('w-full').props('dense')
                else:
                    ui.label('No stocks matched the filters. Try adjusting the criteria.').classes('text-body1 text-grey-6 mt-4')

                with ui.row().classes('w-full justify-end mt-4'):
                    ui.button('Close', on_click=result_dialog.close)
            result_dialog.open()

        except Exception as e:
            if progress_timer:
                progress_timer.cancel()
            if hasattr(self, 'screener_progress_container'):
                self.screener_progress_container.set_visibility(False)
            if hasattr(self, 'test_screener_button'):
                self.test_screener_button.props(remove='loading disable')
            logger.error(f'Error testing screener: {e}', exc_info=True)
            ui.notify(f'Error testing screener: {str(e)}', type='negative')

    async def _test_ai_selection(self):
        """Test AI instrument selection with current prompt."""
        try:
            prompt = self.ai_prompt_textarea.value
            if not prompt.strip():
                ui.notify('Please enter a prompt for AI selection', type='warning')
                return
            
            # Disable button and show loading state
            if hasattr(self, 'test_ai_button'):
                self.test_ai_button.props('loading disable')
            
            from ...core.AIInstrumentSelector import AIInstrumentSelector
            
            # Get the model from the dropdown (use current value even if not saved yet)
            model_string = None
            if hasattr(self, 'dynamic_instrument_selection_model_select'):
                model_string = self.dynamic_instrument_selection_model_select.value
            
            # If no model selected, get from settings or use default
            if not model_string:
                if hasattr(self, 'current_expert_instance') and self.current_expert_instance:
                    # Get expert interface (not database model) to access settings
                    expert = get_expert_instance_from_id(self.current_expert_instance.id)
                    if expert:
                        model_string = expert.settings.get('dynamic_instrument_selection_model')
                if not model_string:
                    # The DECLARED default (no second copy of it here).
                    model_string = _builtin_default('dynamic_instrument_selection_model')
            
            # Initialize with the selected model (model_string is now guaranteed to exist)
            ai_selector = AIInstrumentSelector(model_string=model_string)
            
            # Run AI selection in executor to avoid blocking the UI
            try:
                import asyncio
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, ai_selector.select_instruments, prompt)
                
                # Re-enable button
                if hasattr(self, 'test_ai_button'):
                    self.test_ai_button.props(remove='loading disable')
                
                if result:
                    with ui.dialog() as result_dialog, ui.card().classes('w-96'):
                        ui.label('AI Selection Results').classes('text-lg font-semibold mb-4')
                        ui.label(f'Selected {len(result)} instruments:').classes('mb-2')
                        
                        # Show results in a scrollable area
                        with ui.scroll_area().classes('h-48 w-full'):
                            for symbol in result:
                                ui.chip(symbol, color='green')
                        
                        with ui.row().classes('w-full justify-end mt-4'):
                            ui.button('Close', on_click=result_dialog.close)
                    result_dialog.open()
                else:
                    ui.notify('AI selection failed. Please check your OpenAI API key configuration.', type='warning')
                    
            except Exception as ai_error:
                # Re-enable button on error
                if hasattr(self, 'test_ai_button'):
                    self.test_ai_button.props(remove='loading disable')
                    
                logger.error(f'AI selection test failed: {ai_error}')
                if "openai_api_key" in str(ai_error):
                    ui.notify('OpenAI API key not configured. Please set up your API key in the application settings.', type='warning')
                else:
                    ui.notify(f'AI selection test failed: {str(ai_error)}', type='negative')
            
        except Exception as e:
            # Re-enable button on error
            if hasattr(self, 'test_ai_button'):
                self.test_ai_button.props(remove='loading disable')
                
            logger.error(f'Error testing AI selection: {e}', exc_info=True)
            ui.notify(f'Error testing AI selection: {str(e)}', type='negative')
    
    def _render_expert_settings(self, expert_instance=None):
        """Render expert-specific settings based on the selected expert type.

        A field (or the whole form) that cannot be read is shown as such and recorded in
        ``_expert_settings_load_error``, which ``_save_expert`` refuses on: a truncated or
        defaulted form must never be saved over the expert's real settings.
        """
        self._expert_settings_load_error = None
        tracker = self._shown_values_tracker()
        tracker.forget(getattr(self, '_expert_form_keys', ()))
        self._expert_form_keys = set()
        self._select_checks_expert = {}
        self.expert_settings_container.clear()
        
        expert_type = self.expert_select.value if hasattr(self, 'expert_select') else None
        if not expert_type:
            ui.label('Select an expert type to see settings').move(self.expert_settings_container)
            return
        
        expert_class = self._get_expert_class(expert_type)
        if not expert_class:
            ui.label('No settings available for this expert type').move(self.expert_settings_container)
            return
        
        try:
            # Get settings definitions (only expert-specific, not builtin)
            settings_def = expert_class.get_settings_definitions()
            current_settings = {}
            
            if expert_instance:
                expert = expert_class(expert_instance.id)
                current_settings = expert.settings  # This will include defaults for missing values
            
            self.expert_settings_inputs = {}
            
            if settings_def and len(settings_def.keys()) > 0:
                for key, meta in settings_def.items():
                    label = meta.get("description", key)
                    # Use current setting value or fall back to default
                    current_value = current_settings.get(key)
                    default_value = meta.get("default")
                    
                    # Check if setting has valid_values (dropdown)
                    valid_values = meta.get("valid_values")
                    allow_custom = meta.get("allow_custom", False)  # Check if custom values are allowed
                    help_text = meta.get("help")
                    tooltip_text = meta.get("tooltip")
                    ui_editor_type = meta.get("ui_editor_type")  # Custom UI editor type
                    
                    # 3-column grid: 55% label / 38% input / 7% reset-default button
                    setting_container = ui.element('div').classes('w-full mb-2 bm-setgrid').style(
                        'display: grid; grid-template-columns: 55% 38% 7%; align-items: center; gap: 8px'
                    )
                    with setting_container:
                        # Left column: label with optional tooltip
                        tooltip_combined = tooltip_text or help_text or ''
                        if tooltip_combined:
                            with ui.row().classes('items-center gap-1'):
                                ui.label(label).classes('text-xs')
                                with ui.icon('help_outline', size='xs').classes('text-gray-500 cursor-help'):
                                    ui.tooltip(tooltip_combined).style('font-size: 14px; max-width: 400px; line-height: 1.4')
                        else:
                            ui.label(label).classes('text-xs')
                        display_label = ""
                        
                        # Create the input field directly in the same container
                        # First check for custom ui_editor_type
                        if ui_editor_type == "ModelSelector":
                            # Use ModelSelectorInput component for model selection
                            value = current_value if current_value is not None else default_value or ""
                            # Check for required_labels in setting definition (e.g., ["websearch"])
                            required_labels = meta.get("required_labels")
                            model_selector = ModelSelectorInput(
                                label='',
                                value=value,
                                help_text=None,
                                required_labels=required_labels,
                            )
                            model_selector.render()
                            # Store the ModelSelectorInput instance for value retrieval
                            inp = model_selector
                        elif meta["type"] == "str":
                            value = current_value if current_value is not None else default_value or ""
                            if valid_values:
                                # Show as dropdown (editable if allow_custom is True)
                                if allow_custom:
                                    # Editable select - allows typing custom values
                                    # Add current value to options if not already in list to prevent ValueError
                                    options = list(valid_values)
                                    if value and value not in options:
                                        options.append(value)
                                    inp = ui.select(
                                        options=options,
                                        label=display_label,
                                        value=value,
                                        with_input=True,  # Enable text input
                                        new_value_mode='add-unique'  # Allow adding new custom values
                                    ).classes('w-full').props('use-input')  # Enable search
                                else:
                                    # Regular select - restricted to list. Never the first
                                    # option as a silent fallback: invalid / no value -> EMPTY
                                    # with an error, and the save refuses until one is picked.
                                    select_value, select_error = select_value_for_display(
                                        valid_values, resolve_setting_for_display(settings_def, current_settings, key))
                                    inp = ui.select(
                                        options=valid_values,
                                        label=display_label,
                                        value=select_value
                                    ).classes('w-full')
                                    if len(valid_values) > 10:
                                        inp.props('use-input')  # Enable search for long lists
                                    _show_select_error(key, inp, select_error)
                                    self._select_checks_expert[key] = (inp, list(valid_values))
                            elif is_secret_setting(key, meta):
                                inp = _secret_input(display_label, value).classes('w-full')
                            else:
                                inp = ui.input(label=display_label, value=value).classes('w-full')
                        elif meta["type"] == "list":
                            # Handle list-type settings
                            value = current_value if current_value is not None else default_value or []
                            if valid_values and meta.get("multiple", False):
                                # Show as multi-select dropdown
                                inp = ui.select(
                                    options=valid_values,
                                    label=display_label,
                                    value=value if isinstance(value, list) else [value] if value else [],
                                    multiple=True
                                ).classes('w-full')
                                if len(valid_values) > 10:
                                    inp.props('use-input')  # Enable search for long lists
                            else:
                                # Fallback to JSON input for list without valid_values
                                import json
                                inp = ui.input(label=display_label, value=json.dumps(value)).classes('w-full')
                        elif meta["type"] == "bool":
                            # Stored value (read through coerce_bool -- bool("false") is True),
                            # else the declared default. A bool with neither raises: a
                            # checkbox cannot show "unset", and False would be a silent guess.
                            try:
                                value = resolve_setting_for_display(settings_def, current_settings, key)
                            except ValueError as e:
                                # Unreadable stored value, or no default to show: this ONE
                                # field is shown indeterminate with the error beside it; the
                                # rest of the form still renders. Save is refused (flag).
                                logger.error(f"Expert setting '{key}' cannot be shown: {e}")
                                self._expert_settings_load_error = f"'{key}': {e}"
                                value = None
                                ui.notify(f"Expert setting '{key}' cannot be shown ({e}); it is "
                                          f"left unset and Save is refused for this dialog.",
                                          type='negative', timeout=0, close_button=True)
                            inp = ui.checkbox(text=display_label, value=value)
                        elif meta["type"] in ("int", "float"):
                            # Stored value, else the DECLARED default; neither -> an EMPTY field,
                            # which the save refuses by name. The old `default_value or 0`
                            # showed an invented 0 that a no-edit save then wrote, and an
                            # unparsable stored int was silently replaced by the default; it
                            # is now shown as stored, and the save refuses it by name.
                            value = resolve_setting_for_display(settings_def, current_settings, key)
                            inp = ui.input(label=display_label,
                                           value="" if value is None
                                           else display_text(settings_def, key, value)).classes('w-full')
                        else:
                            value = current_value if current_value is not None else default_value or ""
                            if valid_values:
                                # Show as dropdown for other types too if valid_values exist
                                if allow_custom:
                                    # Editable select for custom values
                                    # Add current value to options if not already in list to prevent ValueError
                                    options = list(valid_values)
                                    if value and value not in options:
                                        options.append(value)
                                    inp = ui.select(
                                        options=options,
                                        label=display_label,
                                        value=value,
                                        with_input=True,
                                        new_value_mode='add-unique'
                                    ).classes('w-full').props('use-input')  # Enable search
                                else:
                                    # Regular select - restricted to list (no silent first-option
                                    # fallback; see the str branch above).
                                    select_value, select_error = select_value_for_display(
                                        valid_values, resolve_setting_for_display(settings_def, current_settings, key))
                                    inp = ui.select(
                                        options=valid_values,
                                        label=display_label,
                                        value=select_value
                                    ).classes('w-full')
                                    if len(valid_values) > 10:
                                        inp.props('use-input')  # Enable search for long lists
                                    _show_select_error(key, inp, select_error)
                                    self._select_checks_expert[key] = (inp, list(valid_values))
                            else:
                                inp = ui.input(label=display_label, value=str(value)).classes('w-full')
                        
                        # Make inputs compact
                        if ui_editor_type != "ModelSelector":
                            try:
                                inp.classes('w-full', remove='flex-1')
                                inp.props('dense')
                            except Exception:
                                pass

                        # 3rd column: reset-to-default button (or placeholder)
                        _render_reset_default_button(inp, default_value, meta)

                    setting_container.move(self.expert_settings_container)
                    
                    self.expert_settings_inputs[key] = inp
                    if expert_instance:
                        # EDIT: an unedited field is never written back (a no-edit save is
                        # byte-for-byte a no-op).
                        self._expert_form_keys.add(key)
                        tracker.record(key, inp.value)
            else:
                ui.label("No expert-specific settings available.").move(self.expert_settings_container)
                
        except Exception as e:
            # The form is TRUNCATED at the failing field; saving it would write whatever
            # rendered and silently skip the rest. Recorded so _save_expert refuses.
            self._expert_settings_load_error = f'{type(e).__name__}: {e}'
            logger.error(f'Error rendering expert settings: {e}', exc_info=True)
            ui.label(f"Error loading settings: {e}. Save is refused for this dialog.") \
                .classes('text-negative').move(self.expert_settings_container)
        # The expert type may have changed: Save follows the form's CURRENT load state.
        self._refresh_save_button()
    
    def _on_expert_type_change(self, event, expert_instance):
        """Handle expert type change."""
        logger.debug(f'Expert type changed to: {event.value if hasattr(event, "value") else event}')
        self._render_expert_settings(expert_instance)
        self._update_schedule_visibility()
        self._update_risk_manager_visibility()
    
    def _get_expert_class(self, expert_type: str):
        """Get the expert class by type name."""
        from ...modules.experts import get_expert_class
        return get_expert_class(expert_type)

    def _render_actions_tab(self, expert_instance, expert_actions):
        """Render expert-specific action buttons."""
        with ui.column().classes('w-full gap-4 p-4'):
            ui.label('Expert Actions').classes('text-subtitle1')
            ui.label('Run expert-specific operations. These actions are executed immediately.').classes('text-body2 text-grey-7 mb-2')

            for action in expert_actions:
                action_name = action.get('name', '')
                label = action.get('label', action_name)
                description = action.get('description', '')
                icon = action.get('icon', 'play_arrow')
                callback_name = action.get('callback', '')

                with ui.card().classes('w-full'):
                    with ui.row().classes('w-full items-center gap-4'):
                        def make_handler(cb_name, ei_id, lbl):
                            async def handler():
                                try:
                                    from ...core.utils import get_expert_instance_from_id
                                    expert = get_expert_instance_from_id(ei_id)
                                    if expert and hasattr(expert, cb_name):
                                        result = getattr(expert, cb_name)()
                                        ui.notify(f'{lbl}: {result}', type='positive')
                                    else:
                                        ui.notify(f'Action not available', type='warning')
                                except Exception as e:
                                    ui.notify(f'Error: {e}', type='negative')
                            return handler

                        ui.button(
                            label,
                            icon=icon,
                            on_click=make_handler(callback_name, expert_instance.id, label),
                        ).props('outline')
                        ui.label(description).classes('text-body2 text-grey-7')

    def _render_import_export_tab(self, expert_instance=None):
        """Render the import/export tab for expert settings."""
        import json
        from datetime import datetime
        
        ui.label('Import / Export Expert Settings').classes('text-subtitle1 mb-4')
        ui.label('Export your expert settings to a file or import from a previously saved configuration.').classes('text-body2 mb-4')
        
        # Export section
        with ui.card().classes('w-full mb-4'):
            ui.label('Export Settings').classes('text-subtitle2 mb-4')
            
            ui.label('Select which settings to export:').classes('text-body2 mb-2')
            with ui.column().classes('w-full mb-4'):
                export_general = ui.checkbox('General Settings', value=True).classes('mb-2')
                export_expert = ui.checkbox('Expert Settings', value=True).classes('mb-2')
                export_symbols = ui.checkbox('Symbol Settings', value=True).classes('mb-2')
                export_instruments = ui.checkbox('Instruments', value=True).classes('mb-2')
            
            def export_settings_click():
                """Export expert settings to JSON file."""
                if not expert_instance:
                    ui.notify('Please save the expert first before exporting', type='warning')
                    return
                
                try:
                    import tempfile
                    import os
                    
                    export_data = {}
                    
                    # Export expert type/class
                    export_data['expert_type'] = expert_instance.expert
                    
                    # Export general settings
                    if export_general.value:
                        export_data['general'] = {
                            'alias': self.alias_input.value,
                            'user_description': self.user_description_textarea.value,
                            'enabled': self.enabled_checkbox.value,
                            'virtual_equity_pct': float(self.virtual_equity_input.value),
                            'priority': self._validated_priority(),
                        }
                    
                    # Export expert settings if editing
                    if expert_instance and (export_expert.value or export_symbols.value):
                        from ...core.utils import get_expert_instance_from_id
                        from ...core.db import get_instance
                        from ...core.models import Ruleset
                        expert = get_expert_instance_from_id(expert_instance.id)
                        if expert:
                            if export_expert.value:
                                export_data['expert_settings'] = dict(expert.settings) if hasattr(expert, 'settings') else {}
                                
                                # Export ruleset references by name instead of ID
                                if expert_instance.enter_market_ruleset_id:
                                    enter_ruleset = get_instance(Ruleset, expert_instance.enter_market_ruleset_id)
                                    export_data['enter_market_ruleset_name'] = enter_ruleset.name if enter_ruleset else None
                                else:
                                    export_data['enter_market_ruleset_name'] = None
                                
                                if expert_instance.open_positions_ruleset_id:
                                    open_ruleset = get_instance(Ruleset, expert_instance.open_positions_ruleset_id)
                                    export_data['open_positions_ruleset_name'] = open_ruleset.name if open_ruleset else None
                                else:
                                    export_data['open_positions_ruleset_name'] = None
                            
                            if export_symbols.value:
                                # Export enabled instruments/symbols
                                enabled_config = expert._get_enabled_instruments_config() if hasattr(expert, '_get_enabled_instruments_config') else {}
                                export_data['symbol_settings'] = enabled_config
                    
                    # Export instruments from selector if available
                    if export_instruments.value and hasattr(self, 'instrument_selector') and self.instrument_selector:
                        instruments_data = {}
                        if hasattr(self.instrument_selector, 'selected_instruments'):
                            for inst_id, inst_config in self.instrument_selector.selected_instruments.items():
                                instruments_data[str(inst_id)] = inst_config
                        export_data['instruments'] = instruments_data
                    
                    # Create filename with timestamp
                    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                    filename = f"expert_settings_{expert_instance.expert}_{expert_instance.id}_{timestamp}.json"
                    
                    # Create temporary file for download
                    temp_fd, temp_path = tempfile.mkstemp(suffix='.json', prefix='expert_settings_')
                    try:
                        # Write JSON data to temp file
                        json_str = json.dumps(export_data, indent=2)
                        os.write(temp_fd, json_str.encode('utf-8'))
                        os.close(temp_fd)
                        
                        # Log and notify
                        logger.info(f'Exporting expert settings: {filename}')
                        ui.notify(f'✅ Starting download: {filename}', type='positive')
                        
                        # Trigger download via browser
                        ui.download(temp_path, filename)
                        
                    except Exception as e:
                        if os.path.exists(temp_path):
                            os.unlink(temp_path)
                        raise
                
                except Exception as e:
                    logger.error(f'Error exporting expert settings: {e}', exc_info=True)
                    ui.notify(f'Error exporting settings: {str(e)}', type='negative')
            
            ui.button('Export Settings', icon='download', on_click=export_settings_click).classes('mb-4')
        
        # Import section
        with ui.card().classes('w-full mb-4'):
            ui.label('Import Settings').classes('text-subtitle2 mb-4')
            
            ui.label('Upload a previously exported JSON settings file to restore settings:').classes('text-body2 mb-2')
            
            async def handle_import_upload(e: UploadEventArguments):
                """Handle JSON file upload for settings import - updates existing expert or creates new one."""
                import asyncio
                
                try:
                    # Read the uploaded file
                    import_json_bytes = await e.file.read()
                    import_json = import_json_bytes.decode('utf-8')
                    if not import_json.strip():
                        ui.notify('Uploaded file is empty', type='warning')
                        return
                    
                    import_data = json.loads(import_json)
                    logger.info(f'Importing expert settings from file')
                    logger.info(f'Import data keys: {list(import_data.keys())}')
                    
                    # Extract data from import
                    general = import_data.get('general', {})
                    expert_settings = import_data.get('expert_settings', {})
                    expert_type = import_data.get('expert_type')
                    instruments_data = import_data.get('instruments', {})

                    # Accept a SAVED-BACKTEST expert-settings export (test platform): it names the
                    # class as ``expert`` and nests the tuned params under ``settings.expert_params``
                    # (with tp/sl alongside). Map those onto the live import fields so a backtested
                    # strategy's expert settings import directly.
                    if not expert_type:
                        expert_type = import_data.get('expert') or import_data.get('expert_class')
                    if not expert_settings:
                        _bt_settings = import_data.get('settings') or {}
                        expert_settings = dict(_bt_settings.get('expert_params') or {})

                    # THE UNIVERSE IS A SETTING, AND IT IS NOT IN expert_params.
                    #
                    # _derive_export_payload carries the screened universe in its OWN top-level
                    # `universe` block, so an import that reads only `settings.expert_params`
                    # deploys the genome onto whatever universe the live instance happened to
                    # have. That is the same defect fixed in tools/import_deploy_payload.py
                    # (parity review 2026-09-07) and never here: measured on bt1298 this path
                    # dropped EIGHT settings, `instrument_selection_method=screener` among them
                    # -- without which the expert does not screen at all and simply trades its
                    # static instrument list.
                    #
                    # The universe is part of WHAT WAS SCORED, so it wins over the run's base
                    # settings, exactly as the tool orders it. Same shared helper, not a second
                    # implementation: it also canonicalises the metric store's unprefixed names
                    # (market_cap_max -> screener_market_cap_max), whose live default is 0 = NO
                    # CEILING, which is how prod instances lost the upper bound of their cap band.
                    _universe = import_data.get('universe')
                    if _universe:
                        from ba2_common.core.deploy_parity import (
                            live_settings_from_universe, unmapped_screener_keys)
                        _universe_params = live_settings_from_universe(_universe)
                        if _universe_params:
                            expert_settings = {**expert_settings, **_universe_params}
                            logger.info(f'Applied {len(_universe_params)} setting(s) from the '
                                        f'payload universe: {sorted(_universe_params)}')
                        _stray = unmapped_screener_keys(_universe)
                        if _stray:
                            # Loud, not silent: a screener key under a name nothing reads leaves
                            # the live screener on its own default while the file looks complete.
                            logger.warning(f'Universe carries screener keys with no live setting: '
                                           f'{sorted(_stray)}')
                            ui.notify(f'⚠️ {len(_stray)} screener key(s) in the file have no live '
                                      f'setting and were NOT applied: {", ".join(sorted(_stray))}',
                                      type='warning', timeout=10000)

                    logger.info(f'Extracted expert_type: {expert_type}')

                    if not expert_type:
                        logger.error(f'Import file missing expert_type field. Available keys: {list(import_data.keys())}')
                        ui.notify('Import file missing expert_type field', type='negative')
                        return
                    
                    from ...core.models import ExpertInstance
                    from ...core.db import add_instance, get_db, update_instance
                    from sqlmodel import select
                    
                    # Determine if we're updating an existing expert or creating a new one
                    if expert_instance:
                        # Update existing expert
                        logger.info(f'Updating existing expert ID: {expert_instance.id}')
                        target_expert_id = expert_instance.id
                        
                        # Update the ExpertInstance fields
                        expert_instance.expert = expert_type
                        expert_instance.alias = general.get('alias', expert_instance.alias)
                        expert_instance.user_description = general.get('user_description', '')
                        expert_instance.enabled = False  # Always disabled for safety
                        from ...core.ExpertPriority import priority_from_settings
                        expert_instance.priority = priority_from_settings(general, current=expert_instance.priority)
                        expert_instance.virtual_equity_pct = float(general.get('virtual_equity_pct', general.get('virtual_equity', 100.0)))
                        
                        # Resolve and set rulesets by name
                        session = get_db()
                        try:
                            if 'enter_market_ruleset_name' in import_data:
                                ruleset_name = import_data['enter_market_ruleset_name']
                                from ...core.models import Ruleset
                                statement = select(Ruleset).where(Ruleset.name == ruleset_name)
                                ruleset = session.exec(statement).first()
                                if ruleset:
                                    expert_instance.enter_market_ruleset_id = ruleset.id
                                    logger.info(f'Set enter_market_ruleset to: {ruleset_name} (ID: {ruleset.id})')
                                else:
                                    expert_instance.enter_market_ruleset_id = None
                            
                            if 'open_positions_ruleset_name' in import_data:
                                ruleset_name = import_data['open_positions_ruleset_name']
                                from ...core.models import Ruleset
                                statement = select(Ruleset).where(Ruleset.name == ruleset_name)
                                ruleset = session.exec(statement).first()
                                if ruleset:
                                    expert_instance.open_positions_ruleset_id = ruleset.id
                                    logger.info(f'Set open_positions_ruleset to: {ruleset_name} (ID: {ruleset.id})')
                                else:
                                    expert_instance.open_positions_ruleset_id = None
                        finally:
                            session.close()
                        
                        # Update in database
                        update_instance(expert_instance)
                        logger.info(f'Updated expert instance ID: {target_expert_id}')
                        
                    else:
                        # Create new expert
                        logger.info(f'Creating new expert')
                        account_id = 1  # Default account
                        
                        from ...core.ExpertPriority import priority_from_settings
                        new_expert_instance = ExpertInstance(
                            priority=priority_from_settings(general),
                            account_id=account_id,
                            expert=expert_type,
                            alias=general.get('alias', 'Imported Expert'),
                            user_description=general.get('user_description', ''),
                            enabled=False,  # Always disabled for imported experts for safety
                            # virtual_equity_pct is the real field; the old name
                            # was dropped, so imported experts silently fell back
                            # to the column default instead of the imported value.
                            virtual_equity_pct=general.get('virtual_equity_pct',
                                                           general.get('virtual_equity', 100.0))
                        )
                        
                        # Resolve and set rulesets by name
                        session = get_db()
                        try:
                            if 'enter_market_ruleset_name' in import_data:
                                ruleset_name = import_data['enter_market_ruleset_name']
                                from ...core.models import Ruleset
                                statement = select(Ruleset).where(Ruleset.name == ruleset_name)
                                ruleset = session.exec(statement).first()
                                if ruleset:
                                    new_expert_instance.enter_market_ruleset_id = ruleset.id
                                    logger.info(f'Set enter_market_ruleset to: {ruleset_name} (ID: {ruleset.id})')
                            
                            if 'open_positions_ruleset_name' in import_data:
                                ruleset_name = import_data['open_positions_ruleset_name']
                                from ...core.models import Ruleset
                                statement = select(Ruleset).where(Ruleset.name == ruleset_name)
                                ruleset = session.exec(statement).first()
                                if ruleset:
                                    new_expert_instance.open_positions_ruleset_id = ruleset.id
                                    logger.info(f'Set open_positions_ruleset to: {ruleset_name} (ID: {ruleset.id})')
                        finally:
                            session.close()
                        
                        # Save to database
                        target_expert_id = add_instance(new_expert_instance)
                        logger.info(f'Created new expert instance with ID: {target_expert_id}')
                    
                    # Now load the expert and apply all settings
                    from ...core.utils import get_expert_instance_from_id
                    expert = get_expert_instance_from_id(target_expert_id)
                    
                    if expert:
                        # Wipe any settings already on this instance BEFORE applying the import.
                        # Otherwise a key the import payload doesn't mention (e.g. risk_manager_mode,
                        # which is only ever a GA-optimized gene sometimes) silently keeps whatever
                        # stale value the instance had from a PRIOR deploy instead of reverting to
                        # the class default - this is exactly how instance 6 ended up on "smart" RM
                        # mode despite the validating backtest never having set it.
                        #
                        # ONLY WHEN THE FILE ACTUALLY CARRIES SETTINGS. The reset was
                        # unconditional, and the export dialog lets you untick "Expert Settings" --
                        # so importing such a file wiped every setting on a live expert and wrote
                        # NOTHING back, leaving it on class defaults. That is not a subtle
                        # difference: allow_automated_trade_opening defaults False (the expert
                        # silently stops placing trades) and use_atr_stop defaults True (its stops
                        # resize). A file that says nothing about settings must CHANGE nothing
                        # about settings.
                        if expert_settings:
                            expert.reset_settings()
                        else:
                            logger.warning(
                                f'Import for expert {target_expert_id} carries no expert_settings; '
                                f'leaving its existing settings untouched rather than clearing them')
                            ui.notify('This file carries no expert settings — existing settings '
                                      'were left as they are', type='warning', timeout=8000)

                        # Save all expert settings
                        for setting_key, setting_value in expert_settings.items():
                            try:
                                expert.save_setting(setting_key, setting_value)
                                logger.debug(f'Imported setting: {setting_key}')
                            except Exception as e:
                                logger.warning(f'Could not import setting {setting_key}: {e}')
                        
                        # Save instruments
                        if instruments_data:
                            # Convert instrument IDs back to symbols and create enabled_instruments config
                            session = get_db()
                            try:
                                from ...core.models import Instrument
                                enabled_instruments = {}
                                for inst_id_str, inst_config in instruments_data.items():
                                    try:
                                        inst_id = int(inst_id_str)
                                        statement = select(Instrument).where(Instrument.id == inst_id)
                                        instrument = session.exec(statement).first()
                                        if instrument and inst_config.get('enabled', False):
                                            enabled_instruments[instrument.name] = {
                                                'weight': inst_config.get('weight', 100.0)
                                            }
                                    except ValueError:
                                        logger.warning(f'Invalid instrument ID: {inst_id_str}')
                                
                                if enabled_instruments:
                                    expert.set_enabled_instruments(enabled_instruments)
                                    logger.info(f'Set {len(enabled_instruments)} enabled instruments')
                            finally:
                                session.close()
                        
                        logger.info(f'Successfully configured expert from import')
                    
                    # Close current dialog
                    self.dialog.close()
                    
                    # Refresh the experts table
                    if hasattr(self, 'table') and self.table:
                        self._load_experts()
                    
                    # Reopen edit dialog for the expert
                    from ...core.models import ExpertInstance
                    from ...core.db import get_db
                    from sqlmodel import select
                    session = get_db()
                    try:
                        statement = select(ExpertInstance).where(ExpertInstance.id == target_expert_id)
                        target_instance = session.exec(statement).first()
                        if target_instance:
                            action = "updated" if expert_instance else "created"
                            ui.notify(f'✅ Expert "{general.get("alias", "Imported Expert")}" {action} successfully! Opening for review...', type='positive')
                            # Small delay to allow dialog to close and table to refresh
                            await asyncio.sleep(0.5)
                            self.show_dialog(target_instance)
                        else:
                            ui.notify(f'✅ Expert saved but could not reopen for editing', type='warning')
                    finally:
                        session.close()
                    
                except json.JSONDecodeError as e:
                    logger.error(f'Invalid JSON format: {e}')
                    ui.notify(f'Invalid JSON format: {str(e)}', type='negative')
                except Exception as e:
                    logger.error(f'Error importing expert settings: {e}', exc_info=True)
                    ui.notify(f'Error importing settings: {str(e)}', type='negative')
            
            ui.upload(
                label='Upload Settings (.json)',
                on_upload=handle_import_upload,
                max_files=1,
                auto_upload=True
            ).classes('w-full')
    
    def _on_instrument_selection_change(self, selected_instruments):
        """Handle instrument selection changes."""
        logger.debug(f'Instrument selection changed: {len(selected_instruments)} instruments selected')
    
    # ----------------------------------------------------------------- market-condition profile
    def _market_condition_profile_options(self) -> list:
        """The multi-select's options: every profile registered in THIS build.

        Read from the interface's own settings definition rather than from the registry, so the
        dialog and the setting can never offer different lists. The definition's ``""`` (off)
        choice is NOT an option here: in a multi-select, "off" is simply nothing selected.
        """
        from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface

        MarketExpertInterface._ensure_builtin_settings()
        return [v for v in MarketExpertInterface._builtin_settings[
            MARKET_CONDITION_PROFILE_SETTING]["valid_values"] if v != MARKET_CONDITION_PROFILE_OFF]

    @staticmethod
    def _split_market_condition_profile(value) -> list:
        """The profile names in a stored setting value, in stored order, blanks dropped.

        Deliberately NOT ``parse_profile_setting``: the dialog must SHOW whatever is stored --
        including a name this build no longer registers -- so the operator can see and fix it.
        Validation stays where it belongs: the save guard (``_refuse_unserved_market_gates``)
        and every runtime reader parse the saved string strictly.
        """
        if value is None:
            return []
        return [t for t in (part.strip() for part in str(value).split(",")) if t]

    def _fill_market_condition_profile(self, value) -> None:
        """Show a stored value -- one profile, several (comma list), or none.

        A profile this build no longer registers is ADDED to the options rather than dropped: a
        select that silently lost it would show a different gating than the stored one, and the
        save path writes back exactly what is shown.
        """
        names = self._split_market_condition_profile(value)
        options = self._market_condition_profile_options()
        extra = [n for n in names if n not in options]
        if extra:
            options = [*options, *extra]
            self.market_condition_profile_select.options = options
        self.market_condition_profile_select.value = names

    def _market_condition_profile_value(self) -> str:
        """The setting value for what is selected: a comma list, ``''`` when nothing is.

        Joined in OPTION order (registered profiles first, then any preserved unknown name), not
        in click order, so the same selection always saves the same string -- the form the
        launcher and the deploy payloads write (``ohlcv-v1,ta-structure-v1``).
        """
        if not hasattr(self, 'market_condition_profile_select'):
            return MARKET_CONDITION_PROFILE_OFF
        selected = self.market_condition_profile_select.value
        if selected is None or selected == MARKET_CONDITION_PROFILE_OFF:
            return MARKET_CONDITION_PROFILE_OFF
        if isinstance(selected, str):
            # A single string can only come from a caller that set the widget directly; treat
            # it as the stored comma form rather than guessing.
            selected = self._split_market_condition_profile(selected)
        chosen = set(selected)
        options = list(self.market_condition_profile_select.options or [])
        ordered = [o for o in options if o in chosen]
        ordered += [s for s in selected if s not in options and s not in ordered]
        return ','.join(ordered)

    def _market_condition_profile_savable(self) -> bool:
        """Whether this dialog may WRITE the profile setting.

        False when the widget is absent, and when editing an instance whose stored value could
        not be read: the select then shows its constructor default, and saving that would clear
        a gated expert's profile because of an unrelated read failure.
        """
        return (hasattr(self, 'market_condition_profile_select')
                and getattr(self, '_market_condition_profile_loaded', False))

    def _effective_market_condition_profile(self, expert_instance_id) -> str:
        """The profile setting the SAVED instance will end up with.

        The widget's value when this dialog is going to write it; otherwise the value already
        stored, because the save is about to skip that write and leave the stored one standing.
        If neither can be established the combination cannot be judged at all -- and a save that
        repoints a ruleset must not proceed unjudged -- so this raises.
        """
        if self._market_condition_profile_savable():
            return self._market_condition_profile_value()
        try:
            expert = get_expert_instance_from_id(expert_instance_id)
            if expert is None:
                raise ValueError(f'no live expert instance for id {expert_instance_id}')
            return str(expert.settings.get(MARKET_CONDITION_PROFILE_SETTING) or
                       MARKET_CONDITION_PROFILE_OFF)
        except Exception as e:
            raise ValueError(
                f'cannot verify the market-condition gates: '
                f'{MARKET_CONDITION_PROFILE_SETTING} for expert instance '
                f'{expert_instance_id} could not be read ({e}), and this save changes the '
                f'ruleset assignment. Fix the instance (or reopen the dialog) before saving.') from e

    def _refuse_unserved_market_gates(self, enter_market_ruleset_id, open_positions_ruleset_id,
                                      expert_instance_id=None) -> None:
        """Refuse a (ruleset, profile setting) combination the live platform cannot run.

        THE FAILURE THIS PREVENTS. The gates and the data that feeds them are two halves of one
        strategy held in two places: the enter-market RULESET carries the leaves, the expert
        SETTING says which profile is served. Saved apart -- a gated ruleset assigned while the
        profile is still empty, or a profile cleared under a gated ruleset -- the instance comes
        up enabled, scheduled and correct-looking, and every gated entry is refused for ever:
        indistinguishable from a strategy that found no setup.

        BOTH DOORS. The open-positions slot may carry a market leaf only on a rule that CLOSES,
        REDUCES or ADJUSTS TP/SL (plan 2026-09-24 Task B2): on the exit pass a failed read is
        unknown and the rule does not fire, which is safe for those actions and for no other
        (``assert_market_rule_actions_live``). Checked FIRST, whatever the profile says. The
        deploy importer gets that refusal from ``trade_rules_to_live_export``; this dialog can
        attach an EXISTING gated ruleset to that slot without converting anything, so it needs its
        own. An exit leaf must ALSO be served by the profile setting, exactly like an entry leaf:
        unserved, it reads unknown for ever and the exit it guards silently never happens.

        Raises ValueError, which ``_save_expert``'s handler turns into a red notification naming
        the leaf, the field and the setting.

        The check itself is services.experts.check_market_gates, shared with the management API.
        """
        from ...services.experts import check_market_gates

        check_market_gates(enter_market_ruleset_id, open_positions_ruleset_id,
                           lambda: self._effective_market_condition_profile(expert_instance_id))

    def _validated_priority(self):
        from ...core.ExpertPriority import validate_expert_priority
        return validate_expert_priority(self.priority_input.value)

    # ------------------------------------------------------------ a no-edit save is a no-op
    def _shown_values_tracker(self) -> ShownValues:
        tracker = getattr(self, '_shown_values', None)
        if tracker is None:
            tracker = self._shown_values = ShownValues()
        return tracker

    def _save_unless_unedited(self, expert, key, control_value, value, setting_type) -> bool:
        """Write ``key`` -- unless its control still shows what it was filled with (stored value
        or declared default, see ShownValues): a no-edit save is byte-for-byte a no-op.
        Returns whether it wrote."""
        if self._shown_values_tracker().unedited(key, control_value):
            logger.debug(f'Not writing {key}: not edited')
            return False
        expert.save_setting(key, value, setting_type=setting_type)
        return True

    def _dialog_load_error(self):
        """Why this dialog's form does not hold the expert's real settings; None when it does."""
        return (getattr(self, '_general_settings_load_error', None)
                or getattr(self, '_expert_settings_load_error', None)
                or getattr(self, '_instrument_selection_load_error', None))

    def _refresh_save_button(self):
        """Enable/disable Save from the CURRENT load state. Re-run whenever a part of the form is
        re-rendered (an expert-type change re-renders the expert-specific form), not decided
        once when the dialog opens."""
        self._save_button_disabled = bool(self._dialog_load_error())
        button = getattr(self, '_save_button', None)
        if button is None:
            return
        if self._save_button_disabled:
            button.disable()
        else:
            button.enable()

    # ------------------------------------------------------------ instrument selection method
    def _instrument_method_options(self, methods: list):
        """The select's options: ``methods``, plus the UNSET entry while this expert has no
        stored method (then a dict value -> label, as the select accepts)."""
        if not getattr(self, '_instrument_method_unset', False):
            return list(methods)
        default = _builtin_default('instrument_selection_method')
        options = {INSTRUMENT_METHOD_UNSET: f"(unset -- the declared default '{default}' applies)"}
        options.update({m: m for m in methods})
        return options

    def _effective_instrument_method(self) -> str:
        """The method the instruments tab renders and saves by: the select's value, or the
        DECLARED default while it shows unset (which is what the runtime applies)."""
        value = getattr(getattr(self, 'instrument_selection_method_select', None), 'value', None)
        if value in (None, '', INSTRUMENT_METHOD_UNSET):
            return _builtin_default('instrument_selection_method')
        return value

    def _load_instrument_selection_method(self, expert_instance):
        """Fill the method select for an EDIT.

        No stored method (no row, or a NULL row) is shown as UNSET and saved as nothing: an
        explicit 'static' would force FactorRanker's static universe where unset defers to its
        universe_source. A failed read used to set 'static' at DEBUG level, and the save wrote
        it back -- a no-edit save switched a screener expert to static. It is now recorded,
        shown, Save is disabled and _save_expert refuses.
        """
        key = 'instrument_selection_method'
        self._instrument_selection_load_error = None
        self._instrument_method_unset = False
        self._instrument_method_loaded = False
        self._stored_instrument_method = None
        select_el = self.instrument_selection_method_select
        try:
            from ...core.utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance.id)
            if expert is None:
                raise ValueError(f'no live expert instance for id {expert_instance.id}')
            shown = resolve_setting_for_display(
                type(expert).get_merged_settings_definitions(), expert.settings, key)
            if (not has_stored_value(expert.settings, key)
                    or key in _null_setting_keys(ExpertSetting, 'instance_id', expert_instance.id)):
                self._instrument_method_unset = True
                select_el.options = self._instrument_method_options(
                    [o for o in (select_el.options or []) if o != INSTRUMENT_METHOD_UNSET])
                shown = INSTRUMENT_METHOD_UNSET
            else:
                self._stored_instrument_method = shown
            select_el.value = shown
            self._shown_values_tracker().record(key, select_el.value)
            self._instrument_method_loaded = True
        except Exception as e:
            self._instrument_selection_load_error = f'{type(e).__name__}: {e}'
            logger.error(f'Could not load instrument_selection_method for expert '
                         f'{expert_instance.id}: {e}. Saving this dialog is refused.',
                         exc_info=True)
            ui.notify(f'Could not load the instrument selection method of expert '
                      f'{expert_instance.id} ({self._instrument_selection_load_error}). '
                      f'Save is disabled for this dialog.',
                      type='negative', timeout=0, close_button=True)

    def _unpicked_selects(self) -> list:
        """Dropdowns (general tab, expert-specific form, screener form when the method is
        screener) that do not hold one of their options -- refused by name."""
        checks = dict(getattr(self, '_select_checks_general', None) or {})
        checks.update(getattr(self, '_select_checks_expert', None) or {})
        checks.update(getattr(self, '_select_checks_instrument', None) or {})
        if self._effective_instrument_method() == 'screener':
            checks.update(getattr(self, '_select_checks_screener', None) or {})
        return unpicked_selects(checks)

    #: The builtin permission checkboxes and the setting each one writes.
    _BUILTIN_BOOL_CONTROLS = {
        'enable_buy': 'enable_buy_checkbox',
        'enable_sell': 'enable_sell_checkbox',
        'allow_automated_trade_opening': 'allow_automated_trade_opening_checkbox',
        'allow_automated_trade_modification': 'allow_automated_trade_modification_checkbox',
        'allow_fractional_shares': 'allow_fractional_shares_checkbox',
    }

    def _unset_bool_controls(self) -> list:
        """Bool settings whose control holds None -- a save must refuse them by name.

        The loader resolves every checkbox from its declared default, so this should never
        fire; it is here so that if something regresses the operator is told WHICH setting,
        before anything is written, instead of a coerce_bool stack trace halfway through the
        save. Never coerced to False: that would be a silent guess at a trading permission.
        """
        values = {key: getattr(self, attr).value
                  for key, attr in self._BUILTIN_BOOL_CONTROLS.items() if hasattr(self, attr)}
        definitions = {key: {'type': 'bool'} for key in values}
        expert_inputs = getattr(self, 'expert_settings_inputs', None) or {}
        if expert_inputs:
            expert_class = self._get_expert_class(self.expert_select.value)
            if expert_class:
                expert_defs = expert_class.get_settings_definitions()
                for key, inp in expert_inputs.items():
                    if expert_defs.get(key, {}).get('type') == 'bool':
                        values[key] = inp.value
                        definitions[key] = expert_defs[key]
        return unset_bool_settings(values, definitions)

    #: The builtin numeric fields: setting -> (widget attribute, int|float).
    _BUILTIN_NUMERIC_CONTROLS = {
        'max_virtual_equity_per_instrument_percent': ('max_virtual_equity_per_instrument_input', float),
        'min_available_balance_pct': ('min_available_balance_pct_input', float),
        'risk_per_trade_pct': ('risk_per_trade_pct_input', float),
        'atr_multiplier': ('atr_multiplier_input', float),
        'atr_period': ('atr_period_input', int),
        'min_stop_loss_pct': ('min_stop_loss_pct_input', float),
        'smart_risk_manager_max_iterations': ('smart_risk_manager_max_iterations_input', int),
        'smart_risk_manager_analysis_window_hours': ('smart_risk_manager_analysis_window_hours_input', int),
    }

    def _numeric_settings_to_save(self) -> dict:
        """Every numeric field this dialog saves, resolved: setting key -> int/float.

        A cleared field saves the DECLARED default (never a literal in this file -- the old
        `or 10.0` / `else 10` / `else 0` fallbacks had drifted from the declarations and
        swallowed parse errors). Raises NumericSettingNotSavable, naming the setting, for an
        unparsable value or an empty field with no declared default.
        """
        expert_class = self._get_expert_class(self.expert_select.value)
        if not expert_class:
            return {}
        definitions = expert_class.get_merged_settings_definitions()
        fields = {}   # key -> (raw value, kind)
        for key, (attr, kind) in self._BUILTIN_NUMERIC_CONTROLS.items():
            if hasattr(self, attr):
                fields[key] = (getattr(self, attr).value, kind)
        expert_defs = expert_class.get_settings_definitions()
        for key, inp in (getattr(self, 'expert_settings_inputs', None) or {}).items():
            meta = expert_defs.get(key, {})
            if (key != 'instrument_selection_method' and meta.get('ui_editor_type') != 'ModelSelector'
                    and meta.get('type') in ('int', 'float')):
                fields[key] = (inp.value, int if meta['type'] == 'int' else float)
        if self._effective_instrument_method() == 'screener':
            for key, inp in (getattr(self, 'screener_settings_inputs', None) or {}).items():
                kind = definitions.get(key, {}).get('type')
                if kind in ('int', 'float'):
                    fields[key] = (inp.value, int if kind == 'int' else float)
        return {key: numeric_setting_for_save(definitions, key, raw, kind)
                for key, (raw, kind) in fields.items()}

    def _save_expert(self, expert_instance=None):
        """Save the expert instance."""
        # A dialog whose stored settings could not be loaded is showing new-expert defaults;
        # saving it would write those over the real settings. Refused, before any write.
        load_error = (getattr(self, '_general_settings_load_error', None)
                      or getattr(self, '_expert_settings_load_error', None)
                      or getattr(self, '_instrument_selection_load_error', None))
        if load_error:
            message = (f"Not saved: this expert's settings could not be loaded ({load_error}), "
                       f"so the form shows defaults, not its real settings. Close the dialog "
                       f"and reopen it; see the log.")
            logger.error(f'Refused to save expert: {message}')
            ui.notify(message, type='negative', timeout=15000)
            return
        try:
            self._numeric_settings_to_save()
        except NumericSettingNotSavable as e:
            message = f'Not saved: {e}'
            logger.error(f'Refused to save expert: {message}')
            ui.notify(message, type='negative', timeout=10000)
            return
        unset = self._unset_bool_controls()
        if unset:
            message = unset_bool_message(unset)
            logger.error(f'Refused to save expert: {message}')
            ui.notify(message, type='negative', timeout=10000)
            return
        unpicked = self._unpicked_selects()
        if unpicked:
            message = unpicked_selects_message(unpicked)
            logger.error(f'Refused to save expert: {message}')
            ui.notify(message, type='negative', timeout=10000)
            return
        try:
            is_edit = expert_instance is not None
            
            # Get account ID from the selected account string
            account_id = self._get_account_id_from_display_string(self.account_select.value)
            if not account_id:
                ui.notify('Please select a valid trading account', type='negative')
                return
            
            if is_edit:
                # Update existing instance
                expert_instance.expert = self.expert_select.value
                expert_instance.alias = self.alias_input.value or None
                expert_instance.user_description = self.user_description_textarea.value or None
                expert_instance.enabled = self.enabled_checkbox.value
                expert_instance.priority = self._validated_priority()
                expert_instance.virtual_equity_pct = float(self.virtual_equity_input.value)
                expert_instance.account_id = account_id
                
                # Apply imported ruleset mappings if available
                if hasattr(self, '_imported_enter_market_ruleset_name') and self._imported_enter_market_ruleset_name is not None:
                    ruleset_id = self._get_ruleset_id_by_name(self._imported_enter_market_ruleset_name)
                    if ruleset_id:
                        expert_instance.enter_market_ruleset_id = ruleset_id
                        logger.info(f'Mapped imported enter_market ruleset "{self._imported_enter_market_ruleset_name}" to ID {ruleset_id}')
                    else:
                        logger.warning(f'Could not find ruleset with name "{self._imported_enter_market_ruleset_name}" for enter_market_ruleset')
                        expert_instance.enter_market_ruleset_id = None
                    self._imported_enter_market_ruleset_name = None
                elif hasattr(self, 'enter_market_ruleset_select') and hasattr(self, 'enter_market_ruleset_map'):
                    # Use normal UI selection
                    selected_display_name = self.enter_market_ruleset_select.value
                    expert_instance.enter_market_ruleset_id = self.enter_market_ruleset_map.get(selected_display_name)
                
                if hasattr(self, '_imported_open_positions_ruleset_name') and self._imported_open_positions_ruleset_name is not None:
                    ruleset_id = self._get_ruleset_id_by_name(self._imported_open_positions_ruleset_name)
                    if ruleset_id:
                        expert_instance.open_positions_ruleset_id = ruleset_id
                        logger.info(f'Mapped imported open_positions ruleset "{self._imported_open_positions_ruleset_name}" to ID {ruleset_id}')
                    else:
                        logger.warning(f'Could not find ruleset with name "{self._imported_open_positions_ruleset_name}" for open_positions_ruleset')
                        expert_instance.open_positions_ruleset_id = None
                    self._imported_open_positions_ruleset_name = None
                elif hasattr(self, 'open_positions_ruleset_select') and hasattr(self, 'open_positions_ruleset_map'):
                    # Use normal UI selection
                    selected_display_name = self.open_positions_ruleset_select.value
                    expert_instance.open_positions_ruleset_id = self.open_positions_ruleset_map.get(selected_display_name)
                
                # BEFORE the first write: a gated enter-market ruleset needs a profile setting
                # that serves its leaves, and the open-positions slot may carry none at all.
                # Nothing has been persisted yet (the assignments above are on a detached row),
                # so a refusal here leaves the instance untouched.
                self._refuse_unserved_market_gates(expert_instance.enter_market_ruleset_id,
                                                   expert_instance.open_positions_ruleset_id,
                                                   expert_instance.id)

                update_instance(expert_instance)
                logger.info(f"Updated expert instance: {expert_instance.id}")
                
                expert_id = expert_instance.id
            else:
                # Create new instance
                enter_market_id = None
                open_positions_id = None
                
                # Check for imported ruleset mappings first
                if hasattr(self, '_imported_enter_market_ruleset_name') and self._imported_enter_market_ruleset_name is not None:
                    enter_market_id = self._get_ruleset_id_by_name(self._imported_enter_market_ruleset_name)
                    if enter_market_id:
                        logger.info(f'Mapped imported enter_market ruleset "{self._imported_enter_market_ruleset_name}" to ID {enter_market_id}')
                    else:
                        logger.warning(f'Could not find ruleset with name "{self._imported_enter_market_ruleset_name}" for enter_market_ruleset')
                    self._imported_enter_market_ruleset_name = None
                elif hasattr(self, 'enter_market_ruleset_select') and hasattr(self, 'enter_market_ruleset_map'):
                    selected_display_name = self.enter_market_ruleset_select.value
                    enter_market_id = self.enter_market_ruleset_map.get(selected_display_name)
                
                if hasattr(self, '_imported_open_positions_ruleset_name') and self._imported_open_positions_ruleset_name is not None:
                    open_positions_id = self._get_ruleset_id_by_name(self._imported_open_positions_ruleset_name)
                    if open_positions_id:
                        logger.info(f'Mapped imported open_positions ruleset "{self._imported_open_positions_ruleset_name}" to ID {open_positions_id}')
                    else:
                        logger.warning(f'Could not find ruleset with name "{self._imported_open_positions_ruleset_name}" for open_positions_ruleset')
                    self._imported_open_positions_ruleset_name = None
                elif hasattr(self, 'open_positions_ruleset_select') and hasattr(self, 'open_positions_ruleset_map'):
                    selected_display_name = self.open_positions_ruleset_select.value
                    open_positions_id = self.open_positions_ruleset_map.get(selected_display_name)
                
                # Same refusal as the edit branch, before the row exists. No instance id: there
                # is nothing stored to fall back to, and the widget is what will be written.
                self._refuse_unserved_market_gates(enter_market_id, open_positions_id)

                new_instance = ExpertInstance(
                    expert=self.expert_select.value,
                    alias=self.alias_input.value or None,
                    user_description=self.user_description_textarea.value or None,
                    enabled=self.enabled_checkbox.value,
                    priority=self._validated_priority(),
                    virtual_equity_pct=float(self.virtual_equity_input.value),
                    account_id=account_id,
                    enter_market_ruleset_id=enter_market_id,
                    open_positions_ruleset_id=open_positions_id
                )
                
                expert_id = add_instance(new_instance)
                logger.info(f"Created new expert instance: {expert_id}")
            
            # Save expert-specific settings
            self._save_expert_settings(expert_id)
            
            # Check if instruments are properly configured based on selection method
            selection_method = self._effective_instrument_method()
            has_instruments = False
            
            if selection_method == 'static':
                # Static method - check if instruments are selected
                if self.instrument_selector:
                    selected_instruments = self.instrument_selector.get_selected_instruments()
                    has_instruments = len(selected_instruments) > 0
            elif selection_method == 'dynamic':
                # Dynamic method - instruments are selected by AI, always considered configured
                has_instruments = True
            elif selection_method == 'expert':
                # Expert method - instruments are selected by expert logic, always considered configured
                expert_class = self._get_expert_class(self.expert_select.value)
                if expert_class:
                    expert_properties = expert_class.get_expert_properties()
                    can_recommend = expert_properties.get('can_recommend_instruments', False)
                    has_instruments = can_recommend
            elif selection_method == 'screener':
                # Screener mode - always considered configured
                has_instruments = True

            # Save instrument configuration
            self._save_instrument_configuration(expert_id)
            
            self.dialog.close()
            self._update_table_rows()
            
            # Show success notification with warning if no instruments
            if has_instruments:
                ui.notify('Expert saved successfully!', type='positive')
            else:
                ui.notify('Expert saved successfully! ⚠️ Warning: No instruments enabled. This expert will not analyze any symbols.', 
                         type='warning', timeout=5000)
            
        except Exception as e:
            logger.error(f"Error saving expert: {e}", exc_info=True)
            ui.notify(f"Error saving expert: {e}", type='negative')
    
    def _save_expert_settings(self, expert_id):
        """Save expert-specific settings and general settings."""
        expert_class = self._get_expert_class(self.expert_select.value)
        if not expert_class:
            return
        
        expert = expert_class(expert_id)
        
        # Apply imported expert settings if available
        if hasattr(self, '_imported_expert_settings') and self._imported_expert_settings:
            for setting_key, setting_value in self._imported_expert_settings.items():
                try:
                    expert.save_setting(setting_key, setting_value)
                    logger.debug(f'Imported expert setting: {setting_key}')
                except Exception as e:
                    logger.warning(f'Could not import setting {setting_key}: {e}')
            # Clear imported settings after applying
            self._imported_expert_settings = None
        
        # Apply imported symbol settings if available
        if hasattr(self, '_imported_symbol_settings') and self._imported_symbol_settings:
            try:
                expert.save_setting('enabled_instruments', self._imported_symbol_settings, setting_type="json")
                logger.debug(f'Imported symbol settings')
            except Exception as e:
                logger.warning(f'Could not import symbol settings: {e}')
            # Clear imported settings after applying
            self._imported_symbol_settings = None
        
        # Clear imported instrument configs after saving (they'll be saved via instrument selector)
        if hasattr(self, '_imported_instrument_configs') and self._imported_instrument_configs:
            self._imported_instrument_configs = None
            logger.debug('Cleared imported instrument configs')
        
        # Save general settings (schedules and trading permissions)
        if hasattr(self, 'enter_market_schedule_days') and hasattr(self, 'enter_market_execution_times'):
            schedule_config = self._get_enter_market_schedule_config()
            self._save_unless_unedited(expert, 'execution_schedule_enter_market', schedule_config,
                                               schedule_config, "json")
            logger.debug(f'Saved execution_schedule_enter_market: {schedule_config}')
        
        if hasattr(self, 'open_positions_schedule_days') and hasattr(self, 'open_positions_execution_times'):
            schedule_config_open = self._get_open_positions_schedule_config()
            self._save_unless_unedited(expert, 'execution_schedule_open_positions', schedule_config_open,
                                               schedule_config_open, "json")
            logger.debug(f'Saved execution_schedule_open_positions: {schedule_config_open}')
        
        if (hasattr(self, 'enable_buy_checkbox') and hasattr(self, 'enable_sell_checkbox') and 
            hasattr(self, 'allow_automated_trade_opening_checkbox') and hasattr(self, 'allow_automated_trade_modification_checkbox')):
            for key, attr in self._BUILTIN_BOOL_CONTROLS.items():
                if not hasattr(self, attr):
                    continue
                value = getattr(self, attr).value
                self._save_unless_unedited(expert, key, value, value, "bool")
            logger.debug(f'Saved trading permissions: buy={self.enable_buy_checkbox.value}, sell={self.enable_sell_checkbox.value}, auto_open={self.allow_automated_trade_opening_checkbox.value}, auto_modify={self.allow_automated_trade_modification_checkbox.value}')
        
        # Numeric fields: resolved by _numeric_settings_to_save (a cleared field saves the
        # DECLARED default; unparsable or default-less refuses). _save_expert already ran it
        # before any write, so it cannot raise here for a dialog that got this far.
        numeric = self._numeric_settings_to_save()
        for key, (attr, kind) in self._BUILTIN_NUMERIC_CONTROLS.items():
            if key in numeric and self._save_unless_unedited(
                    expert, key, getattr(self, attr).value, numeric[key], kind.__name__):
                logger.debug(f'Saved {key}={numeric[key]}')

        # Save risk_atr (risk-based) sizing mode; an empty select saves the declared default.
        if hasattr(self, 'sizing_mode_select'):
            shown_value = sizing_mode_value = self.sizing_mode_select.value
            if sizing_mode_value in (None, ''):
                sizing_mode_value = _builtin_default('sizing_mode')
            self._save_unless_unedited(expert, 'sizing_mode', shown_value, str(sizing_mode_value), "str")
            logger.debug(f'Saved risk management: sizing_mode={sizing_mode_value}')

        # Save AI model settings
        if hasattr(self, 'risk_manager_model_input'):
            self._save_unless_unedited(expert, 'risk_manager_model', self.risk_manager_model_input.value, self.risk_manager_model_input.value, "str")
            logger.debug(f'Saved AI model setting: risk_manager_model={self.risk_manager_model_input.value}')
        
        if hasattr(self, 'dynamic_instrument_selection_model_input'):
            self._save_unless_unedited(expert, 'dynamic_instrument_selection_model', self.dynamic_instrument_selection_model_input.value, self.dynamic_instrument_selection_model_input.value, "str")
            logger.debug(f'Saved AI model setting: dynamic_instrument_selection_model={self.dynamic_instrument_selection_model_input.value}')
        
        # Save risk manager mode
        if hasattr(self, 'risk_manager_mode_select'):
            self._save_unless_unedited(expert, 'risk_manager_mode', self.risk_manager_mode_select.value, self.risk_manager_mode_select.value, "str")
            logger.debug(f'Saved risk manager mode: risk_manager_mode={self.risk_manager_mode_select.value}')
        
        # Save smart risk manager user instructions
        if hasattr(self, 'smart_risk_manager_user_instructions_input'):
            self._save_unless_unedited(expert, 'smart_risk_manager_user_instructions', self.smart_risk_manager_user_instructions_input.value, self.smart_risk_manager_user_instructions_input.value, "str")
            logger.debug(f'Saved smart risk manager user instructions: {self.smart_risk_manager_user_instructions_input.value}')
        
        # Save the market-condition profile (a BUILTIN setting with its own widget next to the
        # ruleset assignment; _refuse_unserved_market_gates has already checked this value
        # against the ruleset's leaves, so nothing unserved reaches the DB).
        #
        # SKIPPED when the dialog could not READ the stored value: the widget then shows its
        # constructor default (''), and writing that back would clear a gated expert's profile
        # because of an unrelated read failure. Never write a default you did not read.
        if self._market_condition_profile_savable():
            profile_value = self._market_condition_profile_value()
            self._save_unless_unedited(expert, MARKET_CONDITION_PROFILE_SETTING, profile_value, profile_value, "str")
            logger.debug(f'Saved {MARKET_CONDITION_PROFILE_SETTING}: {profile_value!r}')

        # Save instrument selection method (moved to main panel). UNSET (no stored method on
        # an edited expert, left alone) writes NOTHING: an explicit 'static' would force
        # FactorRanker's static universe where unset defers to universe_source.
        if hasattr(self, 'instrument_selection_method_select'):
            method = self.instrument_selection_method_select.value
            if method == INSTRUMENT_METHOD_UNSET:
                logger.debug('instrument_selection_method left unset')
            elif self._shown_values_tracker().unedited('instrument_selection_method', method):
                logger.debug('instrument_selection_method not edited')
            else:
                expert.save_setting('instrument_selection_method', method, setting_type="str")
                logger.debug(f'Saved instrument_selection_method: {method}')
        
        # Save expert-specific settings
        if hasattr(self, 'expert_settings_inputs') and self.expert_settings_inputs:
            settings_def = expert.get_settings_definitions()
            
            for key, inp in self.expert_settings_inputs.items():
                # Skip instrument_selection_method as it's now handled separately in the main panel
                if key == 'instrument_selection_method':
                    continue
                    
                meta = settings_def.get(key, {})
                if self._shown_values_tracker().unedited(key, inp.value):
                    continue   # filled from its declared default, not edited: no-op
                
                # Handle ModelSelector special case (ModelSelectorInput has .value property)
                if meta.get("ui_editor_type") == "ModelSelector":
                    # ModelSelectorInput.value returns the selected model string
                    expert.save_setting(key, inp.value or "", setting_type="str")
                elif meta.get("type") == "bool":
                    expert.save_setting(key, inp.value, setting_type="bool")
                elif meta.get("type") in ("int", "float"):
                    # Resolved (and validated) by _numeric_settings_to_save.
                    expert.save_setting(key, numeric[key], setting_type=meta["type"])
                elif meta.get("type") == "list":
                    # Handle list types - save as JSON
                    expert.save_setting(key, inp.value, setting_type="json")
                else:
                    expert.save_setting(key, inp.value, setting_type="str")
        
        logger.debug(f'Saved all expert settings for instance {expert_id}')
        
        # Refresh scheduled jobs for this expert (shared with the management API)
        from ...services.experts import refresh_schedules
        refresh_schedules(expert_id)
    
    def _save_instrument_configuration(self, expert_id):
        """Save instrument selection and configuration."""
        expert_class = self._get_expert_class(self.expert_select.value)
        if not expert_class:
            return
            
        expert = expert_class(expert_id)
        selection_method = self._effective_instrument_method()
        
        if selection_method == 'dynamic':
            # Save AI prompt for dynamic selection
            if hasattr(self, 'ai_prompt_textarea'):
                ai_prompt = self.ai_prompt_textarea.value
                self._save_unless_unedited(expert, 'ai_instrument_prompt', ai_prompt, ai_prompt, "str")
                logger.debug(f'Saved AI instrument prompt for expert {expert_id}')
            
            # For dynamic selection, we don't save static instrument configuration
            # The instruments will be selected dynamically when creating jobs
            return
            
        elif selection_method == 'expert':
            # For expert-driven selection, no instrument configuration needed
            # The expert will determine instruments automatically
            logger.debug(f'Expert {expert_id} uses expert-driven instrument selection - no static configuration saved')
            return

        elif selection_method == 'screener':
            # Save screener settings
            if hasattr(self, 'screener_settings_inputs'):
                from ...core.interfaces.MarketExpertInterface import MarketExpertInterface
                MarketExpertInterface._ensure_builtin_settings()
                builtin = MarketExpertInterface._builtin_settings

                # Numeric screener fields were resolved and validated by
                # _numeric_settings_to_save before _save_expert wrote anything.
                numeric = self._numeric_settings_to_save()
                for key, inp in self.screener_settings_inputs.items():
                    meta = builtin.get(key, {})
                    if self._shown_values_tracker().unedited(key, inp.value):
                        continue   # filled from its declared default, not edited: no-op
                    if meta.get("type") in ("int", "float"):
                        expert.save_setting(key, numeric[key], setting_type=meta["type"])
                    else:
                        expert.save_setting(key, inp.value or "", setting_type="str")
                logger.debug(f'Saved screener settings for expert {expert_id}')
            return

        else:  # static
            # Traditional static instrument selection
            if not self.instrument_selector:
                return
            
            selected_instruments = self.instrument_selector.get_selected_instruments()
            
            # Convert to format expected by expert
            instrument_configs = {}
            for inst in selected_instruments:
                instrument_configs[inst['name']] = {
                    'enabled': True,
                    'weight': inst['weight']
                }
            
            if not instrument_configs and not has_stored_value(expert.settings, 'enabled_instruments'):
                # Nothing selected and nothing stored: writing {} would be a no-edit change.
                logger.debug(f'No instruments selected and none stored for expert {expert_id}')
                return
            expert.set_enabled_instruments(instrument_configs)
            logger.debug(f'Saved instrument configuration for expert {expert_id}: {len(instrument_configs)} instruments')
    
    def _on_table_edit_click(self, msg):
        """Handle edit button click from table."""
        logger.debug(f'Edit expert table click: {msg}')
        row = msg.args['row']
        expert_id = row['id']
        expert_instance = get_instance(ExpertInstance, expert_id)
        if expert_instance:
            self.show_dialog(expert_instance)
        else:
            logger.warning(f'Expert instance with id {expert_id} not found')
            ui.notify('Expert instance not found', type='error')
    
    def _on_table_del_click(self, msg):
        """Handle delete button click from table."""
        logger.debug(f'Delete expert table click: {msg}')
        row = msg.args['row']
        expert_id = row['id']
        expert_instance = get_instance(ExpertInstance, expert_id)
        
        if expert_instance:
            # Show confirmation dialog before deletion
            self._show_delete_confirmation(expert_instance, row)
        else:
            logger.warning(f'Expert instance with id {expert_id} not found')
            ui.notify('Expert instance not found', type='error')
    
    def _on_table_duplicate_click(self, msg):
        """Handle duplicate button click from table."""
        logger.debug(f'Duplicate expert table click: {msg}')
        row = msg.args['row']
        expert_id = row['id']
        source_expert = get_instance(ExpertInstance, expert_id)
        
        if source_expert:
            self._duplicate_expert(source_expert)
        else:
            logger.warning(f'Expert instance with id {expert_id} not found')
            ui.notify('Expert instance not found', type='error')
    
    def _duplicate_expert(self, source_expert: ExpertInstance):
        """Duplicate an expert instance with all its settings by copying database records."""
        try:
            logger.info(f'Duplicating expert instance {source_expert.id} ({source_expert.expert})')
            
            from ...core.models import ExpertSetting
            from sqlmodel import select
            import copy
            
            with get_db() as session:
                # Get the source expert from session to ensure we have all data
                source = session.get(ExpertInstance, source_expert.id)
                if not source:
                    raise ValueError(f"Source expert {source_expert.id} not found")
                
                # Create new expert instance by copying all fields from source
                new_expert = ExpertInstance(
                    expert=source.expert,
                    alias=f"{source.alias or source.expert} (Copy)" if source.alias else f"{source.expert} (Copy)",
                    enabled=False,  # Start disabled for safety
                    account_id=source.account_id,
                    enter_market_ruleset_id=source.enter_market_ruleset_id,
                    open_positions_ruleset_id=source.open_positions_ruleset_id,
                    user_description=source.user_description,
                    priority=source.priority,
                    virtual_equity_pct=source.virtual_equity_pct
                )
                
                # Add and flush to get the new ID
                session.add(new_expert)
                session.flush()
                new_expert_id = new_expert.id
                
                # Clean up any orphaned settings from previous failed duplication attempts
                orphaned_settings = session.exec(
                    select(ExpertSetting).where(ExpertSetting.instance_id == new_expert_id)
                ).all()
                if orphaned_settings:
                    logger.warning(f'Found {len(orphaned_settings)} orphaned settings for new expert {new_expert_id}, cleaning up')
                    for orphaned in orphaned_settings:
                        session.delete(orphaned)
                    session.flush()
                
                # Get all settings from source expert
                source_settings = session.exec(
                    select(ExpertSetting).where(ExpertSetting.instance_id == source.id)
                ).all()
                
                # Copy all settings - use deepcopy for value_json to handle nested structures
                for setting in source_settings:
                    new_setting = ExpertSetting(
                        instance_id=new_expert_id,
                        key=setting.key,
                        value_str=setting.value_str,
                        value_json=copy.deepcopy(setting.value_json) if setting.value_json else None,
                        value_float=setting.value_float
                    )
                    session.add(new_setting)
                
                session.commit()
                
                logger.info(f'Successfully duplicated expert {source.id} to new expert {new_expert_id} with {len(source_settings)} settings')
                ui.notify(f'Expert duplicated successfully! New expert ID: {new_expert_id} ({len(source_settings)} settings copied)', type='positive')
            
            # Refresh the experts table
            if hasattr(self, 'experts_table') and self.experts_table:
                self.experts_table.rows = self._get_all_expert_instances()
                
        except Exception as e:
            logger.error(f'Error duplicating expert {source_expert.id}: {e}', exc_info=True)
            ui.notify(f'Error duplicating expert: {str(e)}', type='negative')
    
    def _show_delete_confirmation(self, expert_instance, row):
        """Show confirmation dialog before deleting expert."""
        expert_name = expert_instance.expert
        expert_alias = expert_instance.alias or "No alias"
        expert_id = expert_instance.id
        
        from ...services.deletion import expert_blockers
        blockers = expert_blockers(expert_id)
        if blockers:
            _show_deletion_blocked(f'Expert {expert_id} ({expert_instance.alias or expert_name}) cannot be deleted now',
                                   blockers)
            return

        with ui.dialog() as delete_dialog, ui.card().classes('w-96'):
            with ui.row().classes('items-center mb-4'):
                ui.icon('warning', size='2rem', color='orange')
                ui.label('Confirm Expert Deletion').classes('text-h6 ml-2')
            
            ui.label('Are you sure you want to delete this expert?').classes('text-body1 mb-2')
            
            # Show expert details
            with ui.card().classes('w-full bg-grey-1 mb-4'):
                ui.label(f'Expert Type: {expert_name}').classes('text-weight-medium')
                ui.label(f'Alias: {expert_alias}').classes('text-grey-7')
                ui.label(f'ID: {expert_id}').classes('text-grey-7')
                if expert_instance.enabled:
                    ui.label('Status: Enabled').classes('text-positive')
                else:
                    ui.label('Status: Disabled').classes('text-grey-7')
            
            ui.label('⚠️ This action cannot be undone. The expert, its settings and its schedules are deleted. Its past '
                     'analyses, recommendations and trades stay in the database, without an owner.').classes('text-negative text-body2 mb-4')
            
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=delete_dialog.close).props('flat')
                ui.button('Delete Expert', 
                         on_click=lambda: self._confirm_delete_expert(expert_instance, delete_dialog),
                         color='negative').props('unelevated')
        
        delete_dialog.open()
    
    async def _confirm_delete_expert(self, expert_instance, dialog):
        """Actually delete the expert after confirmation."""
        from ...services import deletion
        dialog.close()                           # first: a second click must not delete twice
        name = f'Expert {expert_instance.id} ({expert_instance.alias or expert_instance.expert})'
        if await _delete_off_the_loop(deletion.delete_expert, expert_instance.id, name):
            self._update_table_rows()


#: Action-config keys the rule editor has NO widget for, carried forward from the loaded rule
#: by ``_save_rule`` when the action type is unchanged. The save rebuilds ``action_config``
#: from the widgets alone, so without this a re-save silently stripped them -- the
#: covered-call / wheel close (``cc_dte``) lost its ``close_target`` and went back to closing
#: the evaluated order, which on those overlays is the STOCK.
#:
#: A NAMED list, not "every key the editor does not know": a widget-backed field the user
#: cleared (``min_arc``, ``strike_param``, ...) must stay cleared, and a blanket carry-over
#: would resurrect it. Every key here must be one no widget writes (pinned by test). Keys
#: deliberately NOT listed: ``take_profit_price`` / ``stop_loss_price`` (a fixed price wins
#: over the value/reference widgets, so carrying it would make the user's edit inert),
#: ``value`` on the share actions (same: it would override the Target % widget), and
#: ``min_volume`` (no live chain carries volume; see the note in ``_save_rule``).
PRESERVED_HIDDEN_ACTION_KEYS = ('entry_tag', 'close_target', 'entry_cross', 'lot_size')

#: The action-row widget refs and the action_config key each one writes. A key whose widget
#: is RENDERED on the row at save time is one the user could see and clear, so its absence
#: from the saved config is the user's choice. A loaded key with no rendered widget that is
#: not carried by PRESERVED_HIDDEN_ACTION_KEYS is dropped by the save -- and ``_save_rule``
#: says so rather than letting it vanish.
ACTION_WIDGET_KEYS = (
    ('value_input', 'value'),
    ('reference_select', 'reference_value'),
    ('target_percent_input', 'target_percent'),
    ('strike_method_select', 'strike_method'),
    ('strike_param_input', 'strike_param'),
    ('dte_min_input', 'dte_min'),
    ('dte_max_input', 'dte_max'),
    ('sizing_input', 'sizing'),
    ('min_oi_input', 'min_open_interest'),
    ('max_spread_input', 'max_spread_pct'),
    ('wing_width_input', 'wing_width_pct'),
    ('short_dte_min_input', 'short_dte_min'),
    ('short_dte_max_input', 'short_dte_max'),
    ('min_arc_input', 'min_arc'),
    ('min_one_contract_input', 'min_one_contract'),
    ('w_premium_input', 'w_premium'),
    ('w_iv_input', 'w_iv'),
    ('w_rvol_input', 'w_rvol'),
)

#: The type key and its legacy spelling: rewritten by every save, never "dropped".
_ACTION_TYPE_KEYS = ('action_type', 'type')


def _first_unused_row_id(prefix: str, rows) -> str:
    """A row id no current row holds. ``f"{prefix}_{len(rows)}"`` alone is not one: load
    action_0 + action_1, delete action_0, Add -> a second action_1, whose refs REPLACE the
    loaded row's while its card stays on screen, and the save writes the new row over it."""
    n = len(rows)
    while f"{prefix}_{n}" in rows:
        n += 1
    return f"{prefix}_{n}"


class TradeSettingsTab:
    """
    UI tab for managing trading rules and rulesets.
    Features: separate sections for rules (EventAction) and rulesets (Ruleset) with edit/delete functions.
    """

    #: The ruleset dialog's own list: one card per rule THIS ruleset holds, and the three
    #: controls on each. The id-suffixed marks are how a test reaches one card's arrow.
    MARKER_RULESET_RULE = 'ruleset-rule'
    MARKER_RULESET_RULE_NAME = 'ruleset-rule-name'
    MARKER_RULESET_UP = 'ruleset-rule-up'
    MARKER_RULESET_DOWN = 'ruleset-rule-down'
    MARKER_RULESET_REMOVE = 'ruleset-rule-remove'
    MARKER_RULESET_EMPTY = 'ruleset-rules-empty'
    #: The Add-rules modal: the button that opens it, its search box, one tick per
    #: candidate (``MARKER_RULESET_CANDIDATE-<rule id>`` is on the CHECKBOX) and the confirm.
    MARKER_RULESET_ADD = 'ruleset-add-rules'
    MARKER_RULESET_ADD_DIALOG = 'ruleset-add-dialog'
    MARKER_RULESET_ADD_SEARCH = 'ruleset-add-search'
    MARKER_RULESET_CANDIDATE = 'ruleset-candidate'
    MARKER_RULESET_CANDIDATE_NAME = 'ruleset-candidate-name'
    MARKER_RULESET_ADD_CONFIRM = 'ruleset-add-confirm'
    MARKER_RULESET_ADD_EMPTY = 'ruleset-add-empty'

    #: Printed beside the list, in the words the transaction-details dialog uses.
    #: ``TradeActionEvaluator`` breaks after the first rule whose conditions pass unless
    #: that rule carries ``continue_processing``, so a reader who takes the list as "all
    #: of these apply" has the mechanism backwards -- and here they can REORDER it.
    RULESET_PRECEDENCE_NOTE = '— evaluated in order; the first match wins'
    #: On the ×. A rule is shared: several rulesets link the same ``EventAction``, and
    #: deleting the row from here would gut every one of them.
    RULESET_REMOVE_TOOLTIP = ('Remove this rule from this ruleset. The rule itself is not '
                              'deleted — other rulesets may be using it.')

    def __init__(self):
        logger.debug('Initializing TradeSettingsTab')
        self.rules_dialog = ui.dialog()
        self.rules_dialog.props('no-backdrop-dismiss')
        self.rulesets_dialog = ui.dialog()
        self.rulesets_dialog.props('no-backdrop-dismiss')
        self.rules_table = None
        self.rulesets_table = None
        self.triggers = {}
        self.actions = {}
        self.rules_export_import_ui = RulesExportImportUI()
        self.render()
    
    def render(self):
        logger.debug('Rendering TradeSettingsTab UI')
        
        with ui.card().classes('w-full'):
            ui.label('Trading Rules and Rulesets Management').classes('text-h6 mb-4')
            
            # Create tabs for rules and rulesets
            with ui.tabs() as trade_tabs:
                ui.tab('Rules', icon='rule')
                ui.tab('Rulesets', icon='list_alt')
            
            with ui.tab_panels(trade_tabs, value='Rules').classes('w-full'):
                # Rules tab
                with ui.tab_panel('Rules'):
                    with ui.row().classes('w-full justify-between items-center mb-4'):
                        with ui.column():
                            ui.label('Trading Rules (EventAction)').classes('text-h6 mb-0')
                            ui.label('Rules define triggers and actions for automated trading decisions.').classes('text-grey-7')
                        
                        # Help button for rules documentation
                        ui.button('Help & Documentation', on_click=self._show_rules_help, icon='help_outline').props('color=info').tooltip('View comprehensive rules documentation with examples')
                    
                    with ui.row().classes('w-full justify-end gap-2 mb-4'):
                        ui.button('Import Rules', on_click=self.rules_export_import_ui.show_import_dialog, icon='upload_file').props('flat')
                        ui.button('Export Rules', on_click=self.rules_export_import_ui.show_export_rules_dialog, icon='download').props('flat')
                    
                    ui.button('Add Rule', on_click=lambda: self.show_rule_dialog(), icon='add').classes('mb-4')

                    self.rules_table = ui.table(
                        columns=[
                            {'name': 'name', 'label': 'Name', 'field': 'name', 'sortable': True},
                            {'name': 'subtype', 'label': 'Subtype', 'field': 'subtype', 'sortable': True},
                            {'name': 'triggers_count', 'label': 'Triggers', 'field': 'triggers_count', 'align': 'center'},
                            {'name': 'actions_count', 'label': 'Actions', 'field': 'actions_count', 'align': 'center'},
                            {'name': 'continue_processing', 'label': 'Continue Processing', 'field': 'continue_processing', 'align': 'center'},
                            {'name': 'actions', 'label': 'Actions', 'field': 'actions'}
                        ],
                        rows=self._get_all_rules(),
                        row_key='id',
                        selection='multiple'
                    ).classes('w-full')
                    self.rules_table.selected = []

                    with self.rules_table.add_slot('top-left'):
                        with ui.row().classes('items-center gap-4'):
                            ui.button('Delete Selected', icon='delete',
                                      on_click=lambda: self._handle_delete_selected_rules(self.rules_table.selected)) \
                                .props('color=negative') \
                                .bind_enabled_from(self.rules_table, 'selected', backward=lambda val: bool(val))
                            ui.label().bind_text_from(self.rules_table, 'selected',
                                                       backward=lambda val: f'{len(val)} selected' if val else '') \
                                .classes('text-sm text-grey-6')

                    self.rules_table.add_slot('body-cell-continue_processing', '''
                        <q-td :props="props">
                            <q-icon :name="props.value ? 'check_circle' : 'cancel'" 
                                    :color="props.value ? 'green' : 'red'" />
                        </q-td>
                    ''')
                    
                    self.rules_table.add_slot('body-cell-actions', """
                        <q-td :props="props">
                            <q-btn @click="$parent.$emit('edit', props)" icon="edit" flat dense color='blue' title="Edit Rule"/>
                            <q-btn @click="$parent.$emit('duplicate', props)" icon="content_copy" flat dense color='green' title="Duplicate Rule"/>
                            <q-btn @click="$parent.$emit('del', props)" icon="delete" flat dense color='red' title="Delete Rule"/>
                        </q-td>
                    """)
                    
                    self.rules_table.on('edit', self._on_rule_edit_click)
                    self.rules_table.on('duplicate', self._on_rule_duplicate_click)
                    self.rules_table.on('del', self._on_rule_del_click)
                
                # Rulesets tab
                with ui.tab_panel('Rulesets'):
                    with ui.row().classes('w-full justify-between items-center mb-4'):
                        with ui.column():
                            ui.label('Trading Rulesets').classes('text-h6 mb-0')
                            ui.label('Rulesets are collections of rules that work together for specific trading strategies.').classes('text-grey-7')
                        
                        # Help button for rules documentation
                        ui.button('Help', on_click=self._show_rules_help, icon='help_outline').props('color=info outline')
                    
                    with ui.row().classes('w-full justify-end gap-2 mb-4'):
                        ui.button('Import Rulesets', on_click=self.rules_export_import_ui.show_import_dialog, icon='upload_file').props('flat')
                        ui.button('Export Rulesets', on_click=self.rules_export_import_ui.show_export_rulesets_dialog, icon='download').props('flat')
                    
                    ui.button('Add Ruleset', on_click=lambda: self.show_ruleset_dialog(), icon='add').classes('mb-4')

                    self.rulesets_table = ui.table(
                        columns=[
                            {'name': 'name', 'label': 'Name', 'field': 'name', 'sortable': True},
                            {'name': 'description', 'label': 'Description', 'field': 'description'},
                            {'name': 'subtype', 'label': 'Subtype', 'field': 'subtype', 'sortable': True},
                            {'name': 'rules_count', 'label': 'Rules Count', 'field': 'rules_count', 'align': 'center'},
                            {'name': 'actions', 'label': 'Actions', 'field': 'actions'}
                        ],
                        rows=self._get_all_rulesets(),
                        row_key='id',
                        selection='multiple'
                    ).classes('w-full')
                    self.rulesets_table.selected = []

                    with self.rulesets_table.add_slot('top-left'):
                        with ui.row().classes('items-center gap-4'):
                            ui.button('Delete Selected', icon='delete',
                                      on_click=lambda: self._handle_delete_selected_rulesets(self.rulesets_table.selected)) \
                                .props('color=negative') \
                                .bind_enabled_from(self.rulesets_table, 'selected', backward=lambda val: bool(val))
                            ui.label().bind_text_from(self.rulesets_table, 'selected',
                                                       backward=lambda val: f'{len(val)} selected' if val else '') \
                                .classes('text-sm text-grey-6')

                    self.rulesets_table.add_slot('body-cell-actions', """
                        <q-td :props="props">
                            <q-btn v-if="props.row.is_style" :href="'/style/ruleset/' + props.row.id" target="_blank" icon="view_list" flat dense color='purple' title="Structure view (option structures of this entry ruleset, read-only)"/>
                            <q-btn @click="$parent.$emit('test', props)" icon="science" flat dense color='green' title="Test Ruleset"/>
                            <q-btn @click="$parent.$emit('edit', props)" icon="edit" flat dense color='blue' title="Edit Ruleset"/>
                            <q-btn @click="$parent.$emit('duplicate', props)" icon="content_copy" flat dense color='orange' title="Duplicate Ruleset"/>
                            <q-btn @click="$parent.$emit('del', props)" icon="delete" flat dense color='red' title="Delete Ruleset"/>
                        </q-td>
                    """)
                    
                    self.rulesets_table.on('test', self._on_ruleset_test_click)
                    self.rulesets_table.on('edit', self._on_ruleset_edit_click)
                    self.rulesets_table.on('duplicate', self._on_ruleset_duplicate_click)
                    self.rulesets_table.on('del', self._on_ruleset_del_click)
        
        logger.debug('TradeSettingsTab UI rendered')
    
    def _show_rules_help(self):
        """Show comprehensive rules documentation dialog."""
        try:
            from ...core.rules_documentation import get_rules_overview_html
            
            with ui.dialog() as help_dialog, ui.card().classes('w-full max-w-4xl'):
                help_html = get_rules_overview_html()
                ui.html(help_html, sanitize=False)
                
                with ui.row().classes('w-full justify-end mt-4'):
                    ui.button('Close', on_click=help_dialog.close).props('color=primary')
            
            help_dialog.open()
            
        except Exception as e:
            logger.error(f"Error showing rules help: {e}", exc_info=True)
            ui.notify(f'Error loading help: {str(e)}', type='negative')
    
    def _get_all_rules(self):
        """Get all rules (EventAction) for the table."""
        logger.debug('Fetching all rules for table')
        try:
            rules = get_all_instances(EventAction)
            rows = []
            for rule in rules:
                # Manually create dict with JSON-serializable values
                row = {
                    'id': rule.id,
                    'name': rule.name,
                    'type': rule.type.value if rule.type else None,  # Convert enum to string
                    'subtype': rule.subtype.value if rule.subtype else 'Not set',
                    'continue_processing': rule.continue_processing,
                    'triggers_count': len(rule.triggers) if rule.triggers else 0,
                    'actions_count': len(rule.actions) if rule.actions else 0,
                    'actions': 'actions'
                }
                rows.append(row)
            logger.debug(f'Fetched {len(rows)} rules')
            return rows
        except Exception as e:
            logger.error(f'Error fetching rules: {e}', exc_info=True)
            return []
    
    def _get_all_rulesets(self):
        """Get all rulesets for the table."""
        logger.debug('Fetching all rulesets for table')
        try:
            session = get_db()
            from sqlmodel import select
            from sqlalchemy.orm import selectinload
            
            from ...core.style_view import actions_have_style_member
            # Use selectinload to eagerly load the event_actions relationship
            statement = select(Ruleset).options(selectinload(Ruleset.event_actions))
            rulesets = list(session.scalars(statement))
            
            rows = []
            for ruleset in rulesets:
                # Manually create dict with JSON-serializable values
                row = {
                    'id': ruleset.id,
                    'name': ruleset.name,
                    'description': ruleset.description[:47] + '...' if ruleset.description and len(ruleset.description) > 50 else ruleset.description,
                    'subtype': ruleset.subtype.value if ruleset.subtype else 'Not set',
                    'rules_count': len(ruleset.event_actions) if ruleset.event_actions else 0,
                    # Structure view button: only on an entry ruleset that opens option structures
                    # under member tags (a composed option expert's ruleset).
                    'is_style': any(actions_have_style_member(ea.actions)
                                    for ea in (ruleset.event_actions or [])),
                    'actions': 'actions'
                }
                rows.append(row)
            
            session.close()
            logger.debug(f'Fetched {len(rows)} rulesets')
            return rows
        except Exception as e:
            logger.error(f'Error fetching rulesets: {e}', exc_info=True)
            return []
    
    def _update_rules_table(self):
        """Update the rules table with fresh data."""
        if self.rules_table:
            self.rules_table.rows = self._get_all_rules()
            logger.debug('Rules table rows updated')
    
    def _update_rulesets_table(self):
        """Update the rulesets table with fresh data."""
        if self.rulesets_table:
            self.rulesets_table.rows = self._get_all_rulesets()
            logger.debug('Rulesets table rows updated')
    
    def show_rule_dialog(self, rule=None):
        """Show the add/edit rule dialog."""
        logger.debug(f'Showing rule dialog for rule: {rule.id if rule else "new rule"}')
        
        is_edit = rule is not None
        
        with self.rules_dialog:
            self.rules_dialog.clear()
            
            with ui.card().classes('w-full').style('width: 90vw; max-width: 1200px; height: 90vh; margin: auto; display: flex; flex-direction: column'):
                ui.label('Add Rule' if not is_edit else 'Edit Rule').classes('text-h6 mb-4')
                
                # Basic rule information
                with ui.row().classes('w-full gap-4 items-center'):
                    self.rule_name_input = ui.input(
                        label='Rule Name',
                        value=rule.name if is_edit else ''
                    ).classes('flex-1').props('dense')

                    self.rule_subtype_select = ui.select(
                        options={subtype.value: subtype.value.replace('_', ' ').title() for subtype in AnalysisUseCase},
                        label='Subtype',
                        value=rule.subtype.value if is_edit and rule.subtype else AnalysisUseCase.ENTER_MARKET.value
                    ).classes('flex-1').props('dense')

                    self.continue_processing_checkbox = ui.checkbox(
                        'Continue processing',
                        value=rule.continue_processing if is_edit else False
                    )
                
                # Tabs for triggers and actions
                with ui.tabs() as rule_tabs:
                    ui.tab('Triggers', icon='play_arrow')
                    ui.tab('Actions', icon='settings')
                    ui.tab('Help', icon='help')
                
                with ui.tab_panels(rule_tabs, value='Triggers').classes('w-full').style('flex: 1; overflow-y: auto'):
                    # Triggers tab
                    with ui.tab_panel('Triggers'):
                        ui.label('Triggers define when this rule should activate.').classes('text-grey-7 text-xs mb-2')
                        
                        self.triggers_container = ui.column().classes('w-full')
                        self.triggers = {}
                        
                        # Load existing triggers if editing
                        if is_edit and rule.triggers:
                            for trigger_key, trigger_config in rule.triggers.items():
                                self._add_trigger_row(trigger_key, trigger_config)
                        
                        ui.button('Add Trigger', on_click=lambda: self._add_trigger_row(), icon='add').classes('mt-4')
                    
                    # Actions tab
                    with ui.tab_panel('Actions'):
                        ui.label('Actions define what should happen when triggers are met.').classes('text-grey-7 text-xs mb-2')
                        
                        self.actions_container = ui.column().classes('w-full')
                        self.actions = {}
                        
                        # Load existing actions if editing
                        if is_edit and rule.actions:
                            for action_key, action_config in rule.actions.items():
                                self._add_action_row(action_key, action_config)
                        
                        ui.button('Add Action', on_click=lambda: self._add_action_row(), icon='add').classes('mt-4')
                    
                    # Help tab
                    with ui.tab_panel('Help'):
                        ui.label('Rules Documentation').classes('text-subtitle1 mb-4')
                        ui.label('Quick reference for available triggers and actions.').classes('text-grey-7 mb-4')
                        
                        with ui.scroll_area().classes('w-full').style('height: 400px'):
                            # Event Types Documentation
                            ui.label('📋 Available Trigger Types').classes('text-h6 mb-3')
                            event_docs = get_event_type_documentation()
                            
                            # Group by type
                            boolean_events = {k: v for k, v in event_docs.items() if v['type'] == 'boolean'}
                            numeric_events = {k: v for k, v in event_docs.items() if v['type'] == 'numeric'}
                            
                            # Boolean events
                            ui.label('🔄 Boolean Events (True/False)').classes('text-subtitle1 mt-4 mb-2')
                            for event_key, doc in list(boolean_events.items())[:6]:  # Show first 6
                                with ui.card().classes('w-full mb-2 p-2 alert-banner info'):
                                    ui.label(f"{doc['name']} ({event_key})").classes('text-sm font-medium')
                                    ui.label(doc['description']).classes('text-xs text-secondary-custom mt-1')
                            
                            # Numeric events
                            ui.label('🔢 Numeric Events (Comparisons)').classes('text-subtitle1 mt-4 mb-2')
                            for event_key, doc in numeric_events.items():
                                with ui.card().classes('w-full mb-2 p-2 alert-banner success'):
                                    ui.label(f"{doc['name']} ({event_key})").classes('text-sm font-medium')
                                    ui.label(doc['description']).classes('text-xs text-secondary-custom mt-1')
                            
                            # Action Types Documentation
                            ui.separator().classes('my-4')
                            ui.label('⚡ Available Action Types').classes('text-h6 mb-3')
                            action_docs = get_action_type_documentation()
                            
                            for action_key, doc in action_docs.items():
                                with ui.card().classes('w-full mb-2 p-2 alert-banner warning'):
                                    ui.label(f"{doc['name']} ({action_key})").classes('text-sm font-medium')
                                    ui.label(doc['description']).classes('text-xs text-secondary-custom mt-1')
                                    if doc.get('use_cases'):
                                        ui.label(f"• {doc['use_cases'][0]}").classes('text-xs text-secondary-custom mt-1 italic')
                
                # Save button
                with ui.row().classes('w-full justify-end mt-4'):
                    ui.button('Cancel', on_click=self.rules_dialog.close).props('flat')
                    ui.button('Save', on_click=lambda: self._save_rule(rule))
        
        self.rules_dialog.open()
    
    def _add_trigger_row(self, trigger_key=None, trigger_config=None):
        """Add a trigger configuration row."""
        if not hasattr(self, 'triggers_container') or self.triggers_container is None:
            logger.error("Triggers container not initialized")
            return
            
        trigger_id = trigger_key or _first_unused_row_id("trigger", self.triggers)
        
        with self.triggers_container:
            with ui.card().classes('w-full p-2') as trigger_card:
                with ui.row().classes('w-full items-center gap-2'):
                    # The value expression is the ORIGINAL one, character for character. A row
                    # written before the ``event_type`` spelling still says ``type``, and a
                    # malformed row (``event_type`` present but null) shows no trigger at all --
                    # quietly turning that null into ``has_position`` would relabel a broken rule
                    # as a position check, which is a different change wearing this one's name.
                    trigger_value = (trigger_config.get('event_type',
                                                        trigger_config.get('type', ExpertEventType.F_HAS_POSITION.value))
                                     if trigger_config else ExpertEventType.F_HAS_POSITION.value)
                    # A BUTTON, not a select: see TriggerTypePicker for the two failures that
                    # buys off (a menu that hid the market gates, and a select that raised
                    # ValueError on any value outside its own options). The stored shape is
                    # unchanged -- the picker carries one ``event_type`` and nothing else.
                    trigger_picker = TriggerTypePicker(
                        trigger_value, on_change=lambda: update_value_inputs(),
                        rule_subtype=lambda: self.rule_subtype_select.value)

                    # Inline container for operator/value inputs
                    value_container = ui.row().classes('items-center gap-2')

                    # Remove button
                    ui.button(icon='delete', on_click=lambda: self._remove_trigger_row(trigger_id, trigger_card),
                             color='red').props('flat dense round')

                # Foldable documentation area
                with ui.expansion('Info', icon='help_outline', value=False).classes('w-full').props('dense'):
                    docs_container = ui.column().classes('w-full')
                
                def update_trigger_documentation():
                    """Update the documentation for the selected trigger type."""
                    docs_container.clear()
                    selected_type = trigger_picker.value
                    if selected_type:
                        event_docs = get_event_type_documentation()
                        if selected_type in event_docs:
                            doc = event_docs[selected_type]
                            with docs_container:
                                with ui.card().classes('w-full alert-banner info p-3'):
                                    ui.label(f"📘 {doc['name']}").classes('text-sm font-semibold text-[#4dabf7]')
                                    ui.label(doc['description']).classes('text-sm text-secondary-custom mt-1')
                                    if doc.get('example'):
                                        ui.label(f"💡 Example: {doc['example']}").classes('text-xs text-[#4dabf7] mt-1 italic')
                
                operator_select = None
                value_input = None

                def update_value_inputs():
                    value_container.clear()
                    selected_type = trigger_picker.value

                    # Update documentation
                    update_trigger_documentation()

                    # The OPERATORS THE ENGINE ACCEPTS for this trigger, not "all six because the
                    # enum name starts with N_". ``is_numeric_event('structure_state')`` is True
                    # -- the stored value is a float -- so this row used to offer ``>`` on a
                    # regime CODE, and ``structure_state > 1`` means "bear only" (bull=1, bear=2),
                    # the opposite of what somebody who has just read "1 = bull" intends.
                    # ``MarketConditionCompare`` refuses everything but ``==`` there and
                    # everything but ``<``/``>`` on a numeric market field, so an operator this
                    # list does not hold could only ever author a rule that raises.
                    allowed_operators = operator_options_for(selected_type)
                    if allowed_operators:
                        # Numeric trigger - show operator and value inline
                        with value_container:
                            nonlocal operator_select, value_input
                            stored_operator = trigger_config.get('operator') if trigger_config else None
                            options = list(allowed_operators)
                            refused = bool(stored_operator) and stored_operator not in options
                            if refused:
                                # Kept in the list so the row can be OPENED at all (NiceGUI
                                # raises on a select value outside its options, which is how a
                                # trigger the menu did not offer used to make a rule
                                # uninspectable). Flagged below, never silently corrected.
                                options.append(stored_operator)
                            operator_select = ui.select(
                                options=options,
                                label='Op',
                                value=stored_operator or options[0]
                            ).classes('w-32').props('dense')

                            value_input = ui.input(
                                label='Value',
                                value=str(trigger_config.get('value', '')) if trigger_config else ''
                            ).classes('w-32').props('dense')

                            # The value box of a categorical takes a regime CODE. Without the
                            # legend the number being typed has no meaning on screen, and the
                            # difference between 1 and 2 is bull and bear. Read from the
                            # registry: a re-typed legend would go stale the day a code is added,
                            # and a wrong legend reads as authoritative.
                            codes = categorical_codes_for(selected_type)
                            if codes:
                                ui.label(', '.join(f'{name}={code}' for name, code in codes)).classes(
                                    'text-xs text-secondary-custom').mark(MARKER_TRIGGER_LEGEND)

                            if refused:
                                ui.label(OPERATOR_REFUSED_NOTE.format(
                                    operator=stored_operator,
                                    allowed=' '.join(allowed_operators))).classes(
                                    'text-xs text-orange').mark(MARKER_TRIGGER_OPERATOR_REFUSED)
                
                # Initial setup. The picker calls back into update_value_inputs itself, so
                # there is no model-value event to subscribe to.
                update_value_inputs()

                # Store references
                self.triggers[trigger_id] = {
                    'card': trigger_card,
                    'type_picker': trigger_picker,
                    'operator_select': lambda: operator_select,
                    'value_input': lambda: value_input
                }
    
    def _remove_trigger_row(self, trigger_id, trigger_card):
        """Remove a trigger row."""
        trigger_card.delete()
        if trigger_id in self.triggers:
            del self.triggers[trigger_id]
    
    def _add_action_row(self, action_key=None, action_config=None):
        """Add an action configuration row."""
        if not hasattr(self, 'actions_container') or self.actions_container is None:
            logger.error("Actions container not initialized")
            return
            
        action_id = action_key or _first_unused_row_id("action", self.actions)
        
        with self.actions_container:
            with ui.card().classes('w-full p-2') as action_card:
                with ui.row().classes('w-full items-center gap-2'):
                    # Action type selection with user-friendly labels
                    action_options = {a.value: get_action_type_display_label(a.value) for a in ExpertActionType}
                    action_select = ui.select(
                        options=action_options,
                        label='Action Type',
                        value=action_config.get('action_type', action_config.get('type', ExpertActionType.BUY.value)) if action_config else ExpertActionType.BUY.value
                    ).classes('flex-1').props('dense')

                    # Inline container for value inputs
                    action_value_container = ui.row().classes('items-center gap-2')

                    # Remove button
                    ui.button(icon='delete', on_click=lambda: self._remove_action_row(action_id, action_card),
                             color='red').props('flat dense round')

                # Foldable documentation area
                with ui.expansion('Info', icon='help_outline', value=False).classes('w-full').props('dense'):
                    action_docs_container = ui.column().classes('w-full')
                
                def update_action_documentation():
                    """Update the documentation for the selected action type."""
                    action_docs_container.clear()
                    selected_type = action_select.value
                    if selected_type:
                        action_docs = get_action_type_documentation()
                        if selected_type in action_docs:
                            doc = action_docs[selected_type]
                            with action_docs_container:
                                with ui.card().classes('w-full alert-banner success p-3'):
                                    ui.label(f"⚡ {doc['name']}").classes('text-sm font-semibold text-[#00d4aa]')
                                    ui.label(doc['description']).classes('text-sm text-secondary-custom mt-1')
                                    if doc.get('example'):
                                        ui.label(f"💡 Example: {doc['example']}").classes('text-xs text-[#00d4aa] mt-1 italic')
                                    # Show use cases if available
                                    if doc.get('use_cases'):
                                        ui.label("Common use cases:").classes('text-xs text-secondary-custom mt-2 font-medium')
                                        for use_case in doc['use_cases'][:2]:  # Show first 2 use cases
                                            ui.label(f"• {use_case}").classes('text-xs text-[#00d4aa] ml-2')
                
                value_input = None
                reference_select = None
                target_percent_input = None
                # Option-action parameter widgets (one set per action row).
                strike_method_select = None
                strike_param_input = None
                dte_min_input = None
                dte_max_input = None
                sizing_input = None
                min_oi_input = None
                max_spread_input = None
                wing_width_input = None
                short_dte_min_input = None
                short_dte_max_input = None
                min_arc_input = None
                min_one_contract_input = None
                w_premium_input = None
                w_iv_input = None
                w_rvol_input = None

                def update_action_inputs():
                    nonlocal value_input, reference_select, target_percent_input
                    nonlocal strike_method_select, strike_param_input, dte_min_input
                    nonlocal dte_max_input, sizing_input, min_oi_input, max_spread_input
                    nonlocal wing_width_input, min_arc_input, min_one_contract_input
                    nonlocal short_dte_min_input, short_dte_max_input
                    nonlocal w_premium_input, w_iv_input, w_rvol_input

                    action_value_container.clear()
                    # clear() deletes the widgets; these names must forget them too. The save
                    # path reaches them through the closures stored in self.actions[action_id],
                    # and a name left pointing at a deleted widget is not merely untidy -- it
                    # still answers `.value`, so _save_rule writes that value onto the action
                    # type the user switched TO. It bit wing_width_pct, the one CONDITIONALLY
                    # created widget here (all the others are rebuilt on every pass, which is
                    # what kept the problem hidden): picking an iron condor and then changing
                    # your mind to a plain long call persisted a wing width onto a structure
                    # that has no wings. Resetting all of them saves the next conditional
                    # widget from re-learning this.
                    value_input = reference_select = target_percent_input = None
                    strike_method_select = strike_param_input = None
                    dte_min_input = dte_max_input = sizing_input = None
                    min_oi_input = max_spread_input = wing_width_input = None
                    short_dte_min_input = short_dte_max_input = None
                    min_arc_input = min_one_contract_input = None
                    w_premium_input = w_iv_input = w_rvol_input = None

                    selected_type = action_select.value

                    # Update documentation
                    update_action_documentation()

                    if selected_type and is_adjustment_action(selected_type):
                        # Adjustment action - show value and reference inline
                        with action_value_container:
                            value_input = ui.input(
                                label='Value',
                                value=str(action_config.get('value', '')) if action_config else '',
                                placeholder='e.g. 5.0'
                            ).classes('w-32').props('dense')

                            from ...core.types import get_reference_value_options
                            reference_select = ui.select(
                                options=get_reference_value_options(),
                                label='Reference',
                                value=action_config.get('reference_value', 'current_price') if action_config else 'current_price'
                            ).classes('w-40').props('dense')
                    elif selected_type in (ExpertActionType.BUY.value, ExpertActionType.SELL.value):
                        # Optional CLOSE PERCENT: when the buy covers this expert's short, or the
                        # sell closes its long, trade this % of the position (whole shares).
                        # Empty = 100% (a full close). An entry ignores it.
                        with action_value_container:
                            # Prefill ONLY from a saved buy/sell row: switching a row from an
                            # adjust action must not carry its offset (-8) in as a close percent.
                            saved_type = (action_config.get('action_type', action_config.get('type'))
                                          if action_config else None)
                            prefill = (str(action_config.get('value', ''))
                                       if saved_type == selected_type else '')
                            value_input = ui.input(
                                label='Close % (optional)',
                                value=prefill,
                                placeholder='100 = full close'
                            ).classes('w-40').props('dense')
                    elif selected_type and is_share_adjustment_action(selected_type):
                        # Share adjustment action - show target_percent inline
                        with action_value_container:
                            target_percent_input = ui.number(
                                label='Target %',
                                value=action_config.get('target_percent', 10.0) if action_config else 10.0,
                                min=0.0,
                                max=100.0,
                                step=0.1,
                                format='%.1f'
                            ).classes('w-32').props('dense')
                    elif selected_type and is_option_action(selected_type):
                        # Option action - show strike/dte/sizing/liquidity params inline.
                        # CLOSE_OPTION takes no params (it resolves the contract from the
                        # held position), so only render widgets for entry actions.
                        with action_value_container:
                            is_close = selected_type == ExpertActionType.CLOSE_OPTION.value
                            if not is_close:
                                # STRIKE METHOD IS OFFERED ONLY WHERE THE BUILDER READS IT
                                # (OPT-S2). Eight of the nineteen entry builders hard-code
                                # method="percent_otm" at every selection site, so
                                # self.strike_method is a dead attribute on them. This select
                                # used to be rendered for all of them and DEFAULTED to
                                # 'delta': a user configuring an iron condor saw "delta",
                                # typed 0.30 for a 30-delta short, and got a strike 0.30 %
                                # out of the money -- effectively at the money, on the leg
                                # that carries the risk, with nothing anywhere warning.
                                # Refusing at config time is the fix and NOT a fallback:
                                # honouring delta in those eight depends on whether delta is
                                # computable from the chain, which is separate work.
                                if honours_strike_method(selected_type):
                                    strike_method_select = ui.select(
                                        options=['delta', 'percent_otm', 'consensus_target'],
                                        label='Strike Method',
                                        value=(action_config.get('strike_method', 'delta') if action_config else 'delta')
                                    ).classes('w-40').props('dense')
                                    strike_param_input = ui.input(
                                        label='Strike Param',
                                        value=_strike_param_text(action_config.get('strike_param')) if action_config else '',
                                        placeholder='0.30 or {"long":0.45,"short":0.25}'
                                    ).classes('w-44').props('dense')
                                else:
                                    # The method is fixed, so the PARAMETER has to say what
                                    # it is. A bare "Strike Param" with a 0.30 placeholder is
                                    # exactly how "30-delta" became "0.30 % OTM".
                                    strike_param_input = ui.input(
                                        label='Strike % OTM',
                                        value=_strike_param_text(action_config.get('strike_param')) if action_config else '',
                                        placeholder='5.0 (this structure selects by % OTM)'
                                    ).classes('w-44').props('dense')
                                dte_min_input = ui.number(
                                    label='DTE min',
                                    value=action_config.get('dte_min', 20) if action_config else 20,
                                    min=0,
                                    format='%d'
                                ).classes('w-24').props('dense')
                                dte_max_input = ui.number(
                                    label='DTE max',
                                    value=action_config.get('dte_max', 45) if action_config else 45,
                                    min=0,
                                    format='%d'
                                ).classes('w-24').props('dense')
                                sizing_input = ui.number(
                                    label='Sizing %',
                                    value=action_config.get('sizing', 2.0) if action_config else 2.0,
                                    min=0.0,
                                    step=0.1,
                                    format='%.1f'
                                ).classes('w-24').props('dense')
                                # 1-CONTRACT FLOOR (plan 2026-09-24 Task 8). Offered only on
                                # the cost-sized entries: the covered call / protective put size
                                # off held shares and never reach the sizer, so it would be a
                                # decoy there. Unchecked by default == the behaviour every rule
                                # had before the flag. It is here, not just in the GA, because a
                                # deployed genome carries it and re-saving a rule rebuilds
                                # action_config key by key -- no widget would WIPE it.
                                if uses_min_one_contract(selected_type):
                                    # coerce_bool, not bool(): a stored "false"/"0" must load
                                    # unchecked, exactly as the action ctor reads it. A value
                                    # nothing can mean must not break the whole dialog: it is
                                    # shown unchecked and logged -- the action ctor still
                                    # refuses it at run time until the rule is re-saved.
                                    from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
                                    _m1c_raw = action_config.get('min_one_contract') if action_config else None
                                    _m1c = False
                                    if _m1c_raw is not None:
                                        try:
                                            _m1c = coerce_bool(_m1c_raw)
                                        except ValueError:
                                            logger.warning(
                                                f"Rule action {action_key}: stored min_one_contract "
                                                f"{_m1c_raw!r} is not a boolean; showing it unchecked "
                                                f"(saving the rule will store False)")
                                    min_one_contract_input = ui.checkbox(
                                        'Min 1 contract',
                                        value=_m1c,
                                    ).props('dense').tooltip(
                                        'When Sizing % rounds to 0 contracts, buy 1 contract if it '
                                        'fits under the per-instrument cap (max virtual equity per '
                                        'instrument). Buying power and the option risk manager '
                                        'still apply.')
                                min_oi_input = ui.number(
                                    label='Min OI',
                                    value=action_config.get('min_open_interest', 100) if action_config else 100,
                                    min=0,
                                    format='%d'
                                ).classes('w-24').props('dense')
                                max_spread_input = ui.number(
                                    label='Max Spread %',
                                    value=action_config.get('max_spread_pct', 15.0) if action_config else 15.0,
                                    min=0.0,
                                    step=0.5,
                                    format='%.1f'
                                ).classes('w-28').props('dense')
                                # Wing width: only the multi-leg structures read it (iron
                                # condor, jade lizard, butterfly, put ratio spread). It was
                                # plumbed all the way from rule_builders to the action ctor
                                # but had NO field here, so a live 4-leg structure silently
                                # fell back to its class constant (DEFAULT_WING_PCT) with no
                                # way for the user to see or change it. Rendered only for the
                                # structures that use it so it isn't a decoy on the others.
                                if uses_wing_width(selected_type):
                                    wing_width_input = ui.number(
                                        label='Wing Width %',
                                        value=action_config.get('wing_width_pct', 5.0) if action_config else 5.0,
                                        min=0.0,
                                        step=0.5,
                                        format='%.1f'
                                    ).classes('w-28').props('dense')
                                # The SECOND expiry window, for the one structure whose legs
                                # sit on two of them: the PMCC picks its LEAPS from DTE
                                # min/max above (365+) and its short overlay from these
                                # (30-45). Offered only there, for the same reason Wing Width
                                # is offered only on the wing structures -- a second window on
                                # a single-expiry builder is a control that changes nothing.
                                # Without a field here a live PMCC could not be written at
                                # all: the builder REFUSES an unset overlay window rather
                                # than falling back to the LEAPS one.
                                if uses_short_dte_window(selected_type):
                                    short_dte_min_input = ui.number(
                                        label='Overlay DTE min',
                                        value=action_config.get('short_dte_min', 30) if action_config else 30,
                                        min=0,
                                        format='%d'
                                    ).classes('w-28').props('dense')
                                    short_dte_max_input = ui.number(
                                        label='Overlay DTE max',
                                        value=action_config.get('short_dte_max', 45) if action_config else 45,
                                        min=0,
                                        format='%d'
                                    ).classes('w-28').props('dense')
                                # Min ARC: the premium-richness floor, as a PERCENT per year
                                # on the collateral the structure ties up. Offered only for
                                # the CREDIT structures, which are the only ones that post
                                # collateral and the only ones whose builder consults it --
                                # on a debit structure the ratio has no denominator, so any
                                # value at all would refuse the entry rather than tune it.
                                #
                                # BLANK BY DEFAULT, and that is load-bearing: an absent floor
                                # means "no richness requirement", which is the behaviour
                                # every existing live rule has today. A pre-filled 0 would NOT
                                # be the same thing -- a configured 0 is still a gate, and it
                                # refuses every structure whose ARC cannot be measured.
                                if uses_arc_floor(selected_type):
                                    _arc = action_config.get('min_arc') if action_config else None
                                    min_arc_input = ui.number(
                                        label='Min Return on Collateral %/yr',
                                        value=(float(_arc) * 100.0) if _arc is not None else None,
                                        min=0.0,
                                        step=1.0,
                                        format='%.1f'
                                    ).classes('w-52').props('dense clearable').tooltip(
                                        'Minimum annualised return on the collateral this '
                                        'structure reserves, per contract. Leave blank for '
                                        'no floor (any positive net credit is accepted).')
                                # SELECTION-POLICY WEIGHTS: which contract INSIDE the box the
                                # rule states actually gets bought. The rule above owns the
                                # box (a put, this delta band, this DTE window); these decide
                                # which of the contracts in it wins.
                                #
                                # THEY ARE HERE BECAUSE THE GA TUNES THEM AND THE TUNED GENOME
                                # IS DEPLOYED TO A LIVE INSTANCE. rule_builders maps
                                # option_w_* onto these keys, rules_convert carries them
                                # through the backtest->live deploy, and the evaluator
                                # forwards them to the ctor -- so without a field here the
                                # live rule editor was the one layer that could not express
                                # them. That is not merely a missing convenience: opening a
                                # DEPLOYED rule and saving it rebuilds action_config key by
                                # key, so an editor with no weight widgets would have WIPED
                                # the weights the GA chose, leaving a rule that no longer
                                # matches the backtest that justified deploying it. This
                                # project has already shipped GA-tuned weights that were inert
                                # live once (FactorRanker); the same defect, twice, is a
                                # pattern rather than an accident.
                                #
                                # OFFERED FOR EVERY ENTRY ACTION, unlike wing width and the
                                # ARC floor: all twenty select_single calls in TradeActions
                                # pass policy=self.selection_policy, so there is no entry
                                # structure whose pick ignores them. (The five select_wing
                                # calls take no policy BY DESIGN -- a wing is one derived
                                # strike, not a box to rank inside; see select_wing's note.)
                                #
                                # ZERO IS THE DEFAULT AND ZERO IS A PROVABLE NO-OP -- all
                                # three at 0.0 build no policy at all (_OptionEntryAction
                                # maps all-zero to None) and the selector keeps its legacy
                                # path, pick for pick. So unlike min_arc, where a configured
                                # 0 is a GATE and an absent one is not, here a pre-filled 0
                                # and a blank field mean the identical thing, which is why
                                # these are pre-filled rather than clearable.
                                _wp = action_config.get('w_premium') if action_config else None
                                w_premium_input = ui.number(
                                    label='W Premium',
                                    value=float(_wp) if _wp is not None else 0.0,
                                    min=WIRED_WEIGHT_BANDS['w_premium'][0],
                                    max=WIRED_WEIGHT_BANDS['w_premium'][1],
                                    step=0.5,
                                    format='%.2f'
                                ).classes('w-32').props('dense').tooltip(
                                    'Prefer contracts whose premium is rich (positive) or '
                                    'cheap (negative) relative to the rest of the chain. '
                                    '0 = no preference.')
                                _wi = action_config.get('w_iv') if action_config else None
                                w_iv_input = ui.number(
                                    label='W IV',
                                    value=float(_wi) if _wi is not None else 0.0,
                                    min=WIRED_WEIGHT_BANDS['w_iv'][0],
                                    max=WIRED_WEIGHT_BANDS['w_iv'][1],
                                    step=0.5,
                                    format='%.2f'
                                ).classes('w-32').props('dense').tooltip(
                                    'Prefer rich implied volatility (positive) or cheap '
                                    '(negative). Sellers usually want rich, buyers cheap. '
                                    '0 = no preference.')
                                _wr = action_config.get('w_rvol') if action_config else None
                                w_rvol_input = ui.number(
                                    label='W Rel Volume',
                                    value=float(_wr) if _wr is not None else 0.0,
                                    min=WIRED_WEIGHT_BANDS['w_rvol'][0],
                                    max=WIRED_WEIGHT_BANDS['w_rvol'][1],
                                    step=0.5,
                                    format='%.2f'
                                ).classes('w-32').props('dense').tooltip(
                                    'Prefer the more actively traded contracts on the chain. '
                                    'Unsigned by design -- nobody wants an illiquid '
                                    'contract. 0 = no preference.')
                            else:
                                ui.label('Closes the held option position (no parameters).').classes('text-sm text-gray-500')

                # Initial setup
                update_action_inputs()
                action_select.on('update:model-value', lambda: update_action_inputs())
                
                # Store references
                self.actions[action_id] = {
                    'card': action_card,
                    'type_select': action_select,
                    # The rule as loaded, so _save_rule can carry forward the keys no widget
                    # renders (PRESERVED_HIDDEN_ACTION_KEYS). A copy: nothing here may mutate
                    # the rule object before Save.
                    'loaded_config': dict(action_config or {}),
                    'value_input': lambda: value_input,
                    'reference_select': lambda: reference_select,
                    'target_percent_input': lambda: target_percent_input,
                    'strike_method_select': lambda: strike_method_select,
                    'strike_param_input': lambda: strike_param_input,
                    'dte_min_input': lambda: dte_min_input,
                    'dte_max_input': lambda: dte_max_input,
                    'sizing_input': lambda: sizing_input,
                    'min_oi_input': lambda: min_oi_input,
                    'max_spread_input': lambda: max_spread_input,
                    'wing_width_input': lambda: wing_width_input,
                    'short_dte_min_input': lambda: short_dte_min_input,
                    'short_dte_max_input': lambda: short_dte_max_input,
                    'min_arc_input': lambda: min_arc_input,
                    'min_one_contract_input': lambda: min_one_contract_input,
                    'w_premium_input': lambda: w_premium_input,
                    'w_iv_input': lambda: w_iv_input,
                    'w_rvol_input': lambda: w_rvol_input
                }
    
    def _remove_action_row(self, action_id, action_card):
        """Remove an action row."""
        action_card.delete()
        if action_id in self.actions:
            del self.actions[action_id]
    
    def _refuse_market_gates_on_exit_rule(self, subtype_value, triggers_data, actions_data,
                                          rule_id=None) -> None:
        """Refuse a market-condition gate on a rule that runs on the OPEN-POSITIONS pass, unless
        the rule only CLOSES, REDUCES or ADJUSTS TP/SL (plan 2026-09-24 Task B2).

        The same check ``_refuse_market_gates_on_exit_ruleset`` makes, one door earlier. On the
        exit pass a market read that fails is unknown and the rule does not fire: safe for a
        close, a reduction or a TP/SL adjustment, never for an open, a ``stop_processing`` or a
        roll/lifecycle action -- so the rule's ACTIONS (``actions_data``, exactly as this save
        will write them) are part of the question.

        TWO QUESTIONS, BECAUSE THE RULE'S OWN SUBTYPE IS ONLY A PROXY.

        * **Where the rule is LINKED** (``rule_id``). ``db.ruleset_event_actions`` loads a
          ruleset's rules by the link table alone -- there is no ``EventAction.subtype`` filter
          anywhere on the live read path -- so a link into an open-positions ruleset is what
          actually decides that this rule runs on the exit pass. Without this half the guard is
          walked past in three clicks: rule R (open_positions, ungated) is linked into ruleset S
          (open_positions), S is assigned to an expert's open-positions slot; the operator edits
          R, sets its Subtype to Enter Market and adds a gate. A refusal reading R's own subtype
          sees enter_market and allows it, no ruleset save and no expert save happen so neither
          of those doors runs, the (S, R) link survives -- and live, R still evaluates on the
          open-positions pass and never fires again.
        * **What the rule SAYS about itself** (``subtype_value``). Kept as well, because a rule
          being created has no id and no links yet: its Subtype is the only statement there is
          of where it is headed.

        The link table is consulted only when a gate is actually present, so an ordinary save
        pays for no query.

        AND THE EXPERTS BEHIND THOSE LINKS. A gate this rule carries must be SERVED by the
        ``market_condition_profile`` of every expert instance (enabled or not, either slot)
        using a ruleset the rule is linked into -- otherwise it reads ``no_context`` for ever and
        the exit (or entry) it guards never happens. The expert dialog checks this when a
        ruleset is attached; this door checks it when a linked rule CHANGES. A rule linked
        nowhere (a new one) passes.

        The message comes from ``assert_market_rule_actions_live``, the same function the ruleset
        door and the rules importer use (the deploy importer uses its tree-form twin). One
        failure, one vocabulary: two wordings would read as two different problems and send the
        operator looking for two different fixes. The linked
        ruleset is NAMED in it, because "somewhere" is not a place the operator can go and fix.
        """
        from ba2_common.core.market_condition_live import (
            assert_market_leaves_served_by_linked_experts,
        )

        fields = market_condition_fields()
        used = [(key, str(config["event_type"])) for key, config in (triggers_data or {}).items()
                if config["event_type"] in fields]
        if not used:
            return

        # A rule being CREATED has no id and no links; its Subtype is all there is.
        linked = rulesets_for_event_action(rule_id) if rule_id is not None else []
        where = "open-positions rule"
        exit_rulesets = [rs.name for rs in linked
                         if rs.subtype is not None
                         and str(rs.subtype.value) == AnalysisUseCase.OPEN_POSITIONS.value]
        if str(subtype_value or "") != AnalysisUseCase.OPEN_POSITIONS.value and exit_rulesets:
            where = f"rule linked into open-positions ruleset(s) {exit_rulesets!r}"
        if str(subtype_value or "") == AnalysisUseCase.OPEN_POSITIONS.value or exit_rulesets:
            assert_market_rule_actions_live(
                [(self.rule_name_input.value, triggers_data, actions_data)], where)
        assert_market_leaves_served_by_linked_experts(
            used, [rs.id for rs in linked], where=f"rule {self.rule_name_input.value!r}")

    def _save_rule(self, rule=None):
        """Save the rule (EventAction)."""
        try:
            is_edit = rule is not None
            
            # Collect triggers
            triggers_data = {}
            for trigger_id, trigger_refs in self.triggers.items():
                trigger_type = trigger_refs['type_picker'].value
                trigger_config = {'event_type': trigger_type}  # Use 'event_type' instead of 'type'
                
                # The SAME question the row asked when it decided whether to draw the
                # operator box. Two predicates here would let the row render a threshold the
                # save then silently drops.
                if operator_options_for(trigger_type):
                    # Numeric trigger
                    operator_select = trigger_refs['operator_select']()
                    value_input = trigger_refs['value_input']()
                    if operator_select and value_input:
                        trigger_config['operator'] = operator_select.value
                        try:
                            trigger_config['value'] = float(value_input.value)
                        except (ValueError, TypeError):
                            ui.notify(f'Invalid numeric value for trigger {trigger_type}', type='negative')
                            return
                
                triggers_data[trigger_id] = trigger_config

            # Collect actions
            actions_data = {}
            # Drop warnings, shown only once the rule is actually WRITTEN: a notice about a
            # save that validation then refuses would describe something that never happened.
            notices = []
            for action_id, action_refs in self.actions.items():
                action_type = action_refs['type_select'].value
                action_config = {'action_type': action_type}  # Use 'action_type' instead of 'type'
                
                if is_adjustment_action(action_type):
                    # Adjustment action
                    value_input = action_refs['value_input']()
                    reference_select = action_refs['reference_select']()
                    
                    if value_input and value_input.value:
                        try:
                            action_config['value'] = float(value_input.value)
                        except (ValueError, TypeError):
                            ui.notify(f'Invalid numeric value for action {action_type}', type='negative')
                            return
                    
                    # Save reference value (always save, even if value is empty)
                    if reference_select:
                        action_config['reference_value'] = reference_select.value
                
                elif action_type in (ExpertActionType.BUY.value, ExpertActionType.SELL.value):
                    # Optional close percent (1..100) for a buy covering a short / a sell closing
                    # a long; saved as the action's value only when given. .get: a buy/sell row
                    # built without the field (older callers) simply has no percent.
                    value_ref = action_refs.get('value_input')
                    value_input = value_ref() if value_ref else None
                    if value_input and str(value_input.value or '').strip():
                        try:
                            close_pct = float(value_input.value)
                        except (ValueError, TypeError):
                            ui.notify(f'Invalid close percent for action {action_type}', type='negative')
                            return
                        if close_pct < 1 or close_pct > 100:
                            ui.notify(f'Close percent must be between 1 and 100 for action {action_type}', type='negative')
                            return
                        action_config['value'] = close_pct

                elif is_share_adjustment_action(action_type):
                    # Share adjustment action (INCREASE/DECREASE_INSTRUMENT_SHARE)
                    target_percent_input = action_refs['target_percent_input']()
                    
                    if target_percent_input and target_percent_input.value is not None:
                        try:
                            target_percent = float(target_percent_input.value)
                            # Validate range
                            if target_percent < 0 or target_percent > 100:
                                ui.notify(f'Target percent must be between 0 and 100 for action {action_type}', type='negative')
                                return
                            action_config['target_percent'] = target_percent
                        except (ValueError, TypeError):
                            ui.notify(f'Invalid target percent value for action {action_type}', type='negative')
                            return
                    else:
                        ui.notify(f'Target percent is required for action {action_type}', type='negative')
                        return

                elif is_option_action(action_type):
                    # Option action - persist strike/dte/sizing/liquidity params.
                    # CLOSE_OPTION carries no params (resolved from the held position).
                    if action_type != ExpertActionType.CLOSE_OPTION.value:
                        sm = action_refs['strike_method_select']()
                        sp = action_refs['strike_param_input']()
                        dmin = action_refs['dte_min_input']()
                        dmax = action_refs['dte_max_input']()
                        sz = action_refs['sizing_input']()
                        moi = action_refs['min_oi_input']()
                        msp = action_refs['max_spread_input']()
                        wwp = action_refs['wing_width_input']()
                        sdmin = action_refs['short_dte_min_input']()
                        sdmax = action_refs['short_dte_max_input']()
                        maf = action_refs['min_arc_input']()
                        m1c = action_refs['min_one_contract_input']()
                        weight_widgets = (
                            ('w_premium', action_refs['w_premium_input']()),
                            ('w_iv', action_refs['w_iv_input']()),
                            ('w_rvol', action_refs['w_rvol_input']()),
                        )

                        # THE SECOND RAIL, and it is not redundant (OPT-S2). The widget is
                        # only rendered for actions that read strike_method, so `sm` is
                        # normally None here anyway — but `wing_width_pct` proves how that
                        # fails: it is the row's other conditional widget, and its closure
                        # OUTLIVED the row, so a value from a previous action type was
                        # persisted onto a structure that had no such field. `strike_method`
                        # escapes that today only because the rebuild happens to reset its
                        # name. Keyed on the ACTION rather than on the widget, this refuses
                        # whatever the widget state turns out to be.
                        if honours_strike_method(action_type) and sm:
                            action_config['strike_method'] = sm.value
                        if sp and sp.value:
                            raw = sp.value.strip()
                            # Allow a JSON dict for spreads (e.g. {"long":0.45,"short":0.25}),
                            # otherwise parse a single float; fall back to the raw string.
                            import json as _json
                            try:
                                action_config['strike_param'] = _json.loads(raw) if raw.startswith('{') else float(raw)
                            except (ValueError, _json.JSONDecodeError):
                                action_config['strike_param'] = raw
                        if dmin and dmin.value is not None:
                            action_config['dte_min'] = int(dmin.value)
                        if dmax and dmax.value is not None:
                            action_config['dte_max'] = int(dmax.value)
                        if sz and sz.value is not None:
                            action_config['sizing'] = float(sz.value)
                        if moi and moi.value is not None:
                            action_config['min_open_interest'] = int(moi.value)
                        if msp and msp.value is not None:
                            action_config['max_spread_pct'] = float(msp.value)
                        if wwp and wwp.value is not None:
                            action_config['wing_width_pct'] = float(wwp.value)
                        # Keyed on the ACTION as well as on the widget, for the reason
                        # spelled out at strike_method above: these two are CONDITIONAL
                        # widgets, and a conditional widget's closure is exactly what
                        # outlived its row and wrote a wing width onto a long call.
                        if uses_short_dte_window(action_type):
                            if sdmin and sdmin.value is not None:
                                action_config['short_dte_min'] = int(sdmin.value)
                            if sdmax and sdmax.value is not None:
                                action_config['short_dte_max'] = int(sdmax.value)
                        # Percent on screen, FRACTION on the wire: option_economics works in
                        # fractions (0.15 == 15 %/yr) and so does the gene. Only persisted
                        # when the user actually entered one -- a blank field must leave the
                        # key ABSENT (no floor), not write a 0.0, which is a configured gate
                        # that refuses every unmeasurable ARC. Keyed on the ACTION as well as
                        # on the widget, for the reason spelled out at strike_method above.
                        if uses_arc_floor(action_type) and maf and maf.value is not None:
                            action_config['min_arc'] = float(maf.value) / 100.0
                        # Keyed on the ACTION as well as on the widget (the stale-closure
                        # rail above). Written as a real bool: an explicit False means the
                        # same as absent (off), so re-saving an old rule changes nothing.
                        if uses_min_one_contract(action_type) and m1c is not None:
                            action_config['min_one_contract'] = bool(m1c.value)
                        # SELECTION-POLICY WEIGHTS. Persisted for every entry action --
                        # every select_single call in TradeActions is policy-governed, so
                        # there is no structure on which these are a decoy. 0.0 is written
                        # rather than omitted because for THESE keys a configured zero and an
                        # absent key are provably the same thing: _OptionEntryAction maps
                        # all-zero to policy None and the selector runs its legacy path
                        # unchanged. (Contrast min_arc above, where 0 is a real gate.)
                        #
                        # REFUSED, NOT CLAMPED, outside the band the GA searches. A live rule
                        # carrying a weight no genome could have produced is a rule no
                        # backtest can reproduce, and silently clamping would show the user
                        # one number while the picker ranked on another. WIRED_WEIGHT_BANDS
                        # is the same table the launcher samples, so the two cannot drift.
                        # _OptionEntryAction re-checks this; the check here exists only so
                        # the user is told, instead of saving a rule that builds no action.
                        for _wkey, _wwidget in weight_widgets:
                            if _wwidget is None or _wwidget.value is None:
                                continue
                            try:
                                _wval = float(_wwidget.value)
                            except (TypeError, ValueError):
                                ui.notify(f'{_wkey} must be a number for action {action_type}',
                                          type='negative')
                                return
                            _lo, _hi = WIRED_WEIGHT_BANDS[_wkey]
                            if not (_lo <= _wval <= _hi):
                                ui.notify(f'{_wkey} must be between {_lo} and {_hi} for '
                                          f'action {action_type}', type='negative')
                                return
                            action_config[_wkey] = _wval
                        # NOTE: min_volume is deliberately NOT offered here. AlpacaAccount's
                        # chain comes from the option SNAPSHOT endpoint, whose payload
                        # (alpaca.data.models.snapshots.OptionsSnapshot) carries no bar at
                        # all -- symbol / latest_trade / latest_quote / implied_volatility /
                        # greeks -- so OptionContract.volume is always None on the live path
                        # and the gate could only ever raise OptionLiquidityDataUnavailable.
                        # A field whose every value is an error is worse than no field.

                # KEYS NO WIDGET RENDERS: carried forward from the loaded rule, or they are
                # stripped by this rebuild (see PRESERVED_HIDDEN_ACTION_KEYS). Only while the
                # type is unchanged: after a type change they are dropped like any other
                # key, and the user is told.
                loaded = action_refs['loaded_config']
                loaded_type = loaded.get('action_type') or loaded.get('type')
                same_type = loaded_type == action_type
                if same_type:
                    for k in PRESERVED_HIDDEN_ACTION_KEYS:
                        if k in loaded and k not in action_config:
                            action_config[k] = loaded[k]
                # NO SILENT DROP. A loaded key that no rendered widget could have cleared and
                # that was not carried is gone after this save -- say which.
                dropped = [k for k in loaded
                           if k not in action_config and k not in _ACTION_TYPE_KEYS]
                if dropped:
                    editable = {key for ref, key in ACTION_WIDGET_KEYS
                                if action_refs[ref]() is not None}
                    dropped = [k for k in dropped if k not in editable]
                if dropped:
                    if same_type:
                        notices.append(f'Action {action_id}: dropped {", ".join(dropped)} '
                                       f'(no editor field)')
                    else:
                        notices.append(f'Action {action_id}: changing the type from '
                                       f'{loaded_type} to {action_type} dropped '
                                       f'{", ".join(dropped)}; re-author it for the new type')

                actions_data[action_id] = action_config

            # BEFORE any write, and AFTER the actions are collected (what the rule DOES is half
            # the question): a market gate on a rule that runs on the open-positions pass -- by
            # its own subtype, or by the ruleset it is linked into -- may only close, reduce or
            # adjust TP/SL.
            self._refuse_market_gates_on_exit_rule(
                self.rule_subtype_select.value, triggers_data, actions_data,
                rule.id if rule is not None else None)
            
            if is_edit:
                # Update existing rule
                rule.name = self.rule_name_input.value
                rule.type = ExpertEventRuleType.TRADING_RECOMMENDATION_RULE
                rule.subtype = AnalysisUseCase(self.rule_subtype_select.value) if self.rule_subtype_select.value else None
                rule.triggers = triggers_data
                rule.actions = actions_data
                rule.continue_processing = self.continue_processing_checkbox.value
                
                update_instance(rule)
                logger.info(f"Updated rule: {rule.id}")
            else:
                # Create new rule
                new_rule = EventAction(
                    name=self.rule_name_input.value,
                    type=ExpertEventRuleType.TRADING_RECOMMENDATION_RULE,
                    subtype=AnalysisUseCase(self.rule_subtype_select.value) if self.rule_subtype_select.value else None,
                    triggers=triggers_data,
                    actions=actions_data,
                    extra_parameters={},
                    continue_processing=self.continue_processing_checkbox.value
                )
                
                rule_id = add_instance(new_rule)
                logger.info(f"Created new rule: {rule_id}")
            
            self.rules_dialog.close()
            self._update_rules_table()
            ui.notify('Rule saved successfully!', type='positive')
            for notice in notices:
                ui.notify(notice, type='warning')

        except Exception as e:
            logger.error(f"Error saving rule: {e}", exc_info=True)
            ui.notify(f"Error saving rule: {e}", type='negative')
    
    def show_ruleset_dialog(self, ruleset=None):
        """The Edit/Add Ruleset dialog: THIS ruleset's rules, in the order it evaluates them.

        WHAT THIS REPLACED. Every rule in the platform whose subtype matched was drawn
        here with a checkbox, folded shut, as one scrolling list -- so a ruleset of two
        rules was authored by hunting two ticks among dozens of irrelevant ones, and
        nothing on screen said that the sequence of those ticks decides which rule fires.

        The list now holds only the rules this ruleset links, unfolded (it is short), with
        arrows that are THE ONLY thing that changes precedence, and an "Add rules" modal
        for everything else. ``_save_ruleset`` writes ``order_index`` from this list's own
        order: it used to rebuild it from ``get_all_instances(EventAction)`` -- id order --
        so opening a hand-ranked ruleset and pressing Save silently re-ranked it.

        The cards are drawn through ``ui.utils.ruleset_view``, the same formatter the
        transaction-details dialog prints a live position's rules with, so an operator
        holding one screen against the other is not translating between two vocabularies.
        """
        from ..utils import ruleset_picker

        logger.debug(f'Showing ruleset dialog for ruleset: {ruleset.id if ruleset else "new ruleset"}')

        is_edit = ruleset is not None
        # ONE reading of a missing subtype, used by both the filter below and the Subtype
        # select further down. Read twice, it was the bug this dialog would have shipped:
        # ``Ruleset.subtype`` is nullable (the table prints "Not set", and the rules
        # importer writes whatever the payload carries), the select fell back to Enter
        # Market, and the filter fell back to None -- which matches NO rule -- so opening a
        # subtype-less ruleset emptied its list and a Save deleted every link. Falling back
        # here instead means such a ruleset opens as the Enter Market ruleset the select
        # already claimed it was, and saving repairs the missing subtype.
        subtype = (ruleset.subtype.value if is_edit and ruleset.subtype
                   else AnalysisUseCase.ENTER_MARKET.value)
        if is_edit and not ruleset.subtype:
            # SAID ONCE, ON OPEN. The default above is the right one -- it is what the
            # select already claimed -- but a subtype-less ruleset can be sitting in an
            # expert's open-positions slot, and there the default makes the drop below
            # take EVERY rule and a Save write an empty Enter Market ruleset over a live
            # exit. The operator is the only one who knows which slot it is wired into.
            ui.notify(ruleset_picker.SUBTYPE_MISSING, type='warning')

        # THE SOURCE OF TRUTH for what this dialog will save, seeded from the LINK table in
        # ``order_index`` order -- never from the global rule list, which is id order.
        # A linked rule of another subtype is dropped here, loudly: see
        # ``_drop_rules_not_matching``. Nothing is written by this drop -- the links are
        # still in the database and Cancel puts the list back -- so it says so.
        self.ruleset_rule_ids = [rule.id for rule in ruleset_event_actions(ruleset.id)] \
            if is_edit else []
        self._drop_rules_not_matching(subtype, ruleset_picker.DROPPED_FOR_SUBTYPE_PENDING)

        with self.rulesets_dialog:
            self.rulesets_dialog.clear()

            with ui.card().classes('w-full').style('width: 90vw; max-width: 1200px; height: 90vh; margin: auto; display: flex; flex-direction: column'):
                ui.label('Add Ruleset' if not is_edit else 'Edit Ruleset').classes('text-h6 mb-4')

                # Basic ruleset information
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full gap-4'):
                        self.ruleset_name_input = ui.input(
                            label='Ruleset Name',
                            value=ruleset.name if is_edit else ''
                        ).classes('flex-1').props('dense')

                        self.ruleset_subtype_select = ui.select(
                            # ``use_case``, not ``subtype``: ``value=subtype`` on the line
                            # below means the ONE reading of the missing subtype made
                            # above, and a comprehension variable of that name reads as
                            # though it were the loop's last item. It is correct today
                            # only because Python 3 scopes comprehension variables -- a
                            # coincidence, not a decision, and this is the exact double
                            # reading this dialog already shipped once.
                            options={use_case.value: ruleset_picker.subtype_label(use_case.value)
                                     for use_case in AnalysisUseCase},
                            label='Subtype (Analysis Use Case)',
                            value=subtype
                        ).classes('flex-1').props('dense')

                    self.ruleset_description_input = ui.textarea(
                        label='Description',
                        value=ruleset.description if is_edit and ruleset.description else ''
                    ).classes('w-full').props('dense rows=2')

                with ui.row().classes('w-full items-center gap-2 mt-2'):
                    self.ruleset_rules_heading = ui.label().classes('text-subtitle1')
                    ui.label(self.RULESET_PRECEDENCE_NOTE).classes('text-caption text-grey-7')
                    ui.space()
                    ui.button('Add rules', icon='add', on_click=self._open_ruleset_add_dialog) \
                        .props('dense no-caps').mark(self.MARKER_RULESET_ADD)

                self.ruleset_rules_container = ui.column().classes('w-full gap-1') \
                    .style('flex: 1; overflow-y: auto')

                # The modal's SHELL is built once with this dialog. Building it inside the
                # "Add rules" handler instead would leak a fresh dialog tree into the page
                # on every click, and a ruleset is opened and added to repeatedly. Its
                # CONTENTS depend on the current list and subtype, so they are rendered
                # into ``ruleset_candidates_container`` each time the modal opens.
                self._build_ruleset_add_dialog()
                self._render_ruleset_rules()

                with ui.row().classes('w-full justify-end mt-4'):
                    ui.button('Cancel', on_click=self.rulesets_dialog.close).props('flat')
                    ui.button('Save', on_click=lambda: self._save_ruleset(ruleset))

        # A subtype change can leave rules behind that can no longer fire here; the handler
        # drops them and SAYS which, rather than saving a rule that looks live and is not.
        self.ruleset_subtype_select.on('update:model-value',
                                       lambda: self._on_ruleset_subtype_change())

        self.rulesets_dialog.open()

    def _ruleset_rules(self):
        """The rule rows behind ``self.ruleset_rule_ids``, in that order.

        An id that no longer resolves is a rule deleted from the Rules tab while this
        dialog sat open. It is dropped AND reported: carrying a dead id into the save
        would write a link to a row that is not there, and dropping it in silence is a
        ruleset that lost a rule between opening and saving with nothing to show for it.
        """
        from ...core.db import InstanceNotFound

        rules, missing = [], []
        for rule_id in self.ruleset_rule_ids:
            try:
                rules.append(get_instance(EventAction, rule_id))
            except InstanceNotFound:
                # NAMED, not ``except Exception``: "the row is gone" is the one condition
                # this loop may absorb, and a broad handler here would report a database
                # that went away as a rule the operator deleted.
                missing.append(rule_id)
        if missing:
            self.ruleset_rule_ids = [rule.id for rule in rules]
            # IDS, not names, and deliberately so: these rows are GONE. There is nothing
            # left to read a name off -- unlike the stranded ticks in
            # ``_add_ruleset_candidates``, where the row still exists and the name is
            # printed. An id an operator can match against the Rules tab's id column beats
            # "1 rule" with nothing to identify it.
            ui.notify(f'{len(missing)} rule(s) in this ruleset no longer exist and were '
                      f'removed from the list: {missing}', type='warning')
        return rules

    def _render_ruleset_rules(self) -> None:
        """The list of cards. All unfolded: the list is short, and a rule folded shut is
        a rule the operator has to click before they can tell whether it is the one they
        meant -- which is the hunting this whole dialog was rebuilt to end."""
        from ..utils.ruleset_view import build_rule_views, render_clause

        rules = self._ruleset_rules()
        self.ruleset_rules_heading.text = f'Rules in this ruleset ({len(rules)})'
        self.ruleset_rules_container.clear()
        with self.ruleset_rules_container:
            if not rules:
                ui.label('No rules yet — "Add rules" offers the rules that match this '
                         "ruleset's subtype.").classes('text-grey-7 text-sm p-2') \
                    .mark(self.MARKER_RULESET_EMPTY)
                return
            for position, (rule, view) in enumerate(zip(rules, build_rule_views(rules))):
                with ui.card().classes('w-full q-pa-sm').mark(
                        self.MARKER_RULESET_RULE, f'{self.MARKER_RULESET_RULE}-{rule.id}'):
                    with ui.row().classes('w-full items-center gap-2 no-wrap'):
                        # The position, printed: it is the rule's PRECEDENCE, and a list
                        # whose order decides what fires must number itself.
                        ui.label(str(position + 1)).classes(
                            'text-caption text-grey-6 w-6 text-right')
                        ui.label(view.name).classes('text-body2 text-weight-bold') \
                            .mark(self.MARKER_RULESET_RULE_NAME)
                        if view.continues:
                            with ui.badge('continues', color='orange'):
                                ui.tooltip('Evaluation carries on to the next rule even '
                                           'after this one matches.')
                        ui.space()
                        ui.button(icon='arrow_upward',
                                  on_click=partial(self._move_ruleset_rule, position, -1)) \
                            .props('flat dense size=sm').mark(self.MARKER_RULESET_UP) \
                            .set_enabled(position > 0)
                        ui.button(icon='arrow_downward',
                                  on_click=partial(self._move_ruleset_rule, position, 1)) \
                            .props('flat dense size=sm').mark(self.MARKER_RULESET_DOWN) \
                            .set_enabled(position < len(rules) - 1)
                        ui.button(icon='close',
                                  on_click=partial(self._remove_ruleset_rule, rule.id)) \
                            .props('flat dense size=sm color=red') \
                            .tooltip(self.RULESET_REMOVE_TOOLTIP) \
                            .mark(self.MARKER_RULESET_REMOVE)
                    render_clause('WHEN', 'AND', view.when)
                    render_clause('THEN', 'AND', view.then)

    def _move_ruleset_rule(self, index: int, delta: int, _event=None) -> None:
        """Swap a rule with its neighbour. THE ONLY thing in this dialog that re-ranks.

        Nothing is written until Save; ``_save_ruleset`` rewrites ``order_index`` from
        this list, so precedence changes here and at no other moment.
        """
        from ..utils.ruleset_picker import moved

        self.ruleset_rule_ids = moved(self.ruleset_rule_ids, index, delta)
        self._render_ruleset_rules()

    def _remove_ruleset_rule(self, rule_id: int, _event=None) -> None:
        """UNLINK, never delete. The ``EventAction`` row is shared by every ruleset that
        links it, so deleting it from here could gut a ruleset nobody in this dialog is
        looking at. The link goes on Save; the rule itself keeps existing."""
        self.ruleset_rule_ids = [rid for rid in self.ruleset_rule_ids if rid != rule_id]
        self._render_ruleset_rules()

    def _drop_rules_not_matching(self, subtype, message: str) -> None:
        """Drop the listed rules that cannot fire under ``subtype``, and NAME them.

        Three moments need this and they must not drift apart: opening a ruleset whose
        links point at rules of another subtype (the Rules tab lets a rule's subtype be
        edited after it was linked, and an import can write any link at all), changing the
        Subtype select under a list chosen for the previous one, and the save that writes
        the links. A rule of another use case can never fire here: kept, it looks live and
        never runs; dropped in silence, the ruleset loses a rule between opening and saving
        and nothing says so. The old dialog took the silent half -- it simply never drew
        such a rule, and the save rewrote the links without it.

        ``message`` IS THE CALLER'S TO CHOOSE, and it is not decoration. This method never
        writes, but two of its callers do not write either and the third writes
        immediately afterwards, so only the caller knows whether the drop is a proposal or
        a deletion. Spelled as one constant it said "Nothing is written until you Save."
        on the save path too -- one line above "Ruleset saved successfully!", about a link
        that had just been deleted for good. See ``DROPPED_FOR_SUBTYPE_PENDING`` and
        ``DROPPED_FOR_SUBTYPE_APPLIED``.

        This method does not redraw either: it runs on open BEFORE the card container
        exists. The callers that have one redraw after calling it.
        """
        from ..utils.ruleset_picker import partition_by_subtype, subtype_label

        kept, dropped = partition_by_subtype(self._ruleset_rules(), subtype)
        if not dropped:
            return
        self.ruleset_rule_ids = [rule.id for rule in kept]
        ui.notify(message.format(
            count=len(dropped), subtype=subtype_label(subtype),
            names=', '.join(rule.name for rule in dropped)), type='warning')

    def _on_ruleset_subtype_change(self) -> None:
        """The subtype changed under a list chosen for the previous one."""
        from ..utils.ruleset_picker import DROPPED_FOR_SUBTYPE_PENDING

        self._drop_rules_not_matching(self.ruleset_subtype_select.value,
                                      DROPPED_FOR_SUBTYPE_PENDING)
        self._render_ruleset_rules()

    def _build_ruleset_add_dialog(self) -> None:
        """The Add-rules modal's shell: a search box, a tick per candidate, one confirm."""
        with ui.dialog().props('no-backdrop-dismiss').mark(
                self.MARKER_RULESET_ADD_DIALOG) as self.ruleset_add_dialog:
            with ui.card().classes('w-full').style('max-width: 720px; max-height: 80vh; '
                                                   'display: flex; flex-direction: column'):
                ui.label('Add rules to this ruleset').classes('text-subtitle1')
                ui.label("Only rules matching this ruleset's subtype, and only ones it "
                         'does not already hold.').classes('text-caption text-grey-7')
                self.ruleset_candidate_search = (
                    ui.input(placeholder='Search name, gate or action…')
                    .props('dense outlined clearable autofocus').classes('w-full')
                    .mark(self.MARKER_RULESET_ADD_SEARCH))
                self.ruleset_candidate_search.on_value_change(
                    lambda _event=None: self._render_ruleset_candidates())
                self.ruleset_candidates_container = ui.column().classes('w-full gap-1') \
                    .style('flex: 1; overflow-y: auto')
                with ui.row().classes('w-full justify-end gap-2 mt-2'):
                    ui.button('Cancel', on_click=self.ruleset_add_dialog.close).props('flat')
                    ui.button('Add selected', on_click=self._add_ruleset_candidates) \
                        .props('color=primary').mark(self.MARKER_RULESET_ADD_CONFIRM)

    def _open_ruleset_add_dialog(self, _event=None) -> None:
        # The ticks are cleared FIRST: they belong to one trip through the modal, and
        # clearing the search box fires ``on_value_change`` -> a re-render that would
        # otherwise draw the PREVIOUS trip's ticks.
        self.ruleset_candidate_checked = set()
        # A query left over from the last open would show a short list that reads as a
        # short CATALOG -- the same trap the trigger picker clears its search for.
        self.ruleset_candidate_search.value = ''
        self._render_ruleset_candidates()
        self.ruleset_add_dialog.open()

    def _render_ruleset_candidates(self) -> None:
        """The rules on offer: matching subtype, not already listed, matching the search."""
        from ..utils.ruleset_picker import addable_rules, nothing_to_add_message, search_rules
        from ..utils.ruleset_view import build_rule_views, render_clause

        query = self.ruleset_candidate_search.value or ''
        all_rules = get_all_instances(EventAction)
        offered = addable_rules(all_rules, self.ruleset_subtype_select.value,
                                self.ruleset_rule_ids)
        candidates = search_rules(offered, query)

        self.ruleset_candidates_container.clear()
        with self.ruleset_candidates_container:
            if not candidates:
                # The empty states say DIFFERENT things (see nothing_to_add_message):
                # "no rule matches" when they have simply added them all sends an
                # operator hunting for a rule already on the other side of the screen.
                ui.label(nothing_to_add_message(all_rules, self.ruleset_subtype_select.value,
                                                self.ruleset_rule_ids, query)) \
                    .classes('text-xs text-grey-6 p-2').mark(self.MARKER_RULESET_ADD_EMPTY)
                return
            for rule, view in zip(candidates, build_rule_views(candidates)):
                with ui.card().classes('w-full p-2 gap-0').mark(self.MARKER_RULESET_CANDIDATE):
                    with ui.row().classes('w-full items-center gap-2 no-wrap'):
                        # The tick is held in ``ruleset_candidate_checked``, not in the
                        # widget: typing in the search box REBUILDS this list, and a tick
                        # that lived only in the checkbox was thrown away by the next
                        # keystroke -- in a multi-select whose whole purpose is to collect
                        # several rules before confirming.
                        tick = ui.checkbox(
                            value=rule.id in self.ruleset_candidate_checked).props('dense') \
                            .mark(f'{self.MARKER_RULESET_CANDIDATE}-{rule.id}')
                        tick.on_value_change(partial(self._tick_ruleset_candidate, rule.id))
                        ui.label(view.name).classes('text-sm font-medium') \
                            .mark(self.MARKER_RULESET_CANDIDATE_NAME)
                    with ui.column().classes('gap-0 pl-8'):
                        render_clause('WHEN', 'AND', view.when)
                        render_clause('THEN', 'AND', view.then)

    def _tick_ruleset_candidate(self, rule_id: int, event) -> None:
        """Remember a tick OUTSIDE the checkbox, which the next search keystroke deletes."""
        if event.value:
            self.ruleset_candidate_checked.add(rule_id)
        else:
            self.ruleset_candidate_checked.discard(rule_id)

    def _add_ruleset_candidates(self, _event=None) -> None:
        """Every ticked rule, added in one confirm -- the reason this is a modal.

        They land at the END of the list: a rule joining the bottom of the precedence
        cannot pre-empt a rule that already works, and the arrows move it up deliberately.
        Among themselves they keep the order the MODAL listed them in -- iterating the set
        of ticks would hand the ruleset a precedence decided by Python's hashing.
        """
        from ..utils.ruleset_picker import addable_rules

        all_rules = get_all_instances(EventAction)
        offered = addable_rules(all_rules, self.ruleset_subtype_select.value,
                                self.ruleset_rule_ids)
        chosen = [rule.id for rule in offered if rule.id in self.ruleset_candidate_checked]
        stranded = self.ruleset_candidate_checked - set(chosen)
        if stranded:
            # A tick the modal can no longer honour -- the rule was deleted, or the
            # subtype changed under it. Said out loud: the operator ticked it, and a
            # confirm that quietly adds fewer rules than were ticked is a ruleset that
            # goes live missing a rule nobody knows is missing.
            #
            # BY NAME. The usual cause is a re-subtyped rule, whose row is still there, and
            # "rule 47" tells the operator nothing about which of the rules they ticked did
            # not make it in. ``all_rules`` is the list already loaded above, so naming them
            # costs no query. The fallback is for the OTHER cause -- a deleted rule, which
            # has no name left anywhere -- and it keeps the count honest either way.
            names = {rule.id: rule.name for rule in all_rules}
            stranded_names = ', '.join(names[rule_id] if rule_id in names else f'#{rule_id}'
                                       for rule_id in sorted(stranded))
            ui.notify(f'{len(stranded)} ticked rule(s) no longer match this ruleset and '
                      f'were not added: {stranded_names}', type='warning')
        if not chosen:
            if not stranded:
                # Said only when the modal has nothing else to explain: telling someone
                # who DID tick a rule that they ticked nothing contradicts the line above.
                ui.notify('No rule was ticked, so nothing was added.', type='warning')
            return
        self.ruleset_rule_ids = self.ruleset_rule_ids + chosen
        self.ruleset_add_dialog.close()
        self._render_ruleset_rules()
        ui.notify(f'{len(chosen)} rule(s) added at the end of the ruleset. '
                  f'Save to keep them.', type='positive')

    def _refuse_market_gates_on_exit_ruleset(self, subtype_value, selected_rule_ids,
                                             ruleset_id=None) -> None:
        """Refuse a market-condition gate on a ruleset destined for the OPEN-POSITIONS slot,
        on any rule that does anything but CLOSE, REDUCE or ADJUST TP/SL (plan 2026-09-24 B2).

        On the exit pass a market read that fails is unknown and the rule does not fire. That is
        safe for those actions only; an open, a ``stop_processing`` or a roll/lifecycle action
        gated on an unknown read changes the position (``assert_market_rule_actions_live``).

        The deploy importer gets this refusal from ``trade_rules_to_live_export`` and the expert
        dialog got it in Task 12 -- but the RULES editor is a third door: editing a ruleset that
        is ALREADY assigned to the open-positions slot passes through neither. Checked before
        anything is written, against the rules THIS save selects.

        The gates must also be SERVED by every expert instance already using this ruleset
        (``ruleset_id``; enabled or not, either slot): the expert dialog checks that on attach,
        and an edit of a ruleset an unprofiled expert already runs would otherwise add a market
        exit that reads ``no_context`` for ever. A new ruleset (no id) is linked to nobody. No
        market leaf, no expert query.
        """
        from ba2_common.core.market_condition_live import (
            assert_market_leaves_served_by_linked_experts,
        )

        if str(subtype_value or "") != AnalysisUseCase.OPEN_POSITIONS.value:
            return
        rules = []
        for rule_id in selected_rule_ids:
            rule = get_instance(EventAction, rule_id)
            if rule is None:
                continue
            rules.append((rule.name, rule.triggers or {}, rule.actions or {}))
        where = f"ruleset {self.ruleset_name_input.value!r}"
        assert_market_rule_actions_live(rules, where)
        fields = market_condition_fields()
        used = [(f"{name}.{key}", str(trigger["event_type"]))
                for name, triggers, _actions in rules for key, trigger in triggers.items()
                if isinstance(trigger, dict) and trigger.get("event_type") in fields]
        if used and ruleset_id is not None:
            assert_market_leaves_served_by_linked_experts(used, [ruleset_id], where=where)

    def _save_ruleset(self, ruleset=None):
        """Save the ruleset, and its rules IN THE ORDER THE DIALOG SHOWS THEM.

        Every link is deleted and rewritten, so ``order_index`` is decided here on every
        save -- which is why the order this reads from matters as much as the ids do.

        THE ROW AND ITS LINKS GO IN ONE TRANSACTION. They used to be two: the subtype was
        committed by ``update_instance`` and the links rewritten on a second connection
        afterwards. Flip a ruleset to open_positions, have the drop empty the list, and
        let the link rewrite fail -- SQLite "database is locked" from JobManager is the
        realistic way, and the raw link write carries no ``@retry_on_lock`` -- and what is
        left is a ruleset labelled open_positions still linked to enter_market rules: a
        live exit ruleset that can never fire. "The subtype and the links agree" is an
        invariant of this design, so it is written as one commit or not at all.
        """
        from ..utils.ruleset_picker import DROPPED_FOR_SUBTYPE_APPLIED

        try:
            is_edit = ruleset is not None

            # THE LIST'S OWN ORDER, which is what ``order_index`` is written from below.
            # It used to be collected by walking ``self.selected_rules``, a dict built in
            # the order of ``get_all_instances(EventAction)`` -- id order -- so a ruleset
            # ranked by hand came back re-ranked from an untouched Save. The evaluator is
            # first-match, so that silently changed which rule fires.
            #
            # Re-read from the DATABASE here rather than trusted from the last redraw,
            # because the dialog can sit open while the Rules tab DELETES a rule or
            # changes its SUBTYPE, and this is the moment the links are written. Both
            # drops say so. Note what this does NOT do: a link ADDED under the dialog --
            # by the rules importer, say -- is discarded without a word, because the
            # rewrite below is a delete-then-insert of the list on screen. Merging the two
            # would need this no-backdrop-dismiss dialog to be open in two tabs at once.
            self._drop_rules_not_matching(self.ruleset_subtype_select.value,
                                          DROPPED_FOR_SUBTYPE_APPLIED)
            selected_rule_ids = [rule.id for rule in self._ruleset_rules()]
            # REDRAWN, because those drops shortened the list the cards were built from.
            # Invisible on a save that succeeds (the dialog closes), but a save can be
            # REFUSED below and the dialog stays open -- and ``_move_ruleset_rule`` acts on
            # the position captured when the card was drawn, so an untouched screen over a
            # shorter list means the up arrow on the card showing one rule moves another.
            # It cannot live inside ``_drop_rules_not_matching``: that also runs on open,
            # before the container exists.
            self._render_ruleset_rules()

            # BEFORE any write: a market gate may not ride an open-positions ruleset.
            self._refuse_market_gates_on_exit_ruleset(
                self.ruleset_subtype_select.value, selected_rule_ids,
                ruleset.id if ruleset is not None else None)

            from sqlmodel import delete
            from ...core.models import RulesetEventActionLink

            subtype = (AnalysisUseCase(self.ruleset_subtype_select.value)
                       if self.ruleset_subtype_select.value else None)

            # ``with``, not ``session = get_db()`` + ``session.close()``: an exception
            # between the two leaked a connection still holding an open write transaction
            # on a WAL database, and every later writer then waited out its busy_timeout.
            with get_db() as session:
                if is_edit:
                    stmt = delete(RulesetEventActionLink).where(
                        RulesetEventActionLink.ruleset_id == ruleset.id)
                    session.exec(stmt)
                    for order_index, rule_id in enumerate(selected_rule_ids):
                        session.add(RulesetEventActionLink(
                            ruleset_id=ruleset.id, eventaction_id=rule_id,
                            order_index=order_index))

                    # LAST, and it is what commits: ``update_instance`` commits the session
                    # it is handed (db.py), so the delete, the inserts and the row itself
                    # land in one transaction. The row is written last so that a failure
                    # while building the links leaves the stored subtype alone rather than
                    # stranding it out of step with them.
                    ruleset.name = self.ruleset_name_input.value
                    ruleset.description = self.ruleset_description_input.value or None
                    ruleset.subtype = subtype
                    update_instance(ruleset, session=session)

                    logger.info(f"Updated ruleset: {ruleset.id}")
                else:
                    new_ruleset = Ruleset(
                        name=self.ruleset_name_input.value,
                        description=self.ruleset_description_input.value or None,
                        subtype=subtype,
                    )
                    # The same one-transaction shape as the edit path, reached the other
                    # way round: the links need the ruleset's id, and ``flush`` hands that
                    # out WITHOUT committing. So a failure while building them rolls the
                    # ruleset back too, instead of leaving an empty ruleset in the table
                    # under the name the operator thinks they saved their rules under.
                    session.add(new_ruleset)
                    session.flush()
                    ruleset_id = new_ruleset.id
                    for order_index, rule_id in enumerate(selected_rule_ids):
                        session.add(RulesetEventActionLink(
                            ruleset_id=ruleset_id, eventaction_id=rule_id,
                            order_index=order_index))
                    session.commit()

                    logger.info(f"Created new ruleset: {ruleset_id}")
            
            self.rulesets_dialog.close()
            self._update_rulesets_table()
            ui.notify('Ruleset saved successfully!', type='positive')
            
        except Exception as e:
            logger.error(f"Error saving ruleset: {e}", exc_info=True)
            ui.notify(f"Error saving ruleset: {e}", type='negative')
    
    def _on_rule_edit_click(self, msg):
        """Handle edit button click for rules."""
        logger.debug(f'Edit rule table click: {msg}')
        row = msg.args['row']
        rule_id = row['id']
        rule = get_instance(EventAction, rule_id)
        if rule:
            self.show_rule_dialog(rule)
        else:
            logger.warning(f'Rule with id {rule_id} not found')
            ui.notify('Rule not found', type='error')
    
    async def _on_rule_del_click(self, msg):
        """Handle delete button click for rules."""
        logger.debug(f'Delete rule table click: {msg}')
        row = msg.args['row']
        rule_id = row['id']
        rule = get_instance(EventAction, rule_id)
        if rule:
            # Show confirmation dialog
            with ui.dialog() as dialog, ui.card():
                ui.label(f'Delete rule "{rule.name}"?')
                ui.label('This action cannot be undone.').classes('text-grey-6')
                with ui.row():
                    ui.button('Cancel', on_click=dialog.close).props('flat')
                    ui.button('Delete', on_click=lambda: self._confirm_delete_rule(dialog, rule_id)).props('flat color=negative')
            await dialog
        else:
            logger.warning(f'Rule with id {rule_id} not found')
            ui.notify('Rule not found', type='error')
    
    def _confirm_delete_rule(self, dialog, rule_id):
        """Confirm deletion of a rule."""
        rule = get_instance(EventAction, rule_id)
        if rule:
            try:
                logger.debug(f'Deleting rule {rule_id}')
                delete_instance(rule)
                logger.info(f'Rule {rule_id} deleted')
                ui.notify('Rule deleted', type='positive')
                self._update_rules_table()
                # Also update rulesets table as rule counts may have changed
                self._update_rulesets_table()
            except Exception as e:
                logger.error(f'Error deleting rule {rule_id}: {e}', exc_info=True)
                ui.notify(f'Error deleting rule: {e}', type='negative')
        else:
            logger.warning(f'Rule with id {rule_id} not found')
            ui.notify('Rule not found', type='error')
        dialog.close()

    def _handle_delete_selected_rules(self, selected_rows):
        """Show confirmation dialog for bulk-deleting selected rules."""
        if not selected_rows:
            ui.notify('No rules selected', type='warning')
            return

        rule_ids = [row['id'] for row in selected_rows]
        names = [row['name'] for row in selected_rows]

        with ui.dialog() as dialog, ui.card():
            ui.label(f'Delete {len(rule_ids)} rule(s)?').classes('text-h6 mb-2')
            ui.label('This action cannot be undone.').classes('text-grey-6 mb-2')
            with ui.column().classes('gap-0 max-h-48 overflow-auto'):
                for name in names:
                    ui.label(f'• {name}').classes('text-sm')
            with ui.row().classes('w-full justify-end gap-2 mt-4'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Delete', on_click=lambda: self._confirm_delete_selected_rules(rule_ids, dialog)) \
                    .props('flat color=negative')
        dialog.open()

    def _confirm_delete_selected_rules(self, rule_ids, dialog):
        """Bulk-delete the confirmed set of rules, mirroring _confirm_delete_rule's error handling."""
        deleted_count = 0
        errors = []
        for rule_id in rule_ids:
            rule = get_instance(EventAction, rule_id)
            if not rule:
                errors.append(f'Rule {rule_id} not found')
                continue
            try:
                logger.debug(f'Deleting rule {rule_id}')
                delete_instance(rule)
                deleted_count += 1
                logger.info(f'Rule {rule_id} deleted')
            except Exception as e:
                logger.error(f'Error deleting rule {rule_id}: {e}', exc_info=True)
                errors.append(f'Rule {rule_id}: {e}')

        if deleted_count:
            ui.notify(f'Deleted {deleted_count} rule(s)', type='positive')
        if errors:
            error_msg = '; '.join(errors[:3])
            if len(errors) > 3:
                error_msg += f'... and {len(errors) - 3} more errors'
            ui.notify(f'Errors: {error_msg}', type='negative')

        dialog.close()
        self.rules_table.selected = []
        self._update_rules_table()
        # Rule counts on rulesets may have changed
        self._update_rulesets_table()

    def _on_rule_duplicate_click(self, msg):
        """Handle duplicate button click for rules."""
        logger.debug(f'Duplicate rule table click: {msg}')
        row = msg.args['row']
        rule_id = row['id']
        rule = get_instance(EventAction, rule_id)
        if rule:
            try:
                logger.debug(f'Duplicating rule {rule_id}')
                
                # Create a new rule with copied data
                new_rule = EventAction(
                    name=f"{rule.name} (Copy)",
                    type=rule.type,
                    subtype=rule.subtype,
                    continue_processing=rule.continue_processing,
                    triggers=rule.triggers.copy() if rule.triggers else {},
                    actions=rule.actions.copy() if rule.actions else {}
                )
                
                new_rule_id = add_instance(new_rule)
                logger.info(f'Rule {rule_id} duplicated as {new_rule_id}')
                
                # Get fresh instance from database to avoid detached instance error
                new_rule_fresh = get_instance(EventAction, new_rule_id)
                rule_name = new_rule_fresh.name if new_rule_fresh else f"Rule {new_rule_id}"
                
                ui.notify(f'Rule duplicated successfully as "{rule_name}"', type='positive')
                self._update_rules_table()
            except Exception as e:
                logger.error(f'Error duplicating rule {rule_id}: {e}', exc_info=True)
                ui.notify(f'Error duplicating rule: {e}', type='negative')
        else:
            logger.warning(f'Rule with id {rule_id} not found')
            ui.notify('Rule not found', type='error')
    
    def _on_ruleset_test_click(self, msg):
        """Handle test button click for rulesets."""
        logger.debug(f'Test ruleset table click: {msg}')
        row = msg.args['row']
        ruleset_id = row['id']
        ruleset_name = row['name']
        
        # Navigate to ruleset test page with the selected ruleset
        logger.info(f'Navigating to ruleset test page for ruleset: {ruleset_name} (ID: {ruleset_id})')
        ui.navigate.to(f'/rulesettest?ruleset_id={ruleset_id}')
    
    def _on_ruleset_edit_click(self, msg):
        """Handle edit button click for rulesets."""
        logger.debug(f'Edit ruleset table click: {msg}')
        row = msg.args['row']
        ruleset_id = row['id']
        ruleset = get_instance(Ruleset, ruleset_id)
        if ruleset:
            self.show_ruleset_dialog(ruleset)
        else:
            logger.warning(f'Ruleset with id {ruleset_id} not found')
            ui.notify('Ruleset not found', type='error')
    
    async def _on_ruleset_del_click(self, msg):
        """Handle delete button click for rulesets."""
        logger.debug(f'Delete ruleset table click: {msg}')
        row = msg.args['row']
        ruleset_id = row['id']
        ruleset = get_instance(Ruleset, ruleset_id)
        if ruleset:
            # Show confirmation dialog
            with ui.dialog() as dialog, ui.card():
                ui.label(f'Delete ruleset "{ruleset.name}"?')
                ui.label('This will also delete all rule associations. This action cannot be undone.').classes('text-grey-6')
                with ui.row():
                    ui.button('Cancel', on_click=dialog.close).props('flat')
                    ui.button('Delete', on_click=lambda: self._confirm_delete_ruleset(dialog, ruleset_id)).props('flat color=negative')
            await dialog
        else:
            logger.warning(f'Ruleset with id {ruleset_id} not found')
            ui.notify('Ruleset not found', type='error')
    
    def _confirm_delete_ruleset(self, dialog, ruleset_id):
        """Confirm deletion of a ruleset."""
        ruleset = get_instance(Ruleset, ruleset_id)
        if ruleset:
            try:
                logger.debug(f'Deleting ruleset {ruleset_id}')
                # Delete associations first
                session = get_db()
                from sqlmodel import delete
                from ...core.models import RulesetEventActionLink
                stmt = delete(RulesetEventActionLink).where(RulesetEventActionLink.ruleset_id == ruleset_id)
                session.exec(stmt)
                session.commit()
                session.close()
                
                # Delete the ruleset
                delete_instance(ruleset)
                logger.info(f'Ruleset {ruleset_id} deleted')
                ui.notify('Ruleset deleted', type='positive')
                self._update_rulesets_table()
            except Exception as e:
                logger.error(f'Error deleting ruleset {ruleset_id}: {e}', exc_info=True)
                ui.notify(f'Error deleting ruleset: {e}', type='negative')
        else:
            logger.warning(f'Ruleset with id {ruleset_id} not found')
            ui.notify('Ruleset not found', type='error')
        dialog.close()

    def _handle_delete_selected_rulesets(self, selected_rows):
        """Show confirmation dialog for bulk-deleting selected rulesets."""
        if not selected_rows:
            ui.notify('No rulesets selected', type='warning')
            return

        ruleset_ids = [row['id'] for row in selected_rows]
        names = [row['name'] for row in selected_rows]

        with ui.dialog() as dialog, ui.card():
            ui.label(f'Delete {len(ruleset_ids)} ruleset(s)?').classes('text-h6 mb-2')
            ui.label('This will also delete all rule associations. This action cannot be undone.') \
                .classes('text-grey-6 mb-2')
            with ui.column().classes('gap-0 max-h-48 overflow-auto'):
                for name in names:
                    ui.label(f'• {name}').classes('text-sm')
            with ui.row().classes('w-full justify-end gap-2 mt-4'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Delete', on_click=lambda: self._confirm_delete_selected_rulesets(ruleset_ids, dialog)) \
                    .props('flat color=negative')
        dialog.open()

    def _confirm_delete_selected_rulesets(self, ruleset_ids, dialog):
        """Bulk-delete the confirmed set of rulesets, mirroring _confirm_delete_ruleset's
        link-cleanup and error handling."""
        from sqlmodel import delete
        from ...core.models import RulesetEventActionLink

        deleted_count = 0
        errors = []
        for ruleset_id in ruleset_ids:
            ruleset = get_instance(Ruleset, ruleset_id)
            if not ruleset:
                errors.append(f'Ruleset {ruleset_id} not found')
                continue
            try:
                logger.debug(f'Deleting ruleset {ruleset_id}')
                session = get_db()
                stmt = delete(RulesetEventActionLink).where(RulesetEventActionLink.ruleset_id == ruleset_id)
                session.exec(stmt)
                session.commit()
                session.close()

                delete_instance(ruleset)
                deleted_count += 1
                logger.info(f'Ruleset {ruleset_id} deleted')
            except Exception as e:
                logger.error(f'Error deleting ruleset {ruleset_id}: {e}', exc_info=True)
                errors.append(f'Ruleset {ruleset_id}: {e}')

        if deleted_count:
            ui.notify(f'Deleted {deleted_count} ruleset(s)', type='positive')
        if errors:
            error_msg = '; '.join(errors[:3])
            if len(errors) > 3:
                error_msg += f'... and {len(errors) - 3} more errors'
            ui.notify(f'Errors: {error_msg}', type='negative')

        dialog.close()
        self.rulesets_table.selected = []
        self._update_rulesets_table()

    def _on_ruleset_duplicate_click(self, msg):
        """Handle duplicate button click for rulesets."""
        logger.debug(f'Duplicate ruleset table click: {msg}')
        row = msg.args['row']
        ruleset_id = row['id']
        
        session = get_db()
        try:
            # Get the original ruleset with relationships loaded
            from sqlmodel import select
            from sqlalchemy.orm import selectinload
            from ...core.models import RulesetEventActionLink
            
            statement = select(Ruleset).where(Ruleset.id == ruleset_id).options(selectinload(Ruleset.event_actions))
            ruleset = session.scalars(statement).first()
            
            if ruleset:
                logger.debug(f'Duplicating ruleset {ruleset_id}')
                
                # Create a new ruleset with copied data
                new_ruleset = Ruleset(
                    name=f"{ruleset.name} (Copy)",
                    description=ruleset.description,
                    subtype=ruleset.subtype
                )
                
                new_ruleset_id = add_instance(new_ruleset, session)
                session.commit()
                
                # Copy the rule associations with their order
                if ruleset.event_actions:
                    # Get the link records to preserve order
                    links_statement = select(RulesetEventActionLink).where(
                        RulesetEventActionLink.ruleset_id == ruleset_id
                    ).order_by(RulesetEventActionLink.order_index)
                    links = session.exec(links_statement).all()
                    
                    for link in links:
                        new_link = RulesetEventActionLink(
                            ruleset_id=new_ruleset_id,
                            eventaction_id=link.eventaction_id,
                            order_index=link.order_index
                        )
                        session.add(new_link)
                    
                    session.commit()
                
                logger.info(f'Ruleset {ruleset_id} duplicated as {new_ruleset_id} with {len(ruleset.event_actions) if ruleset.event_actions else 0} rules')
                ui.notify(f'Ruleset duplicated successfully as "{new_ruleset.name}"', type='positive')
                self._update_rulesets_table()
            else:
                logger.warning(f'Ruleset with id {ruleset_id} not found')
                ui.notify('Ruleset not found', type='error')
                
        except Exception as e:
            logger.error(f'Error duplicating ruleset {ruleset_id}: {e}', exc_info=True)
            ui.notify(f'Error duplicating ruleset: {e}', type='negative')
        finally:
            session.close()
    

class BatchCleanupTab:
    """Tab for batch cleanup operations across multiple experts."""
    
    def __init__(self):
        """Initialize batch cleanup tab UI."""
        self.expert_checkboxes = {}
        self.cleanup_days_input = None
        self.cleanup_type_select = None
        self.cleanup_status_checkboxes = {}
        self.cleanup_stats_container = None
        self.cleanup_preview_container = None
        self.cleanup_execute_button = None
        # trade_action_result age-based retention (blank payload / delete row)
        self.tar_blank_days_input = None
        self.tar_delete_days_input = None
        self.tar_preview_container = None
        # replay recordings (the live decision recorder's store)
        self.replay_days_input = None
        self.replay_stats_container = None
        self.replay_preview_container = None
        self.render()
    
    def render(self):
        """Render the batch cleanup tab UI."""
        logger.debug('Rendering BatchCleanupTab UI')
        
        with ui.card().classes('w-full'):
            ui.label('Batch Database Cleanup').classes('text-h6 mb-2')
            ui.label('Clean up old market analysis records across multiple experts at once.').classes('text-body2 mb-4')
            ui.label('⚠️ Analyses with open transactions will never be deleted.').classes('text-caption text-orange mb-4')
            
            # Expert selection
            with ui.card().classes('w-full mb-4'):
                ui.label('Select Experts to Clean').classes('text-subtitle2 mb-2')
                ui.label('Choose which experts to clean up. Each selected expert will have its old analyses removed.').classes('text-body2 mb-4')
                
                with ui.row().classes('w-full gap-2 mb-2'):
                    ui.button('Select All', on_click=self._select_all_experts, icon='select_all').props('outline dense')
                    ui.button('Deselect All', on_click=self._deselect_all_experts, icon='deselect').props('outline dense')
                
                # Get all expert instances
                with get_db() as session:
                    expert_instances = session.exec(select(ExpertInstance)).all()
                
                if not expert_instances:
                    ui.label('No experts found in the system.').classes('text-grey')
                else:
                    with ui.column().classes('w-full'):
                        for expert in expert_instances:
                            # Get display name
                            if expert.alias:
                                display_name = f"{expert.alias} (ID: {expert.id})"
                            else:
                                display_name = f"{expert.expert} (ID: {expert.id})"
                            
                            # Create checkbox
                            self.expert_checkboxes[expert.id] = ui.checkbox(
                                display_name,
                                value=False
                            ).classes('mb-2')
            
            # Statistics section
            with ui.card().classes('w-full mb-4'):
                ui.label('Database Statistics').classes('text-subtitle2 mb-2')
                self.cleanup_stats_container = ui.column().classes('w-full')
                with self.cleanup_stats_container:
                    ui.label('Select experts and click "Refresh Statistics" to see current data.').classes('text-body2 text-grey')
                
                refresh_button(self._refresh_batch_statistics, label='Refresh Statistics').classes('mt-2')
            
            # Cleanup configuration
            with ui.card().classes('w-full mb-4'):
                ui.label('Cleanup Configuration').classes('text-subtitle2 mb-2')
                
                # Days to keep
                ui.label('Analyses older than this many days will be cleaned up:').classes('text-body2 mb-2')
                self.cleanup_days_input = ui.number(
                    label='Days to Keep',
                    value=30,
                    min=1,
                    max=365,
                    step=1,
                    format='%.0f'
                ).classes('w-full mb-4').props('outlined')
                
                # Cleanup type selector
                ui.label('What to delete:').classes('text-body2 mb-2')
                self.cleanup_type_select = ui.select(
                    label='Cleanup Scope',
                    value='all',
                    options={
                        'all': '🗑️ All Data - Delete analyses AND their outputs/recommendations',
                        'outputs_only': '📄 Outputs Only - Keep analyses, delete outputs/recommendations'
                    }
                ).classes('w-full mb-4').props('outlined')
                
                # Status filter
                ui.label('Select which analysis statuses to clean up:').classes('text-body2 mb-2')
                with ui.column().classes('w-full mb-4'):
                    self.cleanup_status_checkboxes = {}
                    for status in MarketAnalysisStatus:
                        # Default: clean up COMPLETED and FAILED, but not PENDING, RUNNING, or CANCELLED
                        default_checked = status in [MarketAnalysisStatus.COMPLETED, MarketAnalysisStatus.FAILED]
                        self.cleanup_status_checkboxes[status] = ui.checkbox(
                            status.value.upper(),
                            value=default_checked
                        ).classes('mb-2')
                
                # Option to delete outputs from open transactions
                ui.label('Advanced Options:').classes('text-body2 mt-4 mb-2')
                self.delete_outputs_from_open_transactions_checkbox = ui.checkbox(
                    'Delete outputs from analyses with open transactions',
                    value=False
                ).classes('mb-2')
                ui.label('⚠️ Enable this to delete old analysis outputs even if the transaction is still open. This reduces database size but removes historical analysis data.').classes('text-caption text-grey mb-2')
            
            ui.label('⚠️ Analyses with open transactions will never be deleted.').classes('text-caption text-orange mb-2')
            
            # Activity Log Cleanup Section
            with ui.card().classes('w-full mb-4'):
                ui.label('Activity Log Cleanup').classes('text-subtitle2 mb-2')
                ui.label('Clean up old activity log entries to reduce database size.').classes('text-body2 mb-4')
                
                # Activity log statistics
                self.activity_log_stats_container = ui.column().classes('w-full mb-4')
                with self.activity_log_stats_container:
                    ui.label('Click "Refresh Activity Log Stats" to see current data.').classes('text-body2 text-grey')
                
                refresh_button(self._refresh_activity_log_stats, label='Refresh Activity Log Stats').classes('mb-4')
                
                # Days to keep input for activity logs
                ui.label('Delete activity logs older than:').classes('text-body2 mb-2')
                self.activity_log_days_input = ui.number(
                    label='Days to Keep',
                    value=60,
                    min=1,
                    max=365,
                    step=1,
                    format='%.0f'
                ).classes('w-full mb-4').props('outlined')
                
                # Action button for activity log cleanup
                with ui.row().classes('w-full gap-2 justify-end'):
                    ui.button(
                        'Clean Activity Logs',
                        icon='delete',
                        on_click=self._execute_activity_log_cleanup
                    ).props('color=warning outline')

            self._render_trade_action_result_retention()
            self._render_replay_retention()

            # Preview results container
            with ui.card().classes('w-full mb-4'):
                ui.label('Preview').classes('text-subtitle2 mb-2')
                self.cleanup_preview_container = ui.column().classes('w-full')
                with self.cleanup_preview_container:
                    ui.label('Click "Preview Cleanup" to see what will be deleted.').classes('text-body2 text-grey')
            
            # Action buttons
            with ui.row().classes('w-full gap-2 justify-end'):
                ui.button(
                    'Preview Cleanup',
                    icon='visibility',
                    on_click=self._preview_batch_cleanup
                ).props('outline')
                
                self.cleanup_execute_button = ui.button(
                    'Execute Cleanup',
                    icon='delete_sweep',
                    on_click=self._execute_batch_cleanup
                ).props('color=warning')
                self.cleanup_execute_button.set_enabled(False)  # Disabled until preview is run
    
    def _select_all_experts(self):
        """Select all expert checkboxes."""
        for checkbox in self.expert_checkboxes.values():
            checkbox.value = True
    
    def _deselect_all_experts(self):
        """Deselect all expert checkboxes."""
        for checkbox in self.expert_checkboxes.values():
            checkbox.value = False
    
    def _get_selected_expert_ids(self) -> List[int]:
        """Get list of selected expert IDs."""
        return [
            expert_id for expert_id, checkbox in self.expert_checkboxes.items()
            if checkbox.value
        ]
    
    def _refresh_batch_statistics(self):
        """Refresh statistics for selected experts."""
        self.cleanup_stats_container.clear()
        
        selected_expert_ids = self._get_selected_expert_ids()
        
        if not selected_expert_ids:
            with self.cleanup_stats_container:
                ui.label('⚠️ Please select at least one expert.').classes('text-orange')
            return
        
        try:
            # Aggregate statistics across all selected experts
            total_analyses = 0
            total_outputs = 0
            total_recommendations = 0
            combined_by_status = {}
            combined_by_age = {
                '7_days': 0,
                '30_days': 0,
                '90_days': 0,
                '180_days': 0,
                'older': 0
            }
            
            for expert_id in selected_expert_ids:
                stats = get_cleanup_statistics(expert_id)
                total_analyses += stats['total_analyses']
                total_outputs += stats['total_outputs']
                total_recommendations += stats['total_recommendations']
                
                # Combine status counts
                for status, count in stats['analyses_by_status'].items():
                    combined_by_status[status] = combined_by_status.get(status, 0) + count
                
                # Combine age counts
                for age_key, count in stats['analyses_by_age'].items():
                    combined_by_age[age_key] += count
            
            with self.cleanup_stats_container:
                ui.label(f'Statistics for {len(selected_expert_ids)} selected expert(s)').classes('text-body2 mb-2')
                
                with ui.grid(columns=2).classes('w-full gap-4 mb-4'):
                    # Total analyses
                    with ui.card().classes('p-4'):
                        ui.label('Total Analyses').classes('text-caption text-grey')
                        ui.label(str(total_analyses)).classes('text-h6')
                    
                    # Total outputs
                    with ui.card().classes('p-4'):
                        ui.label('Total Outputs').classes('text-caption text-grey')
                        ui.label(str(total_outputs)).classes('text-h6')
                
                # By status
                if combined_by_status:
                    ui.label('Analyses by Status:').classes('text-body2 mt-4 mb-2')
                    with ui.grid(columns=3).classes('w-full gap-2'):
                        for status, count in sorted(combined_by_status.items()):
                            with ui.card().classes('p-2'):
                                ui.label(status.upper()).classes('text-caption text-grey')
                                ui.label(str(count)).classes('text-subtitle2')
                
                # By age
                ui.label('Analyses by Age:').classes('text-body2 mt-4 mb-2')
                with ui.grid(columns=5).classes('w-full gap-2'):
                    age_labels = {
                        '7_days': '< 7 days',
                        '30_days': '7-30 days',
                        '90_days': '30-90 days',
                        '180_days': '90-180 days',
                        'older': '> 180 days'
                    }
                    for age_key, label in age_labels.items():
                        count = combined_by_age.get(age_key, 0)
                        with ui.card().classes('p-2'):
                            ui.label(label).classes('text-caption text-grey')
                            ui.label(str(count)).classes('text-subtitle2')
        
        except Exception as e:
            logger.error(f'Error refreshing batch statistics: {e}')
            with self.cleanup_stats_container:
                ui.label(f'Error loading statistics: {str(e)}').classes('text-negative')
    
    def _preview_batch_cleanup(self):
        """Preview cleanup for selected experts."""
        import asyncio
        
        self.cleanup_preview_container.clear()
        
        selected_expert_ids = self._get_selected_expert_ids()
        
        if not selected_expert_ids:
            with self.cleanup_preview_container:
                ui.label('⚠️ Please select at least one expert.').classes('text-orange')
            self.cleanup_execute_button.set_enabled(False)
            return
        
        try:
            # Get selected statuses
            selected_statuses = [
                status for status, checkbox in self.cleanup_status_checkboxes.items()
                if checkbox.value
            ]
            
            if not selected_statuses:
                with self.cleanup_preview_container:
                    ui.label('⚠️ Please select at least one status to clean up.').classes('text-orange')
                self.cleanup_execute_button.set_enabled(False)
                return
            
            # Get days to keep
            days_to_keep = int(self.cleanup_days_input.value)
            cleanup_type = self.cleanup_type_select.value
            
            logger.info(f"Starting batch cleanup preview: days_to_keep={days_to_keep}, experts={len(selected_expert_ids)}, "
                       f"cleanup_type={cleanup_type}, statuses={selected_statuses}")
            
            # Show progress indicator
            with self.cleanup_preview_container:
                progress_label = ui.label('Analyzing database for cleanup candidates...').classes('text-body2')
                progress_bar = ui.linear_progress(value=0.1).classes('w-full')
            
            async def run_preview():
                """Run preview in background and update UI."""
                try:
                    logger.info('[BATCH PREVIEW] Starting database query for all selected experts')
                    progress_label.set_text('Fetching analyses from database for all experts...')
                    progress_bar.set_value(0.2)
                    
                    # Run preview in thread pool to avoid blocking
                    loop = asyncio.get_event_loop()
                    
                    # Aggregate preview across all selected experts
                    def aggregate_previews():
                        total_deletable = 0
                        total_protected = 0
                        total_outputs_deleted = 0
                        total_recommendations_deleted = 0
                        combined_preview_items = []
                        
                        for expert_id in selected_expert_ids:
                            preview = preview_cleanup(
                                days_to_keep=days_to_keep,
                                statuses=selected_statuses,
                                expert_instance_id=expert_id
                            )
                            
                            total_deletable += preview['deletable_analyses']
                            total_protected += preview['protected_analyses']
                            total_outputs_deleted += preview['estimated_outputs_deleted']
                            total_recommendations_deleted += preview['estimated_recommendations_deleted']
                            
                            # Add expert ID to preview items
                            for item in preview['preview_items']:
                                item['expert_id'] = expert_id
                                combined_preview_items.append(item)
                        
                        return {
                            'total_deletable': total_deletable,
                            'total_protected': total_protected,
                            'total_outputs_deleted': total_outputs_deleted,
                            'total_recommendations_deleted': total_recommendations_deleted,
                            'combined_preview_items': combined_preview_items
                        }
                    
                    results = await loop.run_in_executor(None, aggregate_previews)
                    
                    logger.info(f"[BATCH PREVIEW] Database query complete: {results['total_deletable']} deletable, "
                              f"{results['total_protected']} protected analyses across {len(selected_expert_ids)} experts")
                    
                    # Update progress
                    progress_label.set_text('Preparing preview display...')
                    progress_bar.set_value(0.8)
                    
                    # Clear and rebuild display
                    self.cleanup_preview_container.clear()
                    
                    with self.cleanup_preview_container:
                        # Summary
                        with ui.card().classes('w-full p-4 mb-4').style('border: 2px solid orange'):
                            # Show cleanup type and scope
                            scope_text = "All Data (Analyses + Outputs + Recommendations)" if cleanup_type == "all" else "Outputs & Recommendations Only"
                            ui.label(f'✓ Batch Cleanup Summary - {scope_text}').classes('text-subtitle2 mb-2')
                            ui.label(f'Across {len(selected_expert_ids)} selected expert(s)').classes('text-body2 mb-2')
                            
                            if results['total_deletable'] == 0:
                                ui.label('✅ No analyses to clean up with current settings.').classes('text-positive')
                                self.cleanup_execute_button.set_enabled(False)
                                logger.info("No analyses matched batch cleanup criteria")
                                return
                            
                            with ui.grid(columns=2).classes('w-full gap-4'):
                                with ui.column():
                                    if cleanup_type == "all":
                                        ui.label(f"Will delete: {results['total_deletable']} analyses").classes('text-body1 font-bold text-orange')
                                    else:
                                        ui.label(f"Will delete outputs for: {results['total_deletable']} analyses").classes('text-body1 font-bold text-orange')
                                    ui.label(f"Protected: {results['total_protected']} analyses (have open transactions)").classes('text-body2')
                                
                                with ui.column():
                                    ui.label(f"Outputs to delete: {results['total_outputs_deleted']}").classes('text-body2')
                                    ui.label(f"Recommendations to delete: {results['total_recommendations_deleted']}").classes('text-body2')
                        
                        # Details table
                        if results['combined_preview_items']:
                            ui.label(f'Sample of analyses to be deleted (up to 100 of {results["total_deletable"]}):').classes('text-body2 mt-4 mb-2')
                            
                            columns = [
                                {'name': 'expert_id', 'label': 'Expert ID', 'field': 'expert_id', 'align': 'left', 'sortable': True},
                                {'name': 'id', 'label': 'Analysis ID', 'field': 'id', 'align': 'left', 'sortable': True},
                                {'name': 'symbol', 'label': 'Symbol', 'field': 'symbol', 'align': 'left', 'sortable': True},
                                {'name': 'status', 'label': 'Status', 'field': 'status', 'align': 'left', 'sortable': True},
                                {'name': 'created_at', 'label': 'Created', 'field': 'created_at', 'align': 'left', 'sortable': True},
                                {'name': 'outputs_count', 'label': 'Outputs', 'field': 'outputs_count', 'align': 'right', 'sortable': True},
                                {'name': 'recommendations_count', 'label': 'Recs', 'field': 'recommendations_count', 'align': 'right', 'sortable': True}
                            ]
                            
                            ui.table(
                                columns=columns,
                                rows=results['combined_preview_items'][:100],
                                row_key='id'
                            ).classes('w-full')
                        
                        # Complete
                        progress_bar.set_value(1.0)
                        ui.label('✓ Preview ready').classes('text-positive text-caption mt-2')
                        
                        # Enable execute button
                        self.cleanup_execute_button.set_enabled(True)
                        logger.info("Batch cleanup preview display completed successfully")
                
                except Exception as e:
                    logger.error(f'Error running batch cleanup preview: {e}', exc_info=True)
                    self.cleanup_preview_container.clear()
                    with self.cleanup_preview_container:
                        ui.label(f'❌ Error: {str(e)}').classes('text-negative')
                    self.cleanup_execute_button.set_enabled(False)
            
            # Schedule the async function to run
            asyncio.ensure_future(run_preview())
        
        except Exception as e:
            logger.error(f'Error starting batch cleanup preview: {e}', exc_info=True)
            with self.cleanup_preview_container:
                ui.label(f'❌ Error: {str(e)}').classes('text-negative')
            self.cleanup_execute_button.set_enabled(False)
    
    def _execute_batch_cleanup(self):
        """Execute batch cleanup with confirmation."""
        # Create confirmation dialog
        with ui.dialog() as dialog, ui.card():
            ui.label('⚠️ Confirm Batch Cleanup').classes('text-h6 mb-4')
            
            selected_count = len(self._get_selected_expert_ids())
            ui.label(f'This will permanently delete the previewed analyses from {selected_count} expert(s).').classes('text-body1 mb-4')
            ui.label('Are you sure you want to continue?').classes('text-body2 mb-4')
            
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Delete', on_click=lambda: self._perform_batch_cleanup(dialog)).props('color=negative')
        
        dialog.open()
    
    def _perform_batch_cleanup(self, dialog):
        """Perform the actual batch cleanup operation (async)."""
        import asyncio
        
        dialog.close()
        
        selected_expert_ids = self._get_selected_expert_ids()
        cleanup_type = self.cleanup_type_select.value
        
        try:
            # Get selected statuses
            selected_statuses = [
                status for status, checkbox in self.cleanup_status_checkboxes.items()
                if checkbox.value
            ]
            
            # Get days to keep
            days_to_keep = int(self.cleanup_days_input.value)
            
            # Show progress
            self.cleanup_preview_container.clear()
            with self.cleanup_preview_container:
                progress_label = ui.label('Starting batch cleanup operation...').classes('text-body2')
                progress_bar = ui.linear_progress(value=0).classes('w-full')
                status_log = ui.column().classes('w-full p-2 bg-grey-2 rounded text-caption')
            
            logger.info(f"Starting batch cleanup execution: days_to_keep={days_to_keep}, experts={len(selected_expert_ids)}, "
                       f"cleanup_type={cleanup_type}, statuses={selected_statuses}")
            
            async def run_batch_cleanup():
                """Run batch cleanup in background and update UI."""
                try:
                    def log_status(msg):
                        logger.info(f"[BATCH CLEANUP] {msg}")
                        with status_log:
                            ui.label(f"• {msg}").classes('text-caption')
                    
                    loop = asyncio.get_event_loop()
                    scope_text = "all data" if cleanup_type == "all" else "outputs only"
                    log_status(f"Starting batch cleanup (scope: {scope_text}, {len(selected_expert_ids)} experts)...")
                    progress_bar.set_value(0.1)
                    
                    # Run cleanup in thread pool
                    progress_label.set_text('Executing batch cleanup (this may take a few moments)...')
                    log_status("Executing cleanup for each expert...")
                    progress_bar.set_value(0.2)
                    
                    # Execute cleanup for each expert
                    def execute_all_cleanups():
                        total_analyses_deleted = 0
                        total_analyses_protected = 0
                        total_outputs_deleted = 0
                        total_recommendations_deleted = 0
                        all_errors = []
                        
                        for i, expert_id in enumerate(selected_expert_ids):
                            cleanup_result = execute_cleanup(
                                days_to_keep=days_to_keep,
                                statuses=selected_statuses,
                                expert_instance_id=expert_id,
                                outputs_only=(cleanup_type == "outputs_only"),
                                delete_outputs_from_open_transactions=self.delete_outputs_from_open_transactions_checkbox.value
                            )
                            
                            if cleanup_result['success']:
                                total_analyses_deleted += cleanup_result['analyses_deleted']
                                total_analyses_protected += cleanup_result['analyses_protected']
                                total_outputs_deleted += cleanup_result['outputs_deleted']
                                total_recommendations_deleted += cleanup_result['recommendations_deleted']
                                
                                if cleanup_result['errors']:
                                    all_errors.extend(cleanup_result['errors'])
                            else:
                                all_errors.extend(cleanup_result['errors'])
                        
                        return {
                            'total_analyses_deleted': total_analyses_deleted,
                            'total_analyses_protected': total_analyses_protected,
                            'total_outputs_deleted': total_outputs_deleted,
                            'total_recommendations_deleted': total_recommendations_deleted,
                            'all_errors': all_errors
                        }
                    
                    cleanup_result = await loop.run_in_executor(None, execute_all_cleanups)
                    
                    progress_bar.set_value(0.8)
                    
                    # Log results based on cleanup type
                    if cleanup_type == "all":
                        log_status(f"Deleted {cleanup_result['total_analyses_deleted']} analyses")
                    else:
                        log_status(f"Kept {cleanup_result['total_analyses_deleted']} analyses (outputs deleted)")
                    log_status(f"Protected {cleanup_result['total_analyses_protected']} analyses with open transactions")
                    log_status(f"Deleted {cleanup_result['total_outputs_deleted']} analysis outputs")
                    log_status(f"Deleted {cleanup_result['total_recommendations_deleted']} expert recommendations")
                    
                    if cleanup_result['all_errors']:
                        log_status(f"⚠️ {len(cleanup_result['all_errors'])} errors occurred during cleanup")
                        for i, error in enumerate(cleanup_result['all_errors'][:5], 1):
                            log_status(f"  Error {i}: {error}")
                        if len(cleanup_result['all_errors']) > 5:
                            log_status(f"  ... and {len(cleanup_result['all_errors']) - 5} more errors")
                    
                    # Complete
                    progress_bar.set_value(1.0)
                    log_status("✓ Batch cleanup completed successfully")
                    
                    # Clear preview and disable button
                    self.cleanup_preview_container.clear()
                    with self.cleanup_preview_container:
                        ui.label('Click "Preview Cleanup" to see what will be deleted.').classes('text-body2 text-grey')
                    
                    self.cleanup_execute_button.set_enabled(False)
                    
                    # Refresh statistics
                    if selected_expert_ids:
                        self._refresh_batch_statistics()
                    
                    logger.info(f"Batch cleanup completed: {cleanup_result['total_analyses_deleted']} analyses deleted, "
                              f"{cleanup_result['total_analyses_protected']} protected")
                
                except Exception as e:
                    logger.error(f'Error running batch cleanup: {e}', exc_info=True)
                    self.cleanup_preview_container.clear()
                    with self.cleanup_preview_container:
                        ui.label(f'❌ Error: {str(e)}').classes('text-negative')
                    self.cleanup_execute_button.set_enabled(False)
            
            # Schedule the async function to run
            asyncio.ensure_future(run_batch_cleanup())
        
        except Exception as e:
            logger.error(f'Error starting batch cleanup: {e}', exc_info=True)
            self.cleanup_preview_container.clear()
            with self.cleanup_preview_container:
                ui.label(f'❌ Error: {str(e)}').classes('text-negative')
            self.cleanup_execute_button.set_enabled(False)
    
    # -----------------------------------------------------------------
    # Trade Action Result retention (blank payload / delete row, by age)
    #
    # PART OF THIS TOOL, not a parallel one. ``trade_action_result`` is the biggest
    # table on the live database (12,221 rows / 189.7 MB, of which 188.2 MB is the
    # ``data`` JSON) and the cleanup above can only reach it THROUGH a deletable
    # analysis — which it refuses to delete while a transaction is open. So it lives
    # here, next to the buttons the user already presses for this problem.
    #
    # THE ONE THING THAT MUST BE VISIBLE. These two windows deliberately IGNORE the
    # open-transaction protection the section above honours: a 180-day-old action
    # record on a still-open position is exactly what needs reclaiming. That is a
    # decision, not an accident, so the preview names the number of affected rows
    # rather than leaving the user to discover it afterwards.
    # -----------------------------------------------------------------

    def _render_trade_action_result_retention(self):
        """Render the trade_action_result retention card."""
        with ui.card().classes('w-full mb-4'):
            ui.label('Trade Action Result Retention').classes('text-subtitle2 mb-2')
            ui.label(
                'Trade action results are the largest table in the database, almost '
                'entirely because of one JSON payload column. Two independent windows: '
                'blank the payload after a short one (the row, its timestamps and its '
                'summary fields are kept), delete the row after a long one.'
            ).classes('text-body2 mb-2')
            ui.label(
                '⚠️ Unlike the analysis cleanup above, these windows also apply to rows '
                'whose transaction is still OPEN. The preview says how many.'
            ).classes('text-caption text-orange mb-4')

            with ui.row().classes('w-full gap-4'):
                self.tar_blank_days_input = ui.number(
                    label='Blank payload after (days)',
                    value=resolve_trade_action_result_blank_days(),
                    min=1, max=3650, step=1, format='%.0f',
                ).classes('flex-1').props('outlined')
                self.tar_delete_days_input = ui.number(
                    label='Delete row after (days)',
                    value=resolve_trade_action_result_delete_days(),
                    min=1, max=3650, step=1, format='%.0f',
                ).classes('flex-1').props('outlined')

            self.tar_preview_container = ui.column().classes('w-full mt-2')
            with self.tar_preview_container:
                ui.label('Click "Preview Retention" to see what would be blanked and '
                         'deleted.').classes('text-body2 text-grey')

            with ui.row().classes('w-full gap-2 justify-end mt-2'):
                ui.button('Preview Retention', icon='visibility',
                          on_click=self._preview_trade_action_result_retention).props('outline')
                ui.button('Apply Retention', icon='cleaning_services',
                          on_click=self._confirm_trade_action_result_retention
                          ).props('color=warning')

    def _trade_action_result_windows(self):
        """The two windows as the user currently has them set."""
        return (int(self.tar_blank_days_input.value),
                int(self.tar_delete_days_input.value))

    def _preview_trade_action_result_retention(self):
        """Dry run: report what an Apply would blank and delete, changing nothing."""
        self.tar_preview_container.clear()
        blank_days, delete_days = self._trade_action_result_windows()

        try:
            preview = preview_trade_action_result_retention(
                blank_days=blank_days, delete_days=delete_days)
        except ValueError as e:
            # An inverted or unusable pair is REFUSED by the core rather than guessed at.
            logger.warning(f'Trade action result retention preview refused: {e}')
            with self.tar_preview_container:
                ui.label(f'❌ {e}').classes('text-negative')
            return

        if preview['error']:
            with self.tar_preview_container:
                ui.label(f"❌ Preview failed: {preview['error']}").classes('text-negative')
            return

        from ba2_common.core.db_maintenance import format_bytes

        with self.tar_preview_container:
            with ui.card().classes('w-full p-4').style('border: 2px solid orange'):
                ui.label(f"Trade action results: {preview['total_rows']} row(s) total"
                         ).classes('text-body2 mb-2')
                with ui.grid(columns=2).classes('w-full gap-4'):
                    with ui.column():
                        ui.label(f"Will DELETE {preview['rows_to_delete']} row(s) older "
                                 f"than {preview['delete_days']} days"
                                 ).classes('text-body1 font-bold text-orange')
                        ui.label(
                            f"…of which {preview['rows_to_delete_with_open_transactions']} "
                            f"belong to a chain whose transaction is still OPEN"
                        ).classes('text-caption text-orange')
                    with ui.column():
                        ui.label(f"Will BLANK {preview['rows_to_blank']} payload(s) older "
                                 f"than {preview['blank_days']} days"
                                 ).classes('text-body1 font-bold text-orange')
                        ui.label(
                            f"…of which {preview['rows_to_blank_with_open_transactions']} "
                            f"belong to a chain whose transaction is still OPEN"
                        ).classes('text-caption text-orange')

                ui.label(
                    f"Already blanked by a previous run: {preview['rows_already_redacted']} · "
                    f"No payload to reclaim: {preview['rows_empty_payload']} · "
                    f"No timestamp, cannot be aged, left untouched: {preview['rows_undated']}"
                ).classes('text-caption mt-2')
                ui.label(
                    f"≈ {format_bytes(preview['payload_bytes_to_free'])} of payload would be "
                    f"freed. That space goes to the database free list first — the file "
                    f"itself shrinks on the next start-up VACUUM."
                ).classes('text-body2 mt-2')

    def _confirm_trade_action_result_retention(self):
        """Confirmation dialog for applying the two retention windows."""
        blank_days, delete_days = self._trade_action_result_windows()
        with ui.dialog() as dialog, ui.card():
            ui.label('⚠️ Confirm Trade Action Result Retention').classes('text-h6 mb-4')
            ui.label(f'Payloads older than {blank_days} days will be blanked (rows kept) '
                     f'and rows older than {delete_days} days will be deleted.'
                     ).classes('text-body1 mb-2')
            ui.label('This also affects rows whose transaction is still open. This cannot '
                     'be undone.').classes('text-body2 text-orange mb-4')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Apply',
                          on_click=lambda: self._perform_trade_action_result_retention(dialog)
                          ).props('color=negative')
        dialog.open()

    def _perform_trade_action_result_retention(self, dialog):
        """Run the retention windows and report the outcome."""
        dialog.close()
        blank_days, delete_days = self._trade_action_result_windows()

        try:
            result = execute_trade_action_result_retention(
                blank_days=blank_days, delete_days=delete_days)
        except ValueError as e:
            logger.warning(f'Trade action result retention refused: {e}')
            ui.notify(str(e), type='negative')
            return
        except Exception as e:
            logger.error(f'Trade action result retention failed: {e}', exc_info=True)
            ui.notify(f'Trade action result retention failed: {e}', type='negative')
            return

        if result['error']:
            # A run that FAILED reports zeros. Announcing "0 rows blanked" as a success
            # is how a broken retention goes unnoticed until the disk fills.
            ui.notify(f"Trade action result retention FAILED: {result['error']}",
                      type='negative')
            return

        from ba2_common.core.db_maintenance import format_bytes
        ui.notify(
            f"Blanked {result['rows_blanked']} payload(s) and deleted "
            f"{result['rows_deleted']} row(s); ≈{format_bytes(result['payload_bytes_freed'])} "
            f"freed to the database free list (the file shrinks on the next start-up "
            f"VACUUM).",
            type='positive')
        if result['rows_undated']:
            ui.notify(f"{result['rows_undated']} row(s) have no timestamp, so their age is "
                      f"unknown and they were left untouched.", type='warning')
        self._preview_trade_action_result_retention()

    # -----------------------------------------------------------------
    # Replay recordings (the live decision recorder's store)
    #
    # The prune logic is ONE function in ba2_common (replay.retention); `ba2-test replay prune` calls
    # the same one. The work runs in the executor, off the UI event loop. The running app's OWN open
    # session and every object a kept session (or a live writer) can reach are never deleted; an
    # inconsistent store is refused loudly (the reason is shown, not swallowed).
    # -----------------------------------------------------------------

    def _replay_store_root(self) -> str:
        """The running app's recording store: ``<CACHE_FOLDER>/replay/v1``."""
        from ...core.replay_capture import store_root
        return store_root()

    def _render_replay_retention(self):
        """Render the replay recordings card."""
        with ui.card().classes('w-full mb-4'):
            ui.label('Replay Recordings').classes('text-subtitle2 mb-2')
            ui.label(
                'The live decision recorder keeps every recorded pass on disk and never deletes anything '
                'by itself. Sessions older than the window below are removed, then the object files no '
                'remaining session uses.'
            ).classes('text-body2 mb-2')
            ui.label(
                '⚠️ The running session is never deleted, nor any object a kept session reaches or that '
                'was written within the last day. Deleted recordings cannot be replayed.'
            ).classes('text-caption text-orange mb-4')

            self.replay_stats_container = ui.column().classes('w-full mb-2')
            with self.replay_stats_container:
                ui.label('Click "Refresh Replay Stats" to see what is stored.').classes('text-body2 text-grey')
            refresh_button(self._refresh_replay_stats, label='Refresh Replay Stats').classes('mb-4')

            self.replay_days_input = ui.number(
                label='Keep recordings of the last (days)',
                value=30, min=replay_retention.MIN_KEEP_DAYS, max=3650, step=1, format='%.0f',
            ).classes('w-full').props('outlined')

            self.replay_preview_container = ui.column().classes('w-full mt-2')
            with self.replay_preview_container:
                ui.label('Click "Preview Replay Cleanup" to see what would be deleted.').classes('text-body2 text-grey')

            with ui.row().classes('w-full gap-2 justify-end mt-2'):
                ui.button('Preview Replay Cleanup', icon='visibility',
                          on_click=self._preview_replay_prune).props('outline')
                ui.button('Delete Old Recordings', icon='delete_sweep',
                          on_click=self._confirm_replay_prune).props('color=warning')

    def _replay_days(self) -> int:
        return int(self.replay_days_input.value)

    async def _refresh_replay_stats(self):
        """Statistics of the store: sessions by status, size, object count, dates, growth per day."""
        self.replay_stats_container.clear()
        root = self._replay_store_root()
        loop = asyncio.get_event_loop()
        try:
            stats = await loop.run_in_executor(None, replay_retention.statistics, root)
        except replay_retention.RetentionError as e:
            logger.warning(f'Replay store statistics unavailable: {e}')
            with self.replay_stats_container:
                ui.label(f'❌ {e}').classes('text-negative')
            return
        except Exception as e:
            logger.error(f'Replay store statistics failed: {e}', exc_info=True)
            with self.replay_stats_container:
                ui.label(f'❌ Replay statistics failed: {e}').classes('text-negative')
            return

        human = replay_retention.human_bytes
        with self.replay_stats_container:
            ui.label(f'Store: {stats["root"]}').classes('text-caption text-grey')
            with ui.grid(columns=4).classes('w-full gap-4'):
                for caption, value in (
                        ('Sessions', str(stats['sessions'])),
                        ('Object files', str(stats['objects'])),
                        ('Size on disk', human(stats['total_bytes'])),
                        ('Oldest / newest session',
                         f'{(stats["oldest_session"] or "-")[:10]} / {(stats["newest_session"] or "-")[:10]}')):
                    with ui.card().classes('p-4'):
                        ui.label(caption).classes('text-caption text-grey')
                        ui.label(value).classes('text-h6')
            ui.label('Sessions by status: ' + (', '.join(
                f'{status}={count}' for status, count in stats['sessions_by_status'].items()) or 'none')
            ).classes('text-body2 mt-2')
            if stats['bytes_by_day']:
                ui.label('Growth per day (object bytes by write date): ' + ', '.join(
                    f'{day}: {human(size)}' for day, size in stats['bytes_by_day'].items())
                ).classes('text-caption')

    async def _preview_replay_prune(self):
        """Dry run: what a prune with the current window would delete (nothing is changed)."""
        self.replay_preview_container.clear()
        root = self._replay_store_root()
        days = self._replay_days()
        with self.replay_preview_container:
            ui.label('Analysing the replay store...').classes('text-body2')
        loop = asyncio.get_event_loop()
        try:
            plan = await loop.run_in_executor(None, replay_retention.preview_prune, root, days)
        except replay_retention.RetentionError as e:
            logger.warning(f'Replay cleanup preview refused: {e}')
            self.replay_preview_container.clear()
            with self.replay_preview_container:
                ui.label(f'❌ {e}').classes('text-negative')
            return
        except Exception as e:
            logger.error(f'Replay cleanup preview failed: {e}', exc_info=True)
            self.replay_preview_container.clear()
            with self.replay_preview_container:
                ui.label(f'❌ Preview failed: {e}').classes('text-negative')
            return
        self.replay_preview_container.clear()
        self._show_replay_plan(plan)

    def _show_replay_plan(self, plan: Dict[str, Any]):
        human = replay_retention.human_bytes
        executed = plan['executed']
        with self.replay_preview_container:
            with ui.card().classes('w-full p-4').style('border: 2px solid orange'):
                if plan['problems']:
                    ui.label(f"❌ The store is inconsistent ({len(plan['problems'])} problem(s)); "
                             f"deleting would be refused:").classes('text-negative')
                    for problem in plan['problems'][:10]:
                        ui.label(problem).classes('text-caption text-negative')
                verb = 'Deleted' if executed else 'Will delete'
                ui.label(f"{verb} {len(plan['sessions_delete'])} session(s) that ended more than "
                         f"{plan['keep_days']} day(s) ago").classes('text-body1 font-bold text-orange')
                for session in plan['sessions_delete'][:10]:
                    ui.label(f"{session['session_id']} ({session['status']}, ended "
                             f"{(session['ended_at'] or session['started_at'] or '')[:10]})").classes('text-caption')
                if len(plan['sessions_delete']) > 10:
                    ui.label(f"... and {len(plan['sessions_delete']) - 10} more").classes('text-caption')
                ui.label(f"{verb} {plan['objects_delete']} object file(s), {human(plan['bytes_delete'])}"
                         ).classes('text-body1 font-bold text-orange mt-2')
                ui.label(
                    f"Kept: {plan['sessions_kept']} session(s), {len(plan['sessions_open_protected'])} running "
                    f"(protected), {plan['objects_kept_reachable']} object(s) still used, "
                    f"{plan['objects_kept_young']} unused but written within the last day"
                ).classes('text-caption mt-2')

    def _confirm_replay_prune(self):
        """Confirmation dialog for deleting old replay recordings."""
        days = self._replay_days()
        with ui.dialog() as dialog, ui.card():
            ui.label('⚠️ Confirm Replay Recording Cleanup').classes('text-h6 mb-4')
            ui.label(f'Recorded sessions that ended more than {days} day(s) ago, and the files only they use, '
                     f'will be permanently deleted. They can no longer be exported or replayed.'
                     ).classes('text-body1 mb-2')
            ui.label('The running session is not touched. This cannot be undone.').classes('text-body2 text-orange mb-4')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Delete', on_click=lambda: self._perform_replay_prune(dialog)).props('color=negative')
        dialog.open()

    async def _perform_replay_prune(self, dialog):
        """Run the prune in the executor and report the outcome; a refusal or failure is shown, never swallowed."""
        dialog.close()
        root = self._replay_store_root()
        days = self._replay_days()
        self.replay_preview_container.clear()
        with self.replay_preview_container:
            ui.label('Deleting old replay recordings...').classes('text-body2')
        loop = asyncio.get_event_loop()
        try:
            plan = await loop.run_in_executor(None, replay_retention.execute_prune, root, days)
        except replay_retention.RetentionError as e:
            logger.error(f'Replay cleanup failed: {e}')
            self.replay_preview_container.clear()
            with self.replay_preview_container:
                ui.label(f'❌ {e}').classes('text-negative')
            ui.notify(f'Replay cleanup FAILED: {e}', type='negative')
            return
        except Exception as e:
            logger.error(f'Replay cleanup failed: {e}', exc_info=True)
            self.replay_preview_container.clear()
            with self.replay_preview_container:
                ui.label(f'❌ Replay cleanup failed: {e}').classes('text-negative')
            ui.notify(f'Replay cleanup failed: {e}', type='negative')
            return
        self.replay_preview_container.clear()
        self._show_replay_plan(plan)
        ui.notify(f"Deleted {len(plan['sessions_delete'])} session(s) and {plan['objects_delete']} object file(s) "
                  f"({replay_retention.human_bytes(plan['bytes_delete'])} freed).", type='positive')
        await self._refresh_replay_stats()

    def _refresh_activity_log_stats(self):
        """Refresh activity log statistics."""
        from ...core.cleanup import get_activity_log_statistics
        
        self.activity_log_stats_container.clear()
        
        try:
            stats = get_activity_log_statistics()
            
            with self.activity_log_stats_container:
                ui.label(f'Activity Log Statistics').classes('text-body2 mb-2')
                
                with ui.grid(columns=2).classes('w-full gap-4 mb-4'):
                    # Total logs
                    with ui.card().classes('p-4'):
                        ui.label('Total Activity Logs').classes('text-caption text-grey')
                        ui.label(str(stats['total_logs'])).classes('text-h6')
                    
                    # Recent logs
                    with ui.card().classes('p-4'):
                        ui.label('Last 7 Days').classes('text-caption text-grey')
                        ui.label(str(stats['logs_by_age']['7_days'])).classes('text-h6')
                
                # By age
                ui.label('Activity Logs by Age:').classes('text-body2 mt-4 mb-2')
                with ui.grid(columns=6).classes('w-full gap-2'):
                    age_labels = {
                        '7_days': '< 7 days',
                        '30_days': '7-30 days',
                        '60_days': '30-60 days',
                        '90_days': '60-90 days',
                        '180_days': '90-180 days',
                        'older': '> 180 days'
                    }
                    for age_key, label in age_labels.items():
                        with ui.card().classes('p-2'):
                            ui.label(label).classes('text-caption text-grey')
                            ui.label(str(stats['logs_by_age'][age_key])).classes('text-subtitle2')
                
                # By severity
                if stats['logs_by_severity']:
                    ui.label('Activity Logs by Severity:').classes('text-body2 mt-4 mb-2')
                    with ui.grid(columns=5).classes('w-full gap-2'):
                        for severity, count in sorted(stats['logs_by_severity'].items()):
                            with ui.card().classes('p-2'):
                                ui.label(severity.upper()).classes('text-caption text-grey')
                                ui.label(str(count)).classes('text-subtitle2')
                
                # By type (top 10)
                if stats['logs_by_type']:
                    ui.label('Top Activity Log Types:').classes('text-body2 mt-4 mb-2')
                    sorted_types = sorted(stats['logs_by_type'].items(), key=lambda x: x[1], reverse=True)[:10]
                    with ui.grid(columns=5).classes('w-full gap-2'):
                        for log_type, count in sorted_types:
                            with ui.card().classes('p-2'):
                                ui.label(log_type.replace('_', ' ').title()).classes('text-caption text-grey')
                                ui.label(str(count)).classes('text-subtitle2')
        
        except Exception as e:
            logger.error(f'Error refreshing activity log statistics: {e}', exc_info=True)
            with self.activity_log_stats_container:
                ui.label(f'❌ Error: {str(e)}').classes('text-negative')
    
    def _execute_activity_log_cleanup(self):
        """Execute activity log cleanup with confirmation."""
        days_to_keep = int(self.activity_log_days_input.value)
        
        # Create confirmation dialog
        with ui.dialog() as dialog, ui.card():
            ui.label('⚠️ Confirm Activity Log Cleanup').classes('text-h6 mb-4')
            
            ui.label(f'This will permanently delete activity logs older than {days_to_keep} days.').classes('text-body1 mb-4')
            ui.label('Are you sure you want to continue?').classes('text-body2 mb-4')
            
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button('Delete', on_click=lambda: self._perform_activity_log_cleanup(dialog, days_to_keep)).props('color=negative')
        
        dialog.open()
    
    def _perform_activity_log_cleanup(self, dialog, days_to_keep):
        """Perform the actual activity log cleanup operation."""
        from ...core.cleanup import cleanup_activity_logs
        
        dialog.close()
        
        try:
            # Show progress
            with ui.dialog() as progress_dialog, ui.card():
                ui.label('Cleaning Activity Logs...').classes('text-h6 mb-4')
                progress_bar = ui.linear_progress(value=0).classes('w-full')
            
            progress_dialog.open()
            
            # Execute cleanup
            result = cleanup_activity_logs(days_to_keep=days_to_keep)
            
            progress_bar.set_value(1.0)
            progress_dialog.close()
            
            # Show result
            if result.get('error'):
                ui.notify(f'Error cleaning activity logs: {result["error"]}', type='negative')
            else:
                ui.notify(f'Successfully deleted {result["deleted_count"]} activity log entries', type='positive')
                # Refresh statistics
                self._refresh_activity_log_stats()
            
            logger.info(f"Activity log cleanup completed: {result['deleted_count']} logs deleted")
        
        except Exception as e:
            logger.error(f'Error during activity log cleanup: {e}', exc_info=True)
            ui.notify(f'Error: {str(e)}', type='negative')


def content() -> None:
    render_timer = PerfLogger.start(PerfLogger.PAGE, PerfLogger.RENDER, "Settings")
    logger.debug('Initializing settings page')

    # PHONE LAYER, installed FIRST: NiceGUI drops ui.add_css / ui.add_head_html made after a
    # page's first await (this function has none; tests/test_settings_phone_css_before_await.py
    # pins it). The registry flips the expert list between table and cards on a breakpoint
    # crossing.
    ui.add_css(phone_css())
    phone_tables = PhoneTableRegistry()
    install_phone_listener(phone_tables, ui.add_head_html, ui.on)

    # Tab configuration: (tab_name, tab_label)
    tab_config = [
        ('global', 'Global Settings'),
        ('account', 'Account Settings'),
        ('expert', 'Expert Settings'),
        ('trade', 'Trade Settings'),
        ('instruments', 'Instruments'),
        ('cleanup', 'Cleanup')
    ]
    
    with ui.tabs() as tabs:
        tab_objects = {}
        for tab_name, tab_label in tab_config:
            tab_objects[tab_name] = ui.tab(tab_name, label=tab_label)
    
    logger.info('Settings page tabs initialized')
            
    with ui.tab_panels(tabs, value=tab_objects['global']).classes('w-full'):
        with ui.tab_panel(tab_objects['global']):
            AppSettingsTab()
        with ui.tab_panel(tab_objects['account']):
            AccountDefinitionsTab()
        with ui.tab_panel(tab_objects['expert']):
            ExpertSettingsTab(phone_tables)
        with ui.tab_panel(tab_objects['trade']):
            TradeSettingsTab()
        with ui.tab_panel(tab_objects['instruments']):
            InstrumentSettingsTab()
        with ui.tab_panel(tab_objects['cleanup']):
            BatchCleanupTab()
    
    # Setup HTML5 history navigation for tabs (NiceGUI 3.0 compatible)
    async def setup_tab_navigation():
        # In NiceGUI 3.0, ui.run_javascript automatically waits for client.connected()
        # So we use await to properly handle the async nature
        from nicegui import context
        await context.client.connected()
        await ui.run_javascript(r'''
            (function() {
                let isPopstateNavigation = false;
                
                // Map display labels to tab names
                const labelToName = {
                    'Global Settings': 'global',
                    'Account Settings': 'account',
                    'Expert Settings': 'expert',
                    'Trade Settings': 'trade',
                    'Instruments': 'instruments',
                    'Cleanup': 'cleanup'
                };
                
                // Get tab name from tab element
                function getTabName(tab) {
                    const label = tab.textContent.trim();
                    return labelToName[label] || label.toLowerCase().replace(/\s+/g, '-');
                }
                
                // Handle browser back/forward buttons
                window.addEventListener('popstate', (e) => {
                    isPopstateNavigation = true;
                    const hash = window.location.hash.substring(1) || 'global';
                    
                    // Find and click the correct tab
                    const tabs = document.querySelectorAll('.q-tab');
                    tabs.forEach(tab => {
                        const tabName = getTabName(tab);
                        if (tabName === hash) {
                            tab.click();
                        }
                    });
                    
                    setTimeout(() => { isPopstateNavigation = false; }, 100);
                });
                
                // Setup click handlers for tabs to update URL
                function setupTabClickHandlers() {
                    const tabs = document.querySelectorAll('.q-tab');
                    console.log('Found', tabs.length, 'tabs');
                    tabs.forEach(tab => {
                        const tabName = getTabName(tab);
                        console.log('Setting up listener for tab:', tabName, '(label:', tab.textContent.trim() + ')');
                        tab.addEventListener('click', () => {
                            if (!isPopstateNavigation) {
                                console.log('Tab clicked:', tabName);
                                history.pushState({tab: tabName}, '', '#' + tabName);
                            }
                        });
                    });
                }
                
                // Handle initial page load with hash
                const hash = window.location.hash.substring(1);
                if (hash && hash !== 'global') {
                    // Wait a bit for tabs to be fully rendered
                    setTimeout(() => {
                        const tabs = document.querySelectorAll('.q-tab');
                        tabs.forEach(tab => {
                            const tabName = getTabName(tab);
                            if (tabName === hash) {
                                console.log('Initial load: activating tab for hash:', hash);
                                tab.click();
                            }
                        });
                    }, 50);
                } else if (!hash) {
                    // Set initial hash if none exists
                    history.replaceState({tab: 'global'}, '', '#global');
                }
                
                setupTabClickHandlers();
            })();
        ''', timeout=3.0)

    # Use timer to run async setup (shorter delay since we explicitly wait for connection)
    ui.timer(0.1, setup_tab_navigation, once=True)
    render_timer.stop()

"""Overview "Heatmap" tab: the thin NiceGUI layer. Rendered into a bare NiceGUI client (no browser) with a fake
loader; storage is replaced by a dict, so these pin the wiring: what is restored, what is offered, what is saved, and
that every load ends in a visible state."""
import asyncio
import threading
from datetime import date, datetime, timezone

import pytest

from ba2_trade_platform.services.position_heatmap import HeatmapData
from ba2_trade_platform.ui.components import PositionHeatmapTab as tab_mod
from ba2_trade_platform.ui.utils import position_heatmap as hm
from ba2_trade_platform.ui.utils.position_heatmap import Fill, Lot, MarketInputs, NO_EXPERT

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)        # Tuesday, 10:00 ET
KEY = 'overview_heatmap_state:8080'


@pytest.fixture
def nicegui_client():
    from nicegui.client import Client
    from nicegui.page import page as nicegui_page
    client = Client(nicegui_page('/test-position-heatmap'), request=None)
    yield client
    client.remove_elements(client.elements.values())


@pytest.fixture
def storage(monkeypatch):
    store = {}
    monkeypatch.setattr(tab_mod, '_read_stored', lambda key: store.get(key))
    monkeypatch.setattr(tab_mod, '_write_stored', lambda key, value: store.__setitem__(key, value))
    return store


def _buy(qty, price, day):
    return Fill('BUY', qty, price, datetime(day.year, day.month, day.day, 15, tzinfo=timezone.utc))


def _data():
    lots = [Lot(1, 'AAPL', 'Alpha-1', 'long', 10.0, (_buy(10.0, 90.0, date(2026, 1, 5)),), account_id=1),
            Lot(2, 'MSFT', NO_EXPERT, 'long', 2.0, (_buy(2.0, 300.0, date(2026, 1, 5)),), account_id=1),
            Lot(3, 'SPY', 'Alpha-1', 'long', 1.0, (), is_option=True, account_id=1)]
    market = MarketInputs(prices={'AAPL': 110.0, 'MSFT': 310.0}, price_missing={},
                          closes={'AAPL': {'2026-11-23': 100.0}, 'MSFT': {'2026-11-23': 300.0}}, closes_missing={},
                          market_caps={'AAPL': 3e12}, market_caps_missing={'MSFT': 'FMP returned no market cap'},
                          labels={'AAPL': ['tech'], 'MSFT': []}, broker_qty={1: {'AAPL': 12.0, 'MSFT': 2.0}})
    return HeatmapData(lots=lots, market=market, calls={})


def _render(client, loader=None, **kw):
    kw.setdefault('background', FakeBackground())          # never the real stores / background loader here

    async def run():
        with client:
            tab = tab_mod.PositionHeatmapTab(loader=loader or (lambda aid, now, timing, progress=None: _data()),
                                             now_fn=lambda: NOW, account_id_fn=lambda: None,
                                             storage_port=8080, **kw)
            await tab._task
        return tab
    return asyncio.run(run())


def _texts(container):
    return [el.text for el in container.descendants() if hasattr(el, 'text')]


def test_the_tab_offers_the_loaded_experts_and_labels(nicegui_client, storage):
    tab = _render(nicegui_client)
    assert list(tab._expert_sel.options) == ['Alpha-1', NO_EXPERT]
    assert list(tab._label_sel.options) == ['tech', hm.UNLABELED]
    assert tab._tf.value == 'today' and tab._metric.value == 'price' and tab._size.value == 'company'


def test_the_tab_restores_stored_choices_and_drops_an_expert_that_is_gone(nicegui_client, storage):
    storage[KEY] = {'timeframe': 'month', 'metric': 'pnl', 'size': 'exposure',
                    'experts': ['Gone-9', 'Alpha-1'], 'labels': ['gone']}
    tab = _render(nicegui_client)
    assert (tab._tf.value, tab._metric.value, tab._size.value) == ('month', 'pnl', 'exposure')
    assert tab._expert_sel.value == ['Alpha-1']
    assert tab._label_sel.value == []                     # nothing left = all
    assert storage[KEY]['experts'] == ['Gone-9', 'Alpha-1']   # not rewritten by a load


def test_a_filter_that_does_not_exist_here_is_named_on_screen(nicegui_client, storage):
    storage[KEY] = {'experts': ['Gone-9'], 'labels': ['gone']}
    tab = _render(nicegui_client)
    assert 'Gone-9' in tab._filter_note.text and 'gone' in tab._filter_note.text
    assert 'not in this account' in tab._filter_note.text


def test_a_change_is_remembered_and_keeps_other_accounts_experts(nicegui_client, storage):
    storage[KEY] = {'experts': ['Gone-9']}
    tab = _render(nicegui_client)
    with nicegui_client:
        tab._tf.value = 'year'
        tab._expert_sel.value = [NO_EXPERT]
    saved = storage[KEY]
    assert saved['timeframe'] == 'year'
    assert saved['experts'] == [NO_EXPERT, 'Gone-9']


def test_the_caption_issue_list_and_quantity_differences_are_drawn(nicegui_client, storage):
    tab = _render(nicegui_client)
    assert '1 option position excluded' in tab._caption.text
    assert 'held at the broker' in tab._caption.text
    assert any('MSFT: no market cap' in t for t in _texts(tab._issues_box))
    assert any('AAPL' in t and '10' in t and '12' in t for t in _texts(tab._mismatch_box))


def test_a_failed_load_says_so_and_redacts_secrets(nicegui_client, storage):
    def boom(aid, now, timing, progress=None):
        raise ConnectionError('GET https://x/api?apikey=SECRET123 failed')

    tab = _render(nicegui_client, loader=boom)
    assert 'ConnectionError' in tab._status.text
    assert 'SECRET123' not in tab._status.text


def test_a_failure_after_the_load_still_ends_in_a_visible_status(nicegui_client, storage, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError('calendar unavailable')

    monkeypatch.setattr(tab_mod.hm, 'build_view', broken)
    tab = _render(nicegui_client)
    assert 'RuntimeError' in tab._status.text
    assert tab._reload_btn.enabled


def test_a_load_that_never_returns_ends_in_a_timeout_status(nicegui_client, storage, monkeypatch):
    monkeypatch.setattr(tab_mod, 'LOAD_DEADLINE_S', 0.2)
    release = threading.Event()

    def hang(aid, now, timing, progress=None):
        release.wait(1)          # asyncio.run waits for this worker at shutdown: keep it short
        return _data()

    try:
        tab = _render(nicegui_client, loader=hang)
    finally:
        release.set()
    assert 'did not finish' in tab._status.text
    assert tab._reload_btn.enabled


def test_reload_while_loading_says_so_and_the_button_is_disabled(nicegui_client, storage):
    release = threading.Event()

    def slow(aid, now, timing, progress=None):
        release.wait(5)
        return _data()

    async def run():
        with nicegui_client:
            tab = tab_mod.PositionHeatmapTab(loader=slow, now_fn=lambda: NOW, account_id_fn=lambda: None,
                                             storage_port=8080, background=FakeBackground())
            await asyncio.sleep(0.05)
            disabled_while_loading = not tab._reload_btn.enabled
            first = tab._task
            tab._reload()
            said = tab._status.text
            same_task = tab._task is first
            release.set()
            await tab._task
        return tab, disabled_while_loading, said, same_task

    tab, disabled_while_loading, said, same_task = asyncio.run(run())
    assert disabled_while_loading and same_task
    assert 'Already loading' in said
    assert tab._reload_btn.enabled


def test_a_tab_closed_while_its_load_runs_is_quiet(nicegui_client, storage, monkeypatch):
    errors, debugs = [], []
    monkeypatch.setattr(tab_mod.logger, 'error', lambda msg, *a, **k: errors.append(msg))
    monkeypatch.setattr(tab_mod.logger, 'debug', lambda msg, *a, **k: debugs.append(msg))

    elements = []

    def closes_the_tab_meanwhile(aid, now, timing, progress=None):
        # the user left the page: its client was deleted and garbage-collected (the elements' weak reference to it
        # is dead -- what raised "The client this element belongs to has been deleted" in production)
        elements.extend(nicegui_client.elements.values())
        for el in elements:
            el._client = lambda: None
        return _data()

    try:
        _render(nicegui_client, loader=closes_the_tab_meanwhile)
    finally:
        for el in elements:
            el._client = lambda c=nicegui_client: c
    assert errors == []
    assert any('page is gone' in m for m in debugs)


def test_the_status_line_shows_the_loads_progress(nicegui_client, storage):
    release = threading.Event()

    def slow(aid, now, timing, progress=None):
        progress('Reading history: 3 of 5 symbols')
        release.wait(5)
        return _data()

    async def run():
        with nicegui_client:
            tab = tab_mod.PositionHeatmapTab(loader=slow, now_fn=lambda: NOW, account_id_fn=lambda: None,
                                             storage_port=8080, background=FakeBackground())
            await asyncio.sleep(0.8)
            shown = tab._status.text
            release.set()
            await tab._task
        return tab, shown

    tab, shown = asyncio.run(run())
    assert 'Reading history: 3 of 5 symbols' in shown
    assert tab._status.text == ''


# ---- the background: drawn from the stores, redrawn as closes, market caps and split calendars arrive --------------

from dataclasses import replace  # noqa: E402

from ba2_trade_platform.services.split_calendar_store import SplitInputs  # noqa: E402


class FakeBackground:
    """Stands in for ``services.position_heatmap`` as the tab's poll sees it (``background_marker``,
    ``refresh_market``): memory reads only. ``arrive`` delivers what the background loader / split checker found."""

    def __init__(self, split_pending=(), closes_loading=(), caps_loading=(), splits=None):
        self.gen = 0
        self.split_pending = set(split_pending)
        self.closes_loading = set(closes_loading)
        self.caps_loading = set(caps_loading)
        self.splits = splits or SplitInputs(splits={}, missing={}, checked_at={}, never_checked=('AAPL', 'MSFT'))
        self.closes = {}
        self.closes_missing = {}
        self.caps = {}
        self.refreshes = 0
        self.nows = []

    def background_marker(self, data):
        return (self.gen, frozenset(self.split_pending), frozenset(self.closes_loading), frozenset(self.caps_loading))

    def refresh_market(self, data, now):
        self.refreshes += 1
        self.nows.append(now)
        m = data.market
        market = replace(m, splits=self.splits.splits, splits_missing=self.splits.missing,
                         closes={**m.closes, **self.closes}, closes_missing={**m.closes_missing, **self.closes_missing},
                         closes_loading=frozenset(self.closes_loading), market_caps={**m.market_caps, **self.caps},
                         market_caps_loading=frozenset(self.caps_loading))
        return replace(data, market=market, splits_checked_at=self.splits.checked_at,
                       splits_pending=frozenset(self.split_pending))

    def arrive(self, *, splits=None, closes=None, closes_missing=None, caps=None, split_done=(), closes_done=(),
               caps_done=(), changed=True):
        if splits is not None:
            self.splits = splits
        self.closes.update(closes or {})
        self.closes_missing.update(closes_missing or {})
        self.caps.update(caps or {})
        self.split_pending -= set(split_done)
        self.closes_loading -= set(closes_done)
        self.caps_loading -= set(caps_done)
        if changed:
            self.gen += 1


def _split_data():
    """``_data()`` as the loader returns it after the store read: AAPL and MSFT never checked."""
    return replace(_data(), split_symbols=('AAPL', 'MSFT'), splits_checked_at={})


def _loading_data():
    """No reference close and no market cap known yet: the background loader is fetching them."""
    data = _split_data()
    market = replace(data.market, closes={}, market_caps={}, market_caps_missing={},
                     closes_loading=frozenset({'AAPL', 'MSFT'}), market_caps_loading=frozenset({'AAPL', 'MSFT'}))
    return replace(data, market=market)


@pytest.fixture
def builds(monkeypatch):
    count = {'n': 0}
    real = tab_mod.hm.build_view

    def counting(*a, **k):
        count['n'] += 1
        return real(*a, **k)

    monkeypatch.setattr(tab_mod.hm, 'build_view', counting)
    return count


def _render_with(client, background, make=_split_data, loads=None):
    def loader(aid, now, timing, progress=None):
        if loads is not None:
            loads.append(1)
        return make()
    return _render(client, loader=loader, background=background)


def _poll(client, tab):
    with client:
        tab._poll_background()


def _labels_drawn(tab):
    from nicegui import ui
    [chart] = [el for el in tab._chart_box.descendants() if isinstance(el, ui.echart)]
    return {n['name']: n['lbl'] for n in chart.options['series'][0]['data']}


def test_pending_first_checks_show_one_status_line_and_start_the_watch(nicegui_client, storage, builds):
    bg = FakeBackground(split_pending={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg)
    assert tab._loading_note.text == 'Splits: checking 2 symbols in the background'
    assert tab._bg_timer.active
    assert not any('split' in t for t in _texts(tab._issues_box))        # merely pending: no per-symbol issue


def test_a_tab_with_nothing_pending_does_not_watch(nicegui_client, storage):
    tab = _render_with(nicegui_client, FakeBackground())
    assert not tab._bg_timer.active and tab._loading_note.text == ''


def test_a_first_load_draws_loading_tiles_at_once_and_lists_no_close_or_cap_issue(nicegui_client, storage):
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg, make=_loading_data)
    assert set(_labels_drawn(tab).values()) == {'{s|AAPL}\n{p|' + hm.LOADING + '}',
                                                '{s|MSFT}\n{p|' + hm.LOADING + '}'}
    assert _texts(tab._issues_box) == []                                  # nothing under "Not measured"
    assert tab._loading_note.text == 'Loading daily history: 2 of 2 symbols; loading market caps'
    assert tab._bg_timer.active


def test_closes_arriving_in_batches_fill_the_tiles_and_redraw_until_nothing_is_left(nicegui_client, storage,
                                                                                    builds):
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    loads = []
    tab = _render_with(nicegui_client, bg, make=_loading_data, loads=loads)
    assert builds['n'] == 1
    _poll(nicegui_client, tab)                                            # nothing new: no redraw
    assert builds['n'] == 1
    bg.arrive(closes={'AAPL': {'2026-11-23': 100.0}}, closes_done={'AAPL'})
    _poll(nicegui_client, tab)
    assert builds['n'] == 2 and loads == [1]                              # redrawn from the held data, not reloaded
    labels = _labels_drawn(tab)
    assert labels['AAPL'] == '{s|AAPL}\n{p|+10.00%}' and labels['MSFT'].endswith(hm.LOADING + '}')
    assert tab._loading_note.text == 'Loading daily history: 1 of 2 symbols; loading market caps'
    bg.arrive(closes={'MSFT': {'2026-11-23': 300.0}}, caps={'AAPL': 3e12}, closes_done={'MSFT'},
              caps_done={'AAPL', 'MSFT'})
    _poll(nicegui_client, tab)
    assert builds['n'] == 3
    assert _labels_drawn(tab)['MSFT'] == '{s|MSFT}\n{p|+3.33%}'
    assert tab._loading_note.text == '' and not tab._bg_timer.active
    _poll(nicegui_client, tab)
    assert builds['n'] == 3


def test_a_symbol_the_loader_gave_up_on_is_listed_with_its_reason(nicegui_client, storage):
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg, make=_loading_data)
    why = 'ConnectionError: 429 Too Many Requests'
    bg.arrive(closes={'AAPL': {'2026-11-23': 100.0}}, closes_missing={'MSFT': why}, closes_done={'AAPL', 'MSFT'})
    _poll(nicegui_client, tab)
    assert f'MSFT: no daily close for 2026-11-23: {why}' in _texts(tab._issues_box)


def test_a_redraw_keeps_the_users_timeframe_and_filters(nicegui_client, storage):
    storage[KEY] = {'timeframe': 'week', 'metric': 'pnl', 'experts': ['Alpha-1']}
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg, make=_loading_data)
    bg.arrive(closes={'AAPL': {'2026-11-20': 100.0}}, closes_done={'AAPL'})
    _poll(nicegui_client, tab)
    assert (tab._tf.value, tab._metric.value, tab._expert_sel.value) == ('week', 'pnl', ['Alpha-1'])
    assert tab._state.timeframe == 'week' and tab._state.experts == ('Alpha-1',)


def test_redraws_log_one_info_line_per_load_not_one_per_tick(nicegui_client, storage, monkeypatch):
    infos = []
    monkeypatch.setattr(tab_mod.logger, 'info', lambda msg, *a, **k: infos.append(msg))
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg, make=_loading_data)
    bg.arrive(closes={'AAPL': {'2026-11-23': 100.0}}, closes_done={'AAPL'})
    _poll(nicegui_client, tab)
    bg.arrive(closes={'MSFT': {'2026-11-23': 300.0}}, closes_done={'MSFT'}, caps_done={'AAPL', 'MSFT'})
    _poll(nicegui_client, tab)
    _poll(nicegui_client, tab)
    heatmap = [m for m in infos if 'Heatmap' in m and 'background' in m]
    assert len(heatmap) == 1 and '2 redraws' in heatmap[0]


def test_a_background_result_that_changes_the_picture_redraws_once_from_the_held_data(nicegui_client, storage,
                                                                                         builds):
    bg = FakeBackground(split_pending={'AAPL'})
    loads = []
    tab = _render_with(nicegui_client, bg, loads=loads)
    assert builds['n'] == 1
    _poll(nicegui_client, tab)                                            # still pending, nothing new: no redraw
    assert builds['n'] == 1 and tab._bg_timer.active
    bg.arrive(splits=SplitInputs(splits={'AAPL': [date(2026, 11, 24)], 'MSFT': []}, missing={},
                                 checked_at={'AAPL': NOW, 'MSFT': NOW}, never_checked=()), split_done={'AAPL'})
    _poll(nicegui_client, tab)
    assert builds['n'] == 2 and loads == [1]                              # redrawn, not reloaded
    assert any('AAPL: split on 2026-11-24 inside the period' in t for t in _texts(tab._issues_box))
    assert tab._data.market.splits == {'AAPL': [date(2026, 11, 24)], 'MSFT': []}
    assert not tab._bg_timer.active and tab._loading_note.text == ''
    _poll(nicegui_client, tab)
    assert builds['n'] == 2


def test_a_background_result_that_changes_nothing_on_screen_does_not_redraw(nicegui_client, storage, builds):
    bg = FakeBackground(split_pending={'AAPL', 'MSFT'})
    tab = _render_with(nicegui_client, bg)
    bg.arrive(splits=SplitInputs(splits={'AAPL': [], 'MSFT': []}, missing={}, checked_at={'AAPL': NOW, 'MSFT': NOW},
                                 never_checked=()), split_done={'AAPL', 'MSFT'}, changed=False)
    _poll(nicegui_client, tab)
    assert builds['n'] == 1
    assert tab._loading_note.text == '' and not tab._bg_timer.active      # the status line still updates


def test_a_first_check_that_fails_names_the_symbol_and_refuses_my_pnl_after_the_redraw(nicegui_client, storage,
                                                                                       builds):
    storage[KEY] = {'timeframe': 'month', 'metric': 'pnl'}
    bg = FakeBackground(split_pending={'MSFT'})
    tab = _render_with(nicegui_client, bg)
    assert not any('MSFT' in t and 'split' in t for t in _texts(tab._issues_box))
    why = 'the FMP split calendar failed (HTTPError: 429 Too Many Requests)'
    bg.arrive(splits=SplitInputs(splits={'AAPL': []}, missing={'MSFT': why}, checked_at={'AAPL': NOW},
                                 never_checked=('MSFT',)), split_done={'MSFT'})
    _poll(nicegui_client, tab)
    texts = _texts(tab._issues_box)
    assert any(t == f'MSFT: not checked for splits: {why}' for t in texts)
    assert any(t.startswith('MSFT: split calendar unavailable') for t in texts)


def test_a_poll_after_the_page_closed_is_quiet(nicegui_client, storage, monkeypatch):
    errors = []
    monkeypatch.setattr(tab_mod.logger, 'error', lambda msg, *a, **k: errors.append(msg))
    bg = FakeBackground(split_pending={'AAPL'})
    tab = _render_with(nicegui_client, bg)
    nicegui_client.remove_elements(nicegui_client.elements.values())
    bg.arrive(splits=SplitInputs(splits={'AAPL': [date(2026, 11, 24)]}, missing={}, checked_at={'AAPL': NOW},
                                 never_checked=('MSFT',)), split_done={'AAPL'})
    tab._poll_background()
    assert errors == []


def test_a_redraw_that_fails_is_shown_and_retried_on_the_next_tick(nicegui_client, storage, builds, monkeypatch):
    bg = FakeBackground(split_pending={'AAPL'})
    tab = _render_with(nicegui_client, bg)
    held = tab._data
    with nicegui_client:
        tab._bg_timer.deactivate()                                        # the retry must not depend on it
    real_draw = tab._draw
    calls = {'n': 0}

    def flaky_draw():
        calls['n'] += 1
        if calls['n'] == 1:
            raise RuntimeError('echart refused the options')
        real_draw()

    monkeypatch.setattr(tab, '_draw', flaky_draw)
    monkeypatch.setattr(tab_mod.logger, 'error', lambda *a, **k: None)
    bg.arrive(splits=SplitInputs(splits={'AAPL': [date(2026, 11, 24)]}, missing={}, checked_at={'AAPL': NOW},
                                 never_checked=('MSFT',)), split_done={'AAPL'})
    _poll(nicegui_client, tab)
    assert 'Could not update the heatmap' in tab._status.text and 'RuntimeError' in tab._status.text
    assert tab._data is held                                              # nothing taken as done
    assert tab._bg_timer.active                                           # so the next tick tries again
    _poll(nicegui_client, tab)
    assert calls['n'] == 2 and builds['n'] == 2
    assert any('AAPL: split on 2026-11-24 inside the period' in t for t in _texts(tab._issues_box))
    assert tab._data.market.splits == {'AAPL': [date(2026, 11, 24)]}
    assert not tab._bg_timer.active


def test_the_background_poll_reads_the_stores_at_the_current_moment(nicegui_client, storage):
    bg = FakeBackground(closes_loading={'AAPL', 'MSFT'}, caps_loading={'AAPL', 'MSFT'})
    _render_with(nicegui_client, bg, make=_loading_data)
    assert bg.nows and all(n == NOW for n in bg.nows)

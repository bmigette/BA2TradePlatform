"""The wheel/CSP screen end to end: live ``StockScreener.screen()`` vs the backtest's daily panel (``live_sim``).

Uses the synthetic worlds and the fake vendor of ``test_live_sim_parity`` (HTTP faked at ``fmp_http_get``), plus synthetic
annual statements served to BOTH sides through ``wheel_filters.load_statement_rows``.  Pinned:

  * DEFAULTS OFF = TODAY: the new keys at their defaults (or absent) leave live's output (results AND stats) and the
    simulation's output identical to the old settings;
  * each new filter on its own, and all of them together, select the SAME ordered list live and in the simulation;
  * the ``volatility_1m`` ordering (descending, unknown last, stable ties);
  * the superset (``select_bounds``) contains every gate selection with the quality filter on;
  * a panel that cannot see the window refuses instead of dropping names live would keep;
  * the weekly metric-store gate refuses the new settings instead of ignoring them.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

import ba2_providers.StockScreener as S
from ba2_providers.screener import live_sim as ls
from ba2_providers.screener import metric_store as ms
from ba2_providers.screener import wheel_filters as wf

from . import test_live_sim_parity as lsp
from .test_live_sim_parity import DAY, World, install_vendor, random_settings, run_live, _off_the_cap_edges

#: the fake vendor's "now" (``install_vendor``): 2026-03-12 14:31 UTC
NOW = datetime(2026, 3, 12, 14, 31)
WHEEL_KEYS = ("avg_volume_min", "avg_volume_days", "trend_filter", "quality_filter")


@pytest.fixture(autouse=True)
def _fresh_quality_memo():
    wf.clear_quality_memo()
    yield
    wf.clear_quality_memo()


def statements_for(world: World, seed: int):
    """Annual statements per symbol: ~45% pass, the rest fail one test or lack data; the newest FY is filed AROUND
    the screen day (some on/before it, some after it: point in time matters)."""
    rng = random.Random(seed * 31 + 5)
    out = {}
    for sym in world.symbols:
        if rng.random() < 0.1:
            out[sym] = {"income": [], "balance": [], "cashflow": []}           # no fundamentals at all
            continue
        inc, bal, cf = [], [], []
        for k, fy in enumerate(range(2025, 2019, -1)):
            filed = datetime(fy + 1, 2, 1) + timedelta(days=rng.randint(0, 70))
            if k == 0 and rng.random() < 0.3:
                filed = NOW + timedelta(days=rng.randint(1, 20))              # filed AFTER the screen: invisible
            f = filed.strftime("%Y-%m-%d")
            rev = rng.uniform(80, 200)
            row = {"date": f"{fy}-12-31", "fillingDate": f, "acceptedDate": f"{f} 16:01:00"}
            inc.append({**row, "revenue": rev * (1.0 + 0.12 * (2025 - fy)) ** -1,
                        "netIncome": rev * rng.choice([0.02, 0.08, 0.15])})
            bal.append({**row, "totalStockholdersEquity": rng.choice([-5.0, 60.0, 120.0, 300.0]),
                        "totalDebt": rng.uniform(0, 150) if rng.random() > 0.05 else None})
            cf.append({**row, "freeCashFlow": rng.choice([-3.0, 4.0, 9.0])})
        out[sym] = {"income": inc, "balance": bal, "cashflow": cf}
    return out


def install_statements(monkeypatch, world: World, seed: int):
    table = statements_for(world, seed)
    monkeypatch.setattr(wf, "load_statement_rows", lambda sym: table[sym])
    wf.clear_quality_memo()          # the panel memoises per symbol name; every synthetic world reuses S00..S44
    return table


def wheel_settings(rng: random.Random) -> dict:
    return {
        "avg_volume_min": rng.choice([0, 0, 3e5, 5e5, 8e5]),
        "avg_volume_days": rng.choice([10, 20, 30, 60]),
        "trend_filter": rng.choice([0, 1]),
        "quality_filter": rng.choice([0, 1]),
    }


def sim(world: World, settings: dict, panel=None, *, cut=True):
    panel = panel or world.panel()
    return panel.select(DAY, settings, ls.POST_FIX, now=world.now_fn(), cut=cut, quality_window=(NOW, NOW))


# ------------------------------------------------------------------------------------------- defaults off = today
@pytest.mark.parametrize("seed", range(20))
def test_defaults_off_leave_live_and_the_simulation_unchanged(seed, monkeypatch):
    """THE backward-compatibility regression: the new keys absent, or present at their defaults (also as the strings a
    settings row may hold), produce the identical live result dicts + stats and the identical simulated list."""
    world = World(seed)
    install_vendor(monkeypatch, world)

    def _no_statements(sym):
        raise AssertionError("the quality filter is off: no statement may be read")
    monkeypatch.setattr(wf, "load_statement_rows", _no_statements)
    old = random_settings(random.Random(seed), world)
    defaults = {"avg_volume_min": 0, "avg_volume_days": 30, "trend_filter": 0, "quality_filter": 0}
    as_strings = {"avg_volume_min": "0", "avg_volume_days": "30", "trend_filter": "0", "quality_filter": "False"}
    prefixed = lambda d: {f"screener_{k}": v for k, v in d.items()}     # noqa: E731
    base = S.StockScreener(prefixed(old)).screen()
    for extra in (defaults, as_strings):
        got = S.StockScreener(prefixed({**old, **extra})).screen()
        assert got == base, (seed, extra)
    panel = world.panel()
    want = panel.select(DAY, old, ls.POST_FIX, now=world.now_fn())
    assert panel.select(DAY, {**old, **defaults}, ls.POST_FIX, now=world.now_fn()) == want
    assert want == [r["symbol"] for r in base["results"]]


def test_default_settings_have_the_new_keys_off():
    s = S.StockScreener({})._settings
    assert (s["screener_avg_volume_min"], s["screener_avg_volume_days"], s["screener_trend_filter"],
            s["screener_quality_filter"]) == (0, 30, 0, 0)


def test_the_replay_identity_of_a_default_screen_is_unchanged():
    """Recorded screens are keyed by their filters: the new keys at their defaults are not part of the identity."""
    scr = S.StockScreener({"screener_max_stocks": 7})
    ident = scr._identity_filters()
    assert not any(k in ident for k in ("screener_avg_volume_min", "screener_avg_volume_days",
                                        "screener_trend_filter", "screener_quality_filter"))
    assert ident["screener_max_stocks"] == 7
    on = S.StockScreener({"screener_trend_filter": 1})._identity_filters()
    assert on["screener_trend_filter"] == 1


@pytest.mark.parametrize("settings,key", [
    ({"screener_avg_volume_min": "2M"}, "avg_volume_min"),
    ({"screener_avg_volume_min": 2e6, "screener_avg_volume_days": "60.5"}, "avg_volume_days"),
    ({"screener_avg_volume_min": 2e6, "screener_avg_volume_days": "sixty"}, "avg_volume_days"),
    ({"screener_trend_filter": "maybe"}, "trend_filter"),
])
def test_live_refuses_a_malformed_wheel_setting_exactly_like_the_simulation(settings, key):
    """ONE reader: live never coerces a malformed wheel value to its default (which would be OFF / 30 days while the
    backtest reads the value or refuses)."""
    with pytest.raises(ValueError, match=key):
        S.StockScreener(settings)
    with pytest.raises(ls.SimulationRefusal, match=key):
        ls.check_settings({k[len("screener_"):]: v for k, v in settings.items()}, ls.POST_FIX)


def test_live_reads_integral_string_spellings_like_the_simulation():
    scr = S.StockScreener({"screener_avg_volume_min": "2000000", "screener_avg_volume_days": "60.0"})
    assert (scr._settings["screener_avg_volume_min"], scr._settings["screener_avg_volume_days"]) == (2e6, 60)
    assert (scr._wheel.avg_volume_min, scr._wheel.avg_volume_days) == (2e6, 60)


def _quality_world(monkeypatch, seed, failing):
    """A world whose statement loader raises FMPError for ``failing`` (a set of symbols, or 'all').  The class is the one
    StockScreener imported (another test module reloads ``fmp_common``, which would make a fresh import a different
    class)."""
    FMPError = S.FMPError
    world = World(seed)
    install_vendor(monkeypatch, world)
    table = statements_for(world, seed)

    def loader(sym):
        if failing == "all" or sym in failing:
            raise FMPError(f"rate limited for {sym}")
        return table[sym]
    monkeypatch.setattr(wf, "load_statement_rows", loader)
    st = {**_off_the_cap_edges(random_settings(random.Random(seed), world)), "price_drop_pct": 0,
          "volume_min": 0, "volume_max": 0, "relative_volume_min": 0, "float_min": 0, "float_max": 0,
          "weinstein_stage2_only": 0, "market_cap_max": 0, "quality_filter": 1, "max_stocks": 40}
    return world, st


def test_a_fetch_failure_is_counted_under_its_own_key(monkeypatch):
    world, st = _quality_world(monkeypatch, 3, failing=set())
    asked = []
    inner = wf.load_statement_rows
    monkeypatch.setattr(wf, "load_statement_rows", lambda sym: (asked.append(sym), inner(sym))[1])
    first = S.StockScreener({f"screener_{k}": v for k, v in st.items()}).screen()
    assert first["stats"]["dropped_quality_fetch_failed"] == 0
    assert len(asked) > 10, asked                     # one failure stays under the 10 % outage guard
    # one failing candidate -> counted on its own, never as missing fundamentals
    victim = next(r["symbol"] for r in first["results"])
    world, st = _quality_world(monkeypatch, 3, failing={victim})
    out = S.StockScreener({f"screener_{k}": v for k, v in st.items()}).screen()
    assert out["stats"]["dropped_quality_fetch_failed"] == 1
    assert out["stats"]["dropped_quality_unavailable"] == first["stats"]["dropped_quality_unavailable"]
    assert out["stats"]["dropped_quality"] == first["stats"]["dropped_quality"]
    assert victim not in [r["symbol"] for r in out["results"]]


@pytest.mark.parametrize("as_of", [None, datetime(2026, 3, 12)])
def test_the_fetch_outage_guard_raises_live_and_on_the_as_of_path(monkeypatch, as_of):
    world, st = _quality_world(monkeypatch, 3, failing="all")
    scr = S.StockScreener({f"screener_{k}": v for k, v in st.items()}, as_of=as_of)
    cands = [{"symbol": s} for s in world.symbols[:20]]
    with pytest.raises(S.ScreenerDataError, match="could not be fetched"):
        scr._apply_quality_stage(cands)


# ------------------------------------------------------------------------------------------- live == simulation
@pytest.mark.parametrize("seed", range(40))
def test_wheel_filters_select_the_same_list_live_and_simulated(seed, monkeypatch):
    world = World(seed)
    install_vendor(monkeypatch, world)
    install_statements(monkeypatch, world, seed)
    rng = random.Random(seed * 13 + 2)
    settings = {**_off_the_cap_edges(random_settings(rng, world)), **wheel_settings(rng),
                "sort_metric": rng.choice(["market_cap", "relative_volume", "price_drop_pct", "volatility_1m"])}
    if settings["sort_metric"] == "price_drop_pct":
        settings["price_drop_pct"] = rng.choice([0, 0, 3.0])
    live = run_live(world, settings)
    assert sim(world, settings) == live, f"seed {seed}: {settings}"


@pytest.mark.parametrize("which", ["avg_volume", "trend", "quality", "volatility"])
def test_each_filter_alone_is_not_vacuous_and_matches(which, monkeypatch):
    """Every criterion, on its own, changes the selection for some worlds AND still matches live."""
    changed = matched = 0
    for seed in range(25):
        world = World(seed)
        install_vendor(monkeypatch, world)
        install_statements(monkeypatch, world, seed)
        base = {**_off_the_cap_edges(random_settings(random.Random(seed), world)), "price_drop_pct": 0,
                "weinstein_stage2_only": 0, "max_stocks": 8}
        on = dict(base)
        if which == "avg_volume":
            on.update(avg_volume_min=5e5, avg_volume_days=30)
        elif which == "trend":
            on["trend_filter"] = 1
        elif which == "quality":
            on["quality_filter"] = 1
        else:
            on["sort_metric"] = "volatility_1m"
        live_on = run_live(world, on)
        assert sim(world, on) == live_on, (which, seed)
        matched += 1
        changed += live_on != run_live(world, base)
    assert matched == 25 and changed >= 5, (which, changed)


def test_volatility_ranking_is_descending_with_unknown_last(monkeypatch):
    world = World(7)
    install_vendor(monkeypatch, world)
    st = {**_off_the_cap_edges(random_settings(random.Random(7), world)), "price_drop_pct": 0, "max_stocks": 40,
          "sort_metric": "volatility_1m"}
    res = S.StockScreener({f"screener_{k}": v for k, v in st.items()}).screen()["results"]
    vols = [wf.volatility_sort_key(r["volatility_1m"]) for r in res]
    assert len(vols) >= 3 and vols == sorted(vols, reverse=True)
    assert all(r["volatility_1m"] is not None for r in res)


def test_the_live_stats_count_every_wheel_drop(monkeypatch):
    world = World(3)
    install_vendor(monkeypatch, world)
    install_statements(monkeypatch, world, 3)
    st = {**_off_the_cap_edges(random_settings(random.Random(3), world)), "price_drop_pct": 0,
          "volume_min": 0, "volume_max": 0, "relative_volume_min": 0, "float_min": 0, "float_max": 0,
          "weinstein_stage2_only": 0, "market_cap_max": 0,
          "avg_volume_min": 4e5, "avg_volume_days": 30, "trend_filter": 1, "quality_filter": 1, "max_stocks": 40}
    out = S.StockScreener({f"screener_{k}": v for k, v in st.items()}).screen()
    stats = out["stats"]
    for k in ("dropped_avg_volume_min", "dropped_avg_volume_no_history", "dropped_trend", "dropped_trend_no_history",
              "dropped_quality", "dropped_quality_unavailable"):
        assert k in stats, k
    diag = {}
    sim_res = world.panel().select(DAY, st, ls.POST_FIX, now=world.now_fn(), quality_window=(NOW, NOW), diag=diag)
    assert sim_res == [r["symbol"] for r in out["results"]]
    for k in ("dropped_avg_volume_min", "dropped_trend", "dropped_quality", "dropped_quality_unavailable"):
        assert diag[k] == stats[k], (k, diag, stats)


# ------------------------------------------------------------------------------------------- superset, refusals
@pytest.mark.parametrize("seed", range(10))
def test_the_superset_contains_the_gate_with_the_quality_filter_on(seed, monkeypatch):
    world = World(seed)
    install_vendor(monkeypatch, world)
    install_statements(monkeypatch, world, seed)
    st = {**random_settings(random.Random(seed), world), "quality_filter": 1, "trend_filter": 1}
    panel = world.panel_with_day_bar()
    bounds = set(panel.select_bounds(DAY, st, ls.POST_FIX, cut=False))
    for hour in (9, 12, 15):
        t = datetime(2026, 3, 12, hour, 45)
        got = panel.select(DAY, st, ls.POST_FIX, now=world.now_fn(), quality_window=(t, t),
                           band_at_now=True, cut=False)
        assert set(got) <= bounds, (seed, hour, set(got) - bounds)


def test_the_quality_filter_without_a_decision_instant_is_refused(monkeypatch):
    world = World(1)
    install_statements(monkeypatch, world, 1)
    st = {**random_settings(random.Random(1), world), "quality_filter": 1}
    with pytest.raises(ls.SimulationRefusal, match="quality"):
        world.panel().select(DAY, st, ls.POST_FIX, now=world.now_fn())


def test_a_panel_that_cannot_see_the_window_refuses(monkeypatch):
    """180 sessions: every symbol listed at the panel's first session has < 200 closes, and the panel cannot know whether
    live (which reads 400 calendar days) has more -- refused, never dropped as 'no history'."""
    orig = lsp._sessions
    monkeypatch.setattr(lsp, "_sessions", lambda n=330, end=DAY: orig(180, end))
    world = World(2)
    st = {**random_settings(random.Random(2), world), "trend_filter": 1, "price_drop_pct": 0}
    with pytest.raises(ls.SimulationRefusal, match="panel"):
        world.panel().select(DAY, st, ls.POST_FIX, now=world.now_fn())


def test_a_short_panel_with_enough_closes_is_decidable(monkeypatch):
    """250 sessions (< 400 calendar days, so the window is cut) but >= 200 closes each: the last 200 closes ARE live's."""
    orig = lsp._sessions
    monkeypatch.setattr(lsp, "_sessions", lambda n=330, end=DAY: orig(250, end))
    world = World(2)
    install_vendor(monkeypatch, world)
    st = {**_off_the_cap_edges(random_settings(random.Random(2), world)), "trend_filter": 1, "price_drop_pct": 0}
    assert sim(world, st) == run_live(world, st)


@pytest.mark.parametrize("extra", [{"trend_filter": 1}, {"quality_filter": "1"}, {"avg_volume_min": 2e6},
                                   {"sort_metric": "volatility_1m"}])
def test_the_weekly_store_gate_refuses_the_wheel_settings(extra):
    df = pd.DataFrame({"date": ["2026-01-02"] * 2, "symbol": ["A", "B"], "market_cap": [2e10, 3e10],
                       "price": [50.0, 60.0], "volume": [3e6, 4e6], "relative_volume": [1.0, 1.0],
                       "price_drop_pct": [1.0, 2.0]})
    base = {"market_cap_min": 1e9, "max_stocks": 5}
    assert ms.screen_universe_for_day(df, "2026-01-02", base) == ["B", "A"]
    assert ms.screen_universe_for_day(df, "2026-01-02", {**base, "trend_filter": 0, "quality_filter": 0,
                                                         "avg_volume_min": 0, "avg_volume_days": 30}) == ["B", "A"]
    with pytest.raises(ms.MetricStoreUnsupportedSetting):
        ms.screen_universe_for_day(df, "2026-01-02", {**base, **extra})
    with pytest.raises(ms.MetricStoreUnsupportedSetting):
        ms.screened_symbol_union(df, "2026-01-02", "2026-01-02", {**base, **extra})


def test_the_store_normaliser_keeps_the_new_keys():
    """The trial-config trap: ``normalize_screener_settings`` drops every key it does not list."""
    got = ms.normalize_screener_settings({"screener_avg_volume_min": 2e6, "screener_avg_volume_days": 30,
                                          "screener_trend_filter": 1, "quality_filter": 0})
    assert got == {"avg_volume_min": 2e6, "avg_volume_days": 30, "trend_filter": 1, "quality_filter": 0}

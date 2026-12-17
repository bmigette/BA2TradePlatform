"""The wheel / cash-secured-put screener genes (2026-12) in the test platform: OPT-IN only.

Pinned: the default screener search space is byte-for-byte the one every existing grid config and running job has;
``--screener-wheel-genes`` (``universe_superset.screener_opt_with_wheel_genes``) adds exactly the trend / quality flag
genes and ``volatility_1m`` as the LAST sort choice (stored indices keep their meaning); the launcher flag, its
refusals and the seed fill; the static superset / launch with a fixed N-session average-volume floor; the bypass
refusal; the trial config carrying every new key to the gate (the ``_build_daily_trial_config`` trap); the panel gate
handing the decision instant to the quality filter.  The live == simulation parity is pinned in
packages/providers/tests/test_wheel_screener_parity.py.
"""
from __future__ import annotations

import argparse
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_screener_launch_shared as S  # noqa: E402
from test_screener_universe_restriction import FULL, env, _prep  # noqa: E402,F401

from app.services.backtest import screener_gate as sg  # noqa: E402
from app.services.backtest import screener_launch as sl  # noqa: E402
from app.services.genetic import GeneticOptimizer  # noqa: E402
from app.services.strategy_param_space import collect_param_space, decode_params  # noqa: E402
from ba2_providers.screener import live_sim as ls  # noqa: E402
from ba2_providers.screener import metric_store as ms  # noqa: E402
from ba2_providers.screener import universe_superset as us  # noqa: E402
from ba2_providers.screener import wheel_filters as wf  # noqa: E402

#: The screener gene set every grid config launched before 2026-12 searches. An opt-in profile must never change it.
LEGACY_SCREENER_OPT = {
    "screener_market_cap_min": {"min": 2e9, "max": 1e10, "step": 1e9, "type": "float", "optimize": True},
    "screener_relative_volume_min": {"min": 0.0, "max": 3.0, "step": 0.1, "type": "float", "optimize": True},
    "screener_price_drop_pct": {"min": 0.0, "max": 25.0, "step": 1.0, "type": "float", "optimize": True},
    "screener_price_drop_days": {"min": 2, "max": 30, "step": 1, "type": "int", "optimize": True},
    "screener_max_stocks": {"min": 10, "max": 50, "step": 10, "type": "int", "optimize": True},
    "screener_weinstein_stage2_only": {"min": 0, "max": 1, "step": 1, "type": "int", "optimize": True},
    "screener_sort_metric": {"type": "choice", "choices": ["market_cap", "relative_volume", "price_drop_pct"],
                             "optimize": True},
}
CHOICES = ["market_cap", "relative_volume", "price_drop_pct"]


def _strategy():
    return types.SimpleNamespace(entry_rules=None, exit_rules=None)


def _space(scr_opt):
    return collect_param_space(_strategy(), screener_cfg=dict(scr_opt))


# ------------------------------------------------------------------------------------------ default space unchanged
def test_the_default_gene_set_is_unchanged():
    assert us.SCREENER_OPT == LEGACY_SCREENER_OPT
    space = _space(us.SCREENER_OPT)
    assert sorted(k for k in space if k.startswith("screener:")) == sorted(f"screener:{k}" for k in LEGACY_SCREENER_OPT)
    assert space["screener:screener_sort_metric"]["choices"] == CHOICES
    assert (space["screener:screener_sort_metric"]["min"], space["screener:screener_sort_metric"]["max"]) == (0, 2)


def test_the_wheel_profile_does_not_mutate_the_default_set():
    w = us.screener_opt_with_wheel_genes(us.SCREENER_OPT)
    assert us.SCREENER_OPT == LEGACY_SCREENER_OPT and w is not us.SCREENER_OPT
    w["screener_trend_filter"]["max"] = 99                      # a copy all the way down
    assert us.WHEEL_SCREENER_GENES["screener_trend_filter"]["max"] == 1


# ------------------------------------------------------------------------------------------ the opt-in profile
def test_the_wheel_profile_adds_two_flags_and_one_last_sort_choice():
    w = us.screener_opt_with_wheel_genes(us.SCREENER_OPT)
    assert set(w) - set(LEGACY_SCREENER_OPT) == {"screener_trend_filter", "screener_quality_filter"}
    for k, v in LEGACY_SCREENER_OPT.items():
        if k != "screener_sort_metric":
            assert w[k] == v, k
    assert w["screener_sort_metric"]["choices"] == CHOICES + ["volatility_1m"]
    for g in ("screener_trend_filter", "screener_quality_filter"):
        assert w[g] == {"min": 0, "max": 1, "step": 1, "type": "int", "optimize": True}
    # idempotent on the sort gene; adds the sort gene when the job did not search it
    assert us.screener_opt_with_wheel_genes(w)["screener_sort_metric"]["choices"] == CHOICES + ["volatility_1m"]
    bare = us.screener_opt_with_wheel_genes({"screener_max_stocks": LEGACY_SCREENER_OPT["screener_max_stocks"]})
    assert bare["screener_sort_metric"]["choices"] == list(us.ALLOWED_SORT_METRIC_CHOICES)


def test_stored_sort_indices_keep_their_meaning_and_the_new_genes_decode():
    space = _space(us.screener_opt_with_wheel_genes(us.SCREENER_OPT))
    e = space["screener:screener_sort_metric"]
    assert (e["min"], e["max"]) == (0, 3)
    opt = GeneticOptimizer(param_ranges=space, population_size=4, n_generations=1)
    names = list(space)
    for idx, want in enumerate(CHOICES + ["volatility_1m"]):
        ind = [space[n]["min"] for n in names]
        ind[names.index("screener:screener_sort_metric")] = idx
        ind[names.index("screener:screener_trend_filter")] = 1
        decoded = decode_params(_strategy(), opt.decode_individual(ind))
        assert decoded["screener_overrides"]["screener_sort_metric"] == want
        assert decoded["screener_overrides"]["screener_trend_filter"] == 1
        assert decoded["screener_overrides"]["screener_quality_filter"] == 0


def test_declared_ranges_loosest_variants_and_the_seed_fill():
    w = us.screener_opt_with_wheel_genes(us.SCREENER_OPT)
    declared = sl.declared_ranges_of(w)
    assert declared["trend_filter"] == {"min": 0, "max": 1} and declared["quality_filter"] == {"min": 0, "max": 1}
    us.check_genes_in_declared_ranges({"screener_trend_filter": 1, "screener_quality_filter": 0}, declared)
    variants = us.loosest_filter_variants({**FULL, "avg_volume_min": 2e6, "avg_volume_days": 30},
                                          us.gene_ranges_from_opt(w))
    assert all(v["trend_filter"] == 0 and v["quality_filter"] == 0 for v in variants)      # searched {0,1}: off
    assert all(v["avg_volume_min"] == 2e6 and v["avg_volume_days"] == 30 for v in variants)  # a fixed floor stays
    pinned = us.loosest_filter_variants({**FULL, "trend_filter": 1}, us.gene_ranges_from_opt(us.SCREENER_OPT))
    assert all(v["trend_filter"] == 1 for v in pinned)                                     # a FIXED filter stays on
    fill, _notes = S.L._screener_seed_fill(_space(w))
    assert fill["screener:screener_trend_filter"] == 0 and fill["screener:screener_quality_filter"] == 0
    assert fill["screener:screener_sort_metric"] == "market_cap"


def test_a_sort_choice_nothing_simulates_still_refuses():
    bad = {"screener_sort_metric": {"type": "choice", "choices": ["market_cap", "composite"], "optimize": True}}
    with pytest.raises(us.ScreenerUniverseError, match="composite"):
        us.loosest_filter_variants(FULL, us.gene_ranges_from_opt(bad))


# ------------------------------------------------------------------------------------------ launcher flag
def _args(**kw):
    base = dict(screen_preset=None, screener=True, screener_base_json=None, screener_cap_band=None,
                screener_wheel_genes=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_the_launcher_flag_is_opt_in():
    base, opt, cap = S.L._screener_launch_inputs(_args())
    assert opt is us.SCREENER_OPT and base == {} and cap is None      # unchanged without the flag: the SAME object
    _b, wopt, _c = S.L._screener_launch_inputs(_args(screener_wheel_genes=True))
    assert wopt == us.screener_opt_with_wheel_genes(us.SCREENER_OPT)
    with pytest.raises(SystemExit, match="needs --screener"):
        S.L._screener_launch_inputs(_args(screener=False, screener_wheel_genes=True))
    with pytest.raises(SystemExit, match="no screener genes"):
        S.L._screener_launch_inputs(_args(screen_preset="xl", screener_wheel_genes=True))


def test_the_launcher_parser_knows_the_flag():
    import inspect
    assert "--screener-wheel-genes" in inspect.getsource(S.L)


# ------------------------------------------------------------------------------------------ launch
def test_launch_with_the_wheel_genes_and_a_fixed_average_volume_floor(env):
    free = _prep(env)
    got = _prep(env, scr_opt=us.screener_opt_with_wheel_genes(us.SCREENER_OPT),
                base_settings={"avg_volume_min": 4e5, "avg_volume_days": 20})
    assert got.base["avg_volume_min"] == 4e5 and got.base["avg_volume_days"] == 20      # the normaliser kept them
    assert got.screener_opt["declared_ranges"]["trend_filter"] == {"min": 0, "max": 1}
    assert set(got.enabled) <= set(free.enabled)
    # the fixed floor IS applied by the superset (nothing trades 50M shares a day in this world)
    with pytest.raises(sl.ScreenerLaunchRefused, match="zero symbols"):
        _prep(env, base_settings={"avg_volume_min": 5e7, "avg_volume_days": 20})
    # the defaults-off launch is exactly the old one (no wheel key in the stamp)
    assert not any(k in free.screener_opt["base_settings"] for k in wf.WHEEL_KEYS)


def test_a_bypass_expert_refuses_the_wheel_filters(env):
    with pytest.raises(sl.ScreenerLaunchRefused, match="daily-panel gate"):
        _prep(env, bypass=True, scr_opt=us.screener_opt_with_wheel_genes(us.SCREENER_OPT))
    with pytest.raises(sl.ScreenerLaunchRefused, match="trend_filter"):
        _prep(env, bypass=True, base_settings={"trend_filter": 1})


# ------------------------------------------------------------------------------------------ trial config + gate
def _backtest_cfg(store, **so):
    return {"backtest_id": 99, "start_date": "2023-01-02", "end_date": "2023-02-28", "enabled_instruments": ["AAA"],
            "experts": [{"class": "FMPRating", "settings": {}}], "initial_capital": 100000.0,
            "account_settings": {"starting_cash": 100000.0}, "warmup_days": 30, "seed": 7,
            "screener_opt": {"store": store, "cadence_days": 7, **so}}


def _store(tmp_path):
    import pandas as pd
    store = str(tmp_path / "s")
    ms.write_partitions(store, pd.DataFrame({
        "symbol": ["AAA"], "date": ["2023-02-20"], "close": [10.0], "market_cap": [3e9], "relative_volume": [1.6],
        "price_drop_pct": [20.0], "sector": ["T"], "volume": [2e6], "price": [10.0]}))
    ms.clear_store_memo()
    return store


def test_the_trial_config_carries_every_wheel_key_to_the_gate(tmp_path):
    """The known trap: ``_build_daily_trial_config`` normalises the effective settings and drops what it does not list."""
    import app.services.strategy_optimization_handler as H
    store = _store(tmp_path)
    cfg = _backtest_cfg(store, gate_only=True, base_settings={"avg_volume_min": 2e6, "avg_volume_days": 30,
                                                              "screener_max_stocks": 10})
    decoded = {"tp": 5.0, "sl": 5.0, "expert_overrides": {}, "buy_tree": None, "sell_tree": None, "exit_rules": [],
               "screener_overrides": {"screener_trend_filter": 1, "screener_quality_filter": 0,
                                      "screener_sort_metric": "volatility_1m"}}
    rt = H._build_daily_trial_config(cfg, decoded, H._build_hoisted_state(cfg), option_trade_records=False)[
        "screener_runtime"]
    assert {k: rt["settings"][k] for k in ("avg_volume_min", "avg_volume_days", "trend_filter", "quality_filter",
                                          "sort_metric")} == {"avg_volume_min": 2e6, "avg_volume_days": 30,
                                                              "trend_filter": 1, "quality_filter": 0,
                                                              "sort_metric": "volatility_1m"}


def test_a_weekly_store_job_with_a_wheel_filter_refuses_loudly(tmp_path):
    import app.services.strategy_optimization_handler as H
    store = _store(tmp_path)
    cfg = _backtest_cfg(store, base_settings={"screener_max_stocks": 10})
    decoded = {"tp": 5.0, "sl": 5.0, "expert_overrides": {}, "buy_tree": None, "sell_tree": None, "exit_rules": [],
               "screener_overrides": {"screener_trend_filter": 1}}
    with pytest.raises(ms.MetricStoreUnsupportedSetting):
        H._build_daily_trial_config(cfg, decoded, H._build_hoisted_state(cfg), option_trade_records=False)


def test_the_panel_gate_hands_the_decision_instant_to_the_quality_filter(env, monkeypatch):
    seen = []

    def fake(symbols, t0, t1):
        seen.append((t0, t1))
        return [wf.QualityState("pass", "") for _ in symbols]

    monkeypatch.setattr(wf, "panel_quality_states", fake)
    rt = {"panel": env["panel"], "panel_fingerprint": ls.read_manifest(env["panel"])["panel_fingerprint"],
          "settings": {**FULL, "quality_filter": 1}, "excluded_symbols": [], "criteria_version": ls.CRITERIA_VERSION}

    class _PS:
        interval = "1d"
        def screener_now_price(self, sym, at): return 50.0
        def screener_session_high(self, sym, at): return 50.0
        def has_symbol(self, sym): return True

    gate = sg.PanelGate(rt, _PS(), intraday=False, history_source="fmp")
    t = datetime.fromisoformat(env["sessions"][-10])
    with_q = gate.symbols(t)
    assert seen and all(a == b == t for a, b in seen)
    plain = sg.PanelGate({**rt, "settings": dict(FULL)}, _PS(), intraday=False, history_source="fmp").symbols(t)
    assert with_q == plain                                            # every name passes: the same list

"""Stage-1 option matrix with the wheel trend / quality genes (owner 2026-12-04, "option A", the DEFAULT).

A GATE-ONLY run (``--screener-gate-store``: the static universe, every name a candidate each day, no top-N cut, each
structure's price cap on the weekly store) gains a daily panel (``--screener-gate-wheel-panel``) and exactly two
searched genes, ``screener_trend_filter`` and ``screener_quality_filter`` {0,1}. The weekly store gate stays
byte-identical (its price cap is still read at the weekly scan); the two filters then drop, at the decision, the
names that fail them, through the SAME ``wheel_filters`` functions live uses. Pinned here:

  * the engine gate: genes off = the store gate unchanged; trend on = the store gate minus the names whose finished
    bars fail the trend (cross-checked with live's bar window on the world's own bars); quality at the decision
    instant; a wheel setting without the panel REFUSES;
  * the launcher block, its genes and declared ranges, the coverage refusal;
  * the handler: hoisted panel, the trial runtime carrying the panel and the decoded genes;
  * phase B: the current command's panel re-points the stored block (data rebase);
  * the export: a winner with trend / quality on deploys with them (deploy parity);
  * the matrix driver: default ON, ``--no-wheel-genes`` = today's exact command, the cell identity.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_screener_launch_shared as S  # noqa: E402
from test_screener_launch_shared import env  # noqa: E402,F401

from app.services.backtest import screener_gate as sg  # noqa: E402
from ba2_providers.screener import live_sim as ls  # noqa: E402
from ba2_providers.screener import metric_store as ms  # noqa: E402
from ba2_providers.screener import wheel_filters as wf  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
L = S.L
GATE_BASE = {"market_cap_min": 0.0, "relative_volume_min": 0.0, "price_drop_pct": 0.0, "weinstein_stage2_only": 0,
             "max_stocks": 10000, "price_max": 300.0}


def _world():
    return S.W.World(2, n_sym=40)


def _store_df(env, day):
    w = env["world"]
    return pd.DataFrame([{"date": day, "symbol": s, "market_cap": 1e10 + i * 1e8, "price": 50.0, "close": 50.0,
                          "volume": 2e6, "relative_volume": 1.0, "price_drop_pct": 1.0}
                         for i, s in enumerate(w.symbols)])


def _runtime(env, settings, *, wheel=True):
    rt = {"store": str(env["store"]), "settings": dict(settings), "cadence_days": 7, "excluded_symbols": []}
    if wheel:
        rt["wheel_panel"] = env["panel"]
        rt["wheel_panel_fingerprint"] = ls.read_manifest(env["panel"])["panel_fingerprint"]
    return rt


def _decision(env, k=-12):
    d = env["sessions"][k]
    return d, datetime.fromisoformat(d)


def _live_trend(env, sym, screen_day):
    """Live's own window (``bars_window`` on the world's vendor bars) and trend test for the morning of ``screen_day``."""
    closes, _v = wf.bars_window(env["world"].history(sym), screen_day)
    return wf.trend_ok(closes)


# ------------------------------------------------------------------------------------------ the engine gate
def test_genes_off_is_the_store_gate_unchanged(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    monkeypatch.setattr(ms, "load_store", lambda path: _store_df(env, d))
    plain = _screened_symbols_for_bar(_runtime(env, GATE_BASE, wheel=False), t, {}, intraday=False)
    off = {**GATE_BASE, "trend_filter": 0, "quality_filter": 0}
    gate = sg.WheelGate(_runtime(env, off), intraday=False, history_source="fmp")
    got = _screened_symbols_for_bar(_runtime(env, off), t, {}, intraday=False, wheel=gate)
    assert plain and got == plain


def test_trend_on_drops_exactly_the_names_live_s_trend_test_drops(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    monkeypatch.setattr(ms, "load_store", lambda path: _store_df(env, d))
    plain = _screened_symbols_for_bar(_runtime(env, GATE_BASE, wheel=False), t, {}, intraday=False)
    on = {**GATE_BASE, "trend_filter": 1, "quality_filter": 0}
    gate = sg.WheelGate(_runtime(env, on), intraday=False, history_source="fmp")
    got = _screened_symbols_for_bar(_runtime(env, on), t, {}, intraday=False, wheel=gate)
    screen_day = sg.next_session(gate.panel, d)                     # daily clock: the next session's morning
    want = [s for s in plain if _live_trend(env, s, screen_day)]
    assert got == want and 0 < len(got) < len(plain), (len(got), len(plain))


def test_quality_is_judged_at_the_decision_instant(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    monkeypatch.setattr(ms, "load_store", lambda path: _store_df(env, d))
    seen = []

    def fake(symbols, t0, t1):
        seen.append((t0, t1))
        return [wf.QualityState("pass" if s < "S20" else "fail", "" if s < "S20" else "roe") for s in symbols]

    monkeypatch.setattr(wf, "panel_quality_states", fake)
    q = {**GATE_BASE, "trend_filter": 0, "quality_filter": 1}
    gate = sg.WheelGate(_runtime(env, q), intraday=False, history_source="fmp")
    got = _screened_symbols_for_bar(_runtime(env, q), t, {}, intraday=False, wheel=gate)
    assert got and all(s < "S20" for s in got) and all(a == b == t for a, b in seen)


def test_a_wheel_setting_without_the_panel_refuses(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    monkeypatch.setattr(ms, "load_store", lambda path: _store_df(env, d))
    with pytest.raises(ms.MetricStoreUnsupportedSetting):
        _screened_symbols_for_bar(_runtime(env, {**GATE_BASE, "trend_filter": 1}, wheel=False), t, {},
                                  intraday=False)


def test_the_volatility_ordering_is_refused_on_the_gate(env):
    with pytest.raises(sg.ScreenerGateRefusal, match="volatility_1m"):
        sg.WheelGate(_runtime(env, {**GATE_BASE, "trend_filter": 1, "sort_metric": "volatility_1m"}),
                     intraday=False, history_source="fmp")


def test_a_gate_symbol_the_panel_cannot_judge_refuses(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    df = _store_df(env, d)
    df.loc[len(df)] = {**df.iloc[0].to_dict(), "symbol": "NOT_IN_PANEL"}
    monkeypatch.setattr(ms, "load_store", lambda path: df)
    on = {**GATE_BASE, "trend_filter": 1}
    gate = sg.WheelGate(_runtime(env, on), intraday=False, history_source="fmp")
    with pytest.raises(sg.ScreenerGateRefusal, match="NOT_IN_PANEL"):
        _screened_symbols_for_bar(_runtime(env, on), t, {}, intraday=False, wheel=gate)


# ------------------------------------------------------------------------------------------ the launcher
def _gate_args(env, **kw):
    base = dict(screener_gate_store=str(env["store"]), screener=False, max_stock_price=0.0, screener_base_json=None,
                screener_cadence_days=7, screener_gate_wheel_panel=env["panel"])
    base.update(kw)
    return argparse.Namespace(**base)


def test_the_gate_block_carries_the_panel_and_the_two_declared_genes(env):
    block = L._screener_gate_opt_block(_gate_args(env), "O_CSP")
    assert block["gate_only"] is True and "panel" not in block and "criteria_version" not in block
    assert block["wheel_panel_fingerprint"] == ls.read_manifest(env["panel"])["panel_fingerprint"]
    assert ls.resolve_panel_path(block["wheel_panel"]) == os.path.abspath(env["panel"])
    assert block["declared_ranges"] == {"trend_filter": {"min": 0, "max": 1}, "quality_filter": {"min": 0, "max": 1}}
    assert block["base_settings"]["price_max"] == 100.0           # O_CSP's own cap, exactly as before
    genes = L._gate_wheel_genes(block)
    assert genes == {f"screener:screener_{k}": {"min": 0, "max": 1, "step": 1, "type": "int", "optimize": True}
                     for k in ("trend_filter", "quality_filter")}
    plain = L._screener_gate_opt_block(_gate_args(env, screener_gate_wheel_panel=None), "O_CSP")
    assert set(block) - set(plain) == {"wheel_panel", "wheel_panel_fingerprint", "declared_ranges", "gene_profile"}
    assert {k: block[k] for k in plain} == plain                    # the weekly gate itself is unchanged
    assert L._gate_wheel_genes(plain) == {}


def test_the_panel_must_cover_the_static_universe(env):
    block = L._screener_gate_opt_block(_gate_args(env), "O_CSP")
    syms = [str(s) for s in _world().symbols]
    L._check_gate_wheel_coverage(block, syms[:5], "fmp")               # covered: no refusal
    with pytest.raises(SystemExit, match="NOT_IN_PANEL"):
        L._check_gate_wheel_coverage(block, syms[:5] + ["NOT_IN_PANEL"], "fmp")


def test_the_flag_needs_the_gate_store(env):
    with pytest.raises(SystemExit, match="--screener-gate-store"):
        L._screener_gate_opt_block(_gate_args(env, screener_gate_store=None), "O_CSP")


# ------------------------------------------------------------------------------------------ the handler
def _backtest_cfg(env, block):
    return {"backtest_id": 7, "start_date": env["sessions"][300], "end_date": env["sessions"][-5],
            "enabled_instruments": [str(s) for s in _world().symbols], "experts": [{"class": "FMPRating", "settings": {}}],
            "initial_capital": 20000.0, "account_settings": {"starting_cash": 20000.0}, "warmup_days": 30, "seed": 7,
            "ohlcv_history_source": "fmp", "screener_opt": block}


def test_the_trial_runtime_carries_the_panel_and_the_decoded_genes(env, monkeypatch):
    import app.services.strategy_optimization_handler as H
    monkeypatch.setattr(ms, "require_store_history_source", lambda *a, **k: "fmp")
    block = L._screener_gate_opt_block(_gate_args(env), "O_CSP")
    cfg = _backtest_cfg(env, block)
    hoisted = H._build_hoisted_state(cfg)
    assert hoisted["screener_gate_only"] is True and "screener_panel" not in hoisted
    assert hoisted["screener_wheel_panel"] == ls.resolve_panel_path(block["wheel_panel"])
    decoded = {"tp": 5.0, "sl": 5.0, "expert_overrides": {}, "buy_tree": None, "sell_tree": None, "exit_rules": [],
               "screener_overrides": {"screener_trend_filter": 1, "screener_quality_filter": 0}}
    rt = H._build_daily_trial_config(cfg, decoded, hoisted, option_trade_records=False)["screener_runtime"]
    assert rt["settings"]["trend_filter"] == 1 and rt["settings"]["quality_filter"] == 0
    assert rt["settings"]["price_max"] == 100.0
    assert rt["wheel_panel"] == hoisted["screener_wheel_panel"] and rt["wheel_panel_fingerprint"] == block[
        "wheel_panel_fingerprint"]
    assert "criteria_version" not in rt                               # still the weekly gate, not the panel gate
    with pytest.raises(Exception, match="outside"):
        H._build_daily_trial_config(cfg, {**decoded, "screener_overrides": {"screener_trend_filter": 2}}, hoisted,
                                    option_trade_records=False)


# ------------------------------------------------------------------------------------------ phase B rebase
def test_the_current_command_s_panel_re_points_the_stored_block(env):
    block = L._screener_gate_opt_block(_gate_args(env), "O_CSP")
    pan = _world().panel()
    other = env["cache"] / "screener" / "daily_panel" / "p2"
    man = {"shares_vendor_snapshot": "x", "shares_lag_days": 45, "stale_listed_symbols": [], "fresh_fraction": 1.0,
           "last_bar_date": pan.sessions[-2], "source_fingerprint": "u2"}
    ls.save_panel(str(other), list(pan.symbols), pan.sessions, {k: np.asarray(v) for k, v in pan.arrays.items()}, man)
    syms = ",".join(str(s) for s in pan.symbols)
    spec = L._data_rebase_from_optimize_args(["--universe", syms, "--screener-gate-store", str(env["store"]),
                                              "--screener-gate-wheel-panel", str(other)])
    assert spec["gate_wheel_panel"] == str(other)
    out = L._rebase_run_data({"screener_opt": block, "enabled_instruments": syms.split(","),
                              "start_date": "2025-01-02", "end_date": "2025-12-31"}, spec)
    assert out["screener_opt"]["wheel_panel_fingerprint"] == ls.read_manifest(str(other))["panel_fingerprint"]
    assert out["screener_opt"]["wheel_panel_fingerprint"] != block["wheel_panel_fingerprint"]
    assert out["screener_opt"]["store"] == block["store"]              # the gate store is kept, as before


# ------------------------------------------------------------------------------------------ export / deploy parity
def test_a_winner_with_trend_and_quality_on_deploys_with_them(env):
    from ba2_common.core.deploy_parity import live_settings_from_universe
    from ba2_common.export.backtest_export import derive_export_payload
    block = L._screener_gate_opt_block(_gate_args(env), "O_CSP")
    bt = SimpleNamespace(id=1, name="TOP1-optwf-x", expert_name="DeterministicScorer", engine_type="daily_expert",
                         strategy_params={"screener:screener_trend_filter": 1, "screener:screener_quality_filter": 1},
                         start_date=datetime(2024, 1, 1), end_date=datetime(2024, 12, 31), initial_capital=20000.0)
    payload = derive_export_payload(bt, "expert_settings", opt_backtest_block={"screener_opt": block})
    live = live_settings_from_universe(payload["universe"])
    assert live["screener_trend_filter"] == 1 and live["screener_quality_filter"] == 1
    assert live["screener_price_max"] == 100.0


# ------------------------------------------------------------------------------------------ the matrix driver
def _rom():
    spec = importlib.util.spec_from_file_location("rom_wheel", _ROOT / "tools" / "run_options_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DISCOVERY = ["--profile", "discovery", "--experts", "DeterministicScorer", "--strategies", "O_CSP",
             "--max-stock-price", "0", "--estimates-source", "fmp"]
LAUNCHER = str(_ROOT / "testplatform" / "ba2test_launcher.py")
VERDICT = ["--wf-top-n", "3", "--wf-report-dir", "rep", "--pass-min-oos-return", "0",
           "--pass-max-dd-mult", "2.5", "--pass-min-folds", "2"]


def _window(env):
    """A plain run inside the synthetic panel: >= 200 finished sessions before the start, ends before 2026."""
    return ["--start", env["sessions"][220], "--end", "2025-12-31"]


#: a LONGER synthetic world (700 sessions, from mid-2023) for the walk-forward tests: two folds (test 2025, 2026)
#: after the 200-session warm-up of the trend filter
LONG_SESSIONS = 700


@pytest.fixture()
def long_panel(env, monkeypatch):
    orig = S.W._sessions
    monkeypatch.setattr(S.W, "_sessions", lambda n=330, end=S.W.DAY: orig(LONG_SESSIONS, end))
    world = S.W.World(2, n_sym=40)
    path = _panel_copy(env, "p_long", world=world)
    return {"panel": path, "sessions": world.sessions, "world": world}


def _wf(long_panel, *, phase_a=True):
    """A two-fold walk-forward inside the long synthetic panel (train from its session 220, test 2025 and 2026)."""
    return (["--walk-forward", "--wf-train-start", long_panel["sessions"][220], "--wf-test-years", "2025,2026",
             *VERDICT] + (["--wf-defer-last-test", "--wf-data-end", "2025-12-31"] if phase_a else []))


def _panel_copy(env, name, world=None, **manifest):
    """A copy of a synthetic panel under <cache>/screener/daily_panel/<name>, its manifest patched."""
    pan = (world or _world()).panel()
    out = env["cache"] / "screener" / "daily_panel" / name
    man = {"shares_vendor_snapshot": "x", "shares_lag_days": 45, "stale_listed_symbols": [], "fresh_fraction": 1.0,
           "last_bar_date": pan.sessions[-2], "source_fingerprint": f"fp-{name}"}
    ls.save_panel(str(out), list(pan.symbols), pan.sessions, {k: np.asarray(v) for k, v in pan.arrays.items()}, man)
    if manifest:
        import json
        mpath = out / "manifest.json"
        doc = json.loads(mpath.read_text())
        doc.update(manifest)
        mpath.write_text(json.dumps(doc))
    return str(out)


def _cmd(R, argv):
    ap = R.build_parser()                       # the parser exactly as main() builds it
    R.add_refused_decision_times_flag(ap)
    R.add_estimates_source_flag(ap)
    R.add_option_history_source_flag(ap)
    args = R.resolve_args(ap, argv)
    return args, R.build_cmd(args, LAUNCHER, "optm-x", "DeterministicScorer", "O_CSP", "AAPL,MSFT")


def test_the_matrix_default_passes_the_panel_and_the_opt_out_is_today_s_command(env, capsys):
    R = _rom()
    store = ["--screener-gate-store", str(env["store"])]
    a_on, on = _cmd(R, [*DISCOVERY, *store, *_window(env), "--wheel-panel", env["panel"]])
    a_off, off = _cmd(R, [*DISCOVERY, *store, *_window(env), "--no-wheel-genes"])
    k = on.index("--screener-gate-wheel-panel")
    assert on[k + 1] == env["panel"]
    assert on[:k] + on[k + 2:] == off and "--screener-gate-wheel-panel" not in off
    # a PLAIN run may take this machine's newest panel: stated on the command (identity) and printed with its fingerprint
    capsys.readouterr()
    _a, dflt = _cmd(R, [*DISCOVERY, *store, *_window(env)])
    assert dflt[dflt.index("--screener-gate-wheel-panel") + 1] == ls.latest_panel(str(env["cache"]))
    out = capsys.readouterr().out
    assert ls.read_manifest(env["panel"])["panel_fingerprint"] in out
    n_on = R.discovery_name(a_on, LAUNCHER, "optm-x", "DeterministicScorer", "O_CSP", "AAPL,MSFT")
    n_off = R.discovery_name(a_off, LAUNCHER, "optm-x", "DeterministicScorer", "O_CSP", "AAPL,MSFT")
    assert n_on != n_off


def test_without_a_gate_store_the_genes_cannot_ride_and_it_says_so(env, capsys):
    R = _rom()
    _a, cmd = _cmd(R, ["--strategies", "O_CC", "--wheel-panel", env["panel"], *_window(env),
                       "--estimates-source", "fmp"])
    assert "--screener-gate-wheel-panel" not in cmd
    assert "wheel genes OFF" in capsys.readouterr().out


# ---- walk-forward: an EXPLICIT panel, pinned for the phase
def test_walk_forward_refuses_the_machine_default_panel(env, long_panel, capsys):
    R = _rom()
    store = ["--screener-gate-store", str(env["store"])]
    with pytest.raises(SystemExit):
        _cmd(R, [*DISCOVERY, *store, *_wf(long_panel)])
    assert "--wheel-panel" in capsys.readouterr().err
    _cmd(R, [*DISCOVERY, *store, *_wf(long_panel), "--wheel-panel", long_panel["panel"]])   # explicit: accepted
    _cmd(R, [*DISCOVERY, *store, *_wf(long_panel), "--no-wheel-genes"])                       # opt-out: accepted


def test_the_wf_cell_name_differs_and_masks_the_panel_under_defer(env, long_panel):
    R = _rom()
    store = ["--screener-gate-store", str(env["store"])]

    def name(*extra):
        args, cmd = _cmd(R, [*DISCOVERY, *store, *_wf(long_panel), *extra])
        return R.wf_cell_name(args, LAUNCHER, "optwf-x", "DeterministicScorer", "O_CSP", cmd)

    on = name("--wheel-panel", long_panel["panel"])
    assert on != name("--no-wheel-genes")
    assert name("--wheel-panel", _panel_copy(env, "p_other", world=long_panel["world"])) == on     # phase B's new panel finds phase A's cells


def test_a_panel_change_inside_a_phase_refuses_and_is_accepted_when_the_data_end_moves(env, tmp_path):
    """The panel is masked in the cell name, so its fingerprint is PINNED per phase in the data identity record: a
    different panel under the same data end (a newer panel built mid-phase, another host) REFUSES; phase B (the data
    end moved) may read a new one."""
    R = _rom()
    rep, cell = str(tmp_path / "rep"), "optwf-x-dabc"
    pin_a = {"wheel_panel": "p1", "wheel_panel_fingerprint": "aaaa"}
    pin_b = {"wheel_panel": "p2", "wheel_panel_fingerprint": "bbbb"}
    R.guard_data_identity(rep, cell, {}, {}, write=True, rename_hint="-", pinned=pin_a, data_end="2025-12-31")
    R.guard_data_identity(rep, cell, {}, {}, write=True, rename_hint="-", pinned=pin_a, data_end="2025-12-31")
    with pytest.raises(SystemExit, match="wheel_panel_fingerprint"):
        R.guard_data_identity(rep, cell, {}, {}, write=True, rename_hint="-", pinned=pin_b, data_end="2025-12-31")
    logs = []
    R.guard_data_identity(rep, cell, {}, {}, write=True, rename_hint="-", pinned=pin_b, data_end="none",
                          log=logs.append)
    assert logs and "bbbb" in logs[0]
    with pytest.raises(SystemExit, match="wheel_panel_fingerprint"):       # pinned again for phase B
        R.guard_data_identity(rep, cell, {}, {}, write=True, rename_hint="-", pinned=pin_a, data_end="none")


def test_the_matrix_pins_its_wheel_panel_identity(env, long_panel):
    R = _rom()
    args, _cmdl = _cmd(R, [*DISCOVERY, "--screener-gate-store", str(env["store"]), *_wf(long_panel),
                           "--wheel-panel", long_panel["panel"]])
    pinned = R.matrix_pinned_identity(args)
    assert pinned == {"wheel_panel": os.path.basename(long_panel["panel"]),
                      "wheel_panel_fingerprint": ls.read_manifest(long_panel["panel"])["panel_fingerprint"]}
    _s, evolving = R.matrix_data_identity(args, "AAPL,MSFT")
    assert "wheel_panel" not in evolving
    args_off, _c = _cmd(R, [*DISCOVERY, "--screener-gate-store", str(env["store"]), *_wf(long_panel),
                            "--no-wheel-genes"])
    assert R.matrix_pinned_identity(args_off) == {}


# ---- the panel is validated at the matrix launch (and in --dry-run)
@pytest.mark.parametrize("case", ["criteria", "start", "end", "history"])
def test_an_unusable_panel_is_refused_at_the_matrix_launch(env, long_panel, capsys, case):
    R = _rom()
    store = ["--screener-gate-store", str(env["store"])]
    argv = [*DISCOVERY, *store]
    panel = env["panel"]
    if case == "criteria":
        panel = _panel_copy(env, "p_old", criteria_version="live-daily-v1")
        argv += _window(env)
    elif case == "start":                                         # fewer than 200 finished sessions before the start
        argv += ["--start", env["sessions"][100], "--end", "2025-12-31"]
    elif case == "end":                                           # phase B: the span reaches 2026-12-31
        argv += _wf(long_panel, phase_a=False)
        panel = long_panel["panel"]
    else:
        argv += [*_window(env), "--ohlcv-history-source", "alpaca"]   # the synthetic panel is an fmp panel
    with pytest.raises(SystemExit):
        _cmd(R, [*argv, "--wheel-panel", panel])
    err = capsys.readouterr().err
    assert "--wheel-panel" in err and {"criteria": "criteria", "start": "200", "end": "2026",
                                       "history": "alpaca"}[case] in err, err


# ------------------------------------------------------------------------------------------ rebase / gate refusals
def _rebase_block(env, panel):
    block = L._screener_gate_opt_block(_gate_args(env, screener_gate_wheel_panel=panel), "O_CSP")
    syms = [str(s) for s in _world().symbols]
    return block, syms


def test_a_stored_wheel_panel_without_one_in_the_phase_b_command_refuses(env):
    block, syms = _rebase_block(env, env["panel"])
    with pytest.raises(ValueError, match="--screener-gate-wheel-panel"):
        L._rebase_run_data({"screener_opt": block, "enabled_instruments": syms, "start_date": "2025-01-02",
                            "end_date": "2025-12-31"}, L._data_rebase_from_optimize_args(["--universe", ",".join(syms)]))


def test_the_phase_b_rebase_checks_the_new_panel_s_coverage_with_its_exclusions(env):
    block, syms = _rebase_block(env, env["panel"])
    bad = _panel_copy(env, "p_excl", excluded_unusable=[{"symbol": "S05", "reason": "r", "added": "2026-12-04",
                                                         "reviewed_by": "owner"}])
    spec = L._data_rebase_from_optimize_args(["--universe", ",".join(syms), "--screener-gate-store",
                                              str(env["store"]), "--screener-gate-wheel-panel", bad])
    with pytest.raises(ValueError, match="S05"):
        L._rebase_run_data({"screener_opt": block, "enabled_instruments": syms, "start_date": "2025-01-02",
                            "end_date": "2025-12-31", "ohlcv_history_source": "fmp"}, spec)


def test_the_wheel_gate_treats_a_reviewed_exclusion_like_a_missing_name(env, monkeypatch):
    from app.services.backtest.daily_engine import _screened_symbols_for_bar
    d, t = _decision(env)
    monkeypatch.setattr(ms, "load_store", lambda path: _store_df(env, d))
    bad = _panel_copy(env, "p_excl2", excluded_unusable=[{"symbol": "S05", "reason": "r", "added": "2026-12-04",
                                                          "reviewed_by": "owner"}])
    on = {**GATE_BASE, "trend_filter": 1}
    rt = {**_runtime(env, on), "wheel_panel": bad, "wheel_panel_fingerprint": ls.read_manifest(bad)["panel_fingerprint"]}
    gate = sg.WheelGate(rt, intraday=False, history_source="fmp")
    with pytest.raises(sg.ScreenerGateRefusal, match="S05"):
        _screened_symbols_for_bar(rt, t, {}, intraday=False, wheel=gate)


def test_a_wheel_key_in_the_gate_base_json_names_the_route_that_works(env, tmp_path):
    import json
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"trend_filter": 1}))
    with pytest.raises(SystemExit, match="--screener-gate-wheel-panel"):
        L._screener_gate_opt_block(_gate_args(env, screener_base_json=str(base), screener_gate_wheel_panel=None),
                                   "O_CSP")

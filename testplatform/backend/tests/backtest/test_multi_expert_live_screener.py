"""Multi-expert, plan Task 11b: LIVE screener members and LIVE members gated on a market-condition profile.

A live screener member is rebuilt through the SAME launch preparation and trial assembly a stored screener row takes
(``screener_launch.build_screener_launch`` -> ``_build_hoisted_state`` -> ``_build_daily_trial_config``), from its live
settings read the way live reads them. A live member whose profile nobody pins gets the newest local snapshot that
covers the run, or a refusal naming the commands that build one.

Every cache, panel, store and DB here lives under ``tmp_path`` (``CACHE_FOLDER`` is patched); nothing real is opened."""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tests.backtest.test_multi_expert_resolver_live import _live_db
from tests.backtest.test_multi_expert_spec import _spec

REPO = Path(__file__).resolve().parents[4]


def _world_module():
    name = "live_sim_parity_worlds_me"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / "packages/providers/tests/test_live_sim_parity.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


W = _world_module()

from ba2_providers.screener import live_sim as ls            # noqa: E402
from ba2_providers.screener import metric_store as ms        # noqa: E402

RUN = {"execution_interval": "1d", "ohlcv_history_source": "fmp", "estimates_source": "fmp",
       "account_settings": {"commission_per_trade": 0.0, "slippage_bps": 0.0, "fill_model": "next_bar_open"},
       "seed": 42}

#: The live instance's screen, stated in full (an absent key would run on StockScreener's defaults, live and here).
LIVE_SCREEN = {"screener_market_cap_min": 4_000_000_000, "screener_market_cap_max": 0, "screener_price_min": 0.0,
               "screener_price_max": 0.0, "screener_volume_min": 0, "screener_volume_max": 0, "screener_float_min": 0,
               "screener_float_max": 0, "screener_relative_volume_min": 0.5, "screener_price_drop_pct": 2.0,
               "screener_price_drop_days": 5, "screener_max_stocks": 8, "screener_sort_metric": "market_cap"}
_STR_KEYS = {"screener_sort_metric", "screener_provider", "instrument_selection_method", "universe_source",
             "screener_store", "screener_symbol_universe"}


def _rows(settings):
    return [{"key": k, "value_str": v} if k in _STR_KEYS else {"key": k, "value_float": float(v)}
            for k, v in settings.items()]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A tmp cache root: the synthetic world's daily panel, cached daily bars for every symbol, and a one-row weekly
    store (the classic gate reads the panel; the store only has to exist and be non-empty)."""
    import ba2_common.config as bc
    from app.services.backtest import screener_gate as sg
    cache = tmp_path / "cache"
    monkeypatch.setattr(bc, "CACHE_FOLDER", str(cache))
    w = W.World(2, n_sym=40)
    panel = w.panel()
    pdir = ls.panel_dir_for(str(cache), "mefp")
    ls.save_panel(pdir, list(panel.symbols), panel.sessions, {k: np.asarray(v) for k, v in panel.arrays.items()},
                  {"shares_vendor_snapshot": "x", "shares_lag_days": 45, "stale_listed_symbols": [],
                   "fresh_fraction": 1.0, "last_bar_date": panel.sessions[-2], "source_fingerprint": "t",
                   "panel_fingerprint": "mefp"})
    sg.clear_panel_memo()
    bars = cache / "FMPOHLCVProvider"
    bars.mkdir(parents=True)
    for s in panel.symbols:
        (bars / f"{s}_1d.parquet").write_bytes(b"")
    store = tmp_path / "store"
    ms.write_partitions(str(store), pd.DataFrame([{"date": panel.sessions[300], "symbol": "S00", "market_cap": 5e9,
                                                   "price": 20.0, "close": 20.0, "volume": 1e6}]))
    ms.clear_store_memo()
    yield {"cache": cache, "panel": pdir, "store": str(store), "world": w, "sessions": panel.sessions}
    sg.clear_panel_memo()
    ms.clear_store_memo()


def _screener_spec(db, *, start, end, store, panel=None):
    from app.services.backtest.multi_expert import parse_spec
    raw = _spec(start=start, end=end)
    raw["run"] = {**RUN, "screener_store": store, **({"screener_panel": panel} if panel else {})}
    raw["members"][1]["source"] = {"live": {"db": db, "instance_id": 5}}
    return parse_spec(raw)


def _classic_live(world, tmp_path, *, end=None, settings=None):
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path / "live", extra_settings=_rows({"instrument_selection_method": "screener",
                                                           **(settings or LIVE_SCREEN)}))
    spec = _screener_spec(db, start=world["sessions"][300], end=end or world["sessions"][-5], store=world["store"],
                          panel=world["panel"])
    return spec, resolve_live_member(spec, spec.members[1])


class _FakePS:
    """The price-source surface the panel gate reads ("now" = the world's open print)."""

    def __init__(self, prices):
        self.prices, self.is_intraday, self.interval = prices, False, "1d"

    def has_symbol(self, symbol):
        return symbol in self.prices

    def screener_now_price(self, symbol, as_of):
        return self.prices.get(symbol)

    def volume_so_far(self, symbol, as_of):
        return 0.0


def _stored_row_config(world, spec):
    """What a STORED screener row with the same screener settings rebuilds to: launched with the floors-off base and
    the selection keys as GA genes, its genome decoding to the live instance's values, through the re-run path's
    ``_build_hoisted_state`` + ``_build_daily_trial_config``."""
    from app.services.backtest import screener_launch as sl
    from app.services.strategy_optimization_handler import _build_daily_trial_config, _build_hoisted_state
    genes = {k: v for k, v in LIVE_SCREEN.items() if k not in ("screener_sort_metric",)}
    scr_opt = {k: {"min": v, "max": v * 2 if v else 1, "step": 1, "type": "float", "optimize": True}
               for k, v in genes.items()}
    launch = sl.build_screener_launch(sl.ScreenerLaunchRequest(
        store=world["store"], start=spec.start, end=spec.end, interval="1d", history_source="fmp", base_settings={"weinstein_stage2_only": 0},
        scr_opt=scr_opt, cadence_days=7, bypass=False, panel=world["panel"]), emit=lambda m: None)
    block = {"experts": [{"class": "FMPRating", "settings": {}}], "start_date": spec.start, "end_date": spec.end,
             "initial_capital": 100000.0, "account_settings": dict(RUN["account_settings"]), "warmup_days": 90,
             "seed": 42, "backtest_id": 0, "execution_interval": "1d", "ohlcv_history_source": "fmp",
             "estimates_source": "fmp", "enabled_instruments": launch.enabled_instruments,
             "screener_opt": launch.screener_opt, "screener_universe_rule": launch.universe_rule}
    return _build_daily_trial_config(block, {"screener_overrides": dict(genes)}, _build_hoisted_state(block),
                                     option_trade_records=True, stored_row=True)


def test_a_live_screener_member_selects_per_bar_what_a_stored_row_with_its_settings_selects(world, tmp_path):
    from app.services.backtest import screener_gate as sg
    spec, m = _classic_live(world, tmp_path)
    cfg = m.config
    rt = cfg["screener_runtime"]
    assert rt["criteria_version"] == ls.CRITERIA_VERSION and rt["panel_fingerprint"] == "mefp"
    assert m.symbols == tuple(cfg["enabled_instruments"]) and cfg["screener_universe_guard"] == "refuse"
    assert 0 < len(m.symbols) < 40                                   # the screen narrowed the 40-name world
    assert any("daily panel" in n for n in m.notes)
    assert any("filter_supported_symbols" in n and "the replay does not" in n for n in m.notes)
    row = _stored_row_config(world, spec)
    assert cfg["enabled_instruments"] == row["enabled_instruments"]
    # THE parity: the gate the engine builds from each runtime selects the same names at every decision
    live_gate = sg.PanelGate(rt, _FakePS(dict(world["world"].open_now)), intraday=False, history_source="fmp")
    row_gate = sg.PanelGate(row["screener_runtime"], _FakePS(dict(world["world"].open_now)), intraday=False,
                            history_source="fmp")
    days = [d for d in world["sessions"] if spec.start <= d <= spec.end]
    picked = []
    for d in days:
        as_of = datetime.fromisoformat(d + "T00:00:00")
        got = live_gate.symbols(as_of)
        assert got == row_gate.symbols(as_of), d
        assert set(got) <= set(m.symbols)
        picked.append(len(got))
    assert max(picked) > 0 and min(picked) <= 8                     # a real selection, capped by max_stocks


def test_a_live_screener_member_merges_into_a_two_member_run_with_its_gate_in_its_block(world, tmp_path):
    from app.services.backtest.multi_expert import ResolvedMember, build_run_config
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    spec, live = _classic_live(world, tmp_path)
    row_cfg = _cfg(enabled_instruments=["S01"], execution_interval="1d", ohlcv_history_source="fmp",
                   start_date=spec.start, end_date=spec.end,
                   account_settings=dict(RUN["account_settings"]))
    row = ResolvedMember(spec=spec.members[0], class_name="FMPRating", config=row_cfg, symbols=("S01",),
                         uses_options=False)
    cfg = build_run_config(spec, [row, live], backtest_id=1)
    assert "screener_runtime" not in cfg and "screener_universe_guard" not in cfg
    block = cfg["multi_expert"]["members"][1]
    assert block["member_config"]["screener_runtime"] == live.config["screener_runtime"]
    assert block["member_config"]["screener_universe_guard"] == "refuse"
    assert block["symbols"] == list(live.symbols)
    assert set(live.symbols) <= set(cfg["enabled_instruments"])
    # the engine's per-member runtime builds the member's panel gate from that block, and it screens
    from app.services.backtest.daily_engine import _MemberRuntime, _screened_symbols_for_bar
    mr = _MemberRuntime.build(block, _FakePS(dict(world["world"].open_now)), cfg)
    assert mr.screen_gate is not None and mr.su_mode == "refuse"
    got = _screened_symbols_for_bar(mr.screener_runtime, datetime.fromisoformat(spec.end + "T00:00:00"),
                                    mr.screened_cache, intraday=False, gate=mr.screen_gate, wheel=mr.wheel_gate)
    assert got and set(got) <= set(live.symbols)


def test_the_live_screener_members_panel_and_fingerprint_reach_the_run_results(world, tmp_path):
    """The panel a live screener member was replayed on is named (relative path + fingerprint) in what the run returns:
    its notes in ``results["multi_expert"]`` and its own ``results["screener_gate"]`` record."""
    from app.services.backtest.daily_backtest_handler import screener_gate_results
    from app.services.backtest.daily_engine import _MemberRuntime
    from app.services.backtest.multi_expert import ResolvedMember, build_run_config, member_results
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    spec, live = _classic_live(world, tmp_path)
    row_cfg = _cfg(enabled_instruments=["S01"], execution_interval="1d", ohlcv_history_source="fmp",
                   start_date=spec.start, end_date=spec.end, account_settings=dict(RUN["account_settings"]))
    row = ResolvedMember(spec=spec.members[0], class_name="FMPRating", config=row_cfg, symbols=("S01",),
                         uses_options=False)
    cfg = build_run_config(spec, [row, live], backtest_id=1)
    panel = live.config["screener_runtime"]["panel"]
    assert panel and os.path.normcase(os.path.join(str(world["cache"]), panel)) == os.path.normcase(str(world["panel"]))
    rec = member_results(cfg)
    assert [m["instance_id"] for m in rec["members"]] == [1, 2]
    assert rec["members"][1]["notes"] == cfg["multi_expert"]["members"][1]["notes"]
    assert any(panel in n and "fingerprint mefp" in n for n in rec["members"][1]["notes"])

    mr = _MemberRuntime.build(cfg["multi_expert"]["members"][1], _FakePS(dict(world["world"].open_now)), cfg)

    class _Engine:
        _screen_gate = None
        _members = {2: mr}
    gate = screener_gate_results(_Engine(), cfg)["members"]["2"]
    assert gate["panel"] == panel and gate["panel_fingerprint"] == "mefp"


def test_every_stockscreener_default_key_is_mapped_or_known_unmapped():
    """A new ``StockScreener._DEFAULTS`` key fails here until it is mapped onto the metric store's vocabulary
    (``normalize_screener_settings``) or listed, with its reason, in ``LIVE_SCREEN_UNMAPPED``."""
    from ba2_providers.StockScreener import StockScreener
    from app.services.backtest.multi_expert import LIVE_SCREEN_UNMAPPED, live_screen_key_maps
    for key in StockScreener._DEFAULTS:
        assert live_screen_key_maps(key) != (key in LIVE_SCREEN_UNMAPPED), key   # exactly one of the two
    assert set(LIVE_SCREEN_UNMAPPED) <= set(StockScreener._DEFAULTS)            # no stale entry
    assert all(reason.strip() for reason in LIVE_SCREEN_UNMAPPED.values())


def test_an_unclassified_live_screener_setting_refuses(world, tmp_path, monkeypatch):
    from ba2_providers.StockScreener import StockScreener
    from app.services.backtest.multi_expert import MultiExpertRefused
    monkeypatch.setattr(StockScreener, "_DEFAULTS", {**StockScreener._DEFAULTS, "screener_new_knob": 0})
    with pytest.raises(MultiExpertRefused, match=r"\['screener_new_knob'\].*LIVE_SCREEN_UNMAPPED"):
        _classic_live(world, tmp_path)


def test_a_live_screener_member_on_a_window_the_panel_does_not_cover_refuses(world, tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match=r"(?s)wheel \(live instance 5\).*daily screener-criteria panel cannot "
                                                 r"serve.*ba2-test prewarm --screener-panel"):
        _classic_live(world, tmp_path, end="2026-06-30")


def test_a_live_screener_member_without_the_panel_refuses_naming_it(world, tmp_path):
    import shutil
    from app.services.backtest.multi_expert import MultiExpertRefused
    shutil.rmtree(world["panel"])
    with pytest.raises(MultiExpertRefused, match="wheel.*panel"):
        _classic_live(world, tmp_path)


def test_a_live_screener_on_another_provider_refuses(world, tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="screener_provider is 'finviz'"):
        _classic_live(world, tmp_path, settings={**LIVE_SCREEN, "screener_provider": "finviz"})


def test_a_live_symbol_universe_becomes_the_screens_restriction(world, tmp_path):
    keep = ["S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S10"]
    _spec_, m = _classic_live(world, tmp_path, settings={**LIVE_SCREEN, "screener_symbol_universe": ",".join(keep)})
    assert m.config["screener_runtime"]["universe_restriction"] == keep
    assert set(m.symbols) <= set(keep)
    assert any("screener_symbol_universe (10 symbols)" in n for n in m.notes)


# ------------------------------------------------------------------------------------- FactorRanker (bypass) member
FR_SCREEN = {"screener_market_cap_min": 3_000_000_000, "screener_market_cap_max": 0, "screener_price_min": 0.0,
             "screener_price_max": 0.0, "screener_volume_min": 0, "screener_volume_max": 0, "screener_float_min": 0,
             "screener_float_max": 0, "screener_relative_volume_min": 0.0, "screener_price_drop_pct": 0.0,
             "screener_price_drop_days": 1, "screener_max_stocks": 5, "screener_sort_metric": "market_cap"}
FR_START, FR_END = "2025-01-06", "2025-03-28"


@pytest.fixture
def weekly(tmp_path, monkeypatch):
    """A weekly metric store over the FR window: 20 names whose caps rotate, so the weekly top-5 changes."""
    import ba2_common.config as bc
    cache = tmp_path / "cache"
    monkeypatch.setattr(bc, "CACHE_FOLDER", str(cache))
    (cache / "FMPOHLCVProvider").mkdir(parents=True)
    scans = [d.strftime("%Y-%m-%d") for d in pd.date_range("2024-12-28", "2025-03-29", freq="W-SAT")]
    rows = []
    for k, d in enumerate(scans):
        for i in range(20):
            sym = f"F{i:02d}"
            cap = (1 + ((i + k) % 20)) * 1e9                     # rotates week to week; 2..20bn pass the 3bn floor
            rows.append({"date": d, "symbol": sym, "market_cap": cap, "price": 50.0, "close": 50.0, "volume": 2e6,
                         "relative_volume": 1.0, "price_drop_pct": 1.0, "float_shares": 1e8})
    for i in range(20):
        (cache / "FMPOHLCVProvider" / f"F{i:02d}_1d.parquet").write_bytes(b"")
    store = tmp_path / "wstore"
    ms.write_partitions(str(store), pd.DataFrame(rows))
    ms.clear_store_memo()
    yield {"store": str(store), "scans": scans}
    ms.clear_store_memo()


def _fr_live(tmp_path, store, *, start=FR_START, end=FR_END):
    from app.services.backtest.multi_expert import resolve_live_member
    db = _live_db(tmp_path / "fr", cls="FactorRanker", with_ruleset=False,
                  extra_settings=_rows({"universe_source": "screener", "screener_store": "D:/live/never/read",
                                        **FR_SCREEN}))
    raw = _spec(start=start, end=end)
    raw["run"] = {**RUN, "screener_store": store}
    raw["members"][1]["source"] = {"live": {"db": db, "instance_id": 5}}
    from app.services.backtest.multi_expert import parse_spec
    spec = parse_spec(raw)
    return spec, resolve_live_member(spec, spec.members[1])


def test_a_live_screener_factorranker_screens_its_own_universe_off_the_runs_store(weekly, tmp_path):
    from app.services.backtest.backtest_db import backtest_trading_db, seed_account_definition
    from app.services.backtest.daily_backtest_handler import _build_live_member_expert
    from app.services.backtest.multi_expert import _member_block
    from app.services.backtest.seam_wiring import wire_backtest_seams
    spec, m = _fr_live(tmp_path, weekly["store"])
    assert m.class_name == "FactorRanker"
    rt = m.config["screener_runtime"]
    assert rt["store"] == weekly["store"] and "criteria_version" not in rt           # the weekly store gate
    assert "screener_universe_guard" not in m.config                                  # bypass: no candidate guard
    # its universe: every name its screen can pick over the window (no max_stocks cut): the caps >= 3bn
    assert set(m.symbols) == {f"F{i:02d}" for i in range(20)} - {
        s for s in (f"F{i:02d}" for i in range(20))
        if all(((int(s[1:]) + k) % 20) + 1 < 3 for k in range(len(weekly["scans"])))}
    assert {r["key"]: r["value_str"] for r in m.live["setting_rows"]}["screener_store"] == weekly["store"]
    assert any("never read live" in n for n in m.notes)
    assert any("cadence differs" in n and "live cadence" in n and "weekly metric-store scan" in n for n in m.notes)
    assert not any("filter_supported_symbols" in n for n in m.notes)       # live FactorRanker never calls it
    resolver = wire_backtest_seams()
    with backtest_trading_db("me-fr-screen"):
        seed_account_definition(1, {})
        expert, _iid, _settings, _rid = _build_live_member_expert(_member_block(m, []), resolver, 1)
        df = ms.load_store(weekly["store"])
        want_settings = ms.normalize_screener_settings(FR_SCREEN)
        for day in ("2025-01-07", "2025-02-12", "2025-03-27"):
            got = expert._screen_universe(datetime.fromisoformat(day + "T10:00:00"))
            assert got == ms.screen_universe_as_of(df, day, want_settings)
            assert len(got) == 5 and set(got) <= set(m.symbols)


def test_a_live_factorranker_on_a_store_that_does_not_cover_the_window_refuses(weekly, tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match=r"wheel \(live instance 5\).*metric store .*wstore.*history fmp.*"
                                                 r"no scan on or before the window start 2024-12-02"):
        _fr_live(tmp_path, weekly["store"], start="2024-12-02")
    with pytest.raises(MultiExpertRefused, match=r"does not reach the window end 2025-09-30"):
        _fr_live(tmp_path / "b", weekly["store"], end="2025-09-30")


# ------------------------------------------------------------------------------ market-condition: a live gated member
def _publish(root, symbols, sessions):
    """A published ohlcv-v1 snapshot over ``symbols`` x ``sessions`` (the values do not matter: coverage does)."""
    from ba2_common.core.market_condition_store import MarketConditionStore
    from ba2_common.core.market_conditions import PROFILES
    from ba2_common.core.market_condition_source import source_profile_for_history
    profile = PROFILES["ohlcv-v1"]
    fields = [f.name for f in profile.fields]
    store = MarketConditionStore(root)
    entries = []
    months = sorted({(s.year, s.month) for s in sessions})
    for sym in symbols:
        for ym in months:                                    # a feature object covers one calendar month
            rows = [{"session": s, "values": [None] * len(fields),
                     "status": ["insufficient_history"] * len(fields), "reasons": ["published row"] * len(fields),
                     "window_digest": "sha256:" + "0" * 64, "raw_shard_ref": "", "raw_row_lo": 0, "raw_row_hi": 0}
                    for s in sessions if (s.year, s.month) == ym]
            entry, _ = store.write_feature_object(profile, sym, rows)
            entries.append(entry)
    manifest = store.make_manifest(
        profile, source_profile=source_profile_for_history("fmp"), timing_policy="prior_session_v1",
        objects=entries, raw_objects=[], coverage={s: {"rows": len(sessions)} for s in symbols},
        universe=list(symbols), sessions=list(sessions), window_start=sessions[0], window_end=sessions[-1])
    return store.write_manifest(manifest)


MC_START, MC_END = "2025-06-02", "2025-06-27"


@pytest.fixture
def mc_cache(tmp_path, monkeypatch):
    import ba2_common.config as bc
    from ba2_common.core.market_calendar import regular_sessions_ending_at
    from ba2_common.core.market_condition_reader import clear_window_coverage_cache
    cache = tmp_path / "cache"
    monkeypatch.setattr(bc, "CACHE_FOLDER", str(cache))
    clear_window_coverage_cache()
    sessions = [s for s in regular_sessions_ending_at(date(2025, 6, 30), 30) if s >= date(2025, 5, 28)]
    yield cache, sessions
    clear_window_coverage_cache()


def _mc_members(n_members):
    from app.services.backtest.multi_expert import ResolvedMember, parse_spec
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    raw = _spec(start=MC_START, end=MC_END)
    raw["run"] = dict(RUN)
    spec = parse_spec(raw)
    live = {"class_name": "FMPRating", "decoded": {"market_condition_profile": "ohlcv-v1"}}
    over = dict(execution_interval="1d", ohlcv_history_source="fmp", start_date=MC_START, end_date=MC_END,
                account_settings=dict(RUN["account_settings"]))
    cfgs = [(_cfg(enabled_instruments=["AAA"], **over), None), (_cfg(enabled_instruments=["BBB"], **over), live)]
    members = [ResolvedMember(spec=m, class_name="FMPRating", config=c, symbols=tuple(c["enabled_instruments"]),
                              uses_options=False, live=lv) for m, (c, lv) in zip(spec.members, cfgs)]
    return spec, members[-n_members:]


@pytest.mark.parametrize("n_members", [1, 2])
def test_a_live_gated_member_is_pinned_to_the_newest_local_snapshot_covering_the_run(mc_cache, n_members):
    from app.services.backtest.multi_expert import build_run_config
    from app.services.backtest.seam_wiring import market_condition_pins
    cache, sessions = mc_cache
    good = _publish(cache, ["AAA", "BBB"], sessions)
    _publish(cache, ["AAA"], sessions)                       # published later, covers only AAA: skipped, not the run's
    spec, members = _mc_members(n_members)
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["market_condition_profiles"] == ["ohlcv-v1"] and cfg["market_condition_manifests"] == {"ohlcv-v1": good}
    assert market_condition_pins(cfg) == (["ohlcv-v1"], {"ohlcv-v1": good})
    notes = cfg["multi_expert"]["members"][-1]["notes"]
    assert any(good in n and "newest local snapshot" in n for n in notes)
    # ... and reaches what the run returns (results["multi_expert"], built from the config by the handler)
    from app.services.backtest.multi_expert import member_results
    rec = member_results(cfg)["members"][-1]
    assert rec["label"] == "wheel" and any(good in n for n in rec["notes"])


def test_a_live_gated_member_without_a_covering_local_snapshot_refuses_with_the_warm_commands(mc_cache):
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    cache, sessions = mc_cache
    partial = _publish(cache, ["AAA"], sessions)
    spec, members = _mc_members(2)
    with pytest.raises(MultiExpertRefused, match=r"(?s)wheel: its live market_condition_profile 'ohlcv-v1'.*"
                                                 + partial + r".*does not cover 1 of the 2 "
                                                 r"symbols \(BBB\).*warm_market_conditions\.py plan --profile ohlcv-v1 "
                                                 r"--universe-file me-ohlcv-v1-universe\.txt --start 2025-06-02 "
                                                 r"--end 2025-06-27 --ohlcv-history-source fmp.*prepare-host"):
        build_run_config(spec, members, backtest_id=1)


@pytest.mark.parametrize("key", ["screener_store", "screener_panel"])
def test_a_blank_run_screener_path_refuses(key):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["run"][key] = " "
    with pytest.raises(MultiExpertRefused, match=key):
        parse_spec(raw)

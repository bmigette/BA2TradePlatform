"""Small-account job 7 (owner 2026-11-13): style ``cheap10k`` (the wheel family at $10k: O_WHEEL > O_CSP > O_BULLPS >
O_LC), its seed policy ``tools/stage2_seed_policy.jobCheap.json`` and the fixed screen ``--screen-preset cheap50`` (the
xl floors plus a $50 share-price ceiling, the 50 largest by market cap) on the stage-2 list.

Why the job exists: one contract of a $170 stock needs $17,000 of collateral, so a $10k account cannot sell a put or
run the wheel on a normally priced name. Restricting the screen to large caps priced at most $50 makes one contract
cost at most about $5,000.

Pins: the members are the named sources verbatim (wheel50k_ndx's WHEEL and CSP, premium_stop's BULLPS, long10k's LC);
only the two rails that decide whether a $50 put fits are narrowed, and the REAL sizer and rails admit one $50 put at
every band floor and two at the top; the $50 ceiling is a screen key the live simulation evaluates per scan on the
as-traded price (``now x fac``), so a name enters and leaves as its price moves; the chain's job 7 command; the seed
policy keeps the loss exits and the wheel entry in every assembled seed."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build  # noqa: E402
from tests.test_option_style_mandatory_exit import _GOLDEN, _bundle_tool, _mini_db  # noqa: E402
from tests.test_option_style_wheel50k_ndx import (  # noqa: E402
    _NEEDS_BASH, _grid_code, _grid_jobs, _last, _run_job_script,
)

_ROOT = Path(__file__).resolve().parents[3]
_TOOLS = _ROOT / "tools"
_STAGE2 = str(_TOOLS / "option_styles.stage2.json")
_POLICY = _TOOLS / "stage2_seed_policy.jobCheap.json"
_STAGE2_LIST = _TOOLS / "options_universe_stage2.txt"
MEMBERS = ["O_WHEEL", "O_CSP", "O_BULLPS", "O_LC"]
ACCOUNT = 10_000.0          # --initial-capital 10000 --equity-cap 10000
PUT_50 = 50.0 * 100         # one contract of a $50 stock, struck at the money: the most the screen lets one put reserve


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _styles():
    return json.loads(Path(_STAGE2).read_text(encoding="utf-8"))["styles"]


def _genome(space, pick):
    return {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}


# ------------------------------------------------------------ the style
def test_cheap10k_members_are_the_named_sources_verbatim():
    st = _styles()
    s, ndx, ps, l10 = st["cheap10k"], st["wheel50k_ndx"], st["premium_stop"], st["long10k"]
    assert s["status"] == "draft" and s["price_cap_policy"] == "none"
    assert [m["key"] for m in s["members"]] == MEMBERS
    by = {m["key"]: m for m in s["members"]}
    ndx_by = {m["key"]: m for m in ndx["members"]}
    assert by["O_WHEEL"] == ndx_by["O_WHEEL"] and by["O_CSP"] == ndx_by["O_CSP"]
    assert by["O_BULLPS"] == next(m for m in ps["members"] if m["key"] == "O_BULLPS")
    lc = dict(by["O_LC"])
    assert lc.pop("structure_share") == l10["structure_share"] == {"min": 20, "max": 80, "step": 10}
    assert lc == next(m for m in l10["members"] if m["key"] == "O_LC")          # long10k's DTE override
    assert s["structure_share"] == ps["structure_share"] == ndx["structure_share"]
    assert "tools/option_styles.stage2.json::cheap10k" in _GOLDEN


def test_only_the_two_rails_that_decide_a_50_dollar_put_are_narrowed():
    s, ndx = _styles()["cheap10k"], _styles()["wheel50k_ndx"]
    assert {k: v for k, v in s["risk"].items() if k != "genes"} == {k: v for k, v in ndx["risk"].items() if k != "genes"}
    g, ng = s["risk"]["genes"], ndx["risk"]["genes"]
    narrowed = {"max_deployment_pct", "max_virtual_equity_per_instrument_percent"}
    assert set(g) == set(ng) and {k: g[k] for k in set(g) - narrowed} == {k: ng[k] for k in set(ng) - narrowed}
    assert g["max_virtual_equity_per_instrument_percent"] == {"min": 50, "max": 100, "step": 10}
    assert g["max_deployment_pct"] == {"min": 50, "max": 100, "step": 10}
    for k in narrowed:                                  # narrowed, never widened: a sub-range of the wheel50k_ndx band
        assert ng[k]["min"] <= g[k]["min"] and g[k]["max"] == ng[k]["max"] and g[k]["step"] == ng[k]["step"]


def test_the_style_builds_only_the_four_members_with_their_bands():
    strat, space = build(_STAGE2, "cheap10k")
    assert [r["id"] for r in strat.entry_rules] == ["o_wheel-o_csp-entry", "o_csp-entry", "o_bullps-entry",
                                                    "o_lc-entry"]
    ids = [r["id"] for r in strat.entry_rules + strat.exit_rules]
    assert {i.split("-")[0] for i in ids} == {"o_wheel", "o_csp", "o_bullps", "o_lc"}
    assert not [k for k in space if any(f"{m}-" in k for m in ("o_cc", "o_pp", "o_jl", "o_rs", "o_ic", "o_bullcs"))]
    for m in ("o_wheel", "o_csp"):
        assert f"exit:{m}-opt_sl:enabled" not in space
        sl = space[f"cond:{m}-sl:value"]
        assert (sl["min"], sl["max"], sl["step"]) == (-200, -50, 25)
    assert "exit:o_bullps-opt_sl:enabled" in space                    # premium_stop's BULLPS: no mandatory exit
    assert "entry:o_wheel-o_csp-entry:enabled" not in space and "entry:o_csp-entry:enabled" in space
    share = {m: space[f"cond:{m}-structure_share:value"] for m in ("o_wheel", "o_csp", "o_bullps", "o_lc")}
    assert {m: (d["min"], d["max"], d["step"]) for m, d in share.items()} == {
        "o_wheel": (30, 60, 10), "o_csp": (10, 60, 10), "o_bullps": (10, 60, 10), "o_lc": (20, 80, 10)}
    sizing = {m: space[f"entry:{e}:a0:option_sizing"] for m, e in (
        ("o_wheel", "o_wheel-o_csp-entry"), ("o_csp", "o_csp-entry"), ("o_bullps", "o_bullps-entry"),
        ("o_lc", "o_lc-entry"))}
    assert {m: (d["min"], d["max"]) for m, d in sizing.items()} == {
        "o_wheel": (5, 100), "o_csp": (5, 100), "o_bullps": (5, 30), "o_lc": (1, 15)}
    for gene, band in (("max_deployment_pct", (50, 100)), ("max_virtual_equity_per_instrument_percent", (50, 100)),
                       ("max_notional_leverage", (1, 5)), ("circuit_breaker_pct", (20, 50))):
        d = space[f"model:{gene}"]
        assert (d["min"], d["max"]) == band, gene


def test_every_decoded_genome_keeps_both_loss_exits_and_the_wheel_entry():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "cheap10k")
    for pick in ("min", "max"):
        out = decode_params(strat, _genome(space, pick))
        assert "o_wheel-o_csp-entry" in [r["id"] for r in out["entry_rules"]], pick
        assert {"o_wheel-opt_sl", "o_csp-opt_sl"} <= {r["id"] for r in out["exit_rules"]}, pick


# ------------------------------------------------------------ the sizing arithmetic, through the real sizer and rails
def _sizer(per_instrument_pct):
    """The production sizer (``_OptionEntryAction._size_by_cost``) of a cash-secured put on the $10k account."""
    from ba2_common.core.TradeActions import SellCashSecuredPutAction

    a = object.__new__(SellCashSecuredPutAction)
    a.min_one_contract = False                         # the chain's jobs: the 1-contract floor is OFF (TEST >= 0187)
    a._virtual_equity = lambda: ACCOUNT
    a._per_instrument_cap_pct = lambda: (float(per_instrument_pct), None)
    return a


def _put(sym, strike):
    from ba2_common.core.option_book import CandidateStructure

    c = strike * 100.0                                 # max loss <= collateral; notional and assignment = strike x 100
    return CandidateStructure(underlying=sym, strategy="short_put", max_loss=c, notional=c, short_put_assignment=c)


def _admit(puts, risk):
    from ba2_common.core.option_book import BookTotals, BreakerState, admit

    empty = BookTotals(committed=0.0, naked_committed=0.0, notional=0.0, premium_outlay=0.0, short_put_assignment=0.0,
                       structure_count=0, underlyings=frozenset())
    return admit(puts, empty, ACCOUNT, risk, BreakerState(), ACCOUNT)


def _risk(pick):
    s = _styles()["cheap10k"]["risk"]
    return {**s["fixed"], **{k: v[pick] for k, v in s["genes"].items()}}


def test_one_50_dollar_put_is_sized_at_every_per_instrument_value_and_refused_below_the_band():
    """budget = equity x min(option_sizing, per-instrument cap): $10,000 x 50% = $5,000 = one $50 put."""
    lo = _styles()["cheap10k"]["risk"]["genes"]["max_virtual_equity_per_instrument_percent"]
    for pct in range(lo["min"], lo["max"] + 1, lo["step"]):
        assert _sizer(pct)._size_by_cost(PUT_50, 50.0) == 1, pct          # option_sizing 50 lies in the 5..100 band
        assert _sizer(pct)._size_by_cost(PUT_50, 45.0) == 0, pct          # the sizing gene below 50 picks cheaper names
    assert _sizer(100)._size_by_cost(PUT_50, 100.0) == 2                   # the top of both bands: two $50 puts
    assert _sizer(40)._size_by_cost(PUT_50, 100.0) == 0                    # wheel50k_ndx's 10..40 would refuse it
    assert _sizer(50)._size_by_cost(20.0 * 100, 50.0) == 2                 # a $20 put: two at the floor


def test_the_rails_admit_one_50_dollar_put_at_the_band_floors_and_two_at_the_top():
    from ba2_common.core.option_book import RAIL_MAX_DEPLOYMENT, RAIL_OK

    puts = [_put("AAA", 50.0), _put("BBB", 50.0), _put("CCC", 10.0)]
    floor = [v.reason for v in _admit(puts, _risk("min"))]                 # deployment 50, leverage 1, naked 100
    assert floor == [RAIL_OK, RAIL_MAX_DEPLOYMENT, RAIL_MAX_DEPLOYMENT]
    top = [v.reason for v in _admit(puts, _risk("max"))]                   # deployment 100, leverage 5
    assert top == [RAIL_OK, RAIL_OK, RAIL_MAX_DEPLOYMENT]                 # $10,000 committed: nothing more fits
    lev1 = {**_risk("max"), "max_notional_leverage": 1}                    # 1x = $10,000 of notional = two $50 puts
    assert [v.reason for v in _admit(puts[:2], lev1)] == [RAIL_OK, RAIL_OK]
    assert _risk("max")["undefined_risk_max_pct"] == 100                   # two $5,000 puts = 100% of the naked sub-cap


# ------------------------------------------------------------ the fixed screen with the $50 ceiling
def _launch_args(**kw):
    base = dict(screen_preset=None, screener=True, screener_cap_band=None, screener_base_json=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _full(settings):
    from ba2_common.core.deploy_parity import SCREENER_OFF_VALUES
    from ba2_providers.screener import metric_store as msb

    return {**SCREENER_OFF_VALUES, **msb.normalize_screener_settings(settings)}


def test_the_cheap50_preset_is_the_xl_screen_with_a_50_dollar_ceiling_and_no_genes():
    from ba2_common.core.deploy_parity import missing_screener_keys
    from ba2_providers.screener import live_sim as ls
    from ba2_providers.screener import universe_superset as us

    base, opt, band = L._screener_launch_inputs(_launch_args(screen_preset="cheap50"))
    assert opt == {} and band is None and base == L._SCREEN_PRESETS["cheap50"]
    assert base["price_max"] == 50 and base["price_min"] == 10
    assert base["max_stocks"] == 50 and base["sort_metric"] == "market_cap"
    assert {k: v for k, v in base.items() if k not in ("price_max", "sort_metric")} == L._SCREEN_PRESETS["xl"]
    full = _full(base)
    assert missing_screener_keys(full) == [] and full["price_max"] == 50
    ls.require_complete_settings(full)
    ls.check_settings(full, ls.POST_FIX)
    (variant,) = us.loosest_filter_variants(dict(base), {})
    assert variant["price_max"] == 50          # the static superset keeps only names that were ever <= $50 (prune)
    with pytest.raises(SystemExit):
        L._screener_launch_inputs(_launch_args(screen_preset="cheap50", screener_cap_band="large"))


def _select(now, fac, last_close=None):
    """``live_sim.select_from_columns`` (the backtest gate's selection) on three large, liquid names."""
    from ba2_providers.screener import live_sim as ls

    syms = np.array(["AAA", "BBB", "CCC"])
    now = np.asarray(now, dtype=float)
    n = len(syms)
    idx = ls.select_from_columns(
        symbols=syms, shares=np.full(n, 2e9), last_close=np.asarray(last_close if last_close is not None else now, float),
        rvol=np.ones(n), last_vol=np.full(n, 1e6), avg20=np.full(n, 1e6), w2=np.ones(n, bool), fl=np.full(n, 1e9),
        peak=None, now=now, fac=np.asarray(fac, dtype=float), settings=_full(L._SCREEN_PRESETS["cheap50"]),
        beh=ls.POST_FIX)
    return [str(syms[i]) for i in idx]


def test_the_ceiling_is_evaluated_per_scan_on_the_as_traded_price():
    """The gate passes, per decision, the price knowable then on the split-ADJUSTED history and the panel's as-traded
    factor ``fac`` (product of the splits dated after that morning): the $50 test is on ``now x fac``."""
    # one morning: AAA $45 passes; BBB $55 fails; CCC reads $30 on the adjusted history but split 2:1 LATER, so it
    # traded at $60 that morning and fails (its options were struck around $60: one put needed $6,000)
    assert _select([45.0, 55.0, 30.0], [1.0, 1.0, 2.0]) == ["AAA"]
    # a later morning: AAA rose to $52 and leaves, BBB fell to $48 and enters, CCC has split ($30 as traded) and enters
    assert _select([52.0, 48.0, 30.0], [1.0, 1.0, 1.0]) == ["BBB", "CCC"]     # ranked by market cap (price x shares)
    # the floor is part of the same preset: a $9 name is not screened (and a NaN factor = unknown splits, never chosen)
    assert _select([9.0, 48.0, 30.0], [1.0, 1.0, np.nan]) == ["BBB"]


# ------------------------------------------------------------ the chain's job 7
def test_job7_is_cheap10k_on_the_stage2_list_with_the_cheap50_screen_and_the_10k_account():
    env, argv = _grid_jobs()[6]
    assert argv[:3] == ["cheap10k", "s3W10", "$B/bundle_jobCheap.json"]
    assert env == {"SCREEN": "--screen-preset cheap50"}                   # UFILE default: the stage-2 list
    assert " ".join(argv[3:]) == "--estimates-source fmp --initial-capital 10000 --equity-cap 10000"   # soft30


def test_job7_runs_behind_its_own_av_check_of_the_stage2_list_after_job6():
    code = _grid_code()
    j6, g7, j7 = code.index('bash "$JOB" wheel50k_ndx'), code.index('if av_complete "$STAGE2" s3W10'), \
        code.index('bash "$JOB" cheap10k')
    assert j6 < g7 < j7 < code.index("jobW10 SKIPPED", j7)
    # ${WFT} is empty in the plain chain (s3chain_small.status) and -wf in walk-forward mode
    assert 'echo "jobW10 exit $? $(date -Is)" >> s3chain_small${WFT}.status' in code and 'WFT=""' in code


@_NEEDS_BASH
def test_the_job_script_emits_the_job7_command(tmp_path):
    rc, argv, store, err = _run_job_script(
        tmp_path, ["cheap10k", "s3W10", "b.json", "--estimates-source", "fmp", "--initial-capital", "10000",
                   "--equity-cap", "10000"],
        {"SCREEN": "--screen-preset cheap50", "OPTION_HISTORY_SOURCE": "alphavantage", "IV_MANIFEST": "c" * 64})
    assert rc == 0, err
    assert _last(argv, "--screen-preset") == "cheap50" and "--screener-cap-band" not in argv
    assert _last(argv, "--screener-universe-file").endswith("tools/options_universe_stage2.txt")
    assert len(_last(argv, "--universe").split(",")) == len([x for x in _STAGE2_LIST.read_text().split() if x])
    assert _last(argv, "--initial-capital") == "10000" and _last(argv, "--equity-cap") == "10000"
    assert _last(argv, "--fitness") == "option_car_target_soft30" and _last(argv, "--estimates-source") == "fmp"
    assert _last(argv, "--style") == "cheap10k" and _last(argv, "--seed-population") == "b.json"
    assert store == "alphavantage" and _last(argv, "--options-store") == "alphavantage"
    # the AV store's iv-v1 gates are on by default (tests/test_option_style_iv_gates.py); a fixed screen: no -whl
    assert _last(argv, "--name") == "optm-DeterministicScorer-O_STYLE-cheap10k-s3W10-optalphavantage-iv"
    assert _last(argv, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1,iv-v1"


# ------------------------------------------------------------ the seed policy
def test_the_cheap_policy_reuses_the_existing_sources_and_folds_the_stop():
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    T = _bundle_tool()
    T.validate_policy(p)
    assert p["style"] == "cheap10k" and len(p["individuals"]) == 19 and p["out_of_range"] == "clamp"
    ndx = json.loads((_TOOLS / "stage2_seed_policy.jobNdx.json").read_text(encoding="utf-8"))
    assert p["fill"] == ndx["fill"]
    _, space = build(_STAGE2, "cheap10k")
    assert p["fill"]["model:max_deployment_pct"] == space["model:max_deployment_pct"]["max"]
    forced = [{"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": -100}]
    src = {"O_WHEEL": 121, "O_CSP": 127, "O_BULLPS": 134, "O_LC": 117}
    for ind in p["individuals"]:
        members = [c["member"] for c in ind["contributions"]]
        assert set(members) <= set(MEMBERS)
        for c in ind["contributions"]:
            assert c["source"]["opt_id"] == src[c["member"]]
            assert c.get("mandatory") == (forced if c["member"] in ("O_WHEEL", "O_CSP") else None), c["member"]
        if "O_WHEEL" not in members:
            assert ind["set"]["cond:o_wheel-structure_share:value"] == 30
    assert sum(len(i["contributions"]) == 4 for i in p["individuals"]) == 4


def test_every_assembled_seed_keeps_the_loss_exits_the_wheel_entry_and_the_bands(tmp_path, monkeypatch):
    """End to end on a stand-in DB (sources swapped for 'best' picks; the job's market profiles and SPY gates on; no
    screener genes, as under --screen-preset cheap50): a stage-1 per-instrument cap of 20 clamps up to 50."""
    from app.services.strategy_param_space import decode_params

    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1"))
    monkeypatch.setattr(L, "_BENCHMARK_REGIME_GATES", True)
    T = _bundle_tool()
    small = {"model:max_virtual_equity_per_instrument_percent": 20.0}
    db = _mini_db(tmp_path, {
        1: {"exit:opt_sl:enabled": 0, "cond:sl:value": -50.0, "entry:o_csp-entry:a0:option_dte": 20, **small},
        2: {"exit:opt_sl:enabled": 1, "cond:sl:value": -150.0, "entry:o_csp-entry:a0:option_dte": 45, **small},
        3: {"exit:opt_sl:enabled": 1, "cond:sl:value": -100.0, "entry:o_bullps-entry:a0:option_dte": 25, **small},
        4: {"exit:opt_tp:enabled": 1, "cond:tp:value": 50.0, "entry:o_lc-entry:a0:option_dte": 90, **small}})
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    which = {"O_WHEEL": 1, "O_CSP": 2, "O_BULLPS": 3, "O_LC": 4}
    for ind in p["individuals"]:
        for c in ind["contributions"]:
            c["source"] = {"opt_id": which[c["member"]], "pick": "best"}
    bundle = T.build_bundle(p, str(db))
    _, space = build(_STAGE2, "cheap10k")
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, "cheap10k")
    strat = L._build_strategy_style("O_STYLE")
    bundle["fill"] = {**bundle["fill"], **{k: v for k, v in _genome(space, "min").items() if k not in bundle["fill"]}}
    seeds, _ = L._assemble_seed_population(bundle, strat, space, "zero", 50)
    assert len(seeds) == 19
    for i, seed in enumerate(seeds):
        out = decode_params(strat, seed)
        assert "o_wheel-o_csp-entry" in [r["id"] for r in out["entry_rules"]], i
        assert {"o_wheel-opt_sl", "o_csp-opt_sl"} <= {r["id"] for r in out["exit_rules"]}, i
        assert not [k for k in seed if k.endswith("o_wheel-opt_sl:enabled") or k.endswith("o_csp-opt_sl:enabled")]
        assert 50 <= seed["model:max_virtual_equity_per_instrument_percent"] <= 100, i
        assert 50 <= seed["model:max_deployment_pct"] <= 100, i
        for g, d in space.items():                                         # every gene inside the style's band
            if d["type"] != "choice":
                assert d["min"] - 1e-9 <= seed[g] <= d["max"] + 1e-9, (i, g, seed[g])    # lattice floats
    assert seeds[0]["cond:o_wheel-sl:value"] == -100        # the wheel source's stop was OFF -> -100 (1x the credit)
    assert seeds[4]["cond:o_csp-sl:value"] == -150          # the CSP source's stop was ON -> its own level
    assert seeds[4]["cond:o_wheel-structure_share:value"] == 30 and seeds[4]["cond:o_csp-spy-trend:mode"] == "pullback"
    assert seeds[12]["entry:o_lc-entry:a0:option_dte"] == 65   # LC's stage-1 tenor clamps into long10k's 25..65 centre

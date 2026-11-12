"""The ``burst10k`` style (owner idea 2026-11-12): a $10k momentum-burst book of O_LC > O_BULLCS, short-dated
(7..25 DTE, never below 7), sized 3..5% per structure, with the take-profit, the premium-based loss exit and the
time stop ALWAYS ON (``mandatory_exits``: no on/off gene, the level is searched); and its seed policy
``tools/stage2_seed_policy.jobBurst.json``.

Pure configuration on the existing style machinery: these tests pin the gene space the job will search, that no
decoded genome can lose an exit or open below 7 DTE, that the job's market-condition profiles reach both members,
and that the policy's ``mandatory`` folds and ``set`` gates assemble into valid seeds."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build  # noqa: E402
from tests.test_option_style_mandatory_exit import _GOLDEN, _bundle_tool, _fields, _mini_db  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_STAGE2 = str(_ROOT / "tools/option_styles.stage2.json")
_POLICY = _ROOT / "tools/stage2_seed_policy.jobBurst.json"
MEMBERS = ["O_LC", "O_BULLCS"]
MANDATORY = ["opt_tp", "opt_sl_ml", "opt_time"]
#: gene suffix -> (min, max, step) of each searched exit level
EXIT_BANDS = {"tp": (60, 200, 20), "sl_ml": (30, 70, 5), "td": (3, 7, 1), "dte": (0, 6, 3)}


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _style():
    return json.loads(Path(_STAGE2).read_text(encoding="utf-8"))["styles"]["burst10k"]


def _genome(space, pick):
    return {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}


# ------------------------------------------------------------ the style definition
def test_burst10k_members_and_risk_block():
    s = _style()
    assert s["status"] == "draft" and s["price_cap_policy"] == "none"
    assert [m["key"] for m in s["members"]] == MEMBERS          # precedence: the long call first
    assert s["structure_share"] == {"min": 20, "max": 60, "step": 10}
    for m in s["members"]:
        assert m["mandatory_exits"] == MANDATORY, m["key"]
        assert "mandatory_entry" not in m and "structure_share" not in m, m["key"]
    risk = s["risk"]
    assert risk["risk_manager_mode"] == "classic_options"
    assert risk["fixed"] == {"max_concurrent_structures": 10, "undefined_risk_max_pct": 0}
    assert risk["genes"]["max_deployment_pct"] == {"min": 20, "max": 60, "step": 10}
    assert risk["genes"]["max_virtual_equity_per_instrument_percent"] == {"min": 5, "max": 15, "step": 5}


def test_burst10k_is_fingerprinted():
    assert "tools/option_styles.stage2.json::burst10k" in _GOLDEN


def test_burst10k_gene_space():
    strat, space = build(_STAGE2, "burst10k")
    for m in (x.lower() for x in MEMBERS):
        for rule in MANDATORY:                                   # always on: no on/off gene
            assert f"exit:{m}-{rule}:enabled" not in space
        assert f"exit:{m}-opt_dte:enabled" in space              # the remaining-life exit stays optional
        for leaf, (lo, hi, step) in EXIT_BANDS.items():
            g = space[f"cond:{m}-{leaf}:value"]
            assert (g["min"], g["max"], g["step"]) == (lo, hi, step), (m, leaf)
        dte = space[f"entry:{m}-entry:a0:option_dte"]
        assert (dte["min"], dte["max"], dte["step"]) == (14, 18, 2)
        size = space[f"entry:{m}-entry:a0:option_sizing"]
        assert (size["min"], size["max"], size["step"]) == (3, 5, 1)
        share = space[f"cond:{m}-structure_share:value"]
        assert (share["min"], share["max"], share["step"]) == (20, 60, 10)
        assert f"entry:{m}-entry:enabled" in space               # the GA may still drop a member
    dep = space["model:max_deployment_pct"]
    assert (dep["min"], dep["max"]) == (20, 60)
    assert "model:max_concurrent_structures" not in space       # fixed rail (10), not a gene
    for rid in (f"{m.lower()}-{r}" for m in MEMBERS for r in MANDATORY):
        rule = next(r for r in strat.exit_rules if r["id"] == rid)
        assert not rule.get("toggle_optimize") and not rule.get("toggleOptimize") and rule.get("enabled") is not False


def test_every_decoded_genome_keeps_the_three_exits_of_both_members():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "burst10k")
    for pick in ("min", "max"):
        ids = {r["id"] for r in decode_params(strat, _genome(space, pick))["exit_rules"]}
        for m in MEMBERS:
            for rule in MANDATORY:
                assert f"{m.lower()}-{rule}" in ids, (pick, m, rule)
    ids = {r["id"] for r in decode_params(strat, _genome(space, "min"))["exit_rules"]}
    assert not {"o_lc-opt_dte", "o_bullcs-opt_dte"} & ids        # the optional one does switch off


def test_no_decoded_entry_window_starts_below_7_dte():
    """Daily bars cannot represent a shorter tenor: every searched DTE centre decodes to a window starting at
    7 or later (half-width 7) and ending by 25; the authored template is the 7..21 window itself."""
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "burst10k")
    for rule in strat.entry_rules:
        for a in rule["actions"]:
            assert (a["option_dte_min"], a["option_dte_max"]) == (7, 21), rule["id"]
    base = _genome(space, "min")
    seen = set()
    for centre in (14, 16, 18):
        genome = {**base, **{f"entry:{m.lower()}-entry:enabled": 1 for m in MEMBERS},
                  **{f"entry:{m.lower()}-entry:a0:option_dte": centre for m in MEMBERS}}
        for rule in decode_params(strat, genome)["entry_rules"]:
            for a in rule["actions"]:
                assert 7 <= a["option_dte_min"] and a["option_dte_max"] <= 25, (centre, rule["id"], a)
                seen.add((a["option_dte_min"], a["option_dte_max"]))
    assert seen == {(7, 21), (9, 23), (11, 25)}


def test_the_jobs_market_profiles_put_the_burst_gates_on_both_members(monkeypatch):
    """The job (tools/option_style_job.sh) runs with --market-condition-profile ohlcv-v1,ta-structure-v1: the
    breakout, realised-vol ratio, trend slope and structure-state leaves are then searched on each member."""
    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1"))
    strat, space = build(_STAGE2, "burst10k")
    want = {"close_vs_prior_high_20_atr", "underlying_realized_vol_ratio_5_20",
            "underlying_trend_slope_50_atr14", "structure_state"}
    for m in MEMBERS:
        rule = next(r for r in strat.entry_rules if r["id"] == f"{m.lower()}-entry")
        fields = _fields(rule)
        assert want <= set(fields), (m, fields)
        assert fields[-1] == "structure_share"
        assert {"rec_direction", "confidence"} <= set(fields)    # the expert's buy signal / confidence gates
        for short in ("vs-prior-high", "rv", "slope", "structure"):
            assert space[f"cond:{m.lower()}-market-{short}:mode"]["type"] == "choice", (m, short)


# ------------------------------------------------------------ the seed policy
def test_the_burst_policy_folds_the_three_exits_into_their_loosest_level():
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    T = _bundle_tool()
    T.validate_policy(p)
    assert p["style"] == "burst10k" and p["out_of_range"] == "clamp" and len(p["individuals"]) == 18
    want = [{"toggle": "exit:opt_tp:enabled", "value": "cond:tp:value", "off_value": 200},
            {"toggle": "exit:opt_sl_ml:enabled", "value": "cond:sl_ml:value", "off_value": 70},
            {"toggle": "exit:opt_time:enabled", "value": "cond:td:value", "off_value": 7}]
    _, space = build(_STAGE2, "burst10k")
    for e in want:                       # each off_value is the band's loosest level, on the lattice
        leaf = e["value"].split(":")[1]
        assert e["off_value"] == EXIT_BANDS[leaf][1]
        assert space[f"cond:o_lc-{leaf}:value"]["max"] == e["off_value"]
    for ind in p["individuals"]:
        for c in ind["contributions"]:
            assert c["member"] in MEMBERS
            assert c["source"]["opt_id"] == {"O_LC": 117, "O_BULLCS": 119}[c["member"]]
            assert c["mandatory"] == want
        if "set" in ind:                 # only the two burst gates, only on the contributed members
            members = {c["member"].lower() for c in ind["contributions"]}
            assert ind["set"] == {k: v for m in members for k, v in (
                (f"cond:{m}-market-vs-prior-high:mode", "above"), (f"cond:{m}-market-vs-prior-high:value", 0.0),
                (f"cond:{m}-market-rv:mode", "above"), (f"cond:{m}-market-rv:value", 1.0))}
    assert sum("set" in i for i in p["individuals"]) == 6
    assert p["fill"]["cond:*-structure_share:value"] == space["cond:o_lc-structure_share:value"]["max"]
    assert p["fill"]["model:max_deployment_pct"] == space["model:max_deployment_pct"]["max"]


def test_the_burst_policy_assembles_into_seeds_that_keep_every_exit(tmp_path, monkeypatch):
    """End to end on a stand-in DB: the policy's contributions (sources swapped for 'best' picks) resolve through
    the bundle tool, the stage-1 toggles disappear, an OFF rule takes the loosest level, the burst `set` gates
    land, and every assembled seed decodes with the three exits of both members."""
    from app.services.strategy_param_space import decode_params

    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1"))
    T = _bundle_tool()
    stage1 = {"exit:opt_tp:enabled": 1, "cond:tp:value": 75.0, "exit:opt_sl_ml:enabled": 0,
              "cond:sl_ml:value": 35.0, "exit:opt_time:enabled": 0, "cond:td:value": 25.0,
              "exit:opt_dte:enabled": 0, "cond:dte:value": 18.0}
    db = _mini_db(tmp_path, {1: {**stage1, "entry:o_lc-entry:a0:option_dte": 50},
                             2: {**stage1, "exit:opt_time:enabled": 1, "cond:td:value": 10.0,
                                 "entry:o_bullcs-entry:a0:option_dte": 60}})
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    for ind in p["individuals"]:
        for c in ind["contributions"]:
            c["source"] = {"opt_id": 1 if c["member"] == "O_LC" else 2, "pick": "best"}
    bundle = T.build_bundle(p, str(db))
    lc = bundle["individuals"][0]["contributions"][0]
    assert lc["genes"] == {"cond:tp:value": 75.0, "cond:sl_ml:value": 70, "cond:td:value": 7,
                           "exit:opt_dte:enabled": 0, "cond:dte:value": 18.0,
                           "entry:o_lc-entry:a0:option_dte": 50}

    _, space = build(_STAGE2, "burst10k")
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, "burst10k")
    strat = L._build_strategy_style("O_STYLE")
    # the stand-in genomes carry few genes: every other gene at its minimum, AFTER the policy's own globs
    # (the first matching fill pattern wins)
    bundle["fill"] = {**bundle["fill"], **{k: v for k, v in _genome(space, "min").items() if k not in bundle["fill"]}}
    seeds, prov = L._assemble_seed_population(bundle, strat, space, "zero", 50)
    assert len(seeds) == 18
    for i, (seed, pv) in enumerate(zip(seeds, prov)):
        assert not [k for k in seed if k.startswith("exit:") and k.split("-", 1)[1].split(":")[0] in MANDATORY]
        ids = {r["id"] for r in decode_params(strat, seed)["exit_rules"]}
        assert {f"{m.lower()}-{r}" for m in MEMBERS for r in MANDATORY} <= ids, i
        for m in MEMBERS:
            assert 14 <= seed[f"entry:{m.lower()}-entry:a0:option_dte"] <= 18
            assert 30 <= seed[f"cond:{m.lower()}-sl_ml:value"] <= 70 and 3 <= seed[f"cond:{m.lower()}-td:value"] <= 7
    assert seeds[0]["cond:o_lc-tp:value"] == 80.0                  # 75 is off the 60+20k lattice: snapped
    assert seeds[0]["cond:o_lc-td:value"] == 7 and seeds[4]["cond:o_bullcs-td:value"] == 7   # 7 / clamped 10
    gated = [s for s, ind in zip(seeds, p["individuals"]) if "set" in ind]
    assert len(gated) == 6 and all(
        s[f"cond:{m}-market-vs-prior-high:mode"] == "above" and s[f"cond:{m}-market-rv:mode"] == "above"
        for s, ind in zip(gated, [i for i in p["individuals"] if "set" in i])
        for m in (c["member"].lower() for c in ind["contributions"]))

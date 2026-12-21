"""The ``fast_premium`` style (owner request 2026-12-21, docs/plans/2026-12-21-fast-premium-lane.md): SHORT-EXPIRY
premium selling -- O_CSP > O_BULLPS > O_BEARCS opened 2..7 days to expiry, the take-profit (70..95 % of the credit
captured) and the premium loss stop ALWAYS ON, the CSP rolls searchable, the premium_stop risk block.

Pure configuration on the existing style machinery plus the optional DTE decode keys
(``option_dte_half_width`` / ``option_dte_floor``): these tests pin the gene space the job will search, that
no decoded genome opens a window under 4 or over 7 DTE or loses a mandatory exit, that no exit band can close a fresh
entry on its first managed bar, and that the walk-forward launcher and the seed check accept the style."""
from __future__ import annotations

import itertools
import json
import os
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_STAGE2 = str(_ROOT / "tools/option_styles.stage2.json")
MEMBERS = ["O_CSP", "O_BULLPS", "O_BEARCS"]
MANDATORY = ["opt_tp", "opt_sl"]
DTE_FLOOR = 4      # owner 2026-12-21: 4..7 days only (entry study: 2-3 DTE loses on volatile names)
#: gene suffix -> (min, max, step) of each searched exit level, on every member
EXIT_BANDS = {"tp": (70, 95, 5), "sl": (-400, -100, 50), "dte": (-1, 0, 1), "td": (3, 7, 1)}


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _style():
    return json.loads(Path(_STAGE2).read_text(encoding="utf-8"))["styles"]["fast_premium"]


def _genome(space, pick):
    return {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}


def _levels(d):
    return [d["min"] + i * d["step"] for i in range(int(round((d["max"] - d["min"]) / d["step"])) + 1)]


# ------------------------------------------------------------ the style definition
def test_members_precedence_and_risk_block():
    s = _style()
    assert s["status"] == "draft" and s["price_cap_policy"] == "none"
    assert [m["key"] for m in s["members"]] == MEMBERS           # the naked-put proxy first
    for m in s["members"]:
        assert m["mandatory_exits"] == MANDATORY, m["key"]
        ao = m["action_overrides"]
        assert (ao["option_dte_min"], ao["option_dte_max"]) == (4, 7), m["key"]
        assert (ao["option_dte_min_range"], ao["option_dte_max_range"], ao["option_dte_step"]) == (4, 5, 1)
        assert (ao["option_dte_half_width"], ao["option_dte_floor"]) == (2, DTE_FLOOR)
    csp = s["members"][0]["action_overrides"]
    assert (csp["option_sizing_min"], csp["option_sizing_max"], csp["option_sizing_step"]) == (5, 100, 5)
    risk = s["risk"]
    assert risk["risk_manager_mode"] == "classic_options"
    assert risk["fixed"] == {"max_concurrent_structures": 20, "undefined_risk_max_pct": 100}
    assert risk["genes"]["max_deployment_pct"] == {"min": 30, "max": 100, "step": 10}


def test_the_call_side_is_the_defined_risk_bear_call_vertical():
    """Alpaca live is options level 3 (no naked calls): the call side is O_BEARCS, a credit vertical of the
    catalog, never a naked short call (O_SSTG/O_SSTD are refused as members)."""
    assert L._OPTION_STRATS["O_BEARCS"]["action_type"] == "open_bear_call_spread"
    assert "O_BEARCS" not in L._UNDEFINED_RISK_MEMBERS
    assert "O_BEARCS" in _style()["note"] and "level 3" in _style()["note"]


def test_the_note_states_the_floor_and_the_known_limits():
    note = _style()["note"]
    for must in ("DTE floor 4", "4..7", "decision label", "take-profit", "return-on-collateral",
                 "next_bar_open", "volatility_1m", "max_spread_pct", "legacy-pct", "TastyTrade",
                 "KNOWN BT/LIVE ASYMMETRY"):
        assert must in note, must


# ------------------------------------------------------------ the gene space
def test_gene_space():
    strat, space = build(_STAGE2, "fast_premium")
    for m in (x.lower() for x in MEMBERS):
        for rule in MANDATORY:                                   # always on: no on/off gene
            assert f"exit:{m}-{rule}:enabled" not in space, (m, rule)
        for rule in ("opt_dte", "opt_time"):                     # optional, searched
            assert f"exit:{m}-{rule}:enabled" in space, (m, rule)
        for leaf, (lo, hi, step) in EXIT_BANDS.items():
            g = space[f"cond:{m}-{leaf}:value"]
            assert (g["min"], g["max"], g["step"]) == (lo, hi, step), (m, leaf)
        dte = space[f"entry:{m}-entry:a0:option_dte"]
        assert (dte["min"], dte["max"], dte["step"]) == (4, 5, 1)
        assert space[f"entry:{m}-entry:a0:option_strike_method"]["choices"] == ["percent_otm", "delta"]
        assert f"entry:{m}-entry:enabled" in space               # the GA may still drop a member
    # the CSP rolls are searched on the CSP member, the up roll's life floor moved into the short window
    for g in ("exit:o_csp-csp_roll_out:enabled", "exit:o_csp-csp_roll_up:enabled",
              "cond:o_csp-roll_delta:value", "cond:o_csp-roll_count:value"):
        assert g in space, g
    up = space["cond:o_csp-roll_up_dte:value"]
    assert (up["min"], up["max"], up["step"]) == (4, 6, 1)
    assert not [g for g in space if "csp_roll" in g and ("o_bullps" in g or "o_bearcs" in g)]
    assert "model:max_concurrent_structures" not in space        # fixed rail (20)
    size = space["entry:o_csp-entry:a0:option_sizing"]
    assert (size["min"], size["max"], size["step"]) == (5, 100, 5)


# ------------------------------------------------------------ the decoded windows
def _decoded_windows(strat, space, genome):
    from app.services.strategy_param_space import decode_params
    out = {}
    for rule in decode_params(strat, genome)["entry_rules"]:
        for a in rule["actions"]:
            if "option_dte_min" in a:
                out[rule["id"]] = (a["option_dte_min"], a["option_dte_max"])
    return out


def test_every_searched_centre_decodes_inside_4_to_7_days():
    strat, space = build(_STAGE2, "fast_premium")
    base = {**_genome(space, "min"), **{f"entry:{m.lower()}-entry:enabled": 1 for m in MEMBERS}}
    seen = set()
    for c in _levels(space["entry:o_csp-entry:a0:option_dte"]):
        genome = {**base, **{f"entry:{m.lower()}-entry:a0:option_dte": c for m in MEMBERS}}
        for rid, (lo, hi) in _decoded_windows(strat, space, genome).items():
            assert DTE_FLOOR <= lo <= hi <= 7, (c, rid, lo, hi)
            seen.add((lo, hi))
    assert seen == {(4, 6), (4, 7)}
    # and on random genomes, every member independently
    rng = random.Random(11)
    for _ in range(40):
        genome = {g: (rng.choice(d["choices"]) if d["type"] == "choice" else rng.uniform(d["min"], d["max"]))
                  for g, d in space.items()}
        genome.update({f"entry:{m.lower()}-entry:enabled": 1 for m in MEMBERS})
        for rid, (lo, hi) in _decoded_windows(strat, space, genome).items():
            assert DTE_FLOOR <= lo <= hi <= 7, (rid, lo, hi)


def test_the_authored_template_is_the_4_to_7_window_itself():
    strat, _ = build(_STAGE2, "fast_premium")
    n = 0
    for rule in strat.entry_rules:
        for a in rule["actions"]:
            if "option_dte_min" in a:
                assert (a["option_dte_min"], a["option_dte_max"]) == (4, 7), rule["id"]
                n += 1
    assert n == len(MEMBERS)


def test_every_decoded_genome_keeps_both_mandatory_exits_of_every_member():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "fast_premium")
    for pick in ("min", "max"):
        ids = {r["id"] for r in decode_params(strat, _genome(space, pick))["exit_rules"]}
        for m, rule in itertools.product(MEMBERS, MANDATORY):
            assert f"{m.lower()}-{rule}" in ids, (pick, m, rule)


def test_no_exit_band_can_close_a_fresh_entry_on_its_first_check():
    """The first managed bar of an entry decided on bar D is its fill session F = N(D); there
    ``days_to_expiry`` (counted from F's own label N(F)) is at least 3 for a DTE-4 entry (the floor), and
    ``days_opened`` (from D) is at most 3 (a weekend) or 4 (a Monday holiday). So ``opt_dte`` may reach
    no further than 0 (fires on the bar before the expiry day, filled at the expiry day's print), and the
    time stop must start above 3. The take-profit's mark on F IS the fill premium on the Alpha Vantage
    store (open == close), so 70 % cannot be met there; the loss stop needs the premium to double+."""
    _, space = build(_STAGE2, "fast_premium")
    for m in (x.lower() for x in MEMBERS):
        assert space[f"cond:{m}-dte:value"]["max"] <= 0
        assert space[f"cond:{m}-td:value"]["min"] >= 3
        assert space[f"cond:{m}-tp:value"]["min"] > 0
        assert space[f"cond:{m}-sl:value"]["max"] <= -100


def test_authored_genome_encodes_strictly():
    from app.services.strategy_param_space import authored_genome, decode_params

    strat, space = build(_STAGE2, "fast_premium")
    genome = authored_genome(strat, space)
    for m in (x.lower() for x in MEMBERS):
        assert genome[f"entry:{m}-entry:a0:option_dte"] == 5
        assert genome[f"cond:{m}-tp:value"] == 80 and genome[f"cond:{m}-sl:value"] == -200
    windows = _decoded_windows(strat, space, genome)
    assert set(windows.values()) == {(4, 7)}
    decode_params(strat, genome)


# ------------------------------------------------------------ the launcher
def _wf():
    import importlib.util
    spec = importlib.util.spec_from_file_location("style_wf_fp", _ROOT / "tools" / "run_option_style_wf.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(_ROOT / "tools"))
    spec.loader.exec_module(mod)
    return mod


def test_the_walk_forward_driver_accepts_the_style_and_dry_runs(monkeypatch, tmp_path, capsys):
    """``option_style_job.sh fast_premium <suffix> none ... --walk-forward --dry-run``: the driver's
    preflight finds the style, the cell is named after it, and the dry run prints the chain and runs nothing."""
    import subprocess
    from types import SimpleNamespace
    sys.path.insert(0, os.path.dirname(__file__))
    from test_option_style_walk_forward import recipe  # noqa: E402

    S = _wf()
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(list(cmd)) or SimpleNamespace(returncode=0))
    monkeypatch.setenv("DB_FILE", str(tmp_path / "no-such.db"))
    for k in ("BA2_HOME", "BACKTEST_OPTIONS_STORE", "BACKTEST_OPTIONS_PARQUET_ROOT"):
        monkeypatch.delenv(k, raising=False)
    cmd = recipe(name="optm-DeterministicScorer-O_STYLE-fast_premium-fp1-optalphavantage")
    cmd[cmd.index("--style") + 1] = "fast_premium"
    S.preflight(cmd)
    argv = ["--estimates-source", "fmp", "--walk-forward", "--wf-defer-last-test", "--wf-data-end", "2025-12-31",
            "--wf-top-n", "3", "--wf-report-dir", str(tmp_path / "rep"), "--pass-min-oos-return", "0",
            "--pass-max-dd-mult", "2.5", "--pass-min-folds", "2", "--dry-run", "--", *cmd]
    S.main(argv)
    out = capsys.readouterr().out
    assert "optwf-DeterministicScorer-O_STYLE-fast_premium-fp1-optalphavantage-d" in out
    assert not os.path.exists(tmp_path / "rep")


def test_the_walk_forward_driver_refuses_a_seed_bundle_for_the_style(tmp_path, capsys):
    sys.path.insert(0, os.path.dirname(__file__))
    from test_option_style_walk_forward import recipe  # noqa: E402

    S = _wf()
    cmd = recipe(bundle="seeds.json")
    cmd[cmd.index("--style") + 1] = "fast_premium"
    with pytest.raises(SystemExit):
        S.main(["--walk-forward", "--wf-report-dir", str(tmp_path / "rep"), "--wf-top-n", "2",
                "--pass-min-oos-return", "0", "--pass-max-dd-mult", "2.5", "--pass-min-folds", "2",
                "--wf-defer-last-test", "--wf-data-end", "2025-12-31", "--", *cmd])
    assert "UNSEEDED" in capsys.readouterr().err


def _run_job_script(tmp_path, args, extra_env, name):
    sys.path.insert(0, os.path.dirname(__file__))
    from test_option_style_walk_forward import _job_script, _run_script  # noqa: E402
    return _run_script(tmp_path, _job_script(), args, extra_env, name)


def test_the_job_script_builds_the_walk_forward_cell_for_the_style(tmp_path):
    """The real ``tools/option_style_job.sh`` (a stand-in interpreter records what it would exec):
    ``fast_premium fp1 none ... --walk-forward`` on the Alpha Vantage store runs the walk-forward driver over
    the plain recipe with this style, no seed bundle, the wheel screener genes and the iv-v1 gates."""
    phase_a = ["--wf-defer-last-test", "--wf-data-end", "2025-12-31"]
    runs = _run_job_script(tmp_path, ["fast_premium", "fp1", "none", "--estimates-source", "fmp", "--walk-forward",
                                      *phase_a], {"OPTION_HISTORY_SOURCE": "alphavantage"}, "wf.sh")
    assert len(runs) == 1
    cmd = runs[0]
    k = cmd.index("--")
    assert cmd[0] == "tools/run_option_style_wf.py" and "--walk-forward" in cmd[:k]
    recipe_ = cmd[k + 1:]
    assert recipe_[recipe_.index("--style") + 1] == "fast_premium"
    assert "--seed-population" not in recipe_
    assert "--screener-wheel-genes" in recipe_
    assert recipe_[recipe_.index("--name") + 1] == \
        "optm-DeterministicScorer-O_STYLE-fast_premium-fp1-optalphavantage-whl-iv"
    assert recipe_[recipe_.index("--initial-capital") + 1] == "20000.0"
    assert recipe_[recipe_.index("--equity-cap") + 1] == "20000"


def test_the_pessimistic_spread_variant_overrides_the_model_last(tmp_path, monkeypatch):
    """The plan's second job: the legacy percent-of-premium model at 20 % with a $0.05 tick. The overrides go
    after the recipe's own ``--option-spread-model pow-2026-09-22`` (argparse keeps the last value)."""
    # The driver resolves the recipe's repo-relative paths (testplatform/ba2test_launcher.py) against the
    # cwd, as on the grid host where the job script cd's to the repo; anchor it on this file, not on where
    # pytest was started.
    monkeypatch.chdir(_ROOT)
    runs = _run_job_script(tmp_path, ["fast_premium", "fp1pess", "none", "--estimates-source", "fmp",
                                      "--option-spread-model", "legacy-pct", "--option-spread-pct", "20",
                                      "--option-spread-min-tick", "0.05", "--walk-forward",
                                      "--wf-defer-last-test", "--wf-data-end", "2025-12-31"],
                           {"OPTION_HISTORY_SOURCE": "alphavantage"}, "pess.sh")
    cmd = runs[0]
    k = cmd.index("--")
    head = cmd[:k]
    assert head[head.index("--option-spread-model") + 1] == "legacy-pct"
    assert head[head.index("--option-spread-pct") + 1] == "20"
    assert head[head.index("--option-spread-min-tick") + 1] == "0.05"
    sys.path.insert(0, str(_ROOT / "tools"))
    S = _wf()
    args, full = S.resolve(head + ["--wf-top-n", "3", "--wf-report-dir", str(tmp_path / "r"),
                                   "--pass-min-oos-return", "0", "--pass-max-dd-mult", "2.5",
                                   "--pass-min-folds", "2", "--", *cmd[k + 1:]])
    idx = [i for i, t in enumerate(full) if t == "--option-spread-model"]
    assert full[idx[-1] + 1] == "legacy-pct"


def test_seed_check_only_accepts_a_bundle_built_for_the_style(tmp_path, monkeypatch, capsys):
    """``optimize --style fast_premium --seed-population B --seed-check-only`` (the real command, GA stubbed):
    a bundle whose contributions are each member's own authored stage-1 genome assembles against the style's
    space -- the mandatory exits' stage-1 toggles drop out, the stage-1 DTE centres clamp into 4..5 -- and
    nothing is written. (Walk-forward folds are unseeded; this is the plain-job path.)"""
    from app.services.strategy_param_space import authored_genome, collect_param_space
    from tests.test_launcher_seed_population import _counts, _go

    argv = ["optimize", "--expert", "FMPRating", "--strategy", "O_STYLE", "--universe", "MU",
            "--start", "2024-03-01", "--end", "2024-04-01", "--population", "10", "--generations", "1",
            "--rerun", "--name", f"fpseed-{os.getpid()}", "--style-config", _STAGE2, "--style", "fast_premium"]
    seen = {}

    def _capture(bundle, strat, space, anchor, population):
        seen.update(space=space)
        raise SystemExit("captured")

    dummy = tmp_path / "dummy.json"
    dummy.write_text(json.dumps({"style": "fast_premium", "individuals": [{"contributions": []}]}))
    monkeypatch.setattr(L, "_assemble_seed_population", _capture)
    with pytest.raises(SystemExit, match="captured"):
        _go(argv + ["--seed-population", str(dummy), "--seed-check-only"], monkeypatch)
    monkeypatch.undo()
    space = seen["space"]
    shared = {k: (c["choices"][0] if c["type"] == "choice" else c["min"])
              for k, c in space.items() if k.partition(":")[0] in ("model", "schedule")}
    contribs = []
    for m in MEMBERS:
        src = L._STRATEGY_BUILDERS[m](m)
        genes = authored_genome(src, collect_param_space(src))
        contribs.append({"member": m, "genes": {**genes, **shared},
                         "resolved": {"opt_id": 1, "opt_name": "x", "status": "completed", "pick": "best",
                                      "rank": None, "fitness": 1.0, "trades": None, "params_key": None,
                                      "backtest_id": None}})
    bundle = {"schema": 1, "style": "fast_premium", "out_of_range": "clamp", "policy_sha256": "0" * 64,
              "fill": {}, "individuals": [
                  {"contributions": [c], "shared_from": 0, "other_members": "off"} for c in contribs]
              + [{"contributions": contribs, "shared_from": 0, "other_members": "authored"}]}
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle))
    before = _counts()
    rc, _ = _go(argv + ["--seed-population", str(path), "--seed-check-only"], monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0 and _counts() == before
    assert "seed population: 4 seeds over" in out
    assert "--seed-check-only: bundle accepted; nothing was written" in out

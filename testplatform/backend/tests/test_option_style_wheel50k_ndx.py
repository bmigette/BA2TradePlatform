"""Small-account job 6 (owner 2026-11-12): style ``wheel50k_ndx`` (premium_stop reduced to O_WHEEL > O_CSP), its seed
policy ``tools/stage2_seed_policy.jobNdx.json``, the universe ``tools/options_universe_nasdaq.txt`` (201 NASDAQ-listed
large caps, a Nasdaq-100 proxy) and the fixed screen ``--screen-preset ndx30`` (the 30 largest by market cap).

Pins: only wheel-family rules are built; the loss exit and the wheel entry survive every decoded genome and every
assembled seed; the universe parses to 201 unique names in every reader; the preset is a 30-name market-cap screen the
live simulation can serve; and the job command (tools/grid_option_small_accounts.sh job 6 through
tools/option_style_job.sh) carries the restriction, the preset and the $50k account."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build  # noqa: E402
from tests.test_option_style_mandatory_exit import _GOLDEN, _bundle_tool, _mini_db  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_TOOLS = _ROOT / "tools"
_STAGE2 = str(_TOOLS / "option_styles.stage2.json")
_POLICY = _TOOLS / "stage2_seed_policy.jobNdx.json"
_UNIVERSE = _TOOLS / "options_universe_nasdaq.txt"
_GRID = _TOOLS / "grid_option_small_accounts.sh"
_JOB = _TOOLS / "option_style_job.sh"
MEMBERS = ["O_WHEEL", "O_CSP"]
NO_OPTION_DATA = ["ADBE", "CHTR", "INTU", "ISRG", "ADP", "REGN", "VRTX", "SNPS", "CDNS", "ATVI"]
LEFT_OUT = ("o_cc", "o_pp", "o_bullps", "o_jl", "o_rs", "o_ic")


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _styles():
    return json.loads(Path(_STAGE2).read_text(encoding="utf-8"))["styles"]


def _genome(space, pick):
    return {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}


# ------------------------------------------------------------ the style
def test_wheel50k_ndx_is_premium_stop_reduced_to_the_wheel_family():
    s, ps = _styles()["wheel50k_ndx"], _styles()["premium_stop"]
    assert s["status"] == "draft"
    for field in ("price_cap_policy", "risk", "structure_share"):
        assert s[field] == ps[field], field
    assert [m["key"] for m in s["members"]] == MEMBERS
    by_key = {m["key"]: m for m in ps["members"]}
    for m in s["members"]:                      # each member verbatim from premium_stop (wheel 30..60, CSP style band)
        assert m == by_key[m["key"]], m["key"]
    assert s["members"][0]["structure_share"] == {"min": 30, "max": 60, "step": 10}
    assert "structure_share" not in s["members"][1] and s["structure_share"] == {"min": 10, "max": 60, "step": 10}
    assert "tools/option_styles.stage2.json::wheel50k_ndx" in _GOLDEN


def test_the_style_builds_only_wheel_family_rules_and_genes():
    strat, space = build(_STAGE2, "wheel50k_ndx")
    ids = [r["id"] for r in strat.entry_rules + strat.exit_rules]
    assert {i.split("-")[0] for i in ids} == {"o_wheel", "o_csp"}
    assert not [k for k in space if any(f"{m}-" in k for m in LEFT_OUT)]
    assert [r["id"] for r in strat.entry_rules] == ["o_wheel-o_csp-entry", "o_csp-entry"]
    wheel_exits = [r["id"] for r in strat.exit_rules if r["id"].startswith("o_wheel-")]
    assert wheel_exits[:3] == ["o_wheel-cc_dte", "o_wheel-cc_guard", "o_wheel-cc_sell"]   # the CC continuation
    for m in ("o_wheel", "o_csp"):
        assert f"exit:{m}-opt_sl:enabled" not in space                                   # mandatory: no toggle
        sl = space[f"cond:{m}-sl:value"]
        assert (sl["min"], sl["max"], sl["step"]) == (-200, -50, 25)                     # 0.5x..2x the credit
    assert "entry:o_wheel-o_csp-entry:enabled" not in space and "entry:o_csp-entry:enabled" in space
    share = {m: space[f"cond:{m}-structure_share:value"] for m in ("o_wheel", "o_csp")}
    assert (share["o_wheel"]["min"], share["o_wheel"]["max"]) == (30, 60)
    assert (share["o_csp"]["min"], share["o_csp"]["max"], share["o_csp"]["step"]) == (10, 60, 10)


def test_every_decoded_genome_keeps_both_loss_exits_and_the_wheel_entry():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "wheel50k_ndx")
    for pick in ("min", "max"):
        out = decode_params(strat, _genome(space, pick))
        assert "o_wheel-o_csp-entry" in [r["id"] for r in out["entry_rules"]], pick
        exits = {r["id"] for r in out["exit_rules"]}
        assert {"o_wheel-opt_sl", "o_csp-opt_sl"} <= exits, pick


# ------------------------------------------------------------ the universe
def _header_and_symbols():
    lines = _UNIVERSE.read_text(encoding="utf-8").splitlines()
    return [x for x in lines if x.startswith("#")], [x for x in lines if x and not x.startswith("#")]


def test_the_universe_file_parses_to_201_unique_symbols_in_every_reader():
    from ba2_providers.screener.symbol_universe import read_universe_file

    sys.path.insert(0, str(_TOOLS))
    import download_av_option_chains as D
    import option_universe_preflight as P

    header, raw = _header_and_symbols()
    assert header and len(raw) == len(set(raw)) == 201
    screener = read_universe_file(str(_UNIVERSE))
    assert screener == raw
    assert P._universe(str(_UNIVERSE)) == raw
    assert D.read_symbols([str(_UNIVERSE)]) == raw          # the header's words are not symbols
    assert set(NO_OPTION_DATA) <= set(raw) and {"WMT", "PLTR", "LIN", "SHOP", "GOOGL"} <= set(raw)
    text = "\n".join(header)
    for word in ("PROXY", "2026-11-12", "WMT", "ndx30", *NO_OPTION_DATA):
        assert word in text, word


def test_the_av_reader_drops_whole_line_and_trailing_comments(tmp_path):
    sys.path.insert(0, str(_TOOLS))
    import download_av_option_chains as D

    f = tmp_path / "u.txt"
    f.write_text("# a header, with words\nAAPL  # trailing words\nmsft,NVDA\n#ZZZ\n")
    assert D.read_symbols([str(f)]) == ["AAPL", "MSFT", "NVDA"]


# ------------------------------------------------------------ the fixed 30-name screen
def _launch_args(**kw):
    base = dict(screen_preset=None, screener=True, screener_cap_band=None, screener_base_json=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_the_ndx30_preset_is_a_30_name_market_cap_screen_with_no_genes_and_no_price_cap():
    from ba2_common.core.deploy_parity import SCREENER_OFF_VALUES, missing_screener_keys
    from ba2_providers.screener import live_sim as ls
    from ba2_providers.screener import metric_store as msb
    from ba2_providers.screener import universe_superset as us

    base, opt, band = L._screener_launch_inputs(_launch_args(screen_preset="ndx30"))
    assert opt == {} and band is None and base == L._SCREEN_PRESETS["ndx30"]
    assert base["max_stocks"] == 30 and base["sort_metric"] == "market_cap" and "price_max" not in base
    assert {k: v for k, v in base.items() if k not in ("max_stocks", "sort_metric")} == \
        {k: v for k, v in L._SCREEN_PRESETS["xl"].items() if k != "max_stocks"}     # the xl floors
    full = {**SCREENER_OFF_VALUES, **msb.normalize_screener_settings(base)}
    assert missing_screener_keys(full) == []
    ls.require_complete_settings(full)
    ls.check_settings(full, ls.POST_FIX)
    (variant,) = us.loosest_filter_variants(dict(base), {})
    assert "max_stocks" not in variant and not variant.get("price_max")
    with pytest.raises(SystemExit):
        L._screener_launch_inputs(_launch_args(screen_preset="ndx30", screener_cap_band="large"))


# ------------------------------------------------------------ the job command
def _job6_command():
    """The job-6 logical line of the grid script: (env assignments, argv after `bash "$JOB"`)."""
    text = _GRID.read_text(encoding="utf-8").replace("\\\n", " ")
    (line,) = [x for x in text.splitlines() if " wheel50k_ndx s3N50 " in x and not x.lstrip().startswith("#")]
    toks = shlex.split(line.split(">", 1)[0])
    i = toks.index("bash")
    env = dict(t.split("=", 1) for t in toks[:i])
    assert toks[i + 1] == "$JOB"
    return env, toks[i + 2:]


def test_job6_in_the_chain_carries_the_restriction_the_preset_and_the_50k_account():
    env, argv = _job6_command()
    assert env == {"UFILE": "$NDX", "SCREEN": "--screen-preset ndx30"}
    assert argv[:3] == ["wheel50k_ndx", "s3N50", "$B/bundle_jobNdx.json"]
    flags = " ".join(argv[3:])
    assert flags == "--estimates-source fmp --initial-capital 50000 --equity-cap 50000"   # default fitness (soft30)
    grid = _GRID.read_text(encoding="utf-8")
    assert 'NDX="$REPO/tools/options_universe_nasdaq.txt"' in grid
    # the job runs only behind the cache-only coverage preflight of the same list
    pre, job = grid.index("tools/option_universe_preflight.py --universe-file \"$NDX\""), grid.index('bash "$JOB" wheel50k_ndx s3N50 ')
    assert pre < job and "--sections coverage" in grid[pre:job] and "SKIPPED" in grid[job:]


def test_the_job_script_feeds_ufile_to_both_universe_flags_and_screen_replaces_the_cap_band():
    job = _JOB.read_text(encoding="utf-8")
    assert 'SCREEN="${SCREEN:---screener-cap-band large}"' in job          # default = every earlier job
    assert re.search(r"--screener-panel \S+ \$SCREEN \\", job)
    assert "--screener-cap-band large \\" not in job
    assert '--screener-universe-file "$UFILE"' in job and '--universe "$UNIVERSE"' in job
    assert '< "$UFILE"' in job and "s/#.*//" in job                          # comment lines never reach --universe
    assert "--initial-capital 20000.0" in job and "--equity-cap 20000" in job  # overridden by job 6's later flags


def _bash():
    """A bash that can run the repo's script by its native path (Git Bash on Windows, /bin/bash elsewhere), or None."""
    exe = shutil.which("bash")
    if not exe:
        return None
    try:
        ok = subprocess.run([exe, "-c", 'test -f "$1"', "_", _JOB.as_posix()], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return exe if ok.returncode == 0 else None


@pytest.mark.skipif(_bash() is None, reason="no bash that can read the repository path")
@pytest.mark.parametrize("job6", [True, False])
def test_the_job_script_really_emits_the_command(tmp_path, job6):
    """Runs tools/option_style_job.sh with a stub interpreter that records the optimize argv: job 6's environment
    and flags give the NASDAQ restriction, the ndx30 preset and $50k; without them the earlier recipe is unchanged."""
    exe = _bash()
    out = tmp_path / "argv.txt"
    stub = tmp_path / "py.sh"
    stub.write_text('case "$1" in\n  -c) echo stub-not-a-key ;;\n  tools/refresh_fred_cache.py) exit 0 ;;\n'
                    '  *) printf "%s\\n" "$@" > "$ARGS_OUT" ;;\nesac\n', newline="\n")
    env = {**os.environ, "REPO": _ROOT.as_posix(), "PY": f"bash {stub.as_posix()}", "BA2_HOME": tmp_path.as_posix(),
           "ARGS_OUT": out.as_posix()}
    args = ["wheel50k_ndx", "s3N50", "b.json"]
    if job6:
        env.update(UFILE=_UNIVERSE.as_posix(), SCREEN="--screen-preset ndx30")
        args += ["--estimates-source", "fmp", "--initial-capital", "50000", "--equity-cap", "50000"]
    else:
        env.pop("UFILE", None)
        env.pop("SCREEN", None)
    r = subprocess.run([exe, _JOB.as_posix(), *args], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    argv = out.read_text().splitlines()

    def last(flag):
        return argv[len(argv) - 1 - argv[::-1].index(flag) + 1]
    universe = last("--universe").split(",")
    if job6:
        assert len(universe) == len(set(universe)) == 201 and not [u for u in universe if "#" in u]
        assert last("--screener-universe-file").replace("\\", "/").endswith("tools/options_universe_nasdaq.txt")
        assert last("--screen-preset") == "ndx30" and "--screener-cap-band" not in argv
        assert last("--initial-capital") == "50000" and last("--equity-cap") == "50000"
        assert last("--estimates-source") == "fmp" and last("--fitness") == "option_car_target_soft30"
    else:
        assert last("--screener-cap-band") == "large" and "--screen-preset" not in argv
        assert last("--screener-universe-file").replace("\\", "/").endswith("tools/options_universe_stage2.txt")
        assert len(universe) == len([x for x in (_TOOLS / "options_universe_stage2.txt").read_text().split() if x])
    assert last("--style") == "wheel50k_ndx" and last("--seed-population") == "b.json"


# ------------------------------------------------------------ the seed policy
def test_the_ndx_policy_keeps_the_stop_mandatory_in_every_contribution():
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    T = _bundle_tool()
    T.validate_policy(p)
    assert p["style"] == "wheel50k_ndx" and len(p["individuals"]) == 12 and p["out_of_range"] == "clamp"
    pstop = json.loads((_TOOLS / "stage2_seed_policy.jobPstop.json").read_text(encoding="utf-8"))
    assert p["fill"] == pstop["fill"]
    forced = [{"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": -100}]
    for ind in p["individuals"]:
        members = [c["member"] for c in ind["contributions"]]
        assert set(members) <= set(MEMBERS)
        for c in ind["contributions"]:
            assert c["mandatory"] == forced
            assert c["source"]["opt_id"] == {"O_WHEEL": 121, "O_CSP": 127}[c["member"]]
        if "O_WHEEL" not in members:      # the always-on wheel stays at its tightest share in a CSP-only seed
            assert ind["set"]["cond:o_wheel-structure_share:value"] == 30


def test_every_assembled_seed_keeps_the_loss_exits_and_the_wheel_entry(tmp_path, monkeypatch):
    """End to end on a stand-in DB (sources swapped for 'best' picks; the job's market profiles and SPY gates on, so
    the policy's `set` keys exist; no screener genes, as under --screen-preset ndx30)."""
    from app.services.strategy_param_space import decode_params

    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1"))
    monkeypatch.setattr(L, "_BENCHMARK_REGIME_GATES", True)
    T = _bundle_tool()
    db = _mini_db(tmp_path, {
        1: {"exit:opt_sl:enabled": 0, "cond:sl:value": -50.0, "exit:opt_tp:enabled": 1, "cond:tp:value": 50.0,
            "entry:o_csp-entry:a0:option_dte": 20},
        2: {"exit:opt_sl:enabled": 1, "cond:sl:value": -150.0, "exit:opt_tp:enabled": 0, "cond:tp:value": 40.0,
            "entry:o_csp-entry:a0:option_dte": 45}})
    p = json.loads(_POLICY.read_text(encoding="utf-8"))
    for ind in p["individuals"]:
        for c in ind["contributions"]:
            c["source"] = {"opt_id": 1 if c["member"] == "O_WHEEL" else 2, "pick": "best"}
    bundle = T.build_bundle(p, str(db))
    _, space = build(_STAGE2, "wheel50k_ndx")
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, "wheel50k_ndx")
    strat = L._build_strategy_style("O_STYLE")
    bundle["fill"] = {**bundle["fill"], **{k: v for k, v in _genome(space, "min").items() if k not in bundle["fill"]}}
    seeds, _ = L._assemble_seed_population(bundle, strat, space, "zero", 50)
    assert len(seeds) == 12
    for i, seed in enumerate(seeds):
        out = decode_params(strat, seed)
        assert "o_wheel-o_csp-entry" in [r["id"] for r in out["entry_rules"]], i
        assert {"o_wheel-opt_sl", "o_csp-opt_sl"} <= {r["id"] for r in out["exit_rules"]}, i
        assert not [k for k in seed if k.endswith("-opt_sl:enabled")]
    assert seeds[0]["cond:o_wheel-sl:value"] == -100        # the wheel source's stop was OFF -> -100 (1x credit)
    assert seeds[4]["cond:o_csp-sl:value"] == -150          # the CSP source's stop was ON -> its own level
    assert seeds[4]["cond:o_wheel-structure_share:value"] == 30 and seeds[4]["cond:o_csp-spy-trend:mode"] == "pullback"

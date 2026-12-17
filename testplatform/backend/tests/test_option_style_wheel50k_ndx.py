"""Small-account job 6 (owner 2026-11-12): style ``wheel50k_ndx`` (premium_stop reduced to O_WHEEL > O_CSP), its seed
policy ``tools/stage2_seed_policy.jobNdx.json``, the universe ``tools/options_universe_nasdaq.txt`` (201 NASDAQ-listed
large caps, a Nasdaq-100 proxy) and the fixed screen ``--screen-preset ndx30`` (the 30 largest by market cap).

Pins: only wheel-family rules are built; the loss exit and the wheel entry survive every decoded genome and every
assembled seed; the universe parses to 201 unique names in every reader; the preset is a 30-name market-cap screen the
live simulation can serve; and the job command (tools/grid_option_small_accounts.sh job 6 through
tools/option_style_job.sh) carries the restriction, the preset and the $50k account; every chain job reads the Alpha
Vantage option store (owner 2026-11-12) behind a completeness check of its universe, while the job script's default
(thetadata) command stays byte-identical."""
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


# ------------------------------------------------------------ the job commands
def _grid_code():
    """The grid script without comment lines, continuation lines joined."""
    text = _GRID.read_text(encoding="utf-8").replace("\\\n", " ")
    return "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))


def _grid_jobs():
    """Every chain job of the grid script, in order: [(env, argv after "$JOB")], argv = <style> <suffix> <bundle> [args].

    Jobs 1-5 are entries of ``stage2_jobs`` (``"$1" <tag> <log> <bundle file> <style> <suffix> [args]``; ``$1`` is
    run_job or wf_preflight, which run ``bash "$JOB" <style> <suffix> "$B/<bundle file>" [args]``); jobs 6-7 are
    literal ``[ENV=..] bash "$JOB" <style> <suffix> ...`` lines. The dispatchers' own ``bash "$JOB" "$1" "$2"`` lines
    are not jobs."""
    out = []
    for line in _grid_code().splitlines():
        if line.strip().startswith('"$1" '):
            _, _tag, log, bfile, style, suffix, *rest = shlex.split(line)
            assert log == suffix, line                   # each job's log prefix is its suffix
            out.append(({}, [style, suffix, f"$B/{bfile}", *rest]))
            continue
        if 'bash "$JOB"' not in line:
            continue
        toks = shlex.split(line.split(">", 1)[0])
        i = toks.index("bash")
        assert toks[i + 1] == "$JOB"
        if toks[i + 2].startswith("$"):                  # run_job / wf_preflight: "$1" "$2" = an entry's style, suffix
            continue
        out.append((dict(t.split("=", 1) for t in toks[:i]), toks[i + 2:]))
    return out


def test_the_chain_has_seven_jobs_and_job6_carries_the_restriction_the_preset_and_the_50k_account():
    jobs = _grid_jobs()
    assert [(a[0], a[1]) for _, a in jobs] == [("long10k", "s3L10"), ("premium_stop", "s3P20"), ("mid_share", "s3A20"),
                                               ("long", "s3C20"), ("burst10k", "s3B10"), ("wheel50k_ndx", "s3N50"),
                                               ("cheap10k", "s3W10")]     # job 7: test_option_style_cheap10k.py
    env, argv = jobs[5]
    assert env == {"UFILE": "$NDX", "SCREEN": "--screen-preset ndx30"}
    assert argv[2] == "$B/bundle_jobNdx.json"
    assert " ".join(argv[3:]) == "--estimates-source fmp --initial-capital 50000 --equity-cap 50000"   # soft30
    assert all(e == {} for e, _ in jobs[:5])
    assert all("--estimates-source fmp" in " ".join(a) for _, a in jobs)


def test_the_chain_reads_the_av_store_and_guards_each_universe_on_it():
    code = _grid_code()
    assert "export OPTION_HISTORY_SOURCE=alphavantage" in code
    assert "thetadata" not in code and "option_universe_preflight" not in code     # no ThetaData check is left
    fn = code[code.index("av_complete() {"):code.index("STAGE2=")]
    assert "tools/download_av_option_chains.py" in fn and "--require-complete" in fn
    assert '--start 2020-01-02 --end "$AV_END"' in fn and 'AV_END="${AV_END:-2025-12-31}"' in code
    # jobs 1-5 (the stage2_jobs entries) run only behind the stage-2 list's check, job 6 behind the NASDAQ list's
    # check, each skipped (and said) otherwise
    jobs15 = code[code.index("stage2_jobs() {"):code.index("STAGE2=")]
    assert jobs15.index('"$1" L10 ') < jobs15.index('"$1" B10 ')
    g1 = code.index('if av_complete "$STAGE2" s3stage2; then')
    j1 = code.index("stage2_jobs run_job", g1)
    g6, j6 = code.index('elif av_complete "$NDX" s3N50'), code.index('bash "$JOB" wheel50k_ndx')
    assert code.count("stage2_jobs run_job") == 1 and code.index("STAGE2=") < g1
    assert g1 < j1 < code.index("else", j1) < code.index("SKIPPED", j1) < g6 < j6 < code.index("SKIPPED", j6)
    assert 'NDX="$REPO/tools/options_universe_nasdaq.txt"' in code
    extra = [x for x in (_TOOLS / "options_universe_nasdaq_av_extra.txt").read_text(encoding="utf-8").split("\n")
             if x and not x.startswith("#")]
    assert sorted(extra) == sorted(NO_OPTION_DATA)


def test_the_job_script_feeds_ufile_to_both_universe_flags_and_screen_replaces_the_cap_band():
    job = _JOB.read_text(encoding="utf-8")
    assert 'SCREEN="${SCREEN:---screener-cap-band large}"' in job          # default = every earlier job
    assert re.search(r'--screener-panel \S+ \$SCREEN \$\{WHEEL_ARGS\[@\]\+"\$\{WHEEL_ARGS\[@\]\}"\} \\', job)
    assert "--screener-cap-band large \\" not in job
    assert '--screener-universe-file "$UFILE"' in job and '--universe "$UNIVERSE"' in job
    assert '< "$UFILE"' in job and "s/#.*//" in job                          # comment lines never reach --universe
    assert "--initial-capital 20000.0" in job and "--equity-cap 20000" in job  # overridden by job 6's later flags
    assert 'OPTION_HISTORY_SOURCE="${OPTION_HISTORY_SOURCE:-thetadata}"' in job
    assert "--option-spread-model pow-2026-09-22" in job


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


_NEEDS_BASH = pytest.mark.skipif(_bash() is None, reason="no bash that can read the repository path")


def _run_job_script(tmp_path, args, env_extra=None, script=None, drop=("UFILE", "SCREEN", "OPTION_HISTORY_SOURCE")):
    """Run the job script with a stub interpreter; -> (returncode, optimize argv, BACKTEST_OPTIONS_STORE, stderr)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    out, store = tmp_path / "argv.txt", tmp_path / "store.txt"
    stub = tmp_path / "py.sh"
    stub.write_text('case "$1" in\n  -c) echo stub-not-a-key ;;\n  tools/refresh_fred_cache.py) exit 0 ;;\n'
                    '  *) printf "%s\\n" "$@" > "$ARGS_OUT"; printf "%s" "$BACKTEST_OPTIONS_STORE" > "$STORE_OUT" ;;\n'
                    'esac\n', newline="\n")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update({"REPO": _ROOT.as_posix(), "PY": f"bash {stub.as_posix()}", "BA2_HOME": tmp_path.as_posix(),
                "ARGS_OUT": out.as_posix(), "STORE_OUT": store.as_posix(), **(env_extra or {})})
    r = subprocess.run([_bash(), (script or _JOB).as_posix(), *args], env=env, capture_output=True, text=True,
                       timeout=120)
    argv = out.read_text().splitlines() if out.exists() else []
    return r.returncode, argv, (store.read_text() if store.exists() else None), r.stderr


def _last(argv, flag):
    return argv[len(argv) - 1 - argv[::-1].index(flag) + 1]


@_NEEDS_BASH
@pytest.mark.parametrize("job6", [True, False])
def test_the_job_script_really_emits_the_command(tmp_path, job6):
    """Job 6's environment and flags give the NASDAQ restriction, the ndx30 preset and $50k; without them the
    earlier recipe is unchanged."""
    args = ["wheel50k_ndx", "s3N50", "b.json"]
    extra = {}
    if job6:
        extra = {"UFILE": _UNIVERSE.as_posix(), "SCREEN": "--screen-preset ndx30"}
        args += ["--estimates-source", "fmp", "--initial-capital", "50000", "--equity-cap", "50000"]
    rc, argv, _, err = _run_job_script(tmp_path, args, extra)
    assert rc == 0, err
    universe = _last(argv, "--universe").split(",")
    if job6:
        assert len(universe) == len(set(universe)) == 201 and not [u for u in universe if "#" in u]
        assert _last(argv, "--screener-universe-file").endswith("tools/options_universe_nasdaq.txt")
        assert _last(argv, "--screen-preset") == "ndx30" and "--screener-cap-band" not in argv
        assert _last(argv, "--initial-capital") == "50000" and _last(argv, "--equity-cap") == "50000"
        assert _last(argv, "--estimates-source") == "fmp" and _last(argv, "--fitness") == "option_car_target_soft30"
    else:
        assert _last(argv, "--screener-cap-band") == "large" and "--screen-preset" not in argv
        assert _last(argv, "--screener-universe-file").endswith("tools/options_universe_stage2.txt")
        assert len(universe) == len([x for x in (_TOOLS / "options_universe_stage2.txt").read_text().split() if x])
    assert _last(argv, "--style") == "wheel50k_ndx" and _last(argv, "--seed-population") == "b.json"


#: The job script as it was before the option history source became a variable (commit 40f5ef57).
_PRE_AV_SHA = "40f5ef57"


@_NEEDS_BASH
@pytest.mark.parametrize("style, suffix", [("premium_stop", "s3P20"), ("long", "s2C")])
def test_the_default_thetadata_command_is_byte_identical_to_the_script_before_the_variable(tmp_path, style, suffix):
    try:
        old = subprocess.run(["git", "show", f"{_PRE_AV_SHA}:tools/option_style_job.sh"], cwd=_ROOT,
                             capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"commit {_PRE_AV_SHA} is not in this clone")
    old_script = tmp_path / "old" / "option_style_job.sh"
    old_script.parent.mkdir()
    old_script.write_bytes(old)
    args = [style, suffix, "b.json", "--estimates-source", "fmp"]
    home = {"BA2_HOME": (tmp_path / "home").as_posix()}           # one data home: the cache paths are compared too
    # WHEEL_GENES=0: the opt-out of the wheel screener genes (on by default since 2026-12-04) restores that command
    rc_new, new_argv, new_store, err = _run_job_script(tmp_path / "new", args, {**home, "WHEEL_GENES": "0"})
    rc_old, old_argv, old_store, err_old = _run_job_script(tmp_path / "old", args, home, script=old_script)
    assert rc_new == rc_old == 0, (err, err_old)
    assert new_argv == old_argv and new_store == old_store == "thetadata"
    assert _last(new_argv, "--options-store") == "thetadata" and "--option-history-source" not in new_argv
    assert _last(new_argv, "--name") == f"optm-DeterministicScorer-O_STYLE-{style}-{suffix}"


@_NEEDS_BASH
def test_every_chain_job_reads_the_av_store_and_names_it(tmp_path):
    """Each of the chain commands (seven since job 7), run through the job script with the chain's OPTION_HISTORY_SOURCE: the AV store
    and vendor flags, no thetadata anywhere, the -optalphavantage name and BACKTEST_OPTIONS_STORE=alphavantage. The
    wheel screener genes are on by default (-whl) except for the fixed screens of jobs 6-7 (SCREEN=--screen-preset)."""
    repl = {"$NDX": _UNIVERSE.as_posix(), "$B/": ""}
    jobs = _grid_jobs()
    assert len(jobs) == 7
    for n, (env, argv) in enumerate(jobs):
        env = {k: repl.get(v, v) for k, v in env.items()}
        argv = [a.replace("$B/", "") for a in argv]
        rc, got, store, err = _run_job_script(tmp_path / str(n), argv, {"OPTION_HISTORY_SOURCE": "alphavantage",
                                                                         "IV_MANIFEST": "c" * 64, **env})
        assert rc == 0, (argv[:2], err)
        assert store == "alphavantage", argv[:2]
        assert [t for t in got if "thetadata" in t] == [], argv[:2]
        assert _last(got, "--options-store") == "alphavantage" and _last(got, "--option-history-source") == "alphavantage"
        whl = "" if "--screen-preset" in env.get("SCREEN", "") else "-whl"
        assert _last(got, "--name") == f"optm-DeterministicScorer-O_STYLE-{argv[0]}-{argv[1]}-optalphavantage{whl}-iv"
        assert ("--screener-wheel-genes" in got) == (whl == "-whl"), argv[:2]
        # the AV store's iv-v1 gates (tests/test_option_style_iv_gates.py), on in every chain job
        assert _last(got, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1,iv-v1", argv[:2]
        assert _last(got, "--market-condition-manifest").endswith(",iv-v1=" + "c" * 64), argv[:2]
        assert _last(got, "--option-spread-model") == "pow-2026-09-22"


@_NEEDS_BASH
def test_an_unknown_option_history_source_is_refused(tmp_path):
    rc, argv, _, err = _run_job_script(tmp_path, ["mid", "x", "b.json"], {"OPTION_HISTORY_SOURCE": "theta"})
    assert rc == 2 and argv == [] and "OPTION_HISTORY_SOURCE" in err


def test_the_av_completeness_check_exits_3_until_every_session_is_recorded(tmp_path, monkeypatch, capsys):
    """tools/download_av_option_chains.py --require-complete, the chain's guard: read-only, no network, no key."""
    from datetime import date

    sys.path.insert(0, str(_TOOLS))
    import download_av_option_chains as D
    from ba2_providers.options.alphavantage import AvOptionStore

    root = tmp_path / "av"
    syms = tmp_path / "u.txt"
    syms.write_text("# header words\nAAA\nBBB\n")
    days = D.trading_days(date(2024, 6, 3), date(2024, 6, 5))
    assert len(days) == 3
    store = AvOptionStore(str(root))
    for d in days:
        store._append_ledger("AAA", {"d": d.isoformat(), "s": "ok", "rows": 0})
    store._append_ledger("BBB", {"d": days[0].isoformat(), "s": "ok", "rows": 0})
    argv = ["--symbols-file", str(syms), "--start", "2024-06-03", "--end", "2024-06-05", "--root", str(root),
            "--db", str(tmp_path / "t.db")]
    assert D.main(argv + ["--require-complete"]) == 3
    assert "BBB:2" in capsys.readouterr().err
    assert D.main(argv + ["--dry-run"]) == 0                    # the plain dry run still only reports
    for d in days[1:]:
        store._append_ledger("BBB", {"d": d.isoformat(), "s": "ok", "rows": 0})
    assert D.main(argv + ["--require-complete"]) == 0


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

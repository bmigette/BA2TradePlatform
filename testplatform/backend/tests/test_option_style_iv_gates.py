"""The implied-volatility gates (profile ``iv-v1``) in the option STYLE recipe, tools/option_style_job.sh.

Owner decision 2026-11-15: the IV30/RV20 and IV30/IV60 gates are searchable in the option reruns, which read the
Alpha Vantage option store (docs/plans/2026-11-15-option-iv-conditions.md). Pinned here, at the command level:

* an ``OPTION_HISTORY_SOURCE=alphavantage`` job runs the profiles ``ohlcv-v1,ta-structure-v1,iv-v1`` with the iv-v1
  manifest pinned next to the other two digests (per universe file, overridable by ``IV_MANIFEST``) and the name
  tag ``-iv``; ``IV_GATES=0`` is the command of before, byte for byte (the script at dev b698e4af);
* while the pinned digest is the placeholder ``PENDING_IV_V1_BUILD`` (the AV snapshot is not built yet) such a job
  is REFUSED (exit 2, nothing launched), never launched without the gates; so is a universe with no pinned digest,
  a malformed digest and an unknown ``IV_GATES`` value;
* the pinned manifest (2026-12-07) brings its chain-quality accept list ``tools/iv_quality_accept/<universe file>``
  (owner: accept all breaching names); ``IV_QUALITY_ACCEPT`` overrides it, ``none`` accepts nothing;
* a ThetaData job is unchanged; ``IV_GATES=1`` on it is refused;
* the profile and the manifest reach the walk-forward driver, every fold command and the deferred tests, and the
  profile (not the masked manifest) is part of the cell name. The out-of-sample re-run of an iv-gated style genome
  is pinned in tests/test_option_style_wf_oos_rerun_genes.py; the launcher's own iv checks in
  tests/test_launcher_iv_profile.py.
"""
from __future__ import annotations

import re
import subprocess

import pytest

from tests.test_option_style_walk_forward import (  # noqa: F401  (env is a fixture)
    PHASE_A, PLAIN_NAME, S, _argv, _cell, _flag, env, recipe,
)
from tests.test_option_style_wheel50k_ndx import (
    _JOB, _NEEDS_BASH, _ROOT, _TOOLS, _UNIVERSE, _last, _run_job_script,
)

MC_OHLCV = "f0fe573aa4c92ca0f3a6cb88553c085f43b6dfe93b4994ab6c0a8d21e5db337a"
MC_TA = "e2ff85f617671c4b5ff8fde1e0375ecf7a4424b13ed9a12918c69df7624d1be4"
IV = "c" * 64
IV2 = "d" * 64
PENDING = "PENDING_IV_V1_BUILD"
AV = {"OPTION_HISTORY_SOURCE": "alphavantage"}
_DROP = ("UFILE", "SCREEN", "OPTION_HISTORY_SOURCE", "IV_GATES", "IV_MANIFEST", "WHEEL_GENES", "IV_QUALITY_ACCEPT")
#: dev before the IV gates entered the recipe (its option_style_job.sh is the merge's, unchanged since).
_PRE_IV_SHA = "b698e4af"
_ARGS = ["premium_stop", "s3P20", "b.json", "--estimates-source", "fmp"]


def _run(tmp_path, args=_ARGS, env_extra=None, script=None):
    return _run_job_script(tmp_path, list(args), env_extra, script=script, drop=_DROP)


def _pins():
    """{universe file name: pinned iv-v1 digest} as written in the job script."""
    text = _JOB.read_text(encoding="utf-8")
    return dict(re.findall(r"^\s+(options_universe_\w+\.txt)\) IV_PINNED=(\S+) ;;", text, re.M))


# ------------------------------------------------------------ the AV job with the gates on
@_NEEDS_BASH
@pytest.mark.parametrize("gates", [{}, {"IV_GATES": "1"}])
def test_an_av_job_carries_the_third_profile_and_its_manifest(tmp_path, gates):
    rc, argv, store, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, **gates})
    assert rc == 0, err
    assert _last(argv, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1,iv-v1"
    assert _last(argv, "--market-condition-manifest") == f"ohlcv-v1={MC_OHLCV},ta-structure-v1={MC_TA},iv-v1={IV}"
    assert argv.count("--market-condition-profile") == argv.count("--market-condition-manifest") == 1
    assert _last(argv, "--name") == "optm-DeterministicScorer-O_STYLE-premium_stop-s3P20-optalphavantage-whl-iv"
    assert store == "alphavantage" and _last(argv, "--options-store") == "alphavantage"


@_NEEDS_BASH
def test_the_other_two_digests_still_follow_their_own_variables(tmp_path):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "MC_OHLCV": "a" * 64, "MC_TA": "b" * 64})
    assert rc == 0, err
    assert _last(argv, "--market-condition-manifest") == f"ohlcv-v1={'a' * 64},ta-structure-v1={'b' * 64},iv-v1={IV}"


@_NEEDS_BASH
@pytest.mark.parametrize("args,extra", [
    (_ARGS, {}),
    (["long10k", "s3L10", "b.json", "--fitness", "option_long_dd40_50", "--estimates-source", "fmp",
      "--initial-capital", "10000", "--equity-cap", "10000"], {}),
    (["wheel50k_ndx", "s3N50", "b.json", "--estimates-source", "fmp"],
     {"UFILE": _UNIVERSE.as_posix(), "SCREEN": "--screen-preset ndx30"}),
    (["long10k", "s3L10", "none", "--estimates-source", "fmp", "--walk-forward", "--wf-defer-last-test",
      "--wf-data-end", "2025-12-31"], {}),
])
def test_iv_gates_0_is_the_command_of_before_byte_for_byte(tmp_path, args, extra):
    try:
        old = subprocess.run(["git", "show", f"{_PRE_IV_SHA}:tools/option_style_job.sh"], cwd=_ROOT,
                             capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        pytest.fail(f"the reference commit {_PRE_IV_SHA} is not in this clone; byte identity cannot be checked: {e}")
    old_script = tmp_path / "old" / "option_style_job.sh"
    old_script.parent.mkdir(parents=True)
    old_script.write_bytes(old)
    home = {"BA2_HOME": (tmp_path / "home").as_posix(), **AV, **extra}
    rc_new, new, new_store, err = _run(tmp_path / "new", args, {**home, "IV_GATES": "0", "IV_MANIFEST": IV})
    rc_old, was, old_store, err_old = _run(tmp_path / "old", args, home, script=old_script)
    assert rc_new == rc_old == 0, (err, err_old)
    # (walk-forward mode names the stand-in interpreter, which lives in each run's own scratch directory)
    new = [a.replace((tmp_path / "new").as_posix(), "<run>") for a in new]
    was = [a.replace((tmp_path / "old").as_posix(), "<run>") for a in was]
    assert new == was and new_store == old_store == "alphavantage"
    assert "iv-v1" not in " ".join(new)


# ------------------------------------------------------------ refusals
@_NEEDS_BASH
def test_the_placeholder_digest_refuses_the_job_and_launches_nothing(tmp_path):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": PENDING})
    assert rc == 2 and argv == []
    assert "IV GATES REFUSED" in err and PENDING in err and "IV_GATES=0" in err


@_NEEDS_BASH
def test_the_walk_forward_preflight_sees_the_refusal(tmp_path):
    """The chain's walk-forward preflight (the job's own --dry-run) records a refusal it can grep ('REFUSED')."""
    rc, argv, _, err = _run(tmp_path, ["long10k", "s3L10", "none", "--estimates-source", "fmp", "--walk-forward",
                                       "--wf-defer-last-test", "--wf-data-end", "2025-12-31", "--dry-run"],
                            {**AV, "IV_MANIFEST": PENDING})
    assert rc == 2 and argv == [] and "REFUSED" in err


def test_each_universe_of_the_chain_has_a_pin_that_is_a_digest_or_the_placeholder():
    pins = _pins()
    assert set(pins) == {"options_universe_stage2.txt", "options_universe_nasdaq.txt", "options_universe_top100.txt"}
    for name, pin in pins.items():
        assert pin == PENDING or re.fullmatch(r"[0-9a-f]{64}", pin), (name, pin)
        assert (_TOOLS / name).is_file()


@_NEEDS_BASH
@pytest.mark.parametrize("ufile", ["options_universe_stage2.txt", "options_universe_nasdaq.txt",
                                   "options_universe_top100.txt"])
def test_the_default_digest_is_the_universes_pin(tmp_path, ufile):
    """Until the AV iv-v1 snapshot is built and pinned the default REFUSES; once pinned it is the job's manifest."""
    pin = _pins()[ufile]
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "UFILE": (_TOOLS / ufile).as_posix()})
    if pin == PENDING:
        assert rc == 2 and argv == [] and "IV GATES REFUSED" in err and ufile in err
    else:
        assert rc == 0, err
        assert _last(argv, "--market-condition-manifest").endswith(f",iv-v1={pin}")


@_NEEDS_BASH
def test_a_universe_without_a_pinned_digest_needs_iv_manifest(tmp_path):
    other = (_TOOLS / "options_universe_nasdaq_av_extra.txt").as_posix()
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "UFILE": other})
    assert rc == 2 and argv == [] and "no iv-v1 manifest is pinned" in err
    rc, argv, _, err = _run(tmp_path / "set", env_extra={**AV, "UFILE": other, "IV_MANIFEST": IV})
    assert rc == 0, err
    assert _last(argv, "--market-condition-manifest").endswith(f",iv-v1={IV}")


@_NEEDS_BASH
@pytest.mark.parametrize("bad", ["abc", "C" * 64, "c" * 63, "c" * 65, "iv-v1=" + "c" * 64])
def test_a_malformed_digest_is_refused(tmp_path, bad):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": bad})
    assert rc == 2 and argv == [] and "64-hex" in err


@_NEEDS_BASH
@pytest.mark.parametrize("value", ["2", "yes", " "])
def test_an_unknown_iv_gates_value_is_refused(tmp_path, value):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "IV_GATES": value})
    assert rc == 2 and argv == [] and "IV_GATES must be 0 or 1" in err


@_NEEDS_BASH
@pytest.mark.parametrize("var", ["IV_GATES", "WHEEL_GENES"])
def test_a_set_but_empty_switch_is_the_default(tmp_path, var):
    home = {"BA2_HOME": (tmp_path / "home").as_posix(), **AV, "IV_MANIFEST": IV}
    rc, unset, _, err = _run(tmp_path / "a", env_extra=home)
    rc_e, empty, _, err_e = _run(tmp_path / "b", env_extra={**home, var: ""})
    assert rc == rc_e == 0, (err, err_e)
    assert empty == unset and _last(empty, "--name").endswith("-whl-iv")


# ------------------------------------------------------------ chain-quality acceptances
@_NEEDS_BASH
def test_iv_quality_accept_reaches_the_optimize_command(tmp_path):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "IV_QUALITY_ACCEPT": "AAPL,BRK.B"})
    assert rc == 0, err
    assert argv.count("--iv-quality-accept") == 1 and _last(argv, "--iv-quality-accept") == "AAPL,BRK.B"
    # inside the recipe, before the operator's extra args (which still override last)
    assert argv.index("--iv-quality-accept") < argv.index("--estimates-source")


_ACCEPT_DIR = _TOOLS / "iv_quality_accept"


def _accept_list(ufile):
    return (_ACCEPT_DIR / ufile).read_text(encoding="utf-8").strip()


def test_each_pinned_universe_has_a_valid_accept_list():
    """Owner 2026-12-07 'accept all': the pinned manifest's chain-quality breaches are accepted by name."""
    for ufile, pin in _pins().items():
        if pin == PENDING:
            continue
        text = _accept_list(ufile)
        assert re.fullmatch(r"[A-Z0-9./-]+(,[A-Z0-9./-]+)*", text), ufile
        names = text.split(",")
        universe = {x.strip().upper() for x in (_TOOLS / ufile).read_text().splitlines()
                    if x.strip() and not x.startswith("#")}
        assert len(names) == len(set(names)) and set(names) <= universe, ufile


@_NEEDS_BASH
@pytest.mark.parametrize("ufile", ["options_universe_stage2.txt", "options_universe_nasdaq.txt",
                                   "options_universe_top100.txt"])
def test_the_pinned_manifest_brings_its_accept_list(tmp_path, ufile):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "UFILE": (_TOOLS / ufile).as_posix()})
    assert rc == 0, err
    assert argv.count("--iv-quality-accept") == 1 and _last(argv, "--iv-quality-accept") == _accept_list(ufile)


@_NEEDS_BASH
def test_the_accept_list_follows_the_operator(tmp_path):
    rc, argv, _, err = _run(tmp_path / "own", env_extra={**AV, "IV_QUALITY_ACCEPT": "AAPL"})
    assert rc == 0, err
    assert _last(argv, "--iv-quality-accept") == "AAPL"
    rc, argv, _, err = _run(tmp_path / "none", env_extra={**AV, "IV_QUALITY_ACCEPT": "none"})
    assert rc == 0, err
    assert "--iv-quality-accept" not in argv
    # a manifest other than the pin gets no default list (the list was measured on the pinned snapshot)
    rc, argv, _, err = _run(tmp_path / "other", env_extra={**AV, "IV_MANIFEST": IV})
    assert rc == 0, err
    assert "--iv-quality-accept" not in argv


@_NEEDS_BASH
@pytest.mark.parametrize("extra", [{"IV_GATES": "0"}, {"OPTION_HISTORY_SOURCE": "thetadata"}])
def test_iv_quality_accept_without_the_gates_is_refused(tmp_path, extra):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "IV_QUALITY_ACCEPT": "AAPL", **extra})
    assert rc == 2 and argv == [] and "IV_QUALITY_ACCEPT refused" in err


@_NEEDS_BASH
@pytest.mark.parametrize("bad", ["aapl", "AAPL, MSFT", ",AAPL", "AAPL,", "AAPL,,MSFT"])
def test_a_malformed_acceptance_list_is_refused(tmp_path, bad):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "IV_QUALITY_ACCEPT": bad})
    assert rc == 2 and argv == [] and "IV_QUALITY_ACCEPT must be" in err


@_NEEDS_BASH
def test_walk_forward_mode_hands_the_driver_the_acceptance(tmp_path):
    rc, argv, _, err = _run(tmp_path, ["long10k", "s3L10", "none", "--estimates-source", "fmp", "--walk-forward",
                                       "--wf-defer-last-test", "--wf-data-end", "2025-12-31"],
                            {**AV, "IV_MANIFEST": IV, "IV_QUALITY_ACCEPT": "AAPL"})
    assert rc == 0, err
    recipe_part = argv[argv.index("--") + 1:]
    assert _last(recipe_part, "--iv-quality-accept") == "AAPL"


# ------------------------------------------------------------ ThetaData
@_NEEDS_BASH
def test_a_thetadata_job_is_unchanged(tmp_path):
    home = {"BA2_HOME": (tmp_path / "home").as_posix()}           # one data home: the cache paths are compared too
    rc, plain, _, err = _run(tmp_path / "a", env_extra=home)
    rc0, off, _, err0 = _run(tmp_path / "b", env_extra={**home, "IV_GATES": "0"})
    assert rc == rc0 == 0, (err, err0)
    assert plain == off and _last(plain, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1"
    assert _last(plain, "--options-store") == "thetadata" and not _last(plain, "--name").endswith("-iv")


@_NEEDS_BASH
def test_iv_gates_1_on_a_thetadata_job_is_refused(tmp_path):
    rc, argv, _, err = _run(tmp_path, env_extra={"IV_GATES": "1", "IV_MANIFEST": IV})
    assert rc == 2 and argv == [] and "IV_GATES=1 refused" in err and "alphavantage" in err


# ------------------------------------------------------------ walk-forward
@_NEEDS_BASH
def test_walk_forward_mode_hands_the_driver_the_iv_recipe(tmp_path):
    rc, argv, _, err = _run(tmp_path, ["long10k", "s3L10", "none", "--estimates-source", "fmp", "--walk-forward",
                                       "--wf-defer-last-test", "--wf-data-end", "2025-12-31"],
                            {**AV, "IV_MANIFEST": IV})
    assert rc == 0, err
    assert argv[0] == "tools/run_option_style_wf.py"
    recipe_part = argv[argv.index("--") + 1:]
    assert _last(recipe_part, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1,iv-v1"
    assert _last(recipe_part, "--market-condition-manifest").endswith(f",iv-v1={IV}")


def _av_iv_recipe(iv=IV, accept=None):
    cmd = recipe(name=PLAIN_NAME + "-optalphavantage-whl-iv",
                 manifests=f"ohlcv-v1=aaaa,ta-structure-v1=bbbb,iv-v1={iv}")
    if accept:
        k = cmd.index("--market-condition-manifest") + 2
        cmd[k:k] = ["--iv-quality-accept", accept]
    cmd[cmd.index("--market-condition-profile") + 1] = "ohlcv-v1,ta-structure-v1,iv-v1"
    k = cmd.index("--options-store")
    cmd[k:k + 2] = ["--options-store", "alphavantage", "--option-history-source", "alphavantage"]
    return cmd


def test_every_fold_command_and_deferred_test_carries_the_iv_profile_and_manifest(env):
    assert S.main(_argv(env, *PHASE_A, cmd=_av_iv_recipe())) == 0
    folds = dict(env.fake.trained)
    assert len(folds) == 3
    for c in folds.values():
        assert _flag(c, "--market-condition-profile") == "ohlcv-v1,ta-structure-v1,iv-v1"
        assert _flag(c, "--market-condition-manifest") == f"ohlcv-v1=aaaa,ta-structure-v1=bbbb,iv-v1={IV}"
        assert _flag(c, "--options-store") == _flag(c, "--option-history-source") == "alphavantage"
    assert env.fake.data_args
    for d in env.fake.data_args:              # the deferred tests read the CURRENT command's manifests
        assert _flag(d, "--market-condition-manifest") == f"ohlcv-v1=aaaa,ta-structure-v1=bbbb,iv-v1={IV}"


def test_the_iv_profile_is_part_of_the_cell_name_and_its_deferred_manifest_is_not(env):
    with_iv = _cell(env, *PHASE_A, cmd=_av_iv_recipe()).name
    assert with_iv.startswith("optwf-DeterministicScorer-O_STYLE-long10k-s3L10-optalphavantage-whl-iv-d")
    # phase B passes its 2026 build of the snapshot: same cell
    assert _cell(env, *PHASE_A, cmd=_av_iv_recipe(IV2)).name == with_iv
    without = _av_iv_recipe()
    without[without.index("--market-condition-profile") + 1] = "ohlcv-v1,ta-structure-v1"
    without[without.index("--market-condition-manifest") + 1] = "ohlcv-v1=aaaa,ta-structure-v1=bbbb"
    assert _cell(env, *PHASE_A, cmd=without).name.rsplit("-d", 1)[1] != with_iv.rsplit("-d", 1)[1]


# ------------------------------------------------------------ the seeded chain jobs with iv-v1 on
#: (style, seed policy) of the seven chain jobs (tools/grid_option_small_accounts.sh).
CHAIN_POLICIES = [("long10k", "jobL10"), ("premium_stop", "jobPstop"), ("mid_share", "jobAshare"), ("long", "jobC"),
                  ("burst10k", "jobBurst"), ("wheel50k_ndx", "jobNdx"), ("cheap10k", "jobCheap")]


def _policy_bundle(L, strat, space, policy, iv_keys):
    """A bundle of ``policy`` whose stage-1 sources carry every gene of their member EXCEPT the iv-v1 ones (the real
    bundles: their sources ran before iv-v1, on ThetaData). The contributions are given already translated to the
    style's keys (``_style_translate_key`` is the identity in these tests); the shared genes come from the first one."""
    owned = L._style_owned_gene_keys(strat, space)
    value = {g: (d["choices"][0] if d["type"] == "choice" else d["min"]) for g, d in space.items()}
    shared = {g: v for g, v in value.items() if not any(g in keys for keys in owned.values())}
    inds = []
    for ind in policy["individuals"]:
        contributions = []
        for n, c in enumerate(ind["contributions"]):
            genes = {g: value[g] for g in owned[c["member"]] if g not in iv_keys}
            if n == ind.get("shared_from", 0):
                genes.update(shared)
            contributions.append({"member": c["member"], "genes": genes,
                                  "resolved": {"opt_id": 1, "pick": "best", "rank": None}})
        out = {"contributions": contributions, "shared_from": ind.get("shared_from", 0),
               "other_members": ind.get("other_members", "authored")}
        if "set" in ind:
            out["set"] = ind["set"]
        inds.append(out)
    return {"individuals": inds, "fill": dict(policy["fill"]), "out_of_range": policy.get("out_of_range", "clamp")}


@pytest.mark.parametrize("style,policy", CHAIN_POLICIES)
def test_a_seed_bundle_without_iv_genes_is_accepted_with_iv_v1_on(monkeypatch, capsys, style, policy):
    """The chain's bundles carry no iv gene. With iv-v1 on, a SEEDED member's iv gene comes from the policy's own fill
    (jobL10/jobC/jobBurst: cond:*-market-* off/authored) or, for the others, from the launcher's iv-v1 seed fill (gate
    OFF at its authored threshold); without that fill `--seed-check-only` refused jobPstop/jobAshare/jobNdx/jobCheap."""
    import json as _json

    from app.services.strategy_param_space import authored_genome
    from tests.style_fingerprint import build
    from tests.test_option_style_wheel50k_ndx import L, _STAGE2

    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1", "iv-v1"))
    monkeypatch.setattr(L, "_BENCHMARK_REGIME_GATES", True)
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    monkeypatch.setattr(L, "_style_translate_key", lambda g, *a, **k: g)
    p = _json.loads((_TOOLS / f"stage2_seed_policy.{policy}.json").read_text(encoding="utf-8"))
    assert p["style"] == style
    _, space = build(_STAGE2, style)
    iv = {k for k in space if "-market-ivrv:" in k or "-market-ivterm:" in k}
    assert iv                                                   # the profile really adds genes to this style
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, style)
    strat = L._build_strategy_style("O_STYLE")
    bundle = _policy_bundle(L, strat, space, p, iv)
    seeds, _ = L._assemble_seed_population(bundle, strat, space, "zero", 200)
    assert len(seeds) == len(p["individuals"])
    authored = authored_genome(strat, space, lattice_anchor="zero")
    owner = {g: m for m, keys in L._style_owned_gene_keys(strat, space).items() for g in keys}
    for seed, ind in zip(seeds, p["individuals"]):
        seeded = {c["member"] for c in ind["contributions"]}
        for k in iv:
            # a seeded member's gate starts OFF (the source was selected without it); an un-seeded member is authored
            want = "off" if (owner[k] in seeded and k.endswith(":mode")) else authored[k]
            assert seed[k] == want, (k, owner[k] in seeded)
    if not any("market" in pat for pat in p["fill"]):
        assert "seed iv-v1 fill" in capsys.readouterr().out


def test_the_iv_seed_fill_leaves_a_space_without_iv_genes_and_the_bundles_own_patterns_alone():
    from tests.test_option_style_wheel50k_ndx import L

    space = {"cond:o_lc-market-rv:mode": {"type": "choice", "choices": ["off", "below", "above"]},
             "cond:o_lc-market-ivrv:mode": {"type": "choice", "choices": ["off", "below", "above"]},
             "cond:o_lc-market-ivrv:value": {"type": "float", "min": 0.6, "max": 2.0, "step": 0.1}}
    assert L._iv_seed_fill({k: v for k, v in space.items() if "iv" not in k}, {"a": 1}) == {"a": 1}
    own = {"cond:*-market-*:mode": "above"}
    assert L._iv_seed_fill(space, own) == {**own, "cond:o_lc-market-ivrv:value": "$authored"}
    assert L._iv_seed_fill(space, {}) == {"cond:o_lc-market-ivrv:mode": "off",
                                          "cond:o_lc-market-ivrv:value": "$authored"}


@pytest.mark.parametrize("style,policy", [sp for sp in CHAIN_POLICIES if sp[1] in ("jobPstop", "jobAshare", "jobNdx",
                                                                                      "jobCheap")])
def test_without_the_iv_seed_fill_those_bundles_are_refused(monkeypatch, style, policy):
    """Why the launcher's iv-v1 seed fill exists: these policies have no cond:*-market-* fill, so a seeded member's iv
    gene had no source and `--seed-check-only` refused the bundle."""
    import json as _json

    from tests.style_fingerprint import build
    from tests.test_option_style_wheel50k_ndx import L, _STAGE2

    monkeypatch.setattr(L, "_MARKET_CONDITION_PROFILES", ("ohlcv-v1", "ta-structure-v1", "iv-v1"))
    monkeypatch.setattr(L, "_BENCHMARK_REGIME_GATES", True)
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    monkeypatch.setattr(L, "_style_translate_key", lambda g, *a, **k: g)
    monkeypatch.setattr(L, "_iv_seed_fill", lambda space, fill: fill)
    p = _json.loads((_TOOLS / f"stage2_seed_policy.{policy}.json").read_text(encoding="utf-8"))
    _, space = build(_STAGE2, style)
    iv = {k for k in space if "-market-ivrv:" in k or "-market-ivterm:" in k}
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, style)
    strat = L._build_strategy_style("O_STYLE")
    with pytest.raises(SystemExit, match="market-iv"):
        L._assemble_seed_population(_policy_bundle(L, strat, space, p, iv), strat, space, "zero", 200)


def test_every_fold_and_deferred_test_carries_the_acceptance(env):
    """The launcher judges chain quality per run window: each fold's training launch reads the acceptance from its
    own command and each deferred test from the current command (``_data_rebase_from_optimize_args``)."""
    assert S.main(_argv(env, *PHASE_A, cmd=_av_iv_recipe(accept="AAPL,MSFT"))) == 0
    for c in dict(env.fake.trained).values():
        assert _flag(c, "--iv-quality-accept") == "AAPL,MSFT"
    assert env.fake.data_args and all(_flag(d, "--iv-quality-accept") == "AAPL,MSFT" for d in env.fake.data_args)


def test_under_defer_the_acceptance_list_is_masked_in_the_cell_name(env):
    """Phase B's 2026 snapshot may need another list, like its manifests: same cell. Accepting at all still counts."""
    one = _cell(env, *PHASE_A, cmd=_av_iv_recipe(accept="AAPL")).name
    assert _cell(env, *PHASE_A, cmd=_av_iv_recipe(accept="AAPL,MSFT")).name == one
    assert _cell(env, *PHASE_A, cmd=_av_iv_recipe()).name != one

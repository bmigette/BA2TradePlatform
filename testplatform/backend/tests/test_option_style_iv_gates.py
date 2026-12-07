"""The implied-volatility gates (profile ``iv-v1``) in the option STYLE recipe, tools/option_style_job.sh.

Owner decision 2026-11-15: the IV30/RV20 and IV30/IV60 gates are searchable in the option reruns, which read the
Alpha Vantage option store (docs/plans/2026-11-15-option-iv-conditions.md). Pinned here, at the command level:

* an ``OPTION_HISTORY_SOURCE=alphavantage`` job runs the profiles ``ohlcv-v1,ta-structure-v1,iv-v1`` with the iv-v1
  manifest pinned next to the other two digests (per universe file, overridable by ``IV_MANIFEST``) and the name
  tag ``-iv``; ``IV_GATES=0`` is the command of before, byte for byte (the script at dev b698e4af);
* while the pinned digest is the placeholder ``PENDING_IV_V1_BUILD`` (the AV snapshot is not built yet) such a job
  is REFUSED (exit 2, nothing launched), never launched without the gates; so is a universe with no pinned digest,
  a malformed digest and an unknown ``IV_GATES`` value;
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
_DROP = ("UFILE", "SCREEN", "OPTION_HISTORY_SOURCE", "IV_GATES", "IV_MANIFEST", "WHEEL_GENES")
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
    assert set(pins) == {"options_universe_stage2.txt", "options_universe_nasdaq.txt"}
    for name, pin in pins.items():
        assert pin == PENDING or re.fullmatch(r"[0-9a-f]{64}", pin), (name, pin)
        assert (_TOOLS / name).is_file()


@_NEEDS_BASH
@pytest.mark.parametrize("ufile", ["options_universe_stage2.txt", "options_universe_nasdaq.txt"])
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
@pytest.mark.parametrize("value", ["2", "yes", ""])
def test_an_unknown_iv_gates_value_is_refused(tmp_path, value):
    rc, argv, _, err = _run(tmp_path, env_extra={**AV, "IV_MANIFEST": IV, "IV_GATES": value})
    assert rc == 2 and argv == [] and "IV_GATES must be 0 or 1" in err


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


def _av_iv_recipe(iv=IV):
    cmd = recipe(name=PLAIN_NAME + "-optalphavantage-whl-iv",
                 manifests=f"ohlcv-v1=aaaa,ta-structure-v1=bbbb,iv-v1={iv}")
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

"""``bash tools/option_style_job.sh ...``: the wheel / cash-secured-put screener genes (2026-12) in an option STYLE
job, plain or ``--walk-forward``.

Pinned: ON by default (owner 2026-12-04; unset = ``WHEEL_GENES=1``): ``--screener-wheel-genes`` is appended to the
optimize command and the job name tagged ``-whl``; ``WHEEL_GENES=0`` is the command of before (byte identity with
the imported reference: tests/test_option_style_walk_forward.py); a FIXED screen (``--screen-preset``, in SCREEN or
the extra args) SKIPS the genes under the default, said on stderr, and REFUSES an explicit ``WHEEL_GENES=1``; an
unknown value refuses; the walk-forward driver
receives the flag inside the recipe, accepts it, and the cell NAME (digest) differs with and without it, with
and without ``--wf-defer-last-test`` -- so a cell with the genes never resumes one without them."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_option_style_walk_forward import (  # noqa: E402,F401
    PHASE_A, S, _FAKE_PY, _git_bash, _job_script, _posix, _resolve, _ROOT, _run_script, env, recipe)

FLAG = "--screener-wheel-genes"
ARGS = ["long10k", "s3L10", "/g/b.json", "--estimates-source", "fmp"]


def _run_rc(tmp_path, args, extra_env):
    """(return code, stderr) of the real script with the stand-in interpreter (nothing runs)."""
    bash = _git_bash()
    if bash is None:
        pytest.skip("no bash")
    script = tmp_path / "job.sh"
    script.write_text(_job_script(), encoding="utf-8", newline="\n")
    fake = tmp_path / "fakepy"
    fake.write_text(_FAKE_PY, encoding="utf-8", newline="\n")
    env = dict(os.environ, REPO=_posix(_ROOT), PY=_posix(fake), BA2_HOME=_posix(tmp_path / "home"),
               REC=_posix(tmp_path / "rec"), **extra_env)
    out = subprocess.run([bash, _posix(script), *args], env=env, capture_output=True, text=True, timeout=120)
    return out.returncode, out.stderr


def _name(cmd):
    return cmd[cmd.index("--name") + 1]


# ------------------------------------------------------------------------------------------ the shell switch
def test_on_by_default_and_one_is_the_same_command(tmp_path):
    """Owner 2026-12-04: the genes are the DEFAULT; WHEEL_GENES=1 states it explicitly."""
    unset = _run_script(tmp_path, _job_script(), ARGS, {}, "a.sh")
    one = _run_script(tmp_path, _job_script(), ARGS, {"WHEEL_GENES": "1"}, "b.sh")
    assert unset == one and len(unset) == 1
    assert FLAG in unset[0] and _name(unset[0]).endswith("-whl")


def test_zero_is_the_opt_out_without_the_flag_or_the_tag(tmp_path):
    zero = _run_script(tmp_path, _job_script(), ARGS, {"WHEEL_GENES": "0"}, "z.sh")[0]
    assert FLAG not in zero and not _name(zero).endswith("-whl")


def test_on_appends_the_flag_and_tags_the_name(tmp_path):
    off = _run_script(tmp_path, _job_script(), ARGS, {"WHEEL_GENES": "0"}, "a.sh")[0]
    on = _run_script(tmp_path, _job_script(), ARGS, {}, "b.sh")[0]
    assert on.count(FLAG) == 1
    assert _name(on) == _name(off) + "-whl"
    # the flag sits in the recipe, BEFORE the operator's extra args (which still override last)
    assert on.index(FLAG) < on.index("--estimates-source")
    stripped = [t for t in on if t != FLAG]
    stripped[stripped.index("--name") + 1] = _name(off)
    assert stripped == off                                   # nothing else moves


def test_on_keeps_the_vendor_tag_before_the_wheel_tag(tmp_path):
    # an AV job also carries the iv-v1 gates by default (tests/test_option_style_iv_gates.py): their tag comes last
    on = _run_script(tmp_path, _job_script(), ARGS, {"OPTION_HISTORY_SOURCE": "alphavantage", "IV_MANIFEST": "c" * 64},
                     "c.sh")[0]
    assert _name(on).endswith("-optalphavantage-whl-iv")
    off = _run_script(tmp_path, _job_script(), ARGS, {"OPTION_HISTORY_SOURCE": "alphavantage", "IV_GATES": "0"},
                      "d.sh")[0]
    assert _name(off).endswith("-optalphavantage-whl")


@pytest.mark.parametrize("extra_env,args", [
    ({"SCREEN": "--screen-preset ndx30"}, ["wheel50k_ndx", "s3N50", "/g/b.json", "--seed-check-only"]),
    ({}, ["cheap10k", "s3W10", "/g/b.json", "--screen-preset", "cheap50"]),
])
def test_by_default_a_fixed_screen_skips_the_genes_and_says_so(tmp_path, extra_env, args):
    """A fixed screen has no screener genes: under the DEFAULT the chain's preset jobs (6 and 7) run exactly as with
    WHEEL_GENES=0, and the launch output says so on stderr (never silently)."""
    rc, err = _run_rc(tmp_path, args, extra_env)
    assert rc == 0 and "WHEEL GENES SKIPPED" in err and "--screen-preset" in err
    dflt = _run_script(tmp_path, _job_script(), args, extra_env, "d.sh")
    zero = _run_script(tmp_path, _job_script(), args, {**extra_env, "WHEEL_GENES": "0"}, "z.sh")
    assert dflt == zero and FLAG not in dflt[0] and not _name(dflt[0]).endswith("-whl")


def test_the_default_on_command_is_the_recipe_plus_the_flag(tmp_path):
    """The hand-written recipe (WHEEL_GENES=0 form) + the flag after the screen = the default command's flags."""
    got = _run_script(tmp_path, _job_script(), ["long10k", "s3L10", "/g/b.json"], {}, "r.sh")[0]
    mine = recipe(bundle="/g/b.json")[1:]
    k = mine.index("--screener-universe-file")
    mine = mine[:k] + [FLAG] + mine[k:]
    assert [t for t in got if t.startswith("--")] == [t for t in mine if t.startswith("--")]


@pytest.mark.parametrize("extra_env,args", [
    ({"WHEEL_GENES": "1", "SCREEN": "--screen-preset ndx30"}, ARGS),
    ({"WHEEL_GENES": "1"}, ARGS + ["--screen-preset", "cheap50"]),
])
def test_a_fixed_screen_refuses_the_switch_loudly(tmp_path, extra_env, args):
    rc, err = _run_rc(tmp_path, args, extra_env)
    assert rc == 2 and "--screen-preset" in err and "WHEEL_GENES" in err


def test_an_unknown_value_refuses(tmp_path):
    rc, err = _run_rc(tmp_path, ARGS, {"WHEEL_GENES": "yes"})
    assert rc == 2 and "WHEEL_GENES" in err


def test_walk_forward_hands_the_flag_to_the_driver_inside_the_recipe(tmp_path):
    wf = _run_script(tmp_path, _job_script(), ["long10k", "s3L10", "none", "--estimates-source", "fmp",
                                               "--walk-forward", *PHASE_A], {}, "w.sh")[0]
    k = wf.index("--")
    assert wf[0] == "tools/run_option_style_wf.py" and FLAG not in wf[:k] and wf[k + 1:].count(FLAG) == 1


# ------------------------------------------------------------------------------------------ the cell identity
@pytest.mark.parametrize("defer", [False, True])
def test_the_cell_name_differs_with_and_without_the_genes(env, defer):
    extra = PHASE_A if defer else ()
    off = S.style_cell_name(*_resolve(env, *extra))
    on = S.style_cell_name(*_resolve(env, *extra, cmd=recipe() + [FLAG]))
    assert off != on
    args, cmd = _resolve(env, *extra, cmd=recipe() + [FLAG])
    assert FLAG in S.wf_optimize_args(cmd)                    # every fold's optimize command carries it
    assert S.identity_config(S.wf_optimize_args(cmd))[FLAG] is True

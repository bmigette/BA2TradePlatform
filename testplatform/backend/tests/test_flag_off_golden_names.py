"""Without any of the goal2027 opt-in flags the capband driver's job names are byte-identical to the ones the code
BEFORE the goal2027 DS/SQM/explr/preset work produced (2a7c2192). The golden file was generated from that commit; a
changed name would resume or skip the wrong completed job."""
import os
import subprocess
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
_DRIVER = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(_HERE))), "tools", "run_screener_capband_matrix.py")
_GOLDEN = os.path.join(_HERE, "data", "golden_capband_names_pre_goal2027.txt")

_CASES = [
    "--name-suffix goal2027 --strategies S1,S2,S3",
    "--name-suffix goal2027-sizegene --search-sizing-mode --strategies S1,S6 --skip-experts FactorRanker",
    "--name-suffix x --strategies S2 --bands large,small --stress-spread-bps large=4,small=28",
]


def _names(args):
    r = subprocess.run([sys.executable, _DRIVER, *args.split(), "--dry-run"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-600:]
    return [ln.split()[1] for ln in r.stdout.splitlines() if ln.strip().startswith(("TODO", "DONE"))]


def _golden():
    out, cur = {}, None
    for ln in open(_GOLDEN, encoding="utf-8").read().splitlines():
        if ln.startswith("## "):
            cur = ln[3:]
            out[cur] = []
        elif ln.strip():
            out[cur].append(ln.strip())
    return out


def test_flag_off_names_are_the_pre_goal2027_names():
    golden = _golden()
    assert set(golden) == set(_CASES)
    for case in _CASES:
        got = _names(case)
        assert got == golden[case], case
        assert len(got) > 5


def _dry_run(args):
    r = subprocess.run([sys.executable, _DRIVER, *args.split(), "--dry-run"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-600:]
    return r.stdout


def test_band_lattice_min_renames_and_anchors_only_the_small_band():
    """--band-lattice-min: the small band (5e7..2e9 step 1e8, off the zero lattice) gets --lattice-anchor min and a new
    name; mid and large keep their argv and names."""
    args = "--name-suffix goal2027 --strategies S1 --bands large,mid,small --skip-experts FactorRanker"
    base, flagged = _names(args), _names(args + " --band-lattice-min")
    small = [n for n in base if n.startswith("scr-small-")]
    assert small and len(base) == len(flagged)
    for b, f in zip(base, flagged):
        assert (b == f) != b.startswith("scr-small-"), (b, f)
    out = _dry_run(args + " --band-lattice-min --print-commands")
    anchored = [ln for ln in out.splitlines() if "--lattice-anchor min" in ln]
    assert len(anchored) == len(small) and all("scr-small-" in ln for ln in anchored)


def test_band_lattice_tokens_follow_the_band_geometry():
    sys.path.insert(0, os.path.dirname(_DRIVER))
    import run_screener_capband_matrix as m
    on, off = SimpleNamespace(band_lattice_min=True), SimpleNamespace(band_lattice_min=False)
    assert m.band_lattice_tokens(on, "small") == ["--lattice-anchor", "min"]
    assert m.band_lattice_tokens(on, "mid") == [] and m.band_lattice_tokens(on, "large") == []
    assert m.band_lattice_tokens(on, "xl") == [] and m.band_lattice_tokens(on, "senate") == []
    assert m.band_lattice_tokens(off, "small") == []


def test_the_new_flags_change_the_names_they_apply_to_and_only_those():
    base = _names("--name-suffix goal2027-dsfw --strategies S1")
    flagged = _names("--name-suffix goal2027-dsfw --strategies S1 --search-ds-factor-weights")
    ds = [n for n in base if "DeterministicScorer" in n]
    ds_f = [n for n in flagged if "DeterministicScorer" in n]
    assert ds and ds != ds_f
    assert [n for n in base if "DeterministicScorer" not in n] == [n for n in flagged if "DeterministicScorer" not in n]

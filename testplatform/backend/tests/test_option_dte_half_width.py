"""The OPTIONAL per-action DTE window keys ``option_dte_half_width`` and ``option_dte_floor`` (fast_premium
lane, 2026-12-21).

``strategy_param_space._apply_option_dte`` decodes the ``option_dte`` gene (the window CENTRE) into
``[option_dte_min, option_dte_max]``. Its rule before these keys: half-width = max(authored half-width, 7),
min floored at 0. That rule cannot express a 1..7-day window. The two keys, when an action carries them,
replace the half-width and raise the floor; when ABSENT the decode is today's rule byte for byte -- proven
here against a frozen copy of the old function on a sweep, and on every option action of every existing
style (no existing style or authored row carries either key)."""
from __future__ import annotations

import copy
import itertools
import json
import os
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_STYLE_FILES = [_ROOT / "tools/option_styles.stage2.json", _ROOT / "tools/option_styles.candidates.json"]
_NEW_KEYS = ("option_dte_half_width", "option_dte_floor")


def _old_apply_option_dte(action, center_val):
    """FROZEN copy of the decode before the optional keys (dev bd559236). Never edit."""
    center = int(round(center_val))
    base_hw = 0
    try:
        bmin = action.get("option_dte_min")
        bmax = action.get("option_dte_max")
        if bmin is not None and bmax is not None and bmax > bmin:
            base_hw = int((bmax - bmin) // 2)
    except Exception:  # noqa: BLE001
        base_hw = 0
    hw = max(base_hw, 7)
    action["option_dte_min"] = max(0, center - hw)
    action["option_dte_max"] = center + hw


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _decode(action, centre):
    from app.services.strategy_param_space import _apply_option_dte
    a = copy.deepcopy(action)
    _apply_option_dte(a, centre)
    return a


# ------------------------------------------------------------ absent keys: today's rule exactly
def test_without_the_keys_the_decode_is_the_old_rule_on_a_sweep():
    windows = [(None, None), (25, 45), (20, 50), (15, 29), (7, 21), (5, 5), (30, 10), (0, 3), (10, 11),
               (365, 540), (25.0, 45.0)]
    for (lo, hi), centre in itertools.product(windows, [0, 1, 2, 3.4, 5, 7, 12.6, 20, 37, 240, 480]):
        action = {"action_type": "sell_cash_secured_put"}
        if lo is not None:
            action.update(option_dte_min=lo, option_dte_max=hi)
        want = copy.deepcopy(action)
        _old_apply_option_dte(want, centre)
        assert _decode(action, centre) == want, (lo, hi, centre)


def _style_names(path):
    return list(json.loads(path.read_text(encoding="utf-8"))["styles"])


def _option_actions(rules):
    from ba2_common.core.types import get_option_entry_action_values
    entries = set(get_option_entry_action_values())
    for rule in rules:
        for a in rule.get("actions") or []:
            if str(a.get("action_type") or a.get("action") or "") in entries and "option_dte_min" in a:
                yield rule["id"], a


@pytest.mark.parametrize("path,name", [(p, n) for p in _STYLE_FILES for n in _style_names(p)
                                       if n != "fast_premium"])
def test_every_existing_style_decodes_its_dte_windows_exactly_as_before(path, name):
    """No existing style action carries a new key, and for every option action of the style that has an
    ``option_dte`` gene (entries, and exit overlays such as the covered call), at every lattice level of
    that gene and one random in-band value, the decoded window is the old rule's."""
    from app.services.strategy_param_space import _gene_rule_id, decode_params

    strat, space = build(str(path), name)
    actions = list(_option_actions(strat.entry_rules)) + list(_option_actions(strat.exit_rules))
    assert actions, name
    for rid, a in actions:
        assert not set(_NEW_KEYS) & set(a), (name, rid)
    dte_genes = sorted(g for g in space if g.endswith(":option_dte"))
    assert dte_genes, name
    rng = random.Random(7)
    genome = {g: (d["choices"][0] if d["type"] == "choice" else d["min"]) for g, d in space.items()}
    for g in dte_genes:
        d = space[g]
        levels = [d["min"] + i * d["step"] for i in range(int(round((d["max"] - d["min"]) / d["step"])) + 1)]
        for level in levels + [rng.uniform(d["min"], d["max"])]:
            decoded = decode_params(strat, {**genome, g: level,
                                            **{k: 1 for k in space if k.endswith(":enabled")}})
            ns, rid, aidx = g.split(":")[0], g.split(":")[1], int(g.split(":")[2][1:])
            part = "entry_rules" if ns == "entry" else "exit_rules"
            by_id = {r["id"]: r for r in decoded[part]}
            pairs = [(by_id[src["id"]], src) for src in getattr(strat, part)
                     if _gene_rule_id(src) == rid and src["id"] in by_id]
            assert pairs, (name, g)
            for got, src in pairs:
                a_src, a_got = src["actions"][aidx], got["actions"][aidx]
                want = copy.deepcopy(a_src)
                _old_apply_option_dte(want, level)
                assert (a_got["option_dte_min"], a_got["option_dte_max"]) == \
                       (want["option_dte_min"], want["option_dte_max"]), (name, g, level)


def test_no_authored_option_row_carries_a_new_key():
    for key, row in L._OPTION_STRATS.items():
        assert not set(_NEW_KEYS) & set(row), key


# ------------------------------------------------------------ the keys when present
def test_the_half_width_replaces_the_seven_day_minimum():
    a = {"option_dte_min": 2, "option_dte_max": 6, "option_dte_half_width": 2}
    assert [(_decode(a, c)["option_dte_min"], _decode(a, c)["option_dte_max"]) for c in (2, 3, 4, 5)] == \
           [(0, 4), (1, 5), (2, 6), (3, 7)]


def test_the_floor_raises_the_window_start_and_never_crosses_the_end():
    a = {"option_dte_min": 2, "option_dte_max": 6, "option_dte_half_width": 2, "option_dte_floor": 2}
    assert [(_decode(a, c)["option_dte_min"], _decode(a, c)["option_dte_max"]) for c in (2, 3, 4, 5)] == \
           [(2, 4), (2, 5), (2, 6), (3, 7)]
    # the floor alone (old half-width rule) raises only the start
    b = {"option_dte_min": 15, "option_dte_max": 29, "option_dte_floor": 10}
    assert (_decode(b, 12)["option_dte_min"], _decode(b, 12)["option_dte_max"]) == (10, 19)
    # a centre whose whole window is under the floor collapses onto the floor, never inverts
    assert (_decode(a, 0)["option_dte_min"], _decode(a, 0)["option_dte_max"]) == (2, 2)


def test_the_keys_survive_the_decode_unchanged():
    a = {"option_dte_min": 2, "option_dte_max": 6, "option_dte_half_width": 2, "option_dte_floor": 2}
    out = _decode(a, 5)
    assert (out["option_dte_half_width"], out["option_dte_floor"]) == (2, 2)


# ------------------------------------------------------------ style action_overrides admit them
def _spec(overrides):
    return {"schema": 1, "styles": {"t": {"status": "draft", "price_cap_policy": "none", "members": [
        {"key": "O_CSP", "action_overrides": overrides}]}}}


def _write(tmp_path, spec):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(spec))
    return str(p)


_SHORT = {"option_dte_min": 2, "option_dte_max": 6, "option_dte_min_range": 2, "option_dte_max_range": 5,
          "option_dte_step": 1, "option_dte_half_width": 2, "option_dte_floor": 2}


def test_a_style_member_may_set_the_half_width_and_the_floor(tmp_path):
    from app.services.strategy_param_space import decode_params

    strat, space = build(_write(tmp_path, _spec(_SHORT)), "t")
    g = space["entry:o_csp-entry:a0:option_dte"]
    assert (g["min"], g["max"], g["step"]) == (2, 5, 1)
    base = {k: (d["choices"][0] if d["type"] == "choice" else d["min"]) for k, d in space.items()}
    seen = set()
    for c in (2, 3, 4, 5):
        dec = decode_params(strat, {**base, "entry:o_csp-entry:enabled": 1, "entry:o_csp-entry:a0:option_dte": c})
        a = dec["entry_rules"][0]["actions"][0]
        seen.add((a["option_dte_min"], a["option_dte_max"]))
    assert seen == {(2, 4), (2, 5), (2, 6), (3, 7)}


@pytest.mark.parametrize("bad,why", [
    ({"option_dte_half_width": 0}, "half_width must be >= 1"),
    ({"option_dte_half_width": 1.5}, "non-negative integer"),
    ({"option_dte_floor": -1}, "non-negative integer"),
    ({"option_dte_min": 2, "option_dte_max": 7}, "does not reproduce"),        # 2..7 is not 4 +/- 2
    ({"option_dte_floor": 9}, "does not reproduce"),                          # 2..6 starts below 9
    ({"option_dte_min_range": 0, "option_dte_floor": 3, "option_dte_min": 3, "option_dte_max": 6,
      "option_dte_max_range": 5}, "under the floor"),                         # centre 0: 0+2 < 3
])
def test_an_undecodable_or_inconsistent_short_window_is_refused(tmp_path, bad, why):
    with pytest.raises((ValueError, SystemExit), match=why):
        build(_write(tmp_path, _spec({**_SHORT, **bad})), "t")


def test_the_keys_on_an_action_that_does_not_search_its_dte_are_refused(tmp_path, monkeypatch):
    """O_CSP searches its DTE; strip the search flag and the keys would be inert."""
    row = copy.deepcopy(L._OPTION_STRATS["O_CSP"])
    row.pop("option_dte_optimize")
    monkeypatch.setitem(L._OPTION_STRATS, "O_CSP", row)
    with pytest.raises((ValueError, SystemExit), match="inert"):
        build(_write(tmp_path, _spec({"option_dte_half_width": 2, "option_dte_floor": 2})), "t")


# ------------------------------------------------------------ the inverse (authored_genome) and the shared rule
def _author_dte(action):
    from app.services.strategy_param_space import _author_action
    got = {}
    _author_action("entry", "r", 0, {"action_type": "sell_cash_secured_put", "option_dte_optimize": True,
                                     **action}, lambda k, v, loc: got.__setitem__(k, v))
    return got["entry:r:a0:option_dte"]


def test_the_inverse_reads_a_template_window_back_as_its_centre():
    assert _author_dte(_SHORT) == 4
    assert _decode(_SHORT, 4)["option_dte_min"] == 2 and _decode(_SHORT, 4)["option_dte_max"] == 6


def test_the_inverse_refuses_a_floor_clipped_decoded_window():
    """Centre 2 decodes to 2..4, whose midpoint 3 decodes to 2..5: a floor-clipped window does not invert to
    its centre. The inverse is for AUTHORED templates only; fed an already-decoded window it refuses."""
    decoded = _decode(_SHORT, 2)
    assert (decoded["option_dte_min"], decoded["option_dte_max"]) == (2, 4)
    with pytest.raises(ValueError, match="does not invert"):
        _author_dte(decoded)


def test_a_decoded_window_that_reproduces_still_inverts():
    # centre 3 is clipped too (2..5) but its midpoint is 3 again, so it reads back exactly
    for centre in (3, 4, 5):
        assert _author_dte(_decode(_SHORT, centre)) == centre


def test_without_the_keys_the_inverse_is_unchanged():
    old = {"option_dte_min": 30, "option_dte_max": 34, "option_dte_min_range": 20, "option_dte_max_range": 60,
           "option_dte_step": 5}
    assert _author_dte(old) == 32          # a narrow legacy window is widened by the decoder; never refused


def test_the_launcher_shape_check_uses_the_decode_half_width_rule(monkeypatch):
    """``_style_check_dte_shape`` takes the half-width from the decoder's own helper, not a copy of it."""
    import app.services.strategy_param_space as SPS
    seen = []
    real = SPS.option_dte_half_width

    def spy(action):
        seen.append(dict(action))
        return real(action)

    monkeypatch.setattr(SPS, "option_dte_half_width", spy)
    floor_only = {"option_dte_min": 15, "option_dte_max": 29, "option_dte_min_range": 12,
                  "option_dte_max_range": 22, "option_dte_step": 1, "option_dte_floor": 10}
    L._style_check_dte_shape("w", floor_only, 15, 29, 12, 22)
    # once inside the decode of the authored centre, once for the floor check (no private copy of the rule)
    assert len(seen) == 2 and all("option_dte_floor" in a for a in seen)

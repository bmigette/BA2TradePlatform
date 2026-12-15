"""Style member ``mandatory_exits``: a named exit rule that is ALWAYS on and has no on/off gene
(its threshold gene is still searched); the ``premium_stop`` style (premium + a mandatory
premium-based ``opt_sl`` for the four full-collateral put sellers); the seed policy / bundle /
seed assembly for it; and the deploy export of the stop.

Existing styles must come out EXACTLY as before: ``fixtures/style_fingerprints.json`` was generated
from the launcher before this capability existed (``tests/style_fingerprint.py``)."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402
from tests.style_fingerprint import build, fingerprint  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_STAGE2 = str(_ROOT / "tools/option_styles.stage2.json")
_GOLDEN = json.loads((Path(__file__).parent / "fixtures/style_fingerprints.json").read_text())
_POLICY_P = _ROOT / "tools/stage2_seed_policy.jobP.json"
_POLICY_PSTOP = _ROOT / "tools/stage2_seed_policy.jobPstop.json"
STOP_MEMBERS = ["O_WHEEL", "O_CSP", "O_RS", "O_JL"]


@pytest.fixture(autouse=True)
def _no_style_leaks(monkeypatch):
    monkeypatch.setattr(L, "_STYLE_ACTIVE", None)
    yield


def _spec(members, **kw):
    return {"schema": 1, "styles": {"t": {"status": "draft", "price_cap_policy": "none", "members": members,
                                          **kw}}}


def _write(tmp_path, spec):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(spec))
    return str(p)


def _built(tmp_path, members):
    return build(_write(tmp_path, _spec(members)), "t")


# ------------------------------------------------------------ existing styles are unchanged
_CSP_ROLL_RULE_IDS = {"csp_roll_up", "csp_roll_out", "csp_roll_out_tested"}
_CSP_ROLL_COND_IDS = {"roll_up_captured", "roll_up_dte", "roll_count", "roll_delta"}


def _without_csp_roll(path, name):
    """The style's fingerprint with the CSP roll additions (design 2026-12-15 csp-roll §9) taken
    out: its authored-off rules, the genes that only those rules emit, and their id-map entries.
    Everything else must hash to the golden -- so the roll ADDS to a style and changes nothing."""
    from tests.style_fingerprint import _sha
    try:
        strat, space = build(path, name)
    finally:
        L._STYLE_ACTIVE = None
    exits = [r for r in strat.exit_rules
             if not any(r["id"].endswith(f"-{rid}") for rid in _CSP_ROLL_RULE_IDS)]
    roll_genes = {g for g in space
                  if any(f"-{c}:" in g for c in _CSP_ROLL_COND_IDS)
                  or any(f"-{rid}:" in g for rid in _CSP_ROLL_RULE_IDS)}
    kept = {g: v for g, v in space.items() if g not in roll_genes}
    id_maps = {member: {part: {k: v for k, v in table.items()
                               if k not in (_CSP_ROLL_RULE_IDS | _CSP_ROLL_COND_IDS)}
                        for part, table in maps.items()}
               for member, maps in strat.style_id_maps.items()}
    return ({"entry_rules": _sha(strat.entry_rules), "exit_rules": _sha(exits),
             "id_maps": _sha(id_maps), "space": _sha(kept), "n_genes": len(kept)},
            len(strat.exit_rules) - len(exits), len(roll_genes))


@pytest.mark.parametrize("key", sorted(_GOLDEN))
def test_existing_styles_build_exactly_as_before(key):
    """Byte-identical, except that a style holding O_CSP / O_WHEEL gains the CSP roll's three
    authored-off rules and eight genes per member (decoded with their toggles absent or 0 they are
    dropped, test_csp_roll_genes.py). The golden is the PRE-roll file, untouched."""
    rel, name = key.split("::")
    reduced, n_rules, n_genes = _without_csp_roll(str(_ROOT / rel), name)
    assert reduced == _GOLDEN[key]
    members = {m["key"] for m in json.loads((_ROOT / rel).read_text())["styles"][name]["members"]}
    n_roll_members = len(members & {"O_CSP", "O_WHEEL"})
    assert (n_rules, n_genes) == (3 * n_roll_members, 8 * n_roll_members)


# ------------------------------------------------------------ the config capability
def test_a_mandatory_rule_has_no_toggle_gene_but_keeps_its_threshold_gene(tmp_path):
    _, base = _built(tmp_path, [{"key": "O_CSP"}])
    strat, space = _built(tmp_path, [{"key": "O_CSP", "mandatory_exits": ["opt_sl"]}])
    assert "exit:o_csp-opt_sl:enabled" in base
    assert "exit:o_csp-opt_sl:enabled" not in space
    assert space["cond:o_csp-sl:value"] == base["cond:o_csp-sl:value"]
    band = space["cond:o_csp-sl:value"]
    assert (band["min"], band["max"], band["step"]) == (-200, -50, 25)
    assert set(base) - set(space) == {"exit:o_csp-opt_sl:enabled"}
    rule = next(r for r in strat.exit_rules if r["id"] == "o_csp-opt_sl")
    assert not rule.get("toggle_optimize") and not rule.get("toggleOptimize")
    assert rule.get("enabled") is not False
    assert "exit:o_csp-opt_tp:enabled" in space      # the other rules keep their toggles


def test_every_decoded_genome_keeps_the_mandatory_rule(tmp_path):
    from app.services.strategy_param_space import decode_params

    strat, space = _built(tmp_path, [{"key": "O_CSP", "mandatory_exits": ["opt_sl"]}])
    for pick in ("min", "max"):
        genome = {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}
        ids = [r["id"] for r in decode_params(strat, genome)["exit_rules"]]
        assert "o_csp-opt_sl" in ids, (pick, ids)
    genome = {g: (d["choices"][0] if d["type"] == "choice" else d["min"]) for g, d in space.items()}
    assert "o_csp-opt_tp" not in [r["id"] for r in decode_params(strat, genome)["exit_rules"]]


@pytest.mark.parametrize("bad, text", [
    ("opt_sl", "must be a list"),
    ([], "non-empty"),
    ([1], "string"),
    (["opt_sl", "opt_sl"], "twice"),
])
def test_the_field_shape_is_refused_loudly(tmp_path, bad, text):
    with pytest.raises(ValueError, match=text):
        L._load_style_spec(_write(tmp_path, _spec([{"key": "O_CSP", "mandatory_exits": bad}])), "t")


@pytest.mark.parametrize("member, rule, text", [
    ("O_CSP", "no_such_rule", "no_such_rule"),          # unknown rule id
    ("O_LC", "opt_sl", "opt_sl"),                        # a rule this (debit) member does not have
    ("O_WHEEL", "cc_guard", "no on/off gene"),           # present, but nothing to make mandatory
    ("O_CSP", "o_csp-opt_sl", "o_csp-opt_sl"),           # the namespaced id is not the member's own id
])
def test_an_unusable_rule_is_refused_at_build_naming_style_member_and_rule(tmp_path, member, rule, text):
    L._STYLE_ACTIVE = L._load_style_spec(
        _write(tmp_path, _spec([{"key": member, "mandatory_exits": [rule]}])), "t")
    with pytest.raises(ValueError) as e:
        L._build_strategy_style("O_STYLE")
    msg = str(e.value)
    assert text in msg and member in msg and "'t'" in msg and "mandatory_exits" in msg


def test_an_unknown_member_is_refused_by_the_existing_member_check(tmp_path):
    with pytest.raises(ValueError, match="O_NOPE"):
        L._load_style_spec(_write(tmp_path, _spec([{"key": "O_NOPE", "mandatory_exits": ["opt_sl"]}])), "t")


def test_a_mandatory_entry_has_no_toggle_gene_but_keeps_its_gates(tmp_path):
    _, base = _built(tmp_path, [{"key": "O_CSP"}])
    strat, space = _built(tmp_path, [{"key": "O_CSP", "mandatory_entry": True}])
    assert set(base) - set(space) == {"entry:o_csp-entry:enabled"}
    assert not set(space) - set(base)


@pytest.mark.parametrize("val", [False, 1, "yes"])
def test_mandatory_entry_must_be_true(tmp_path, val):
    with pytest.raises(ValueError, match="mandatory_entry must be true"):
        L._load_style_spec(_write(tmp_path, _spec([{"key": "O_CSP", "mandatory_entry": val}])), "t")


_RISK = {"risk_manager_mode": "classic_options",
         "fixed": {"max_concurrent_structures": 20, "undefined_risk_max_pct": 100},
         "genes": {"max_deployment_pct": {"min": 30, "max": 100, "step": 10},
                   "circuit_breaker_pct": {"min": 20, "max": 50, "step": 10},
                   "max_notional_leverage": {"min": 1, "max": 5, "step": 1}}}


def test_a_member_share_band_overrides_the_style_band_and_opts_in_alone(tmp_path):
    members = [{"key": "O_CSP", "structure_share": {"min": 30, "max": 60, "step": 10}}, {"key": "O_BULLPS"}]
    _, space = build(_write(tmp_path, _spec(members, risk=_RISK)), "t")
    assert space["cond:o_csp-structure_share:value"]["min"] == 30
    assert "cond:o_bullps-structure_share:value" not in space
    _, space = build(_write(tmp_path, _spec(members, risk=_RISK,
                                            structure_share={"min": 10, "max": 50, "step": 10})), "t")
    csp, bull = space["cond:o_csp-structure_share:value"], space["cond:o_bullps-structure_share:value"]
    assert (csp["min"], csp["max"]) == (30, 60)
    assert (bull["min"], bull["max"]) == (10, 50)


@pytest.mark.parametrize("band, text", [
    ({"min": 0, "max": 60, "step": 10}, "0 < min"),
    ({"min": 30, "max": 60}, "exactly"),
    ({"min": 60, "max": 30, "step": 10}, "0 < min"),
    ({"min": 30, "max": 40, "step": 20}, "single value"),
    ("40", "must be an object"),
])
def test_a_bad_member_share_band_is_refused(tmp_path, band, text):
    with pytest.raises(ValueError, match=text):
        L._load_style_spec(_write(tmp_path, _spec([{"key": "O_CSP", "structure_share": band}], risk=_RISK)), "t")


def test_a_member_share_needs_the_risk_block(tmp_path):
    band = {"min": 30, "max": 60, "step": 10}
    for key in ("O_CSP", "O_CC"):
        with pytest.raises(ValueError, match="risk block"):
            L._load_style_spec(_write(tmp_path, _spec([{"key": key, "structure_share": band}])), "t")


def test_a_stock_entry_member_may_carry_its_own_share_band(tmp_path):
    """O_CC / O_PP enter by buying shares: the cap is enforced where the stock is sized (see
    TradeRiskManagement), and the rule-time leaf is the cheap pre-check, last in the entry rule."""
    band = {"min": 10, "max": 60, "step": 10}
    strat, space = build(_write(tmp_path, _spec(
        [{"key": "O_CC", "structure_share": band}, {"key": "O_CSP"}], risk=_RISK)), "t")
    assert (space["cond:o_cc-structure_share:value"]["min"], space["cond:o_cc-structure_share:value"]["max"]) == (10, 60)
    assert "cond:o_csp-structure_share:value" not in space
    rule = next(r for r in strat.entry_rules if r["id"].startswith("o_cc-"))
    assert _fields(rule)[-1] == "structure_share"
    buys = [a for a in rule["actions"] if a.get("action_type") == "buy"]
    assert buys and all(a["entry_tag"] == L._STYLE_MEMBER_TAGS["O_CC"] and a["lot_size"] == 100 for a in buys)


def test_a_style_level_band_never_reaches_a_stock_entry_member(tmp_path):
    """Only a member's OWN band caps a stock-entry member; the style-level band keeps its meaning
    (option members), so existing styles holding O_CC / O_PP are unchanged."""
    _, space = build(_write(tmp_path, _spec([{"key": "O_CC"}, {"key": "O_CSP"}], risk=_RISK,
                                            structure_share={"min": 10, "max": 60, "step": 10})), "t")
    assert "cond:o_csp-structure_share:value" in space
    assert "cond:o_cc-structure_share:value" not in space


# ------------------------------------------------------------ the premium_stop style
def _style(name):
    return json.loads(Path(_STAGE2).read_text())["styles"][name]


def test_premium_stop_is_premium_plus_the_three_guarantees():
    premium, stop = _style("premium"), _style("premium_stop")
    assert stop["status"] == "draft"
    assert stop["structure_share"] == {"min": 10, "max": 60, "step": 10}
    for field in ("price_cap_policy", "risk"):
        assert stop[field] == premium[field]
    assert [m["key"] for m in stop["members"]] == [m["key"] for m in premium["members"]]
    for sm, pm in zip(stop["members"], premium["members"]):
        sm = dict(sm)
        mandatory = sm.pop("mandatory_exits", None)
        entry = sm.pop("mandatory_entry", None)
        share = sm.pop("structure_share", None)
        assert sm == pm, pm["key"]
        assert mandatory == (["opt_sl"] if pm["key"] in STOP_MEMBERS else None), pm["key"]
        assert entry == (True if pm["key"] == "O_WHEEL" else None), pm["key"]
        want_share = {"O_WHEEL": {"min": 30, "max": 60, "step": 10},
                      "O_CC": {"min": 10, "max": 60, "step": 10},
                      "O_PP": {"min": 10, "max": 60, "step": 10}}.get(pm["key"])
        assert share == want_share, pm["key"]


def test_premium_is_byte_identical_to_the_committed_text():
    import subprocess

    old = subprocess.run(["git", "show", "6acca14d:tools/option_styles.stage2.json"], cwd=_ROOT,
                         capture_output=True, check=True).stdout.decode("utf-8")
    new = Path(_STAGE2).read_text(encoding="utf-8")

    def block(t, nxt):
        a = t.index('    "premium": {')
        return t[a:t.index(nxt, a)]
    assert block(old, '    "long": {') == block(new, '    "premium_stop": {')
    assert new.index('    "premium_stop": {') < new.index('    "long": {')


def test_premium_stop_gene_space_difference_to_premium():
    _, prem = build(_STAGE2, "premium")
    strat, stop = build(_STAGE2, "premium_stop")
    # Both styles hold O_WHEEL + O_CSP, so the CSP roll's 2 x 8 genes (2026-12-15) are in both
    # and cancel out of the difference; only the absolute counts moved by 16.
    gone = {f"exit:{m.lower()}-opt_sl:enabled" for m in STOP_MEMBERS} | {"entry:o_wheel-o_csp-entry:enabled"}
    new = {f"cond:{m}-structure_share:value"
           for m in ("o_wheel", "o_csp", "o_bullps", "o_jl", "o_rs", "o_ic", "o_cc", "o_pp")}
    assert set(prem) - set(stop) == gone
    assert set(stop) - set(prem) == new
    assert (len(prem), len(stop)) == (243 + 16, 246 + 16)
    for m in STOP_MEMBERS:
        assert f"cond:{m.lower()}-sl:value" in stop
    assert "exit:o_bullps-opt_sl:enabled" in stop and "exit:o_ic-opt_sl:enabled" in stop
    assert "entry:o_csp-entry:enabled" in stop            # the other members keep their entry toggles
    for k in new:
        want = (30, 60, 10) if "wheel" in k else (10, 60, 10)
        assert (stop[k]["min"], stop[k]["max"], stop[k]["step"]) == want, k
    # the share leaf is the LAST leaf of each member's entry rule, the wheel's entry has no toggle
    wheel = next(r for r in strat.entry_rules if r["id"] == "o_wheel-o_csp-entry")
    assert not wheel.get("toggle_optimize") and not wheel.get("toggleOptimize")
    assert _fields(wheel)[-1] == "structure_share"


def test_the_wheel_entry_survives_every_decoded_genome():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "premium_stop")
    for pick in ("min", "max"):
        genome = {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}
        ids = [r["id"] for r in decode_params(strat, genome)["entry_rules"]]
        assert "o_wheel-o_csp-entry" in ids, pick
    genome = {g: (d["choices"][0] if d["type"] == "choice" else d["min"]) for g, d in space.items()}
    assert "o_csp-entry" not in [r["id"] for r in decode_params(strat, genome)["entry_rules"]]


def test_premium_stop_every_decoded_genome_keeps_the_four_stops():
    from app.services.strategy_param_space import decode_params

    strat, space = build(_STAGE2, "premium_stop")
    for pick in ("min", "max"):
        genome = {g: (d["choices"][0] if d["type"] == "choice" else d[pick]) for g, d in space.items()}
        ids = [r["id"] for r in decode_params(strat, genome)["exit_rules"]]
        for m in STOP_MEMBERS:
            assert f"{m.lower()}-opt_sl" in ids, (pick, m)


def test_the_stock_members_share_leaf_reaches_the_buy_action_as_a_cap():
    """Engine-level: the built O_CC / O_PP entry rule, converted exactly as the backtest seeds / the deploy
    exports it, gives the evaluator a BUY carrying the member tag AND a structure_share '<' trigger,
    from which ``_rule_share_cap_pct`` reads the cap the sizing pass keeps (the leaf's authored value is
    the loosest: the band's max)."""
    from types import SimpleNamespace

    from ba2_common.core.rules_convert import trade_rules_to_live_export
    from ba2_common.core.TradeActionEvaluator import _rule_share_cap_pct

    strat, _ = build(_STAGE2, "premium_stop")
    for member in ("O_CC", "O_PP"):
        rules = [r for r in strat.entry_rules if r["id"].startswith(member.lower() + "-")]
        assert rules, member
        live = trade_rules_to_live_export(entry_rules=rules)["rulesets"][0]["rules"]
        for rule in live:
            buy = next(a for a in rule["actions"].values() if a["action_type"] == "buy")
            assert buy["entry_tag"] == L._STYLE_MEMBER_TAGS[member] and buy["lot_size"] == 100
            share = [t for t in rule["triggers"].values() if t["event_type"] == "structure_share"]
            assert len(share) == 1 and share[0]["operator"] == "<", rule["triggers"]
            assert _rule_share_cap_pct(SimpleNamespace(triggers=rule["triggers"])) == 60.0


# ------------------------------------------------------------ the wheel's rule order
def _fields(rule):
    out = []

    def walk(n):
        if "field" in n:
            out.append(n["field"])
        for c in n.get("conditions") or []:
            walk(c)
    walk(rule["conditions"])
    return out


def test_the_wheels_stop_sits_behind_both_stock_phase_halts_and_is_tag_scoped():
    strat, _ = build(_STAGE2, "premium_stop")
    ids = [r["id"] for r in strat.exit_rules if r["id"].startswith("o_wheel-")]
    assert ids[:4] == ["o_wheel-cc_dte", "o_wheel-cc_guard", "o_wheel-cc_sell", "o_wheel-wheel_stock_guard"]
    assert ids.index("o_wheel-opt_sl") > ids.index("o_wheel-wheel_stock_guard")
    by_id = {r["id"]: r for r in strat.exit_rules}
    for rid, field in (("o_wheel-cc_guard", "has_covered_call"), ("o_wheel-wheel_stock_guard", "has_assigned_shares")):
        r = by_id[rid]
        assert [a["action_type"] for a in r["actions"]] == ["stop_processing"]
        assert not r.get("continue_processing")
        assert _fields(r)[0] == field
    stop = by_id["o_wheel-opt_sl"]
    assert [a["action_type"] for a in stop["actions"]] == ["close_option"]
    assert stop["actions"][0].get("close_target") != "covered_call"
    assert _fields(stop) == ["profit_loss_percent", "entry_tag"]


# ------------------------------------------------------------ seed policy / bundle
def _bundle_tool():
    spec = importlib.util.spec_from_file_location("bsb_mand", str(_ROOT / "tools/build_style_seed_bundle.py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["bsb_mand"] = m
    spec.loader.exec_module(m)
    return m


def test_the_pstop_policy_is_jobP_with_the_stop_forced_on_for_the_four_members():
    p, q = json.loads(_POLICY_P.read_text()), json.loads(_POLICY_PSTOP.read_text())
    assert q["style"] == "premium_stop" and p["style"] == "premium"
    assert q["schema"] == p["schema"] and q["out_of_range"] == p["out_of_range"]
    assert q["fill"] == {**p["fill"], "cond:*-structure_share:value": 60}
    assert len(q["individuals"]) == len(p["individuals"]) == 32
    forced = {"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": -100}
    for pi, qi in zip(p["individuals"], q["individuals"]):
        assert len(pi["contributions"]) == len(qi["contributions"])
        for pc, qc in zip(pi["contributions"], qi["contributions"]):
            qc = dict(qc)
            m = qc.pop("mandatory", None)
            assert qc == pc
            assert m == ([forced] if pc["member"] in STOP_MEMBERS else None), pc["member"]
        has_wheel = any(c["member"] == "O_WHEEL" for c in pi["contributions"])
        want_set = dict(pi["set"]) if "set" in pi else {}
        if not has_wheel:                       # the always-on wheel stays at its tightest share
            want_set["cond:o_wheel-structure_share:value"] = 30
        assert (qi["set"] if "set" in qi else {}) == want_set
        assert ({k: v for k, v in qi.items() if k not in ("contributions", "set")}
                == {k: v for k, v in pi.items() if k not in ("contributions", "set")})


def _mini_db(tmp_path, params_by_id):
    import sqlite3
    db = tmp_path / "m.db"
    c = sqlite3.connect(db)
    c.execute("create table strategy_optimizations (id integer primary key, name text, status text, "
              "parameter_ranges text, best_params text, best_fitness real, all_results text, optimization_config text)")
    for oid, params in params_by_id.items():
        space = {k: {"type": "int"} for k in params}
        c.execute("insert into strategy_optimizations values (?,?,?,?,?,1.0,?,?)",
                  (oid, f"o{oid}", "completed", json.dumps(space), json.dumps(params), "[]", "{}"))
    c.commit()
    c.close()
    return db


def _pol(mandatory):
    c = {"member": "O_CSP", "source": {"opt_id": 1, "pick": "best"}}
    if mandatory is not None:
        c["mandatory"] = mandatory
    return {"schema": 1, "style": "premium_stop", "out_of_range": "clamp", "fill": {},
            "individuals": [{"contributions": [c], "shared_from": 0, "other_members": "off"}]}


_M = [{"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": -100}]


def test_bundle_keeps_the_sources_threshold_when_its_stop_was_on_and_drops_the_toggle(tmp_path):
    T = _bundle_tool()
    db = _mini_db(tmp_path, {1: {"exit:opt_sl:enabled": 1, "cond:sl:value": -150}})
    c = T.build_bundle(_pol(_M), str(db))["individuals"][0]["contributions"][0]
    assert c["genes"] == {"cond:sl:value": -150}
    assert c["resolved"]["mandatory"] == [{"toggle": "exit:opt_sl:enabled", "was_on": True, "value": -150}]


def test_bundle_uses_the_off_value_when_the_sources_stop_was_off(tmp_path):
    T = _bundle_tool()
    db = _mini_db(tmp_path, {1: {"exit:opt_sl:enabled": 0, "cond:sl:value": -50}})
    c = T.build_bundle(_pol(_M), str(db))["individuals"][0]["contributions"][0]
    assert c["genes"] == {"cond:sl:value": -100}
    assert c["resolved"]["mandatory"] == [{"toggle": "exit:opt_sl:enabled", "was_on": False, "value": -100}]


@pytest.mark.parametrize("genes", [{"cond:sl:value": -50}, {"exit:opt_sl:enabled": 1}])
def test_bundle_refuses_a_mandatory_entry_the_source_genome_cannot_answer(tmp_path, genes):
    T = _bundle_tool()
    db = _mini_db(tmp_path, {1: genes})
    with pytest.raises(T.Refused, match="mandatory"):
        T.build_bundle(_pol(_M), str(db))


@pytest.mark.parametrize("bad", [
    [], [{"toggle": "exit:opt_sl:enabled"}],
    [{"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": "x"}],
    [{"toggle": "exit:opt_sl:enabled", "value": "cond:sl:value", "off_value": -1, "x": 1}]])
def test_policy_validation_refuses_a_malformed_mandatory(bad):
    T = _bundle_tool()
    with pytest.raises(T.Refused, match="mandatory"):
        T.validate_policy(_pol(bad))


def _assemble(contrib_genes, *, member="O_CSP", style="premium_stop"):
    _, space = build(_STAGE2, style)
    L._STYLE_ACTIVE = L._load_style_spec(_STAGE2, style)
    strat = L._build_strategy_style("O_STYLE")
    # every gene the contribution does not carry is filled with its minimum / first choice
    fill = {k: (d["choices"][0] if d["type"] == "choice" else d["min"]) for k, d in space.items()}
    bundle = {"style": style, "out_of_range": "clamp", "fill": fill,
              "individuals": [{"contributions": [{"member": member, "genes": contrib_genes,
                                                   "resolved": {"opt_id": 1, "pick": "best", "rank": None}}],
                               "shared_from": 0, "other_members": "off"}]}
    return L._assemble_seed_population(bundle, strat, space, "zero", 10)


def _stop_genes(stop_on, sl):
    return {"exit:opt_sl:enabled": 1 if stop_on else 0, "cond:sl:value": sl}


def test_assembly_drops_a_stage1_stop_toggle_that_is_on_and_reports_it():
    seeds, prov = _assemble(_stop_genes(True, -150))
    assert seeds[0]["cond:o_csp-sl:value"] == -150
    assert "exit:o_csp-opt_sl:enabled" not in seeds[0]
    assert prov[0]["dropped_mandatory"] == ["O_CSP:exit:opt_sl:enabled"]


def test_assembly_refuses_a_stage1_stop_toggle_that_is_off_naming_the_remedy():
    with pytest.raises(SystemExit) as e:
        _assemble(_stop_genes(False, -150))
    msg = str(e.value)
    assert "seed #0" in msg and "O_CSP" in msg and "opt_sl" in msg and "mandatory" in msg


def test_assembly_on_a_style_without_mandatory_rules_is_unchanged():
    seeds, prov = _assemble(_stop_genes(False, -150), style="premium")
    assert seeds[0]["exit:o_csp-opt_sl:enabled"] == 0
    assert prov[0]["dropped_mandatory"] == []


# ------------------------------------------------------------ deploy export
def test_a_premium_stop_backtest_exports_the_stop_rule_enabled():
    from datetime import datetime

    from app.api.backtests import _derive_export_payload
    from app.models.backtest import Backtest
    from app.models.database import Base, SessionLocal, engine
    from app.services.strategy_param_space import decode_params

    Base.metadata.create_all(bind=engine)
    strat, space = build(_STAGE2, "premium_stop")
    genome = {g: (d["choices"][0] if d["type"] == "choice" else d["min"]) for g, d in space.items()}
    out = decode_params(strat, genome)           # every toggle at 0: the harshest case for the stop
    db = SessionLocal()
    try:
        bt = Backtest(id=1, name="x", expert_name="DeterministicScorer", engine_type="daily",
                      initial_capital=20000.0, start_date=datetime(2024, 1, 1), end_date=datetime(2024, 6, 1),
                      strategy_params={"entryRules": out["entry_rules"], "exitRules": out["exit_rules"]})
        payload = _derive_export_payload(bt, "ruleset", db)
    finally:
        db.rollback()
        db.close()
    by_id = {r["id"]: r for r in payload["exit_rules"]}
    for m in STOP_MEMBERS:
        r = by_id[f"{m.lower()}-opt_sl"]
        assert r.get("enabled") is not False
        assert [a["action_type"] for a in r["actions"]] == ["close_option"]
        assert not r.get("toggle_optimize") and not r.get("toggleOptimize")
        leaf = next(c for c in r["conditions"]["conditions"] if c["field"] == "profit_loss_percent")
        assert (leaf.get("comparison") or leaf.get("op")) == "<"


# ------------------------------------------------------------ mid_share (mid + a share cap on every member)
_POLICY_A = _ROOT / "tools/stage2_seed_policy.jobA.json"
_POLICY_ASHARE = _ROOT / "tools/stage2_seed_policy.jobAshare.json"
MID_MEMBERS = ["O_STRG", "O_STRD", "O_BULLCS", "O_BF", "O_LC"]


def test_mid_share_is_mid_plus_a_style_level_share_band():
    mid, ms = _style("mid"), _style("mid_share")
    assert ms["status"] == "draft"
    assert ms["structure_share"] == {"min": 10, "max": 60, "step": 10}
    assert "structure_share" not in mid
    for field in ("price_cap_policy", "risk", "members"):
        assert ms[field] == mid[field], field


def test_mid_is_byte_identical_to_the_committed_text():
    import subprocess

    old = subprocess.run(["git", "show", "6acca14d:tools/option_styles.stage2.json"], cwd=_ROOT,
                         capture_output=True, check=True).stdout.decode("utf-8")
    new = Path(_STAGE2).read_text(encoding="utf-8")

    def block(t, nxt):
        a = t.index('    "mid": {')
        return t[a:t.index(nxt, a)]
    assert block(old, '    "premium": {') == block(new, '    "mid_share": {')


def test_mid_share_adds_exactly_one_share_gene_per_member_including_the_joint_members():
    _, mid = build(_STAGE2, "mid")
    strat, ms = build(_STAGE2, "mid_share")
    assert set(ms) - set(mid) == {f"cond:{m.lower()}-structure_share:value" for m in MID_MEMBERS}
    assert not set(mid) - set(ms)
    assert (len(mid), len(ms)) == (145, 150)
    for k in set(ms) - set(mid):
        assert (ms[k]["min"], ms[k]["max"], ms[k]["step"]) == (10, 60, 10), k
    # every entry rule of every member -- the joint members O_STRG / O_STRD have a hold and a
    # low_confidence rule -- ends in the share leaf and its action carries the member tag the
    # condition reads (entry_tag_of_actions refuses disagreeing tags)
    by_member = {}
    for r in strat.entry_rules:
        member = next(m for m in MID_MEMBERS if r["id"].startswith(m.lower() + "-"))
        assert _fields(r)[-1] == "structure_share", r["id"]
        tags = {a["option_entry_tag"] for a in r["actions"]}
        assert tags == {L._STYLE_MEMBER_TAGS[member]}, r["id"]
        by_member.setdefault(member, []).append(r["id"])
    assert set(by_member) == set(MID_MEMBERS)
    assert len(by_member["O_STRG"]) == len(by_member["O_STRD"]) == 2


def test_the_ashare_policy_is_jobA_with_the_share_genes_filled_at_60():
    p, q = json.loads(_POLICY_A.read_text()), json.loads(_POLICY_ASHARE.read_text())
    assert (p["style"], q["style"]) == ("mid", "mid_share")
    assert q["fill"] == {**p["fill"], "cond:*-structure_share:value": 60}
    assert q["individuals"] == p["individuals"] and len(q["individuals"]) == 24
    assert {k: v for k, v in q.items() if k not in ("style", "fill", "note")} == \
        {k: v for k, v in p.items() if k not in ("style", "fill", "note", "individuals")} | {"individuals": p["individuals"]}


def test_premium_stop_and_mid_share_are_fingerprinted_as_new_entries():
    for name in ("mid_share", "premium_stop"):
        assert f"tools/option_styles.stage2.json::{name}" in _GOLDEN


def test_the_pstop_fill_glob_seeds_every_share_gene_including_cc_and_pp_at_the_loosest_60():
    from fnmatch import fnmatch

    _, space = build(_STAGE2, "premium_stop")
    fill = json.loads(_POLICY_PSTOP.read_text())["fill"]
    glob, value = "cond:*-structure_share:value", fill["cond:*-structure_share:value"]
    hit = {k for k in space if fnmatch(k, glob)}
    assert hit == {f"cond:{m}-structure_share:value"
                   for m in ("o_wheel", "o_csp", "o_bullps", "o_jl", "o_rs", "o_ic", "o_cc", "o_pp")}
    assert value == 60 and all(space[k]["min"] <= value <= space[k]["max"] for k in hit)

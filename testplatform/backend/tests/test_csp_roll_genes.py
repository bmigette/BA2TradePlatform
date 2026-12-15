"""CSP roll genes and rules (design docs/plans/2026-12-15-csp-roll-design.md §9).

BACKWARD COMPATIBILITY is the first half of this file: the roll rules are authored OFF with the
existing toggle convention, and a toggle gene that is absent (a genome that predates it) or 0 (its
authored value) drops them,
so the DECODED ruleset is byte-identical to the template without the roll rules -- i.e. to what
the launcher built before this change. The second half proves the rules are reachable, ordered
before every close, scoped to the put phase of the wheel, and namespaced per member in a style.
"""
from __future__ import annotations

import copy

import pytest

from tests.test_option_grid_foundations import _launcher, _space

ROLL_RULE_IDS = ["csp_roll_up", "csp_roll_out", "csp_roll_out_tested"]
OUT_TOGGLE, UP_TOGGLE = "exit:csp_roll_out:enabled", "exit:csp_roll_up:enabled"
NEW_GENES = {
    OUT_TOGGLE, UP_TOGGLE,
    "exit:csp_roll_out:a0:option_roll_min_credit_pct",
    "exit:csp_roll_up:a0:option_roll_min_credit_pct",
    "cond:roll_delta:value",
    "cond:roll_up_captured:value",
    "cond:roll_up_dte:value",
    "cond:roll_count:value",
}


#: off / out / up / both, spelled as the two toggle genes.
MODES = {"off": (0, 0), "out": (1, 0), "up": (0, 1), "both": (1, 1)}


def _mode(mode, prefix=""):
    out, up = MODES[mode]
    return {f"exit:{prefix}csp_roll_out:enabled": out, f"exit:{prefix}csp_roll_up:enabled": up}


def _build(m, kind):
    return m._build_strategy(kind, f"g-{kind}", "FMPRating")


def _without_roll_template(m, kind, monkeypatch):
    monkeypatch.setattr(m, "_csp_roll_rules", lambda k: [])
    return _build(m, kind)


def _decode(strategy, genome):
    from app.services.strategy_param_space import decode_params
    return decode_params(strategy, genome)


def _authored(strategy):
    from app.services.strategy_param_space import authored_genome, collect_param_space
    return authored_genome(strategy, collect_param_space(strategy))


# ============================================================ backward compatibility
@pytest.mark.parametrize("kind", ["O_CSP", "O_WHEEL"])
def test_the_new_genes_are_exactly_eight_and_nothing_else_moved(kind, monkeypatch):
    m = _launcher()
    with_roll = set(_space(m, kind))
    m2 = _launcher()
    monkeypatch.setattr(m2, "_csp_roll_rules", lambda k: [])
    before = set(_space(m2, kind))
    assert with_roll - before == NEW_GENES
    assert before <= with_roll


@pytest.mark.parametrize("kind", ["O_CSP", "O_WHEEL"])
def test_a_genome_without_the_roll_genes_decodes_byte_identical_to_before(kind, monkeypatch):
    m = _launcher()
    strategy = _build(m, kind)
    genome = _authored(strategy)
    assert (genome[OUT_TOGGLE], genome[UP_TOGGLE]) == (0, 0)
    old_genome = {k: v for k, v in genome.items() if k not in NEW_GENES}

    m2 = _launcher()
    before = _without_roll_template(m2, kind, monkeypatch)
    expected = _decode(before, old_genome)
    # the OLD genome on the NEW template, and the authored (toggles off) genome on the new template
    for g in (old_genome, genome):
        got = _decode(strategy, g)
        assert got["exit_rules"] == expected["exit_rules"]
        assert got["entry_rules"] == expected["entry_rules"]


@pytest.mark.parametrize("kind", ["O_LC", "O_BULLPS", "O_IC", "O_PMCC", "O_CC", "OS1"])
def test_no_other_key_gains_a_roll_rule_or_gene(kind):
    m = _launcher()
    space = _space(m, kind)
    assert not NEW_GENES & set(space)
    ids = {r.get("id") for r in _build(m, kind).exit_rules}
    assert not ids & set(ROLL_RULE_IDS)


def test_an_undecoded_template_never_runs_a_roll_rule():
    """The fail-closed half: a Strategy used WITHOUT decode (an unsearched run seeded straight
    from the template) drops the authored-off roll rules in the shared live conversion."""
    from ba2_common.core.rules_convert import live_actions_from_trade_rule
    m = _launcher()
    for rule in _build(m, "O_CSP").exit_rules:
        if rule.get("id") in ROLL_RULE_IDS:
            assert not live_actions_from_trade_rule(rule)


# ============================================================ the rules themselves
@pytest.mark.parametrize("mode, kept", [
    ("off", []),
    ("out", ["csp_roll_out", "csp_roll_out_tested"]),
    ("up", ["csp_roll_up"]),
    ("both", ROLL_RULE_IDS),
])
def test_the_two_toggles_select_the_roll_rules(mode, kept):
    m = _launcher()
    strategy = _build(m, "O_CSP")
    genome = dict(_authored(strategy), **_mode(mode))
    rules = _decode(strategy, genome)["exit_rules"]
    ids = [r["id"] for r in rules]
    assert [i for i in ids if i in ROLL_RULE_IDS] == kept
    for r in rules:
        assert "gene_rule_id" not in r
        if r["id"] in ROLL_RULE_IDS:
            assert "enabled" not in r and r["continue_processing"] is True


def test_the_roll_rules_come_before_every_close_and_carry_their_genes():
    m = _launcher()
    strategy = _build(m, "O_CSP")
    genome = dict(_authored(strategy), **_mode("both"), **{
        "exit:csp_roll_out:a0:option_roll_min_credit_pct": 25.0,
        "exit:csp_roll_up:a0:option_roll_min_credit_pct": 30.0,
        "cond:roll_count:value": 2, "cond:dte:value": 15, "cond:roll_delta:value": 0.6,
        "cond:roll_up_captured:value": 70, "cond:roll_up_dte:value": 21})
    rules = _decode(strategy, genome)["exit_rules"]
    ids = [r["id"] for r in rules]
    assert ids[:3] == ROLL_RULE_IDS
    assert ids.index("opt_dte") > 2 and ids.index("opt_tp") > 2
    by_id = {r["id"]: r for r in rules}
    # the two out rules share the out floor (gene_rule_id), the up rule has its own
    for rid, floor in (("csp_roll_up", 30.0), ("csp_roll_out", 25.0), ("csp_roll_out_tested", 25.0)):
        (action,) = by_id[rid]["actions"]
        assert action["option_roll_min_credit_pct"] == floor
        assert action["option_roll_max_count"] == 3      # the action's hard cap: authored
    leaves = {(rid, leaf["field"]): (leaf["op"], leaf["value"])
              for rid in ROLL_RULE_IDS for leaf in by_id[rid]["conditions"]["conditions"]}
    assert leaves[("csp_roll_up", "credit_decayed_pct")] == (">=", 70)
    assert leaves[("csp_roll_up", "days_to_expiry")] == (">=", 21)
    assert leaves[("csp_roll_out", "days_to_expiry")] == ("<=", 15)
    assert leaves[("csp_roll_out_tested", "short_leg_delta")] == (">=", 0.6)
    for rid in ROLL_RULE_IDS:
        assert leaves[(rid, "option_roll_count")] == ("<=", 2)   # at most 3 rolls
    # the out roll's DTE IS opt_dte's gene: roll at N DTE, close at N DTE if refused
    opt_dte = by_id["opt_dte"]["conditions"]["conditions"][0]
    assert (opt_dte["id"], opt_dte["value"]) == ("dte", 15)


def test_the_roll_rules_map_to_live_actions_with_their_credit_floor_and_cap():
    from ba2_common.core.rules_convert import live_actions_from_trade_rule
    m = _launcher()
    strategy = _build(m, "O_CSP")
    genome = dict(_authored(strategy), **_mode("both"), **{
        "exit:csp_roll_out:a0:option_roll_min_credit_pct": 15.0,
        "exit:csp_roll_up:a0:option_roll_min_credit_pct": 15.0})
    rules = {r["id"]: r for r in _decode(strategy, genome)["exit_rules"]}
    for rid, at in (("csp_roll_up", "roll_short_put_up"),
                    ("csp_roll_out", "roll_short_put_out"),
                    ("csp_roll_out_tested", "roll_short_put_out")):
        acts = live_actions_from_trade_rule(rules[rid])
        assert [a["action_type"] for a in acts.values()] == [at]
        assert [a["roll_min_credit_pct"] for a in acts.values()] == [15.0]
        assert [a["roll_max_count"] for a in acts.values()] == [3]


def test_the_wheel_rolls_only_its_put_phase():
    """The roll rules sit AFTER the wheel's stock guard, so the assigned-stock phase (and its
    covered call) never reaches them; the action itself also refuses a non-CSP transaction."""
    m = _launcher()
    strategy = _build(m, "O_WHEEL")
    genome = dict(_authored(strategy), **_mode("both"))
    ids = [r["id"] for r in _decode(strategy, genome)["exit_rules"]]
    guard = next(i for i, r in enumerate(ids) if "stock_guard" in r)
    assert ids.index("cc_sell") < guard < ids.index("csp_roll_up")
    assert ids.index("csp_roll_out_tested") < ids.index("opt_tp")


def test_the_credit_floor_band_cannot_reach_zero():
    from app.services.strategy_param_space import collect_param_space
    m = _launcher()
    strategy = _build(m, "O_CSP")
    space = collect_param_space(strategy)
    for kind in ("out", "up"):
        assert space[f"exit:csp_roll_{kind}:a0:option_roll_min_credit_pct"]["min"] > 0
    bad = copy.deepcopy(strategy)
    for r in bad.exit_rules:
        for a in r.get("actions") or []:
            if "option_roll_min_credit_pct_min" in a:
                a["option_roll_min_credit_pct_min"] = 0.0
    with pytest.raises(ValueError, match="must be > 0"):
        collect_param_space(bad)


# ============================================================ memo key
def test_genes_of_unselected_roll_rules_leave_the_memo_key():
    from app.services.strategy_param_space import neutralise_csp_roll_genes
    base = {"exit:csp_roll_out:a0:option_roll_min_credit_pct": 10.0,
            "exit:csp_roll_up:a0:option_roll_min_credit_pct": 10.0,
            "cond:roll_delta:value": 0.5, "cond:roll_up_captured:value": 50,
            "cond:roll_up_dte:value": 14, "cond:roll_count:value": 2, "cond:dte:value": 21,
            "exit:opt_dte:enabled": 0}
    assert neutralise_csp_roll_genes(dict(base, **_mode("off"))) == dict(
        _mode("off"), **{"cond:dte:value": 21, "exit:opt_dte:enabled": 0})
    out = neutralise_csp_roll_genes(dict(base, **_mode("out")))
    assert "cond:roll_up_captured:value" not in out and "cond:roll_delta:value" in out
    assert "exit:csp_roll_up:a0:option_roll_min_credit_pct" not in out
    assert "exit:csp_roll_out:a0:option_roll_min_credit_pct" in out and "cond:roll_count:value" in out
    up = neutralise_csp_roll_genes(dict(base, **_mode("up")))
    assert "cond:roll_delta:value" not in up and "cond:roll_up_dte:value" in up
    both = dict(base, **_mode("both"))
    assert neutralise_csp_roll_genes(both) is both
    plain = {"cond:dte:value": 21, "exit:opt_dte:enabled": 1}
    assert neutralise_csp_roll_genes(plain) is plain
    # a style member's roll is keyed by its prefix, and only its own genes go
    styled = {"exit:o_csp-csp_roll_out:enabled": 0, "exit:o_csp-csp_roll_up:enabled": 1,
              "cond:o_csp-roll_delta:value": 0.5, "cond:o_wheel-roll_delta:value": 0.5,
              "exit:o_wheel-csp_roll_out:enabled": 1, "exit:o_wheel-csp_roll_up:enabled": 1}
    assert set(styled) - set(neutralise_csp_roll_genes(styled)) == {"cond:o_csp-roll_delta:value"}


# ============================================================ style
def test_a_style_namespaces_each_members_roll_and_translates_its_seed():
    from tests.test_option_style_ga_neutral import _STAGE2
    from app.services.strategy_param_space import collect_param_space
    m = _launcher()
    m._STYLE_ACTIVE = m._load_style_spec(_STAGE2, "premium")
    try:
        s = m._build_strategy_style("O_STYLE")
    finally:
        m._STYLE_ACTIVE = None
    space = collect_param_space(s)
    for member in ("o_csp", "o_wheel"):
        for gene in (OUT_TOGGLE, UP_TOGGLE, "exit:csp_roll_out:a0:option_roll_min_credit_pct"):
            want = gene.replace("exit:", f"exit:{member}-")
            assert want in space
            assert m._style_translate_key(gene, s.style_id_maps[member.upper()],
                                          member.upper(), space) == want
        assert f"cond:{member}-roll_count:value" in space
        tested = next(r for r in s.exit_rules if r["id"] == f"{member}-csp_roll_out_tested")
        assert tested["gene_rule_id"] == f"{member}-csp_roll_out"
    assert OUT_TOGGLE not in space and UP_TOGGLE not in space


@pytest.mark.parametrize("style_name", ["premium", "wheel50k_ndx", "cheap10k"])
def test_a_style_genome_without_the_roll_genes_decodes_byte_identical_to_before(style_name,
                                                                                monkeypatch):
    from tests.test_option_style_ga_neutral import _STAGE2

    def build(m):
        m._STYLE_ACTIVE = m._load_style_spec(_STAGE2, style_name)
        try:
            return m._build_strategy_style("O_STYLE")
        finally:
            m._STYLE_ACTIVE = None

    m = _launcher()
    now = build(m)
    genome = _authored(now)
    m2 = _launcher()
    monkeypatch.setattr(m2, "_csp_roll_rules", lambda k: [])
    before = build(m2)
    old_genome = {k: v for k, v in genome.items()
                  if "csp_roll" not in k and "-roll_" not in k}
    expected = _decode(before, old_genome)
    for g in (old_genome, genome):
        got = _decode(now, g)
        assert got["exit_rules"] == expected["exit_rules"]
        assert got["entry_rules"] == expected["entry_rules"]


def test_the_deploy_export_carries_the_kept_roll_rules_and_no_gene_marker():
    import json

    from ba2_common.core.rules_convert import trade_rules_to_live_export
    m = _launcher()
    strategy = _build(m, "O_CSP")
    for mode, present in (("both", True), ("off", False)):
        genome = dict(_authored(strategy), **_mode(mode))
        txt = json.dumps(trade_rules_to_live_export(_decode(strategy, genome)["exit_rules"]),
                         default=str)
        assert ("roll_short_put_out" in txt) is present
        assert ("roll_min_credit_pct" in txt) is present
        assert ("roll_max_count" in txt) is present
        assert "gene_rule_id" not in txt and "toggle_optimize" not in txt

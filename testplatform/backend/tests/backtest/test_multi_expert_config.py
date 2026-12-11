"""Multi-expert run-config builder (plan Task 9; design docs/plans/2026-12-10-multi-expert-backtest-design.md).

``build_run_config`` merges the resolved members into ONE ``run_daily_backtest`` config: run facts from the spec,
data sources that every member must agree on, unions for data preparation, and each member's own rules/schedule in
its ``multi_expert`` block. A ONE-member run passes the member's config through unchanged (strict parity)."""
import copy
from pathlib import Path

import pytest

from tests.backtest.test_multi_expert_resolver_row import _cfg
from tests.backtest.test_multi_expert_spec import _spec

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def _members(*cfgs, uses_options=None, live=None):
    from app.services.backtest.multi_expert import ResolvedMember, parse_spec
    spec = parse_spec(_spec())
    out = []
    for i, (m, cfg) in enumerate(zip(spec.members, cfgs)):
        cfg = dict(cfg)
        cfg["account_settings"] = {k: v for k, v in cfg["account_settings"].items() if k != "equity_cap"}
        out.append(ResolvedMember(spec=m, class_name=cfg["experts"][0]["class"], config=cfg,
                                  symbols=tuple(cfg["enabled_instruments"]),
                                  uses_options=bool(uses_options and uses_options[i]),
                                  live=(live[i] if live else None)))
    return spec, out


def test_two_members_merge_into_one_run_with_member_blocks():
    from app.services.backtest.multi_expert import build_run_config
    a = _cfg(run_schedule_override={"days": {"monday": True}, "times": ["10:00"]}, entry_rules=[{"id": "a"}])
    b = _cfg(enabled_instruments=["NVDA"], warmup_days=300, experts=[{"class": "FactorRanker", "settings": {}}])
    spec, members = _members(a, b)
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["enabled_instruments"] == ["AAPL", "MSFT", "NVDA"] and cfg["warmup_days"] == 300
    assert "run_schedule_override" not in cfg and "entry_rules" not in cfg       # per-member keys left the run level
    blocks = cfg["multi_expert"]["members"]
    assert blocks[0]["member_config"]["run_schedule_override"]["times"] == ["10:00"]
    assert [e["class"] for e in cfg["experts"]] == ["FMPRating", "FactorRanker"]
    assert cfg["account_settings"]["starting_cash"] == 100000.0 and cfg["initial_capital"] == 100000.0


def test_member_blocks_carry_share_reserve_priority_and_identity():
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(), _cfg(enabled_instruments=["NVDA"]))
    blocks = build_run_config(spec, members, backtest_id=1)["multi_expert"]["members"]
    assert [(b["instance_id"], b["virtual_equity_pct"], b["overalloc_min_res_pct"], b["priority"]) for b in blocks] \
        == [(1, 60.0, 0.0, 2), (2, 60.0, 20.0, 1)]
    assert [b["label"] for b in blocks] == ["member-1", "wheel"]
    assert blocks[1]["symbols"] == ["NVDA"] and blocks[0]["live"] is None


@pytest.mark.parametrize("key,value", [("execution_interval", "1d"), ("ohlcv_history_source", "fmp"),
                                       ("estimates_source", "alphavantage")])
def test_a_member_on_another_data_source_refuses(key, value):
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(), _cfg(**{key: value}))
    with pytest.raises(MultiExpertRefused, match=key):
        build_run_config(spec, members, backtest_id=1)


@pytest.mark.parametrize("key,value", [("subtype", "options"), ("stress_spread_bps", 25.0),
                                       ("intraday_basis_exclusions", ["AAPL"])])
def test_a_member_with_another_run_fact_refuses(key, value):
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(), _cfg(**{key: value}))
    with pytest.raises(MultiExpertRefused, match=key):
        build_run_config(spec, members, backtest_id=1)


def test_a_mismatch_refusal_names_the_key_the_member_and_what_to_set():
    """A real run refused with only "the run's is None": every refusal must name the key, the member and both values."""
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(subtype="daily_expert"), _cfg(subtype="daily_expert"))
    with pytest.raises(MultiExpertRefused) as e:
        build_run_config(spec, members, backtest_id=1)
    msg = str(e.value)
    assert "member-1 (backtest 11)" in msg and "its subtype is 'daily_expert'" in msg
    assert "the run block's subtype is None (the run block does not set it)" in msg
    assert "set run.subtype to 'daily_expert'" in msg


def test_an_account_settings_refusal_names_each_value():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    b = _cfg()
    b["account_settings"] = {**b["account_settings"], "slippage_bps": 5.0, "spread_bps": 9.0}
    spec, members = _members(_cfg(), b)
    with pytest.raises(MultiExpertRefused) as e:
        build_run_config(spec, members, backtest_id=1)
    msg = str(e.value)
    assert "wheel (live C:/x/db.sqlite instance 5)" in msg
    assert "slippage_bps: member 5.0, run 0.0" in msg and "spread_bps: member 9.0, run (absent)" in msg


def _sourced(cfgs, sources, run_over=None, uses_options=None):
    """A spec whose members have the given ``sources`` ("bt" or "live") over ``cfgs``; a live member gets a
    ``live`` record (what ``resolve_live_member`` returns), a stored one None."""
    from app.services.backtest.multi_expert import ResolvedMember, parse_spec
    from tests.backtest.test_multi_expert_spec import _spec
    raw = _spec()
    raw["run"].update(run_over or {})
    raw["members"] = [{"source": ({"backtest": {"id": 10 + i}} if kind == "bt"
                                  else {"live": {"db": "C:/x/db.sqlite", "instance_id": 10 + i}}),
                       "virtual_equity_pct": 30, "overalloc_min_res_pct": 0, "priority": 1, "label": f"M{i}"}
                      for i, kind in enumerate(sources, start=1)]
    spec = parse_spec(raw)
    members = []
    for i, (m, cfg, kind) in enumerate(zip(spec.members, cfgs, sources)):
        cfg = {**cfg, "account_settings": {k: v for k, v in cfg["account_settings"].items() if k != "equity_cap"}}
        members.append(ResolvedMember(spec=m, class_name=cfg["experts"][0]["class"], config=cfg,
                                      symbols=tuple(cfg["enabled_instruments"]),
                                      uses_options=bool(uses_options and uses_options[i]),
                                      live=({"decoded": {}} if kind == "live" else None)))
    return spec, members


def test_unanimous_stored_row_keys_absent_from_the_run_block_are_derived():
    """``subtype`` / ``stress_spread_bps`` / ``intraday_basis_exclusions`` (and an option row's parquet root and
    risk-free rate) are row facts an operator cannot know: absent from the run block and equal on every stored-row
    member, the run takes them; a LIVE member (which carries the run block's) gets the derived value too."""
    from app.services.backtest.multi_expert import build_run_config, derive_run_keys
    a = _cfg(subtype="daily_expert", stress_spread_bps=13.5)
    b = _cfg(subtype="daily_expert", stress_spread_bps=13.5, enabled_instruments=["NVDA"])
    live = _cfg(enabled_instruments=["TSLA"])              # what resolve_live_member builds: the run block's keys only
    spec, members = _sourced([a, b, live], ["bt", "bt", "live"])
    spec2, members2, derived, notes = derive_run_keys(spec, members)
    assert derived == {"subtype": "daily_expert", "stress_spread_bps": 13.5}
    assert spec2.run["subtype"] == "daily_expert" and "subtype" not in spec.run      # the input spec is untouched
    assert members2[2].config["subtype"] == "daily_expert" and "subtype" not in members[2].config
    assert members2[0] is members[0] and members2[1] is members[1]                  # stored rows unchanged
    assert any("run.subtype = 'daily_expert' was derived" in n and "M1, M2" in n for n in notes)
    cfg = build_run_config(spec2, members2, backtest_id=1)                          # no refusal now
    assert cfg["subtype"] == "daily_expert" and cfg["stress_spread_bps"] == 13.5


def test_a_derivable_key_the_run_block_sets_is_never_overridden():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config, derive_run_keys
    spec, members = _sourced([_cfg(stress_spread_bps=13.5), _cfg(stress_spread_bps=13.5)], ["bt", "bt"],
                             run_over={"stress_spread_bps": 25.0})
    spec2, members2, derived, notes = derive_run_keys(spec, members)
    assert derived == {} and notes == [] and spec2.run["stress_spread_bps"] == 25.0
    with pytest.raises(MultiExpertRefused, match="its stress_spread_bps is 13.5, but the run block's"):
        build_run_config(spec2, members2, backtest_id=1)


def test_stored_rows_that_disagree_on_a_derivable_key_refuse_with_each_value():
    from app.services.backtest.multi_expert import MultiExpertRefused, derive_run_keys
    spec, members = _sourced([_cfg(subtype="daily_expert"), _cfg(), _cfg()], ["bt", "bt", "live"])
    with pytest.raises(MultiExpertRefused) as e:
        derive_run_keys(spec, members)
    msg = str(e.value)
    assert "disagree on subtype" in msg
    assert "M1 (backtest 11) has 'daily_expert'" in msg and "M2 (backtest 12) has None" in msg
    assert "M3" not in msg                                     # a live member states no row fact


def test_option_keys_are_derived_from_option_members_only():
    from app.services.backtest.multi_expert import derive_run_keys
    spec, members = _sourced([_cfg(options_risk_free_rate=0.045), _cfg(options_risk_free_rate=0.01)], ["bt", "bt"],
                             uses_options=[True, False])
    _s, _m, derived, _n = derive_run_keys(spec, members)
    assert derived == {"options_risk_free_rate": 0.045}          # the equity member's copy is inert, not compared


def test_a_member_with_other_account_settings_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    b = _cfg()
    b["account_settings"] = {**b["account_settings"], "slippage_bps": 5.0}
    spec, members = _members(_cfg(), b)
    with pytest.raises(MultiExpertRefused, match="slippage_bps"):
        build_run_config(spec, members, backtest_id=1)


def test_a_member_off_the_spec_window_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(), _cfg(start_date="2024-01-02"))
    with pytest.raises(MultiExpertRefused, match="window"):
        build_run_config(spec, members, backtest_id=1)


def test_option_data_keys_are_compared_for_option_members_only():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    # An EQUITY member's option keys are inert (``_build_config`` writes options_store on every row): not compared.
    spec, members = _members(_cfg(options_store="sqlite", option_trade_records=True), _cfg())
    build_run_config(spec, members, backtest_id=1)
    # An OPTION member must use the run's option data.
    spec, members = _members(_cfg(options_cache_db="C:/o/a.sqlite"), _cfg(), uses_options=[True, False])
    with pytest.raises(MultiExpertRefused, match="options_cache_db"):
        build_run_config(spec, members, backtest_id=1)


def test_an_option_member_on_the_runs_option_data_merges_with_the_runs_keys():
    from app.services.backtest.multi_expert import build_run_config, parse_spec
    raw = _spec()
    raw["run"]["options_cache_db"] = "C:/o/a.sqlite"
    spec = parse_spec(raw)
    _, members = _members(_cfg(options_cache_db="C:/o/a.sqlite", options_store="sqlite"), _cfg(),
                          uses_options=[True, False])
    members = [type(m)(spec=s, class_name=m.class_name, config=m.config, symbols=m.symbols,
                       uses_options=m.uses_options) for m, s in zip(members, spec.members)]
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["options_cache_db"] == "C:/o/a.sqlite" and cfg["options_store"] == "sqlite"
    assert cfg["option_trade_records"] is True


def test_an_equity_only_run_carries_no_option_data():
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(options_store="sqlite"), _cfg())
    cfg = build_run_config(spec, members, backtest_id=1)
    assert "options_cache_db" not in cfg and "options_store" not in cfg


def test_the_builder_never_mutates_or_shares_a_members_config():
    from app.services.backtest.multi_expert import build_run_config
    a = _cfg(entry_rules=[{"id": "a"}], experts=[{"class": "FMPRating", "settings": {"x": {"deep": 1}}}])
    spec, members = _members(a, _cfg(enabled_instruments=["NVDA"]))
    before = copy.deepcopy([m.config for m in members])
    cfg = build_run_config(spec, members, backtest_id=1)
    assert [m.config for m in members] == before
    cfg["experts"][0]["settings"]["x"]["deep"] = 99
    cfg["multi_expert"]["members"][0]["member_config"]["entry_rules"][0]["id"] = "changed"
    cfg["account_settings"]["slippage_bps"] = 99.0
    assert [m.config for m in members] == before
    # ... and the one-member passthrough too
    cfg1 = build_run_config(spec, members[:1], backtest_id=1)
    cfg1["experts"][0]["settings"]["x"]["deep"] = 7
    cfg1["account_settings"]["slippage_bps"] = 7.0
    assert [m.config for m in members] == before


def test_one_member_passes_its_own_config_through():
    from app.services.backtest.multi_expert import build_run_config
    a = _cfg(run_schedule_override={"days": {"monday": True}})
    spec, members = _members(a)
    cfg = build_run_config(spec, members[:1], backtest_id=1)
    assert cfg["run_schedule_override"] == {"days": {"monday": True}}      # unchanged single-expert shape
    assert len(cfg["multi_expert"]["members"]) == 1


def _ed_config():
    from app.services.backtest import daily_backtest_handler as H
    from tests.backtest.fixtures.e2e_support import earnings_drift_payload, ensure_host_schema, new_backtest_row
    ensure_host_schema()          # the conftest's isolated throwaway host DB, never a real one
    return H._build_config(earnings_drift_payload(new_backtest_row("me-config-parity"), seed=42))


def _one_member(cfg):
    """The Task 10 parity helper's shape: a spec mirroring ``cfg``'s own run facts."""
    from ba2_common.core import estimates_source as es
    from ba2_common.core.ohlcv_history import resolve_job_history_source
    from app.services.backtest.multi_expert import ResolvedMember, parse_spec
    run = {"execution_interval": cfg["execution_interval"] if "execution_interval" in cfg else "1d",
           "ohlcv_history_source": resolve_job_history_source(cfg),
           "estimates_source": es.resolve_job_estimates_source(cfg),
           "account_settings": dict(cfg["account_settings"]), "seed": cfg["seed"]}
    spec = parse_spec({"start": str(cfg["start_date"])[:10], "end": str(cfg["end_date"])[:10],
                       "initial_cash": cfg["account_settings"]["starting_cash"], "margin_factor": 1.0, "run": run,
                       "members": [{"source": {"backtest": {"id": 1}}, "virtual_equity_pct": 100.0,
                                    "overalloc_min_res_pct": 0, "priority": 1}]})
    member = ResolvedMember(spec=spec.members[0], class_name=cfg["experts"][0]["class"], config=cfg,
                            symbols=tuple(cfg["enabled_instruments"]), uses_options=False)
    return spec, member


def test_a_one_member_run_config_equals_the_plain_single_expert_config_exactly():
    """STRICT parity (design: 'a one-member multi-expert run equals the plain single-expert run exactly'): the
    passthrough is the plain ``_build_config`` result, key for key and type for type (a datetime window stays a
    datetime), plus only the ``multi_expert`` block."""
    from app.services.backtest.multi_expert import build_run_config
    plain = _ed_config()
    snapshot = copy.deepcopy(plain)
    spec, member = _one_member(plain)
    out = build_run_config(spec, [member], backtest_id=plain["backtest_id"])
    assert set(out) - set(plain) == {"multi_expert"}
    rest = {k: v for k, v in out.items() if k != "multi_expert"}
    assert rest == snapshot
    assert all(type(rest[k]) is type(snapshot[k]) for k in snapshot)
    assert plain == snapshot                                     # the member's config was not touched


def test_a_one_member_optimizer_row_loses_only_the_dropped_keys():
    from app.services.backtest.multi_expert import DROPPED_KEYS, build_run_config
    plain = _ed_config()
    stamped = {**plain, "_ga_trial": True, "robust_fitness": True, "profit_cap_pct": 50.0,
               "persist_trading_db": True}
    spec, member = _one_member(stamped)
    out = build_run_config(spec, [member], backtest_id=plain["backtest_id"])
    assert not (set(out) & DROPPED_KEYS)
    assert "persist_trading_db" not in out                       # never overwrites a stored row's trading DB
    assert {k: v for k, v in out.items() if k != "multi_expert"} == plain


def test_the_screener_guard_is_per_member_on_a_multi_member_run():
    """Task 11: the guard (and its static list) travels in each member's block; the run level carries none, so a
    symbol one member lists can never satisfy another member's guard. One member: passes through unchanged."""
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(screener_universe_guard=None), _cfg(screener_universe_guard=None))
    assert "screener_universe_guard" not in build_run_config(spec, members, backtest_id=1)
    spec, members = _members(_cfg(screener_universe_guard="refuse", screener_static_universe=["AAPL", "MSFT", "X"]),
                             _cfg(enabled_instruments=["NVDA"], screener_universe_guard="warn"))
    cfg = build_run_config(spec, members, backtest_id=1)
    assert "screener_universe_guard" not in cfg and "screener_static_universe" not in cfg
    a, b = (blk["member_config"] for blk in cfg["multi_expert"]["members"])
    assert (a["screener_universe_guard"], a["screener_static_universe"]) == ("refuse", ["AAPL", "MSFT", "X"])
    assert b["screener_universe_guard"] == "warn" and "screener_static_universe" not in b
    one = build_run_config(spec, members[:1], backtest_id=1)
    assert (one["screener_universe_guard"], one["screener_static_universe"]) == ("refuse", ["AAPL", "MSFT", "X"])


def _mc(profile, digest=None):
    return {"experts": [{"class": "FMPRating", "settings": {"market_condition_profile": profile}}],
            "market_condition_profiles": [profile],
            "market_condition_manifests": {profile: digest}}


def test_market_condition_pins_are_unioned_and_keep_their_digests():
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(**_mc("ohlcv-v1", DIGEST_A)),
                             _cfg(**_mc("ta-structure-v1", DIGEST_B), enabled_instruments=["NVDA"]))
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["market_condition_profiles"] == ["ohlcv-v1", "ta-structure-v1"]
    assert cfg["market_condition_manifests"] == {"ohlcv-v1": DIGEST_A, "ta-structure-v1": DIGEST_B}


def test_one_profile_pinned_to_two_manifests_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(**_mc("ohlcv-v1", DIGEST_A)), _cfg(**_mc("ohlcv-v1", DIGEST_B)))
    with pytest.raises(MultiExpertRefused, match="ohlcv-v1"):
        build_run_config(spec, members, backtest_id=1)


@pytest.mark.parametrize("n", [1, 2])
def test_a_profile_without_a_pinned_manifest_refuses(n):
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(**_mc("ohlcv-v1", None)), _cfg(enabled_instruments=["NVDA"]))
    with pytest.raises(MultiExpertRefused, match="manifest"):
        build_run_config(spec, members[:n], backtest_id=1)


def test_a_live_member_with_a_market_condition_profile_nobody_pins_and_no_local_snapshot_refuses(tmp_path, monkeypatch):
    """Plan Task 11b: no member pins the profile and this machine has no covering snapshot: refused with the commands
    that build one (nothing is built in the run)."""
    import ba2_common.config as bc
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    monkeypatch.setattr(bc, "CACHE_FOLDER", str(tmp_path / "cache"))        # an empty cache: never the real one
    live = {"class_name": "FMPRating", "decoded": {"market_condition_profile": "ohlcv-v1"}}
    spec, members = _members(_cfg(), _cfg(enabled_instruments=["NVDA"]), live=[None, live])
    with pytest.raises(MultiExpertRefused, match=r"(?s)market_condition_profile 'ohlcv-v1'.*warm_market_conditions\.py plan "
                                                 r"--profile ohlcv-v1"):
        build_run_config(spec, members, backtest_id=1)
    with pytest.raises(MultiExpertRefused, match="market_condition_profile"):      # alone, too
        build_run_config(spec, members[1:], backtest_id=1)


def test_a_stored_row_never_inherits_another_members_manifest():
    """Review fix (Task 9): a row naming a profile WITHOUT its own digest used to read the other member's snapshot
    silently. It refuses now, in either member order."""
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    pinned, unpinned = _cfg(**_mc("ohlcv-v1", DIGEST_A)), _cfg(**_mc("ohlcv-v1", None), enabled_instruments=["NVDA"])
    for pair in ((pinned, unpinned), (unpinned, pinned)):
        spec, members = _members(*pair)
        with pytest.raises(MultiExpertRefused, match="pins no manifest for it itself"):
            build_run_config(spec, members, backtest_id=1)


def test_a_stored_row_pinning_the_same_digest_itself_merges():
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(**_mc("ohlcv-v1", DIGEST_A)),
                             _cfg(**_mc("ohlcv-v1", DIGEST_A), enabled_instruments=["NVDA"]))
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["market_condition_manifests"] == {"ohlcv-v1": DIGEST_A}
    assert all(b["notes"] == [] for b in cfg["multi_expert"]["members"])


def test_a_live_member_reads_the_pinned_snapshot_and_its_notes_name_the_digest():
    """Live pins no snapshot (it computes conditions); a live member reads the snapshot a stored-row member pins for
    the same profile, and its member block says which digest it inherited from whom."""
    from app.services.backtest.multi_expert import build_run_config
    live = {"class_name": "FMPRating", "decoded": {"market_condition_profile": "ohlcv-v1"}}
    spec, members = _members(_cfg(enabled_instruments=["NVDA"]), _cfg(**_mc("ohlcv-v1", DIGEST_A)),
                             live=[live, None])
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["market_condition_profiles"] == ["ohlcv-v1"]
    assert cfg["market_condition_manifests"] == {"ohlcv-v1": DIGEST_A}
    live_notes, row_notes = (b["notes"] for b in cfg["multi_expert"]["members"])
    assert len(live_notes) == 1 and DIGEST_A in live_notes[0] and "wheel" in live_notes[0]
    assert row_notes == []


@pytest.mark.parametrize("live_first", [True, False])
def test_a_live_member_sharing_a_stored_members_profiles_merges_in_either_order(live_first):
    """Task 10 review fix: the stored member's SETTING lists its profiles in its own order; the union used to list them
    in first-appearance order, so a live member listed first produced a profile list the seam read back in a different
    order and the run was falsely refused. The merged list now follows the settings' order; the read-back compares
    (profile, digest) pins order-insensitively."""
    from app.services.backtest.multi_expert import build_run_config
    live = {"class_name": "FMPRating", "decoded": {"market_condition_profile": "ohlcv-v1"}}
    row = _cfg(experts=[{"class": "FMPRating", "settings": {"market_condition_profile": "ta-structure-v1,ohlcv-v1"}}],
               market_condition_profiles=["ta-structure-v1", "ohlcv-v1"],
               market_condition_manifests={"ta-structure-v1": DIGEST_B, "ohlcv-v1": DIGEST_A})
    live_cfg = _cfg(enabled_instruments=["NVDA"])
    pair, lives = ((live_cfg, row), [live, None]) if live_first else ((row, live_cfg), [None, live])
    spec, members = _members(*pair, live=lives)
    cfg = build_run_config(spec, members, backtest_id=1)
    assert sorted(cfg["market_condition_profiles"]) == ["ohlcv-v1", "ta-structure-v1"]
    assert cfg["market_condition_manifests"] == {"ta-structure-v1": DIGEST_B, "ohlcv-v1": DIGEST_A}
    from app.services.backtest.seam_wiring import market_condition_pins
    assert market_condition_pins(cfg) == (cfg["market_condition_profiles"], cfg["market_condition_manifests"])


def test_a_merged_pin_that_reads_back_differently_still_refuses(monkeypatch):
    """The order-insensitive read-back still refuses a REAL mismatch (another profile set or another digest)."""
    from app.services.backtest import multi_expert as M
    from app.services.backtest import seam_wiring
    spec, members = _members(_cfg(**_mc("ohlcv-v1", DIGEST_A)),
                             _cfg(**_mc("ta-structure-v1", DIGEST_B), enabled_instruments=["NVDA"]))
    cfg = M.build_run_config(spec, members, backtest_id=1)
    for fake in ((["ohlcv-v1"], {"ohlcv-v1": DIGEST_A}),
                 (["ta-structure-v1", "ohlcv-v1"], {"ohlcv-v1": DIGEST_B, "ta-structure-v1": DIGEST_B})):
        monkeypatch.setattr(seam_wiring, "market_condition_pins", lambda c, required=True, _f=fake: _f)
        with pytest.raises(M.MultiExpertRefused, match="read back as"):
            M._refuse_unreadable_merged_pins(cfg)
    monkeypatch.setattr(seam_wiring, "market_condition_pins",
                        lambda c, required=True: (["ta-structure-v1", "ohlcv-v1"],
                                                  {"ta-structure-v1": DIGEST_B, "ohlcv-v1": DIGEST_A}))
    M._refuse_unreadable_merged_pins(cfg)          # the same pins in another order: accepted


def test_the_option_history_source_is_compared_through_the_resolved_store():
    """``option_history_source`` is read by ``resolve_options_store`` only: an option member naming the vendor matches a
    run that names the same store; a different vendor refuses on ``options_store``."""
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config, parse_spec
    raw = _spec()
    raw["run"].update(options_cache_db="C:/o/a.sqlite", options_store="thetadata")
    spec = parse_spec(raw)

    def members(source):
        _, ms = _members(_cfg(options_cache_db="C:/o/a.sqlite", option_history_source=source), _cfg(),
                         uses_options=[True, False])
        return [type(m)(spec=s, class_name=m.class_name, config=m.config, symbols=m.symbols,
                        uses_options=m.uses_options) for m, s in zip(ms, spec.members)]
    cfg = build_run_config(spec, members("thetadata"), backtest_id=1)
    assert cfg["options_store"] == "thetadata" and "option_history_source" not in cfg
    with pytest.raises(MultiExpertRefused, match="options_store"):
        build_run_config(spec, members("alphavantage"), backtest_id=1)


def test_a_one_member_run_keeps_its_own_name_and_a_merged_run_has_none():
    from app.services.backtest.multi_expert import FIXED_KEYS, build_run_config
    assert "name" not in FIXED_KEYS
    spec, members = _members(_cfg(name="row-7"), _cfg(name="row-8", enabled_instruments=["NVDA"]))
    assert build_run_config(spec, members[:1], backtest_id=1)["name"] == "row-7"
    assert "name" not in build_run_config(spec, members, backtest_id=1)


#: The expressions that hold a RUN config where the engine/handler/their helpers read it (verified 2026-12-11:
#: ``config`` everywhere, ``self.config`` in the engine, ``cfg`` in the handler/seam helpers, ``job_config`` in the
#: package-side source resolvers). ``run_config`` / ``self._config`` are listed so a rename cannot slip past.
_RUN_CONFIG_EXPRS = frozenset({"config", "cfg", "run_config", "job_config", "self.config", "self._config"})
#: (file, expression) pairs where that NAME holds something else; each with the reason.
_NOT_A_RUN_CONFIG = {
    ("monte_carlo.py", "cfg"): "the Monte-Carlo settings dict (run_monte_carlo's cfg)",
    ("rerun_handler.py", "cfg"): "an optimization_config (the job request), not the run config",
    ("screener_job_request.py", "cfg"): "an optimization_config (the job request), not the run config",
    ("backtest_account.py", "cfg"): "the account settings (self._cfg), compared whole as account_settings",
    ("multi_expert.py", "cfg"): "the builder itself (reads keys generically to classify them)",
}
#: (file, function, name) aliases the alias tracking finds that hold something else; each with the reason.
_NOT_A_RUN_CONFIG_ALIAS = {
    ("seam_wiring.py", "walk", "node"): "named_field_leaves_in's recursive walker: every NESTED value of the config "
                                        "(rule trees), reading their 'field'/'id', never a run-level key",
}
#: Modules OUTSIDE app/services/backtest that the engine/handler hand the run config to.
_PACKAGE_READERS = ("ba2_common.core.ohlcv_history", "ba2_common.core.estimates_source")


def _str_values(node, consts):
    """The string(s) ``node`` evaluates to statically: a literal, a tuple/list/set of literals, or a constant name."""
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out = set()
        for elt in node.elts:
            vals = _str_values(elt, consts)
            if vals is None:
                return None
            out |= vals
        return out
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    return None


def _module_constants(tree, modname):
    """Module-level string / string-tuple constants, including ones imported by name (resolved by importing their
    source module, never the scanned module itself)."""
    import ast
    import importlib
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            vals = _str_values(node.value, consts)
            if vals is not None:
                consts[node.targets[0].id] = vals
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                name = alias.asname or alias.name
                if not name.isupper() and not name.endswith("_KEY") and not name.endswith("_KEYS"):
                    continue
                value = getattr(importlib.import_module(node.module), alias.name, None)
                if isinstance(value, str):
                    consts[name] = {value}
                elif isinstance(value, (tuple, list, frozenset, set)) and all(isinstance(v, str) for v in value):
                    consts[name] = set(value)
    return consts


def _loop_bindings(scope, consts):
    """Loop / comprehension variables bound to a static string collection (``for key in ("a", "b")``) inside ONE
    function (its nested functions included): a name is resolved in the scope that binds it, never file-wide."""
    import ast
    out = {}
    for node in ast.walk(scope):
        if isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
            vals = _str_values(node.iter, consts)
            if vals is not None:
                out.setdefault(node.target.id, set()).update(vals)
    return out


def _scoped_nodes(tree):
    """(node, enclosing scopes) for every node of ``tree``: the module first, then each enclosing function, the
    innermost last."""
    import ast

    def walk(node, chain):
        for child in ast.iter_child_nodes(node):
            inner = chain + (child,) if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else chain
            yield child, inner
            yield from walk(child, inner)
    yield from walk(tree, (tree,))


#: Wrappers whose result is the run config again (``dict(config)``, ``copy.deepcopy(config)``, ...).
_COPY_CALLS = frozenset({"dict", "copy", "deepcopy", "copy.copy", "copy.deepcopy"})


def _params(fn):
    return [a.arg for a in fn.args.posonlyargs + fn.args.args]


def _run_config_reads_many(files):
    """Every key read off a run config across ``files`` [(path, modname)]: ``x["k"]``, ``x.get/pop/setdefault("k")``
    and ``"k" in x``, where ``x`` is a run-config expression (``_RUN_CONFIG_EXPRS``) or an ALIAS of one.

    Aliases (to a fixed point, across the scanned files): a local assigned from a run config (``payload = config``,
    ``c = dict(config)`` / ``copy.deepcopy(config)``, ``t = {**config, "k": v}``), and a PARAMETER of a function in the
    scanned files that some call passes a run config to (``helper(config)`` -> ``def helper(trial_config)``; a callee
    is matched by name, a method call skips ``self``/``cls``). An alias holds in the function that binds it and in
    the functions nested in it.

    BEST EFFORT, not a proof. Not followed: ``f(**config)`` (the callee reads parameters, not keys); a config stored
    on an attribute other than ``self.config`` / ``self._config``, in a container, or returned; a callee outside the
    scanned files (whole-dict consumers: the package-side readers are scanned explicitly, ``_PACKAGE_READERS``); a
    callee whose name no scanned function has. Returns (keys, unresolved): unresolved lists the reads whose key is
    not static."""
    import ast
    parsed = []
    index = {}
    for path, modname in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = list(_scoped_nodes(tree))
        parsed.append((path, modname, tree, nodes))
        for node, _chain in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                index.setdefault(node.name, []).append((path, node))
    aliases = {}                                              # id(function or module node) -> {name}

    def is_config(expr, chain, path):
        text = ast.unparse(expr)
        if text in _RUN_CONFIG_EXPRS and (path.name, text) not in _NOT_A_RUN_CONFIG:
            return True
        return (isinstance(expr, ast.Name)
                and any(expr.id in aliases.get(id(scope), ()) and (path.name, scope_name(scope), expr.id)
                        not in _NOT_A_RUN_CONFIG_ALIAS for scope in chain))

    def scope_name(scope):
        return getattr(scope, "name", "<module>")

    def holds_config(value, chain, path):
        if is_config(value, chain, path):
            return True
        if (isinstance(value, ast.Call) and ast.unparse(value.func) in _COPY_CALLS and value.args
                and is_config(value.args[0], chain, path)):
            return True
        return isinstance(value, ast.Dict) and any(k is None and is_config(v, chain, path)
                                                   for k, v in zip(value.keys, value.values))

    def add(scope, name):
        bucket = aliases.setdefault(id(scope), set())
        if name in bucket:
            return False
        bucket.add(name)
        return True

    changed = True
    while changed:
        changed = False
        for path, _modname, _tree, nodes in parsed:
            for node, chain in nodes:
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if (len(targets) == 1 and isinstance(targets[0], ast.Name)
                            and holds_config(node.value, chain, path)):
                        changed |= add(chain[-1], targets[0].id)
                elif isinstance(node, ast.Call):
                    callee = node.func.id if isinstance(node.func, ast.Name) else (
                        node.func.attr if isinstance(node.func, ast.Attribute) else None)
                    if callee not in index:
                        continue
                    passed = [(i, None) for i, a in enumerate(node.args)
                              if not isinstance(a, ast.Starred) and is_config(a, chain, path)]
                    passed += [(None, kw.arg) for kw in node.keywords
                               if kw.arg is not None and is_config(kw.value, chain, path)]
                    for _p, fn in index[callee] if passed else ():
                        params = _params(fn)
                        skip = 1 if (isinstance(node.func, ast.Attribute) and params[:1] in (["self"], ["cls"])) else 0
                        for pos, kw in passed:
                            name = (params[pos + skip] if pos is not None and pos + skip < len(params)
                                    else kw if kw in params else None)
                            if name is not None:
                                changed |= add(fn, name)
    keys, unresolved = set(), []
    for path, modname, tree, nodes in parsed:
        consts = _module_constants(tree, modname)
        bindings = {}
        for node, chain in nodes:
            scope = chain[-1]
            if id(scope) not in bindings:
                bindings[id(scope)] = _loop_bindings(scope, consts) if scope is not tree else {}
            loops = bindings[id(scope)]
            if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
                holder, key = node.value, node.slice
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in ("get", "pop", "setdefault") and node.args):
                holder, key = node.func.value, node.args[0]
            elif (isinstance(node, ast.Compare) and len(node.ops) == 1
                  and isinstance(node.ops[0], (ast.In, ast.NotIn))):
                holder, key = node.comparators[0], node.left
            else:
                continue
            if not is_config(holder, chain, path):
                continue
            vals = _str_values(key, {**consts, **loops})
            if vals is None:
                unresolved.append(f"{path.name}:{node.lineno} {ast.unparse(holder)}[{ast.unparse(key)}]")
            else:
                keys |= vals
    return keys, unresolved


def _run_config_reads(path, modname):
    """``_run_config_reads_many`` on one file."""
    return _run_config_reads_many([(path, modname)])


def test_every_run_config_key_the_engine_reads_is_classified():
    """Fail-loud guard: a NEW run-level key must be classified (agree / union / per-member / fixed / dropped) before
    a multi-expert run can carry it, or it would silently fall off the run level. Scans EVERY module of the backtest
    package plus the package-side readers the handler hands the config to, through the AST (literal keys, module
    constants such as OPTION_HISTORY_SOURCE_KEY, loop variables over literal key tuples, ``in`` checks)."""
    import importlib
    from app.services.backtest import multi_expert as M
    root = Path(M.__file__).parent
    files = [(p, f"app.services.backtest.{p.stem}") for p in sorted(root.glob("*.py"))]
    files += [(Path(importlib.import_module(m).__file__), m) for m in _PACKAGE_READERS]
    keys, unresolved = _run_config_reads_many(files)
    assert not unresolved, f"run-config reads with a non-static key (classify or make static): {unresolved}"
    assert {"execution_interval", "option_history_source", "car_min_trades_per_year"} <= keys   # the scan sees them
    assert not (keys - M.CLASSIFIED_RUN_KEYS), sorted(keys - M.CLASSIFIED_RUN_KEYS)


# --- seam_wiring: a multi-expert run keeps the market-condition checks FATAL (review note, Task 7) ----------------

@pytest.fixture
def ps():
    from datetime import date

    from ba2_common.core.market_calendar import regular_sessions_ending_at
    from tests.backtest.test_market_condition_bt_context import _source
    return _source({"AAA": regular_sessions_ending_at(date(2025, 7, 31), 200)})


def test_a_multi_expert_run_without_a_pinned_manifest_is_refused_by_the_seam(ps):
    from app.services.backtest import seam_wiring
    with pytest.raises(ValueError, match="pins no manifest"):
        seam_wiring.install_backtest_market_conditions(
            {"market_condition_profile": "ohlcv-v1", "multi_expert": {"members": []}}, ps)


def test_a_multi_expert_run_the_snapshot_does_not_cover_is_refused(ps, tmp_path, monkeypatch):
    import ba2_common.config as bc
    from ba2_common.core.market_condition_reader import clear_window_coverage_cache
    from app.services.backtest import seam_wiring
    from tests.backtest.test_market_condition_bt_context import _publish_manifest

    clear_window_coverage_cache()
    store, digest = _publish_manifest(tmp_path / "cache", symbol="AAA")
    monkeypatch.setattr(bc, "CACHE_FOLDER", str(store.cache_root))
    base = {"market_condition_profile": "ohlcv-v1", "market_condition_manifest": digest,
            "multi_expert": {"members": []}}
    with pytest.raises(ValueError, match="does not cover"):
        seam_wiring.install_backtest_market_conditions({**base, "enabled_instruments": ["AAA", "BBB"]}, ps)
    with pytest.raises(ValueError, match="does not serve the feature rows"):
        seam_wiring.install_backtest_market_conditions(
            {**base, "enabled_instruments": ["AAA"], "start_date": "2025-07-01", "end_date": "2025-12-31"}, ps)
    # The research single-expert run is unchanged: it reports and proceeds.
    assert seam_wiring.install_backtest_market_conditions(
        {k: v for k, v in base.items() if k != "multi_expert"} | {"enabled_instruments": ["AAA", "BBB"]},
        ps) is not None
    clear_window_coverage_cache()


def test_the_key_scanner_sees_every_read_shape(tmp_path):
    """The guard's scanner itself: subscripts, .get/.pop, ``in``, module constants, scoped loop variables, a
    non-static key reported (never silently skipped), and ALIASES: a local assigned from a config (plain, a copy, a
    ``**`` spread), a parameter a config is passed to (function and method), nested functions; a parameter of the
    same NAME that no call passes a config to is not one."""
    src = tmp_path / "probe_mod.py"
    src.write_text(
        'K = "const_key"\n'
        'class E:\n'
        '    def f(self, config, cfg, other):\n'
        '        a = self.config.get(K)\n'
        '        b = "in_key" in cfg\n'
        '        c = other["not_a_config"]\n'
        '        for key in ("loop_a", "loop_b"):\n'
        '            config.pop(key)\n'
        '        return config["literal"], [cfg.get(k) for k in ("comp_key",)]\n'
        'def g(config, name):\n'
        '    return config[name]\n'
        'def h(config):\n'
        '    payload = config\n'
        '    c = dict(config)\n'
        '    t = {**config, "x": 1}\n'
        '    d = copy.deepcopy(payload)\n'
        '    helper(payload, other={})\n'
        '    E2().m(t)\n'
        '    def inner():\n'
        '        return payload["nested_key"]\n'
        '    return payload["alias_key"], c.get("copy_key"), "spread_key" in t, d["deep_key"]\n'
        'def helper(trial_config, other):\n'
        '    return trial_config["param_key"], other["not_a_config_either"]\n'
        'class E2:\n'
        '    def m(self, job):\n'
        '        self._use(job)\n'
        '    def _use(self, x):\n'
        '        return x["method_param_key"]\n'
        'def unrelated(payload):\n'
        '    return payload["never_passed_a_config"]\n', encoding="utf-8")
    keys, unresolved = _run_config_reads(src, "probe_mod")
    assert keys == {"const_key", "in_key", "loop_a", "loop_b", "literal", "comp_key", "nested_key",
                    "alias_key", "copy_key", "spread_key", "deep_key", "param_key", "method_param_key"}
    assert unresolved == ["probe_mod.py:11 config[name]"]

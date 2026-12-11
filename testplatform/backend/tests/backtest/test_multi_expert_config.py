"""Multi-expert run-config builder (plan Task 9; design docs/plans/2026-12-10-multi-expert-backtest-design.md).

``build_run_config`` merges the resolved members into ONE ``run_daily_backtest`` config: run facts from the spec,
data sources that every member must agree on, unions for data preparation, and each member's own rules/schedule in
its ``multi_expert`` block. A ONE-member run passes the member's config through unchanged (strict parity)."""
import copy
import re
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


def test_the_screener_guard_is_unioned_without_turning_a_static_run_on():
    from app.services.backtest.multi_expert import build_run_config
    spec, members = _members(_cfg(screener_universe_guard=None), _cfg(screener_universe_guard=None))
    assert "screener_universe_guard" not in build_run_config(spec, members, backtest_id=1)
    spec, members = _members(_cfg(screener_universe_guard="refuse", screener_static_universe=["AAPL", "MSFT", "X"]),
                             _cfg(enabled_instruments=["NVDA"], screener_universe_guard=None))
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["screener_universe_guard"] == "refuse"
    assert cfg["screener_static_universe"] == ["AAPL", "MSFT", "NVDA", "X"]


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


def test_a_live_member_with_a_market_condition_profile_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    live = {"class_name": "FMPRating", "decoded": {"market_condition_profile": "ohlcv-v1"}}
    spec, members = _members(_cfg(), _cfg(enabled_instruments=["NVDA"]), live=[None, live])
    with pytest.raises(MultiExpertRefused, match="market_condition_profile"):
        build_run_config(spec, members, backtest_id=1)


def test_every_run_config_key_the_engine_reads_is_classified():
    """Fail-loud guard: a NEW run-level key must be classified (agree / union / per-member / fixed / dropped) before
    a multi-expert run can carry it, or it would silently fall off the run level."""
    from app.services.backtest import multi_expert as M
    root = Path(M.__file__).parent
    keys = set()
    for name in ("daily_engine.py", "daily_backtest_handler.py", "results.py", "options_store.py",
                 "seam_wiring.py", "intraday_basis_preflight.py", "backtest_account.py"):
        keys |= set(re.findall(r'config(?:\.get\(|\[)"([A-Za-z_0-9]+)"', (root / name).read_text(encoding="utf-8")))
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

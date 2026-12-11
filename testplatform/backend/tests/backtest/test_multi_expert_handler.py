"""Multi-expert handler (plan Task 10): the members are seeded (share, reserve, priority, enabled) in descending
priority order on ONE account; a one-member multi-expert run equals the plain single-expert run exactly.

Every DB here is the run's own in-memory trading DB or a ``tmp_path`` file; no test opens a real DB."""
import copy

import pytest

from tests.backtest._results_fingerprint import results_fingerprint


@pytest.fixture(autouse=True)
def _seams_wired_outside_the_fixture_providers():
    """Wire the process-wide seams BEFORE any hermetic block (see test_single_expert_golden_guard)."""
    from app.services.backtest.seam_wiring import wire_backtest_seams
    wire_backtest_seams()


def test_member_order_is_descending_priority_then_spec_position():
    from app.services.backtest.daily_backtest_handler import member_order
    blocks = [{"instance_id": 1, "priority": 1}, {"instance_id": 2, "priority": 3},
              {"instance_id": 3, "priority": 3}, {"instance_id": 4, "priority": 2}]
    assert member_order(blocks) == [2, 3, 4, 1]


# --- real members through the real handler -------------------------------------------------------------------------

def _payload_config(payload_fn, name):
    from app.services.backtest import daily_backtest_handler as H
    from tests.backtest.fixtures.e2e_support import ensure_host_schema, new_backtest_row
    ensure_host_schema()          # the conftest's isolated throwaway host DB, never a real one
    return H._build_config(payload_fn(new_backtest_row(name), seed=42))


def _ed_config():
    from tests.backtest.fixtures.e2e_support import earnings_drift_payload
    return _payload_config(earnings_drift_payload, "me-handler-ed")


def _ic_config():
    from tests.backtest.fixtures.e2e_support import insider_cluster_payload
    return _payload_config(insider_cluster_payload, "me-handler-ic")


def _run_block(cfg):
    from ba2_common.core import estimates_source as es
    from ba2_common.core.ohlcv_history import resolve_job_history_source
    return {"execution_interval": cfg["execution_interval"] if "execution_interval" in cfg else "1d",
            "ohlcv_history_source": resolve_job_history_source(cfg),
            "estimates_source": es.resolve_job_estimates_source(cfg),
            "account_settings": dict(cfg["account_settings"]), "seed": cfg["seed"]}


def _spec_for(cfgs, members):
    """A spec over ``cfgs`` (all on one window and run block) with ``members`` = [(pct, reserve, priority), ...]."""
    from app.services.backtest.multi_expert import ResolvedMember, build_run_config, parse_spec
    first = cfgs[0]
    spec = parse_spec({"start": str(first["start_date"])[:10], "end": str(first["end_date"])[:10],
                       "initial_cash": first["account_settings"]["starting_cash"], "margin_factor": 1.0,
                       "run": _run_block(first),
                       "members": [{"source": {"backtest": {"id": 100 + i}}, "virtual_equity_pct": pct,
                                    "overalloc_min_res_pct": res, "priority": prio}
                                   for i, (pct, res, prio) in enumerate(members)]})
    resolved = [ResolvedMember(spec=s, class_name=c["experts"][0]["class"], config=c,
                               symbols=tuple(c["enabled_instruments"]), uses_options=False)
                for s, c in zip(spec.members, cfgs)]
    return build_run_config(spec, resolved, backtest_id=first["backtest_id"])


def test_a_one_member_multi_run_equals_the_plain_single_expert_run():
    """STRICT: the full results fingerprint (every trade, the curve point by point, full float precision)."""
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    cfg = _ed_config()
    multi_cfg = _spec_for([copy.deepcopy(cfg)], [(100.0, 0, 1)])
    with hermetic_providers():
        plain = run_daily_backtest(copy.deepcopy(cfg))
        multi = run_daily_backtest(multi_cfg)
    assert plain["total_trades"] > 0                  # the parity is about a run that trades
    assert results_fingerprint(multi) == results_fingerprint(plain)


def test_the_members_share_reaches_the_run():
    """The parity above is not vacuous: the same member at a 25 % share sizes (and so ends) differently."""
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    cfg = _ed_config()
    with hermetic_providers():
        full = run_daily_backtest(_spec_for([copy.deepcopy(cfg)], [(100.0, 0, 1)]))
        quarter = run_daily_backtest(_spec_for([copy.deepcopy(cfg)], [(25.0, 0, 1)]))
    assert results_fingerprint(quarter)["sha256"] != results_fingerprint(full)["sha256"]


def test_each_members_notes_reach_the_run_results():
    """What the resolver noted per member (the pinned manifest digest, the screener panel, ...) is in what
    ``run_daily_backtest`` returns: ``results["multi_expert"]["members"]``, one row per member in spec order."""
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from app.services.backtest.multi_expert import member_results
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    cfg = _spec_for([_ed_config()], [(100.0, 0, 1)])
    notes = ["wheel: its live market_condition_profile 'ohlcv-v1' reads manifest sha256:abc",
             "wheel: replayed through the daily panel screener_panels/fp (fingerprint fp, criteria live-daily-v2)"]
    cfg["multi_expert"]["members"][0]["notes"] = list(notes)
    with hermetic_providers():
        results = run_daily_backtest(copy.deepcopy(cfg))
    # Task 14's attribution EXTENDS each row (pnl, trades, capital in use); the resolver's fields are kept as they were.
    base = member_results(cfg)["members"]
    rows = results["multi_expert"]["members"]
    assert len(rows) == len(base)
    for b, r in zip(base, rows):
        assert {k: r[k] for k in b if k != "notes"} == {k: v for k, v in b.items() if k != "notes"}
        assert r["notes"][:len(b["notes"])] == b["notes"]
    row = rows[0]
    assert (row["instance_id"], row["class"], row["notes"][:2]) == (1, "FMPEarningsDrift", notes)


def test_a_plain_single_expert_run_has_no_multi_expert_results():
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    with hermetic_providers():
        assert "multi_expert" not in run_daily_backtest(_ed_config())


class _Captured(Exception):
    pass


def _capture_engine(monkeypatch):
    """Spy on the engine constructor: record the experts, their seeded rows and settings, and the account; then stop
    the run (this task is the seeding; later tasks own the shared-book run)."""
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import ExpertInstance
    from app.services.backtest import daily_engine
    seen = {}

    def spy(self, *, account, experts, **kwargs):
        seen["account"] = account
        seen["order"] = [iid for _e, iid, _s, _r in experts]
        seen["rows"] = {iid: get_instance(ExpertInstance, iid) for _e, iid, _s, _r in experts}
        seen["settings"] = {iid: dict(e.settings) for e, iid, _s, _r in experts}
        raise _Captured()
    monkeypatch.setattr(daily_engine.DailyBacktestEngine, "__init__", spy)
    return seen


def test_two_real_members_are_seeded_with_their_share_reserve_and_priority(monkeypatch):
    """ED (priority 1, 40 %) + InsiderCluster (priority 2, 70 %, reserve 20) through the REAL handler."""
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    ed, ic = _ed_config(), _ic_config()
    ic["backtest_id"] = ed["backtest_id"]
    cfg = _spec_for([ed, ic], [(40.0, 0, 1), (70.0, 20, 2)])
    seen = _capture_engine(monkeypatch)
    with hermetic_providers(), pytest.raises(_Captured):
        run_daily_backtest(cfg)
    assert seen["order"] == [2, 1]                                     # priority 2 first
    rows = seen["rows"]
    assert (rows[1].expert, rows[1].virtual_equity_pct, rows[1].priority, rows[1].enabled) == \
        ("FMPEarningsDrift", 40.0, 1, True)
    assert (rows[2].expert, rows[2].virtual_equity_pct, rows[2].priority, rows[2].enabled) == \
        ("FMPInsiderClusterBuy", 70.0, 2, True)
    assert seen["settings"][2]["overalloc_min_res_pct"] == 20.0
    assert seen["settings"][1]["overalloc_min_res_pct"] == 0.0
    assert seen["account"].shared_by_experts is True


def test_a_one_member_run_does_not_share_the_book(monkeypatch):
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    seen = _capture_engine(monkeypatch)
    with hermetic_providers(), pytest.raises(_Captured):
        run_daily_backtest(_spec_for([_ed_config()], [(100.0, 0, 1)]))
    assert seen["account"].shared_by_experts is False
    assert seen["order"] == [1] and seen["rows"][1].virtual_equity_pct == 100.0


# --- seeding a member directly (stored row + live instance) --------------------------------------------------------

@pytest.fixture
def run_db():
    """The run's in-memory trading DB with its account, and the resolver; nothing touches a real DB."""
    from app.services.backtest.backtest_db import backtest_trading_db, seed_account_definition
    from app.services.backtest.seam_wiring import wire_backtest_seams
    resolver = wire_backtest_seams()
    with backtest_trading_db("me-handler-seed"):
        seed_account_definition(1, {})
        yield resolver


def _live_and_row_config(tmp_path, *, per_symbol, row_over=None, priorities=(1, 3)):
    """Member 1: a stored row (FMPRating, ``_cfg``); member 2: a LIVE FMPRating whose enabled_instruments carries
    per-symbol config. Returns the merged run config."""
    import json
    import sqlite3

    from app.services.backtest.multi_expert import ResolvedMember, build_run_config, resolve_live_member
    from tests.backtest.test_multi_expert_resolver_live import _live_db, _live_spec
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    db = _live_db(tmp_path)
    con = sqlite3.connect(db)
    con.execute("UPDATE expertsetting SET value_json = ? WHERE key = 'enabled_instruments'",
                (json.dumps(per_symbol),))
    con.commit()
    con.close()
    spec = _live_spec(db)
    spec = type(spec)(start=spec.start, end=spec.end, initial_cash=spec.initial_cash, margin_factor=1.0,
                      run=spec.run, members=tuple(type(m)(**{**m.__dict__, "priority": p})
                                                  for m, p in zip(spec.members, priorities)))
    live = resolve_live_member(spec, spec.members[1])
    row_cfg = _cfg(**(row_over or {}))
    row_cfg["account_settings"] = {k: v for k, v in row_cfg["account_settings"].items() if k != "equity_cap"}
    row = ResolvedMember(spec=spec.members[0], class_name="FMPRating", config=row_cfg,
                         symbols=tuple(row_cfg["enabled_instruments"]), uses_options=False)
    return build_run_config(spec, [row, live], backtest_id=1)


PER_SYMBOL = {"AAPL": {"max_virtual_equity_per_instrument_percent": 7.5}, "MSFT": {"note": "live-only"}}


def test_a_live_member_is_seeded_with_its_rows_its_per_symbol_dict_and_its_rules(tmp_path, run_db):
    """Task 8 review: the seeded live member reads its per-symbol enabled_instruments DICT, not just the symbols;
    its rules are its own, imported in the live order; its share/reserve/priority are the spec's."""
    from ba2_common.core.db import get_db, get_instance
    from ba2_common.core.models import EventAction, ExpertInstance, RulesetEventActionLink
    from sqlmodel import select
    from app.services.backtest.daily_backtest_handler import _build_member_experts
    cfg = _live_and_row_config(tmp_path, per_symbol=PER_SYMBOL)
    built = _build_member_experts(cfg, run_db, 1)
    assert [iid for _e, iid, _s, _r in built] == [2, 1]                # live member has priority 3
    expert, iid, settings, enter_id = built[0]
    assert expert.settings["enabled_instruments"] == PER_SYMBOL
    assert settings["enabled_instruments"] == PER_SYMBOL               # what the engine hands _process
    assert expert.settings["max_virtual_equity_per_instrument_percent"] == 12.5     # a live row, verbatim
    assert expert.settings["overalloc_min_res_pct"] == 20.0
    row = get_instance(ExpertInstance, iid)
    assert (row.virtual_equity_pct, row.priority, row.enabled, row.enter_market_ruleset_id) == \
        (60.0, 3, True, enter_id)
    with get_db() as s:
        names = [ea.name for _l, ea in s.exec(
            select(RulesetEventActionLink, EventAction)
            .join(EventAction, RulesetEventActionLink.eventaction_id == EventAction.id)
            .where(RulesetEventActionLink.ruleset_id == enter_id)
            .order_by(RulesetEventActionLink.order_index)).all()]
    assert names == ["first", "second"]                                 # the live link order
    # No backtest-forced gate overrides a live member's own values (none were stored here: unset, as live).
    assert expert.settings["allow_automated_trade_opening"] is None


def test_a_stored_row_member_runs_on_its_own_schedule_in_its_settings(tmp_path, run_db):
    """A >1-member run has no run-level schedule: the member's own override lands in ITS settings, where the
    engine's _entry_schedule / _manage_schedule read it."""
    from app.services.backtest.daily_backtest_handler import _build_member_experts
    enter = {"days": {"monday": True}, "times": ["10:00"]}
    manage = {"days": {"friday": True}, "times": ["15:00"]}
    cfg = _live_and_row_config(tmp_path, per_symbol={"AAPL": {}},
                               row_over={"run_schedule_override": enter, "manage_schedule_override": manage})
    assert "run_schedule_override" not in cfg
    built = {iid: (e, s) for e, iid, s, _r in _build_member_experts(cfg, run_db, 1)}
    row_expert, _ = built[1]
    assert row_expert.settings["execution_schedule_enter_market"] == enter
    assert row_expert.settings["execution_schedule_open_positions"] == manage
    assert row_expert.settings["allow_automated_trade_opening"] is True        # the stored row's forced gates
    assert built[2][0].settings["execution_schedule_enter_market"] is None     # the live member: its own (none)


def test_a_stored_factorranker_member_seeds_its_own_universe_not_the_union(run_db):
    """Task 11 review: a bypass member resolves its universe from its seeded ``enabled_instruments`` setting, so on a
    >1-member run it must be the member's OWN symbols (the run level carries the union)."""
    from app.services.backtest.daily_backtest_handler import _build_member_experts
    from app.services.backtest.multi_expert import ResolvedMember, build_run_config, parse_spec
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    from tests.backtest.test_multi_expert_spec import _spec
    spec = parse_spec(_spec())
    a = _cfg()
    b = _cfg(enabled_instruments=["NVDA"], experts=[{"class": "FactorRanker", "settings": {}}])
    members = []
    for m, c in zip(spec.members, (a, b)):
        c["account_settings"] = {k: v for k, v in c["account_settings"].items() if k != "equity_cap"}
        members.append(ResolvedMember(spec=m, class_name=c["experts"][0]["class"], config=c,
                                      symbols=tuple(c["enabled_instruments"]), uses_options=False))
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["enabled_instruments"] == ["AAPL", "MSFT", "NVDA"]
    built = {iid: e for e, iid, _s, _r in _build_member_experts(cfg, run_db, 1)}
    assert set(built[2].settings["enabled_instruments"]) == {"NVDA"}


def test_a_live_members_rule_import_warnings_reach_its_notes(tmp_path, run_db):
    """``RulesImporter`` warns when a rule name is already taken in the run's DB (renamed or reused): the live member's
    notes say so (it was logged at INFO only)."""
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import EventAction
    from ba2_common.core.types import ExpertEventRuleType
    from app.services.backtest.daily_backtest_handler import _build_member_experts
    from app.services.backtest.multi_expert import member_results
    cfg = _live_and_row_config(tmp_path, per_symbol={"AAPL": {}})
    add_instance(EventAction(name="first", type=ExpertEventRuleType.TRADING_RECOMMENDATION_RULE, subtype=None,
                             triggers={}, actions={}, extra_parameters={}))     # another content under the name
    _build_member_experts(cfg, run_db, 1)
    notes = member_results(cfg)["members"][1]["notes"]
    hits = [n for n in notes if "enter ruleset import" in n]
    assert hits == ["wheel (live instance 5): enter ruleset import: Rule 'first' exists with DIFFERENT content; "
                    "imported as 'first-1'"]

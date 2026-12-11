"""The multi-expert report and the standalone-sum diagnostic (multi-expert plan 2026-12-10, Task 15).

``run_multi_expert`` runs the combined account and each member ALONE at its slice; the standalone sum adds the solo
runs' P&L on one initial cash, and the gap (combined - sum) is what sharing the account changed. Two TRADING members
always interact through the shared equity base their slices are a percent of, so the "no interaction" equality uses a
second member that never trades (its ``entry_rules`` is ``[]``). Every DB is the run's own in-memory trading DB or the
conftest's throwaway host DB; no test opens a real DB."""
import copy

import pytest

from tests.backtest._results_fingerprint import results_fingerprint


def test_standalone_sum_forward_fills_on_the_union_of_dates():
    from app.services.backtest.multi_expert import standalone_sum
    out = standalone_sum(100.0, [[{"date": "d1", "equity": 100}, {"date": "d3", "equity": 110}],
                                 [{"date": "d2", "equity": 95}]])
    assert out["equity_curve"] == [{"date": "d1", "equity": 100.0}, {"date": "d2", "equity": 95.0},
                                   {"date": "d3", "equity": 105.0}]
    assert out["total_return"] == 5.0 and out["profit"] == 5.0 and out["final_equity"] == 105.0
    assert out["max_drawdown"] == -5.0                               # 100 -> 95, the most negative point
    assert out["annualized_return"] == 0.0                           # undated points: no elapsed time


def test_standalone_sum_of_no_curve_is_the_initial_cash():
    from app.services.backtest.multi_expert import standalone_sum
    out = standalone_sum(100.0, [[]])
    assert out["equity_curve"] == [] and out["total_return"] == 0.0 and out["max_drawdown"] == 0.0


# --- through run_multi_expert (real hermetic members, monkeypatched resolver) ---------------------------------------

@pytest.fixture(scope="module")
def report_and_runs():
    """ED (40 %, priority 2) + an ED member that never trades (30 %, priority 1). Run ONCE for the module."""
    from app.services.backtest import multi_expert as ME
    from app.services.backtest.seam_wiring import wire_backtest_seams
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    from tests.backtest.test_multi_expert_handler import _ed_config, _run_block
    wire_backtest_seams()
    ed = _ed_config()
    idle = copy.deepcopy(ed)
    idle["entry_rules"] = []                         # an explicitly empty entry ruleset: it never enters
    raw = {"start": str(ed["start_date"])[:10], "end": str(ed["end_date"])[:10],
           "initial_cash": ed["account_settings"]["starting_cash"], "margin_factor": 1.0, "run": _run_block(ed),
           "members": [{"source": {"backtest": {"id": 501}}, "label": "ED", "virtual_equity_pct": 40.0,
                        "overalloc_min_res_pct": 0.0, "priority": 2},
                       {"source": {"backtest": {"id": 502}}, "label": "IDLE", "virtual_equity_pct": 30.0,
                        "overalloc_min_res_pct": 0.0, "priority": 1}]}

    def resolve(spec, db):
        assert db == "host-db"
        return [ME.ResolvedMember(spec=s, class_name=c["experts"][0]["class"], config=c,
                                  symbols=tuple(c["enabled_instruments"]), uses_options=False,
                                  notes=[f"{s.label}: resolver note"])
                for s, c in zip(spec.members, (ed, idle))]

    runs = []
    real_run = __import__("app.services.backtest.daily_backtest_handler", fromlist=["x"]).run_daily_backtest

    def recording_run(cfg):
        out = real_run(cfg)
        runs.append((cfg, out))
        return out

    mp = pytest.MonkeyPatch()
    mp.setattr(ME, "resolve_members", resolve)
    mp.setattr("app.services.backtest.daily_backtest_handler.run_daily_backtest", recording_run)
    try:
        with hermetic_providers():
            report = ME.run_multi_expert(raw, db="host-db")
    finally:
        mp.undo()
    return report, runs


def test_members_that_never_interact_sum_to_the_combined_run(report_and_runs):
    report, runs = report_and_runs
    (combined_cfg, combined), (_c1, solo_ed), (_c2, solo_idle) = runs
    assert len(combined_cfg["multi_expert"]["members"]) == 2
    assert solo_idle["total_trades"] == 0 and combined["total_trades"] > 0
    assert results_fingerprint(combined, with_curve=False) == results_fingerprint(solo_ed, with_curve=False)
    s = report["standalone"]["sum"]
    assert report["combined"]["final_equity"] == pytest.approx(s["final_equity"])
    assert report["combined"]["total_return"] == pytest.approx(s["total_return"])
    assert report["combined"]["total_trades"] == s["total_trades"]
    assert report["standalone"]["gap"] == {"total_return": 0.0, "profit": 0.0, "max_drawdown": 0.0,
                                           "annualized_return": 0.0}


def test_the_report_shape(report_and_runs):
    from app.services.backtest.multi_expert import STANDING_NOTES
    report, runs = report_and_runs
    assert {"spec", "combined", "members", "conflicts", "standalone", "notes"} <= set(report)
    assert report["spec"]["total_share_pct"] == 70.0 and report["spec"]["oversubscribed"] is False
    assert set(report["combined"]) >= {"total_return", "max_drawdown", "annualized_return", "profit", "final_equity",
                                       "total_trades", "equity_curve"}
    combined = runs[0][1]
    assert report["combined"]["profit"] == pytest.approx(combined["final_equity"] - report["spec"]["initial_cash"])
    assert report["combined"]["equity_curve"] == combined["equity_curve"]
    rows = report["members"]
    assert [(r["label"], r["virtual_equity_pct"], r["priority"]) for r in rows] == [("ED", 40.0, 2), ("IDLE", 30.0, 1)]
    for r in rows:
        assert {"pnl", "trades", "avg_capital_in_use", "peak_capital_in_use", "overalloc_min_res_pct"} <= set(r)
    assert rows[1]["trades"] == 0 and rows[0]["trades"] == combined["total_trades"]
    assert isinstance(report["conflicts"], list)
    rec = report["reconciliation"]
    assert rec["sum_member_pnl"] + rec["unattributed_pnl_residual"] == pytest.approx(rec["account_pnl"])
    st = report["standalone"]
    assert [m["label"] for m in st["members"]] == ["ED", "IDLE"]
    assert st["members"][1]["total_trades"] == 0 and st["members"][1]["profit"] == 0.0
    assert set(st["gap"]) == {"total_return", "profit", "max_drawdown", "annualized_return"}
    notes = report["notes"]
    assert list(STANDING_NOTES) == notes[:len(STANDING_NOTES)]
    text = " ".join(notes).lower()
    for phrase in ("today's settings for the whole window", "measure the whole account", "spec position",
                   "equity_cap is dropped"):
        assert phrase in text
    assert "ED: resolver note" in notes and "IDLE: resolver note" in notes


def test_each_standalone_run_is_the_member_alone_at_its_slice(report_and_runs):
    from app.services.backtest.multi_expert import MULTI_EXPERT_BACKTEST_ID
    _report, runs = report_and_runs
    ids = [cfg["backtest_id"] for cfg, _out in runs]
    assert ids == [MULTI_EXPERT_BACKTEST_ID, MULTI_EXPERT_BACKTEST_ID + 1, MULTI_EXPERT_BACKTEST_ID + 2]
    for (cfg, _out), (label, pct) in zip(runs[1:], (("ED", 40.0), ("IDLE", 30.0))):
        (block,) = cfg["multi_expert"]["members"]
        assert (block["label"], block["virtual_equity_pct"]) == (label, pct)
        assert "persist_trading_db" not in cfg


def test_logging_is_restored_after_the_runs(report_and_runs):
    import logging
    assert logging.root.manager.disable == logging.NOTSET


def test_a_missing_stored_row_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec, resolve_members

    class _Q:
        def filter(self, *_a):
            return self

        def first(self):
            return None

    class _Db:
        def query(self, _model):
            return _Q()

    spec = parse_spec({"start": "2024-01-02", "end": "2024-02-01", "initial_cash": 1000.0, "margin_factor": 1.0,
                       "run": {"execution_interval": "1d", "ohlcv_history_source": "fmp", "estimates_source": "x",
                               "account_settings": {}, "seed": 1},
                       "members": [{"source": {"backtest": {"id": 7}}, "virtual_equity_pct": 50.0,
                                    "overalloc_min_res_pct": 0.0, "priority": 1}]})
    with pytest.raises(MultiExpertRefused, match="backtest 7 not found"):
        resolve_members(spec, _Db())


# --- run_multi_expert orchestration with a stubbed engine (Task 16b) -----------------------------------------------

def _stub_results(cfg):
    """A results dict of the shape ``assemble_report`` reads, for a stubbed ``run_daily_backtest``."""
    rows = [{"instance_id": b["instance_id"], "label": b["label"], "class": b["class"], "source": b["source"],
             "notes": list(b["notes"]), "pnl": 0.0, "trades": 0, "avg_capital_in_use": None,
             "peak_capital_in_use": None} for b in cfg["multi_expert"]["members"]]
    curve = [{"date": "2025-01-02", "equity": 100000.0}]
    return {"total_return": 0.0, "max_drawdown": 0.0, "annualized_return": 0.0, "final_equity": 100000.0,
            "total_trades": 0, "equity_curve": curve, "drawdown_curve": [],
            "multi_expert": {"members": rows, "conflicts": [], "shared_symbols": [], "margin_events": [],
                             "account_pnl": 0.0, "sum_member_pnl": 0.0, "unattributed_pnl_residual": 0.0,
                             "residual_components": {}, "residual_note": ""}}


def _stubbed(monkeypatch, n_members, run=None, uses_options=False):
    """``run_multi_expert`` on ``n_members`` stored rows of ``_cfg()`` with ``run_daily_backtest`` = ``run``
    (default: ``_stub_results``). Returns (raw spec, list of the configs it ran)."""
    from app.services.backtest import multi_expert as ME
    from tests.backtest.test_multi_expert_resolver_row import _cfg
    from tests.backtest.test_multi_expert_spec import RUN
    raw = {"start": "2025-01-02", "end": "2025-06-30", "initial_cash": 100000.0, "margin_factor": 1.0,
           "run": copy.deepcopy(RUN),
           "members": [{"source": {"backtest": {"id": 20 + i}}, "label": f"M{i}", "virtual_equity_pct": 30.0,
                        "overalloc_min_res_pct": 0.0, "priority": 1} for i in range(1, n_members + 1)]}
    ran = []

    def resolve(spec, db):
        out = []
        for s in spec.members:
            c = _cfg(enabled_instruments=[f"S{s.index}"])
            c["account_settings"] = {k: v for k, v in c["account_settings"].items() if k != "equity_cap"}
            if uses_options:
                c["options_cache_db"] = "C:/o/a.sqlite"
            out.append(ME.ResolvedMember(spec=s, class_name="FMPRating", config=c, symbols=(f"S{s.index}",),
                                         uses_options=uses_options))
        return out

    def default_run(cfg):
        ran.append(cfg)
        return _stub_results(cfg)

    monkeypatch.setattr(ME, "resolve_members", resolve)
    monkeypatch.setattr("app.services.backtest.daily_backtest_handler.run_daily_backtest", run or default_run)
    return raw, ran


def test_a_one_member_spec_runs_once_and_says_so(monkeypatch):
    from app.services.backtest import multi_expert as ME
    raw, ran = _stubbed(monkeypatch, 1)
    report = ME.run_multi_expert(raw, db=None)
    assert len(ran) == 1                                          # combined only; the solo run would be the same job
    assert report["standalone"]["note"] == ME.ONE_MEMBER_STANDALONE_NOTE
    assert ME.ONE_MEMBER_STANDALONE_NOTE in report["notes"]
    assert report["standalone"]["gap"] == {"total_return": 0.0, "profit": 0.0, "max_drawdown": 0.0,
                                           "annualized_return": 0.0}
    assert not set(ME.MULTI_MEMBER_NOTES) & set(report["notes"])


def test_a_multi_member_report_states_the_per_member_caveats(monkeypatch):
    from app.services.backtest import multi_expert as ME
    raw, ran = _stubbed(monkeypatch, 2)
    report = ME.run_multi_expert(raw, db=None)
    assert len(ran) == 3
    text = " ".join(report["notes"])
    assert "own warm-up and universe" in text and "union of the universes" in text
    assert "undecidable_symbol_days counts per member" in text
    assert ME.OPTION_CONFLICT_NOTE not in report["notes"]          # no option member
    raw, _ran = _stubbed(monkeypatch, 2, uses_options=True)
    raw["run"]["options_cache_db"] = "C:/o/a.sqlite"
    report = ME.run_multi_expert(raw, db=None)
    assert ME.OPTION_CONFLICT_NOTE in report["notes"] and "no own-room comparison" in ME.OPTION_CONFLICT_NOTE


def test_derived_run_keys_are_in_the_report(monkeypatch):
    from app.services.backtest import multi_expert as ME
    raw, ran = _stubbed(monkeypatch, 2)
    real_resolve = ME.resolve_members

    def resolve(spec, db):
        return [ME.ResolvedMember(spec=m.spec, class_name=m.class_name, config={**m.config, "subtype": "daily_expert"},
                                  symbols=m.symbols, uses_options=False) for m in real_resolve(spec, db)]
    monkeypatch.setattr(ME, "resolve_members", resolve)
    report = ME.run_multi_expert(raw, db=None)
    assert report["spec"]["derived_run_keys"] == {"subtype": "daily_expert"}
    assert any(n.startswith("run.subtype = 'daily_expert' was derived") for n in report["notes"])
    assert all(cfg["subtype"] == "daily_expert" for cfg in ran)


def test_overlapping_runs_restore_the_logging_level_only_when_the_last_ends(monkeypatch):
    """``logging.disable`` is process-global: A starts, B starts, A ends, B ends. With a per-run save/restore, A's
    exit re-enabled INFO under B and B's exit restored A's INFO-disabled level for good."""
    import logging
    import threading
    from app.services.backtest import multi_expert as ME
    b_started, a_done = threading.Event(), threading.Event()
    seen = {}

    def run(cfg):
        me = threading.current_thread().name
        if me == "A" and cfg["backtest_id"] == ME.MULTI_EXPERT_BACKTEST_ID:
            assert b_started.wait(10)
        if me == "B" and cfg["backtest_id"] == ME.MULTI_EXPERT_BACKTEST_ID:
            b_started.set()
            assert a_done.wait(10)
            seen["under_b_after_a"] = logging.root.manager.disable
        return _stub_results(cfg)

    raw, _ran = _stubbed(monkeypatch, 1, run=run)
    prior = logging.root.manager.disable
    errors = []

    def go():
        try:
            ME.run_multi_expert(copy.deepcopy(raw), db=None)
        except Exception as e:  # noqa: BLE001 -- surfaced by the assertion below
            errors.append(e)

    a, b = threading.Thread(target=go, name="A"), threading.Thread(target=go, name="B")
    a.start()
    b.start()
    a.join(20)
    a_done.set()
    b.join(20)
    assert not errors, errors
    assert seen["under_b_after_a"] >= logging.INFO               # A's exit left B quiet
    assert logging.root.manager.disable == prior                 # B's exit restored the level before both


# --- determinism (Task 17) -----------------------------------------------------------------------------------------

def test_the_same_two_member_spec_twice_gives_a_byte_identical_report(monkeypatch):
    """ED (40 %, priority 1) + InsiderCluster (50 %, reserve 10, priority 2), both trading, through
    ``run_multi_expert`` twice: the serialized reports (combined, members, conflicts, standalone, notes) are equal
    byte for byte."""
    import json

    from app.services.backtest import multi_expert as ME
    from app.services.backtest.seam_wiring import wire_backtest_seams
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    from tests.backtest.test_multi_expert_handler import _ed_config, _ic_config, _run_block
    wire_backtest_seams()
    ed, ic = _ed_config(), _ic_config()
    raw = {"start": str(ed["start_date"])[:10], "end": str(ed["end_date"])[:10],
           "initial_cash": ed["account_settings"]["starting_cash"], "margin_factor": 1.0, "run": _run_block(ed),
           "members": [{"source": {"backtest": {"id": 601}}, "label": "ED", "virtual_equity_pct": 40.0,
                        "overalloc_min_res_pct": 0.0, "priority": 1},
                       {"source": {"backtest": {"id": 602}}, "label": "IC", "virtual_equity_pct": 50.0,
                        "overalloc_min_res_pct": 10.0, "priority": 2}]}

    def resolve(spec, _db):
        return [ME.ResolvedMember(spec=s, class_name=c["experts"][0]["class"], config=copy.deepcopy(c),
                                  symbols=tuple(c["enabled_instruments"]), uses_options=False)
                for s, c in zip(spec.members, (ed, ic))]

    monkeypatch.setattr(ME, "resolve_members", resolve)
    with hermetic_providers():
        first = ME.run_multi_expert(copy.deepcopy(raw), db=None)
        second = ME.run_multi_expert(copy.deepcopy(raw), db=None)
    assert first["combined"]["total_trades"] > 0
    assert all(m["trades"] > 0 for m in first["members"]), [(m["label"], m["trades"]) for m in first["members"]]
    a, b = (json.dumps(r, sort_keys=True, default=str).encode() for r in (first, second))
    assert a == b

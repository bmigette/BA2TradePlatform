"""Multi-expert engine (plan Task 11): on a run with MORE than one member, each member decides on ITS OWN universe and
through ITS OWN screener gate (and screener-universe guard); a run without members (or with one) is unchanged.
Design docs/plans/2026-12-10-multi-expert-backtest-design.md."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import OrderRecommendation, Recommendation
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 4)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
END = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day)
FLAT = [100.0] * len(DAYS)
BARS = {"SYN": H.bar_rows(DAYS, FLAT), "ALT": H.bar_rows(DAYS, FLAT), "ZZZ": H.bar_rows(DAYS, FLAT)}


class _Recorder(MarketExpertInterface):
    """HOLDs everything; records every symbol the engine asks it about."""
    def __init__(self, id, ps):
        super().__init__(id)
        self.asked = set()

    @classmethod
    def description(cls):
        return "recording stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        self.asked.add(getattr(self, "_gather_symbol", None))
        return Recommendation(signal=OrderRecommendation.HOLD, confidence=50.0, current_price=100.0,
                              details="stub", expected_profit_percent=0.0)


def _member(iid, label, symbols, member_config=None):
    return {"instance_id": iid, "label": label, "symbols": symbols, "pct": 50.0, "reserve": 0.0, "priority": 1,
            "factory": lambda i, ps: _Recorder(i, ps), "member_config": member_config or {}}


def _run(members, *, multi_block, account_id, bars=None):
    engine, account, _ps, ctx = H.build(members, bars or {s: BARS[s] for s in ("SYN", "ALT")}, start=START, end=END,
                                        account_id=account_id, shared_book=multi_block, multi_block=multi_block)
    try:
        engine.run()
    finally:
        ctx.__exit__(None, None, None)
    return engine, {e[1]: e[0].asked for e in engine.experts}


def test_each_member_is_asked_only_about_its_own_symbols():
    _engine, asked = _run([_member(401, "A", ["SYN"]), _member(402, "B", ["ALT"])], multi_block=True,
                          account_id=401)
    assert asked == {401: {"SYN"}, 402: {"ALT"}}


def test_an_engine_without_members_asks_every_expert_about_the_run_universe():
    """Today's single-config behaviour (no ``multi_expert`` block): every expert sees the whole run universe."""
    _engine, asked = _run([_member(411, "A", ["SYN"]), _member(412, "B", ["ALT"])], multi_block=False,
                          account_id=411)
    assert asked == {411: {"SYN", "ALT"}, 412: {"SYN", "ALT"}}


@pytest.fixture
def fake_gate(monkeypatch):
    """Each runtime names the symbols its gate allows; proves the ENGINE routes each member through its own."""
    from app.services.backtest import daily_engine as E
    calls = []

    def fake(runtime, as_of_dt, cache, *, intraday, gate=None, wheel=None):
        if not runtime:
            return None
        calls.append(runtime["name"])
        return runtime["allowed"]
    monkeypatch.setattr(E, "_screened_symbols_for_bar", fake)
    return calls


def test_each_member_enters_through_its_own_screener_gate(fake_gate):
    a = _member(421, "A", ["SYN", "ALT"], {"screener_runtime": {"name": "a", "allowed": ["ALT"]}})
    b = _member(422, "B", ["SYN", "ALT"])                                           # no screener: its whole universe
    engine, asked = _run([a, b], multi_block=True, account_id=421)
    assert asked == {421: {"ALT"}, 422: {"SYN", "ALT"}}
    assert set(fake_gate) == {"a"}
    assert engine.screener_universe_record() is None                                # no member carries a guard


def test_the_screener_guard_is_per_member_not_the_union(fake_gate):
    """B's gate selects SYN: inside the run's UNION universe (A holds it), outside B's own. The run-level guard would
    have passed it; B's own guard refuses, naming B. A's warn-mode selection outside its universe only warns."""
    from app.services.backtest.daily_engine import ScreenerUniverseRefusal
    a = _member(431, "A", ["SYN"], {"screener_runtime": {"name": "a", "allowed": ["SYN", "ZZZ"]},
                                    "screener_universe_guard": "warn"})
    b = _member(432, "B", ["ALT"], {"screener_runtime": {"name": "b", "allowed": ["ALT", "SYN"]},
                                    "screener_universe_guard": "refuse",
                                    "screener_static_universe": ["ALT"]})
    engine, asked = _run([a, b], multi_block=True, account_id=431)
    assert asked == {431: {"SYN"}, 432: {"ALT"}}           # a selection outside a member's universe never enters
    rec = engine.screener_universe_record()
    assert set(rec["members"]) == {"431", "432"}
    ra, rb = rec["members"]["431"], rec["members"]["432"]
    # the fake gate returns the SAME list every bar = one decision (the real gates memoise per decision key)
    assert (ra["label"], ra["mode"], ra["decisions"], ra["outside_static_universe"]) == ("A", "warn", 1, 1)
    assert (rb["label"], rb["mode"], rb["decisions"], rb["outside_static_universe"]) == ("B", "refuse", 1, 1)
    assert rb["first_examples"][0]["symbol"] == "SYN"
    with pytest.raises(ScreenerUniverseRefusal, match=r"member B \(instance 432\)"):
        engine.refuse_if_screener_universe_outside()


def test_a_warn_only_member_guard_never_refuses(fake_gate, caplog):
    a = _member(441, "A", ["SYN"], {"screener_runtime": {"name": "a", "allowed": ["SYN", "ALT"]},
                                    "screener_universe_guard": "warn"})
    b = _member(442, "B", ["ALT"])
    engine, _asked = _run([a, b], multi_block=True, account_id=441)
    engine.refuse_if_screener_universe_outside()                     # warns, does not raise
    assert engine.screener_universe_record()["members"]["441"]["outside_static_universe"] == 1


def test_a_bad_member_guard_mode_refuses_at_construction():
    with pytest.raises(ValueError, match="screener_universe_guard"):
        _run([_member(451, "A", ["SYN"], {"screener_universe_guard": "maybe"}), _member(452, "B", ["ALT"])],
             multi_block=True, account_id=451)


def test_a_one_member_block_takes_the_run_level_path(fake_gate):
    """One member: no per-member runtime is built (``_members`` stays None); the run level decides as it always has."""
    engine, asked = _run([_member(461, "A", ["SYN", "ALT"], {"screener_runtime": {"name": "a", "allowed": ["ALT"]}})],
                         multi_block=True, account_id=461)
    assert engine._members is None
    assert asked == {461: {"SYN", "ALT"}} and fake_gate == []        # the run level carries no runtime here


# --------------------------------------------------------------------------------- market-condition gate check
def _gated(field, leaf_id):
    return [{"id": f"{leaf_id}-entry", "conditions": {"all": [{"id": leaf_id, "field": field, "op": "<",
                                                               "value": 25.0}]}}]


def _mc_block(iid, profile, rules, live_profile=None):
    member_config = {"experts": [{"class": "FMPRating", "settings": ({} if live_profile else
                                                                     {"market_condition_profile": profile})}],
                     "entry_rules": rules}
    live = ({"class_name": "FMPRating", "decoded": {"market_condition_profile": live_profile}}
            if live_profile else None)
    return {"instance_id": iid, "label": f"m{iid}", "member_config": member_config, "live": live}


def test_each_member_serves_only_its_own_gates():
    """Each member's rules sit in its own block; the check reads them against THAT member's profile, not as shared
    rules every expert evaluates (which would refuse a gated >1-member run that is correct)."""
    from app.services.backtest.seam_wiring import assert_each_expert_serves_its_gates
    a = _mc_block(1, "ohlcv-v1", _gated("underlying_adx_14", "a-adx"))
    b = _mc_block(2, "ta-structure-v1", _gated("structure_state", "b-state"))
    cfg = {"experts": [a["member_config"]["experts"][0], b["member_config"]["experts"][0]],
           "multi_expert": {"members": [a, b]}}
    assert assert_each_expert_serves_its_gates(cfg) is None


def test_a_member_reading_another_members_profile_is_refused():
    from app.services.backtest.seam_wiring import assert_each_expert_serves_its_gates
    a = _mc_block(1, "ohlcv-v1", _gated("structure_state", "a-state"))               # A's profile cannot serve it
    b = _mc_block(2, "ta-structure-v1", _gated("structure_state", "b-state"))
    cfg = {"experts": [a["member_config"]["experts"][0], b["member_config"]["experts"][0]],
           "multi_expert": {"members": [a, b]}}
    with pytest.raises(ValueError, match="a-state"):
        assert_each_expert_serves_its_gates(cfg)


def test_a_live_members_gates_are_served_by_its_live_profile():
    """A live member's profile is its raw setting (``live.decoded``), not ``experts[i].settings``."""
    from app.services.backtest.seam_wiring import assert_each_expert_serves_its_gates
    a = _mc_block(1, None, _gated("structure_state", "a-state"), live_profile="ta-structure-v1")
    b = _mc_block(2, "ohlcv-v1", _gated("underlying_adx_14", "b-adx"))
    cfg = {"experts": [a["member_config"]["experts"][0], b["member_config"]["experts"][0]],
           "multi_expert": {"members": [a, b]}}
    assert assert_each_expert_serves_its_gates(cfg) is None
    a = _mc_block(1, None, _gated("structure_state", "a-state"), live_profile="ohlcv-v1")
    cfg["multi_expert"]["members"][0] = a
    with pytest.raises(ValueError, match="a-state"):
        assert_each_expert_serves_its_gates(cfg)


def test_run_level_rules_still_count_against_every_member():
    from app.services.backtest.seam_wiring import assert_each_expert_serves_its_gates
    a = _mc_block(1, "ohlcv-v1", [])
    b = _mc_block(2, "ta-structure-v1", [])
    cfg = {"experts": [a["member_config"]["experts"][0], b["member_config"]["experts"][0]],
           "entry_rules": _gated("structure_state", "shared-state"), "multi_expert": {"members": [a, b]}}
    with pytest.raises(ValueError, match="shared-state"):
        assert_each_expert_serves_its_gates(cfg)


def test_member_panel_gates_are_listed_for_the_end_of_run_check():
    """The handler runs each member's ``assert_complete`` (job-fatal) from this list; an engine without members has
    none (its run-level gate is checked as before)."""
    from app.services.backtest.daily_engine import _MemberRuntime
    engine, _asked = _run([_member(471, "A", ["SYN"]), _member(472, "B", ["ALT"])], multi_block=True, account_id=471)
    assert engine.member_screen_gates() == []
    sentinel = object()
    engine._members[471] = _MemberRuntime(471, "A", frozenset({"SYN"}), {"criteria_version": "x"}, sentinel)
    assert engine.member_screen_gates() == [sentinel]
    engine._members = None
    assert engine.member_screen_gates() == []


# --------------------------------------------------------------------- review findings (bypass/basket, manage bars)
class _BypassRecorder(_Recorder):
    bypasses_classic_rm = True


class _BasketRecorder(_Recorder):
    analyzes_as_basket = True


@pytest.fixture
def dated_gate(monkeypatch):
    """Like ``fake_gate`` but records (runtime name, bar date) per call, and stubs the bypass/basket passes (the gate
    is under test, not their trading)."""
    from app.services.backtest import daily_engine as E
    calls = []

    def fake(runtime, as_of_dt, cache, *, intraday, gate=None, wheel=None):
        if not runtime:
            return None
        calls.append((runtime["name"], as_of_dt.date()))
        return runtime["allowed"]
    monkeypatch.setattr(E, "_screened_symbols_for_bar", fake)
    monkeypatch.setattr(E.DailyBacktestEngine, "_run_bypass_expert_bar", lambda *a, **k: None)
    monkeypatch.setattr(E.DailyBacktestEngine, "_run_basket_expert_bar", lambda *a, **k: None)
    return calls


@pytest.mark.parametrize("kind", ["bypass", "basket"])
def test_a_bypass_or_basket_member_counts_its_own_gate_and_guard(dated_gate, kind):
    """Single-expert evaluates the gate (and counts its guard) for EVERY expert type; a >1-member run does the same
    per member, so a bypass/basket member's guard is never silently inert."""
    factory = (lambda i, ps: _BypassRecorder(i, ps)) if kind == "bypass" else (lambda i, ps: _BasketRecorder(i, ps))
    a = {**_member(481, "A", ["SYN"], {"screener_runtime": {"name": "a", "allowed": ["SYN", "ZZZ"]},
                                       "screener_universe_guard": "refuse"}),
         "factory": factory, "bypass": kind == "bypass"}
    b = _member(482, "B", ["ALT"])
    engine, _asked = _run([a, b], multi_block=True, account_id=481 if kind == "bypass" else 491)
    assert {name for name, _d in dated_gate} == {"a"}
    assert {d for _n, d in dated_gate} == set(DAYS)
    rec = engine.screener_universe_record()["members"]["481"]
    assert (rec["decisions"], rec["outside_static_universe"]) == (1, 1)
    from app.services.backtest.daily_engine import ScreenerUniverseRefusal
    with pytest.raises(ScreenerUniverseRefusal, match=r"member A \(instance 481\)"):
        engine.refuse_if_screener_universe_outside()


def test_a_member_gate_is_evaluated_on_manage_only_bars(dated_gate):
    """Entry on Tuesdays only, management every bar: single-expert evaluates the gate on every bar that runs a pass
    (entry OR manage); so does each member."""
    a = {**_member(501, "A", ["SYN"], {"screener_runtime": {"name": "a", "allowed": ["SYN"]}}),
         "settings": {"execution_schedule_enter_market": (
             {"days": {d: d == "tuesday" for d in ("monday", "tuesday", "wednesday", "thursday", "friday",
                                                   "saturday", "sunday")}}, "json"),
             "execution_schedule_open_positions": (
                 {"days": {d: True for d in ("monday", "tuesday", "wednesday", "thursday", "friday",
                                             "saturday", "sunday")}}, "json")}}
    b = _member(502, "B", ["ALT"])
    engine, asked = _run([a, b], multi_block=True, account_id=501)
    assert {d for _n, d in dated_gate} == set(DAYS)
    assert asked[501] == {"SYN"}


@pytest.mark.parametrize("key,value", [("screener_runtime", {"name": "run", "allowed": ["SYN"]}),
                                       ("screener_universe_guard", "refuse")])
def test_a_stray_run_level_screener_key_refuses_on_a_multi_member_run(key, value):
    """Per-member on a >1-member run: a run-level copy would be silently ignored, so it refuses."""
    with pytest.raises(ValueError, match=key):
        H.build([_member(511, "A", ["SYN"]), _member(512, "B", ["ALT"])], {s: BARS[s] for s in ("SYN", "ALT")},
                start=START, end=END, account_id=511, shared_book=True, multi_block=True,
                extra_config={key: value})


def test_screener_gate_results_are_per_member_on_a_multi_member_run():
    from app.services.backtest.daily_backtest_handler import screener_gate_results
    from app.services.backtest.daily_engine import _MemberRuntime

    class _Gate:
        def diagnostics(self):
            return {"no_price_candidate_decisions": 2}

    class _Engine:
        _screen_gate = None
        _members = {7: _MemberRuntime(7, "A", frozenset({"SYN"}),
                                      {"criteria_version": "live-daily-v2", "panel": "screener_panels/fp",
                                       "panel_fingerprint": "fp"}, _Gate()),
                    8: _MemberRuntime(8, "B", frozenset({"ALT"}), None)}
    rec = screener_gate_results(_Engine(), {"multi_expert": {"members": [{}, {}]}})
    assert rec == {"members": {"7": {"label": "A", "criteria_version": "live-daily-v2", "panel": "screener_panels/fp",
                                     "panel_fingerprint": "fp", "behaviour": "post-fix",
                                     "no_price_candidate_decisions": 2}}}

    class _Single:
        _screen_gate = _Gate()
        _members = None
    assert screener_gate_results(_Single(), {"screener_runtime": {"criteria_version": "v", "panel_fingerprint": "f"}}) \
        == {"criteria_version": "v", "panel_fingerprint": "f", "behaviour": "post-fix", "no_price_candidate_decisions": 2}
    assert screener_gate_results(_Single(), {}) is None

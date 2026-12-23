"""A dead FMP must neither abort nor hold the paths that protect open positions (2026-12-22).

TRACE of a failed earnings read in the live exit pass, before this change:
``get_past_earnings`` -> ``FMPError`` -> ``DaysToEarningsCondition`` re-raised it (``absorb_if_benign`` knows OSError
only) -> ``TradeActionEvaluator`` re-raised -> ``TradeManager`` caught it per recommendation. The other positions were
evaluated, but THIS position lost every exit rule after the earnings one (stop, take-profit, close), and each symbol
waited out the vendor's retries under the expert's open_positions lock (a second pass gives up after 0.5 s).
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

import ba2_common.core.TradeConditions as TC
from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator
from ba2_providers import fmp_common as fc
from ba2_trade_platform.core import fmp_live_price as flp
from ba2_trade_platform.core import TradeManager as tm_mod
from ba2_trade_platform.core.types import AnalysisUseCase, OrderRecommendation, OrderStatus, TransactionStatus
from tests.factories import (
    create_account_definition, create_event_action, create_expert_instance, create_recommendation, create_ruleset,
    create_trading_order, create_transaction, link_rule_to_ruleset)

SYMBOLS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {})
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)


def _tighten(monkeypatch, module, name, seconds):
    """The same policy shape with a short clock, so that a test does not wait out the real one."""
    p = getattr(fc, name)
    monkeypatch.setattr(module, name, replace(p, per_call_s=seconds, total_failed_s=seconds, gate_wait_s=seconds / 4,
                                              cool_off_s=30, retry_pause_s=0.01))
    monkeypatch.setattr(fc, "RETRY_READ_S", seconds)
    monkeypatch.setattr(fc, "_FMPSDK_TIMEOUT_S", seconds * 0.8)


def _hanging_sdk(release, own_timeout):
    """An fmpsdk call on a dead FMP: the first try ends with its own read timeout, the next ones would hang on."""
    waits = iter([own_timeout])
    return lambda **k: release.wait(next(waits, 20)) or None


def _hanging_get(asked, scale):
    """``requests.get`` on a dead FMP: gives up after the caller's read timeout (scaled down)."""
    def get(*a, timeout=None, **k):
        asked.append(timeout)
        time.sleep(min(timeout, 15) * scale)
        raise fc.requests.exceptions.ReadTimeout("dead")
    return get


class _Expert:
    def get_setting_with_interface_default(self, key, log_warning=True):
        return True


class _Account:
    def __init__(self, account_id):
        self.id = account_id

    def has_pending_closing_order(self, transaction_id):
        return False

    def get_instrument_current_price(self, symbol, price_type="bid"):
        return 100.0


@pytest.fixture
def exits(monkeypatch):
    """Six open positions; the FIRST exit rule asks for the earnings date, the second closes anything open."""
    import ba2_common.core.TradeActionEvaluator as tae_mod
    import ba2_trade_platform.core.utils as core_utils
    import ba2_trade_platform.modules.accounts as accounts_mod
    account = create_account_definition()
    ruleset = create_ruleset(name="exits")
    earnings = create_event_action(name="close before earnings", actions={"a": {"action_type": "close"}}, triggers={
        "t": {"event_type": "days_to_earnings", "operator": "<=", "value": 5}})
    stop = create_event_action(name="protective close", actions={"a": {"action_type": "close"}}, triggers={
        "t": {"event_type": "days_opened", "operator": ">=", "value": -1}})
    link_rule_to_ruleset(ruleset.id, earnings.id, 0)
    link_rule_to_ruleset(ruleset.id, stop.id, 1)
    inst = create_expert_instance(account_id=account.id, open_positions_ruleset_id=ruleset.id)
    for sym in SYMBOLS:
        create_recommendation(instance_id=inst.id, symbol=sym, recommended_action=OrderRecommendation.SELL,
                              subtype=AnalysisUseCase.OPEN_POSITIONS)
        txn = create_transaction(symbol=sym, status=TransactionStatus.OPENED, expert_id=inst.id)
        create_trading_order(account_id=account.id, symbol=sym, status=OrderStatus.FILLED, transaction_id=txn.id)
    monkeypatch.setattr(core_utils, "get_expert_instance_from_id", lambda expert_id, use_cache=True: _Expert())
    monkeypatch.setattr(accounts_mod, "get_account_class", lambda provider: _Account)
    fired = {}

    def execute(self, submit_to_broker=True):
        fired[self.instrument_name] = [r["rule_name"] for r in self.rule_evaluations if r.get("executed")]
        return []
    monkeypatch.setattr(tae_mod.TradeActionEvaluator, "execute", execute)
    return inst.id, fired


def _wire(monkeypatch, answer):
    """The real FMP earnings path down to ``fmp_list_call``, with ``answer()`` as the vendor."""
    asked = []

    class Details:
        def get_past_earnings(self, symbol, **k):
            asked.append(symbol)
            fc.fmp_list_call(answer, symbol=symbol, endpoint="historical_earning_calendar")
            return {"earnings": []}
    monkeypatch.setattr(TC, "_provider_resolver", lambda category, name, **k: Details(), raising=False)
    return asked


def test_a_missing_earnings_date_costs_a_position_none_of_its_other_exit_rules(exits, monkeypatch):
    expert_id, fired = exits
    _tighten(monkeypatch, tm_mod, "FAIL_FAST_EXIT", 0.2)
    asked = _wire(monkeypatch, lambda: None)
    tm_mod.TradeManager().process_open_positions_recommendations(expert_id)
    assert fired == {s: ["protective close"] for s in SYMBOLS} and set(asked) == set(SYMBOLS)


def test_an_fmp_that_hangs_holds_the_exit_pass_for_one_call_not_one_per_position(exits, monkeypatch):
    expert_id, fired = exits
    _tighten(monkeypatch, tm_mod, "FAIL_FAST_EXIT", 0.5)
    release = threading.Event()
    _wire(monkeypatch, _hanging_sdk(release, 0.5))
    t0 = time.monotonic()
    tm_mod.TradeManager().process_open_positions_recommendations(expert_id)
    took = time.monotonic() - t0
    release.set()
    assert len(fired) == len(SYMBOLS) and took < 0.5 * 2 + 2


def test_a_quota_error_does_not_abort_the_exit_rules_either(exits, monkeypatch):
    expert_id, fired = exits
    monkeypatch.setattr(fc.time, "sleep", lambda s: None)      # it keeps its full patience, without the wait here
    monkeypatch.setattr(fc, "_gate_arm", lambda d: None)
    _wire(monkeypatch, lambda: {"Error Message": "Limit Reach"})
    tm_mod.TradeManager().process_open_positions_recommendations(expert_id)
    assert fired == {s: ["protective close"] for s in SYMBOLS}


def test_the_account_refresh_reads_fmp_under_the_exit_policy(monkeypatch):
    """It sends the staged stop replacements, and it reads SPY from FMP before any order work."""
    seen = []
    tm = tm_mod.TradeManager()
    monkeypatch.setattr(tm, "_publish_market_regime", lambda: seen.append(fc.current_fail_fast()))
    monkeypatch.setattr(tm, "_publish_benchmark_regime", lambda: None)
    monkeypatch.setattr(tm_mod, "get_all_instances", lambda *a, **k: [])
    tm.refresh_accounts()
    assert seen == [tm_mod.FAIL_FAST_EXIT] and fc.current_fail_fast() is None


def test_a_dead_fmp_is_one_error_per_endpoint_in_an_exit_pass(exits, monkeypatch, tmp_path):
    """Not one per position: 50 identical ERROR lines per pass hide the one that matters."""
    import logging
    from ba2_providers import get_provider
    expert_id, fired = exits
    _tighten(monkeypatch, tm_mod, "FAIL_FAST_EXIT", 0.2)
    _tighten(monkeypatch, flp, "FAIL_FAST_PRICE", 0.2)
    monkeypatch.setattr("ba2_common.config.CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr("ba2_common.config.get_app_setting", lambda k, *a: "k")
    monkeypatch.setattr("ba2_providers.ohlcv.FMPOHLCVProvider.get_app_setting", lambda k, *a: "k", raising=False)

    def refuse(*a, **k):
        raise fc.requests.exceptions.ConnectionError("dead")
    monkeypatch.setattr(fc.requests, "get", refuse)
    _wire(monkeypatch, lambda: None)
    real = TC.DaysToEarningsCondition.evaluate

    def evaluate(self):                                     # each position also reads its price and its daily bars
        flp.fetch_fmp_last_prices([self.instrument_name], api_key="k")
        try:
            fc.fmp_http_get("https://example.invalid", endpoint="historical-price-full", symbol=self.instrument_name)
        except fc.FMPError:
            pass
        return real(self)
    monkeypatch.setattr(TC.DaysToEarningsCondition, "evaluate", evaluate)
    seen = []

    class H(logging.Handler):
        def emit(self, r):
            if r.levelno >= logging.ERROR and "FMP" in r.getMessage() and "API key" not in r.getMessage():
                seen.append(r.getMessage())
    h, loggers = H(), [logging.getLogger("ba2_common"), logging.getLogger("ba2_trade_platform")]
    [lg.addHandler(h) for lg in loggers]
    try:
        tm_mod.TradeManager().process_open_positions_recommendations(expert_id)
    finally:
        [lg.removeHandler(h) for lg in loggers]
    assert len(fired) == len(SYMBOLS)
    assert len(seen) == 3, seen                             # quote, earnings calendar, daily bars


# ------------------------------------------------------------------------------ live prices
def test_live_prices_give_up_within_the_price_policy(monkeypatch):
    _tighten(monkeypatch, flp, "FAIL_FAST_PRICE", 0.5)
    asked = []
    monkeypatch.setattr(fc.requests, "get", _hanging_get(asked, 0.04))
    t0 = time.monotonic()
    for sym in SYMBOLS:                                     # one read per symbol, as an exit pass does
        assert flp.fetch_fmp_last_prices([sym], api_key="k") == {}
    took = time.monotonic() - t0
    # its own 15 s first (a slow answer is an answer), one retry, then the endpoint is refused
    assert took < 2.5 and asked == [15, 0.5]


def test_the_price_policy_is_a_few_seconds():
    assert fc.FAIL_FAST_PRICE.per_call_s <= 6 and fc.FAIL_FAST_PRICE.gate_wait_s <= 2
    assert fc.FAIL_FAST_EXIT.per_call_s <= 10


# ------------------------------------------------------------------------------ penny
@pytest.fixture
def penny(monkeypatch):
    import logging
    from ba2_experts.PennyMomentumTrader import data_gathering as dg

    class P(dg.DataGatheringMixin):
        logger = logging.getLogger("penny-test")
        regular = True

        def _is_regular_session(self):
            return self.regular
    monkeypatch.setattr("ba2_common.config.get_app_setting", lambda k: "k")
    return dg, P()


@pytest.mark.parametrize("regular", [True, False])
def test_penny_quotes_fail_fast_in_and_out_of_the_session(penny, monkeypatch, regular):
    dg, p = penny
    p.regular = regular
    _tighten(monkeypatch, dg, "FAIL_FAST_PRICE", 0.5)
    _tighten(monkeypatch, dg, "FAIL_FAST_AFTERMARKET", 0.3)
    release = threading.Event()
    monkeypatch.setattr(fc.requests, "get", _hanging_get([], 0.04))
    import fmpsdk
    monkeypatch.setattr(fmpsdk, "quote", _hanging_sdk(release, 0.5))
    t0 = time.monotonic()
    out = p._get_fmp_quotes(SYMBOLS)
    took = time.monotonic() - t0
    release.set()
    assert out == {s: None for s in SYMBOLS} and took < 3.5


@pytest.mark.parametrize("phase", ["_phase_0_review", "_phase_5_monitor", "_phase_6_eod", "_eod_flat_close_all",
                                   "evaluate_conditions_now"])
def test_every_penny_phase_that_handles_open_positions_runs_under_the_exit_policy(phase, monkeypatch):
    from ba2_experts.PennyMomentumTrader import monitoring as mon

    class Reached(Exception):
        pass

    class Spy(mon.MonitoringPhasesMixin):
        def __getattr__(self, name):                         # the first thing the phase touches
            raise Reached(fc.current_fail_fast().name if fc.current_fail_fast() else None)
    with pytest.raises(Reached, match="exit"):
        getattr(Spy(), phase)(*([] if phase == "evaluate_conditions_now" else [None]))
    assert fc.current_fail_fast() is None


# ------------------------------------------------------------------------------ backtest identity
def test_the_condition_still_raises_what_a_hermetic_backtest_raises(monkeypatch):
    """A cache miss / a network refusal of a backtest is another class than a vendor failure."""
    from datetime import date
    from types import SimpleNamespace
    from ba2_common.core.types import ExpertEventType

    class Acct:
        id = 1

        def _as_of_date(self):
            return date(2024, 4, 5)

    def cond(exc):
        class Details:
            def get_past_earnings(self, *a, **k):
                raise exc
        monkeypatch.setattr(TC, "_provider_resolver", lambda *a, **k: Details(), raising=False)
        return TC.create_condition(ExpertEventType.N_DAYS_TO_EARNINGS, Acct(), "MSFT",
                                   SimpleNamespace(created_at=None, instance_id=1, symbol="MSFT", data={}),
                                   operator_str=">=", value=0)
    for exc in (fc.FMPHistoryCacheMiss("x"), fc.FMPHermeticViolation("x"), KeyError("defect")):
        with pytest.raises(type(exc)):
            cond(exc).evaluate()
    for exc in (fc.FMPNoAnswer("x"), fc.FMPError("Limit Reach")):
        with pytest.raises(type(exc)):                      # the evaluator decides, per rule
            cond(exc).evaluate()

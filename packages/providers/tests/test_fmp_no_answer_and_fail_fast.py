"""How long a caller may wait on a dead or throttled FMP (2026-12-22).

``FMPNoAnswer`` (timeout, connection, 5xx, undecodable body) says nothing about the quota: one short
retry, not the 105 s kept for rate limits. The shared pause is bounded per call. Inside
``fmp_fail_fast`` (live prices, exits, page cards) a call has a wall-clock limit, and an endpoint that
used up its allowance is refused at once for a cool-off, so N symbols do not each pay for it.
"""
from __future__ import annotations

import threading
import time as real_time

import pytest
import requests

from ba2_common.core.failure_modes import VendorUnavailable
from ba2_providers import fmp_common as fc

LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class _Resp:
    content = b"[]"

    def __init__(self, body=(), status=200, headers=None):
        self._body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        return None


class _Clock:
    def __init__(self):
        self.now, self.sleeps, self.after_sleep = 1000.0, [], None

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s
        if self.after_sleep:
            self.after_sleep()


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(fc, "_now", lambda: c.now)
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)
    monkeypatch.setattr(fc.time, "sleep", c.sleep)
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {}, raising=False)
    return c


def _http(getter, clock, **kw):
    return fc.fmp_http_get("https://example.invalid", endpoint="x", sleep=clock.sleep, getter=getter, **kw)


def _raises(exc, calls=None):
    def _get(*a, **k):
        if calls is not None:
            calls.append(k.get("timeout"))
        raise exc
    return _get


# ---------------------------------------------------------------------- the failure class
def test_no_answer_is_an_fmp_error_and_a_rate_limit_is_not_a_no_answer(clock):
    assert issubclass(fc.FMPNoAnswer, fc.FMPError) and issubclass(fc.FMPError, VendorUnavailable)
    with pytest.raises(fc.FMPError) as e:
        fc.fmp_list_call(lambda: LIMIT)
    assert not isinstance(e.value, fc.FMPNoAnswer)


def test_a_swallowed_failure_is_retried_once_after_a_short_pause(clock):
    calls = []
    with pytest.raises(fc.FMPNoAnswer):
        fc.fmp_list_call(lambda: calls.append(1))
    assert len(calls) == 2 and clock.sleeps == [5]
    answers = iter([None, [1]])
    assert fc.fmp_list_call(lambda: next(answers)) == [1]


def test_a_rate_limit_keeps_the_long_patience_also_after_a_no_answer(clock):
    answers = iter([None, LIMIT, LIMIT, LIMIT, [1]])
    assert fc.fmp_list_call(lambda: next(answers)) == [1]
    assert clock.sleeps[0] == 5 and sum(clock.sleeps) >= 5 + 15 + 30 + 60


def test_an_undecodable_body_is_a_no_answer(clock):
    calls = []
    with pytest.raises(fc.FMPNoAnswer, match="not JSON"):
        fc.fmp_json_call(lambda: calls.append(1) or _Resp(ValueError("<html>")), expect=list)
    assert len(calls) == 2 and sum(clock.sleeps) == 5


def test_http_timeouts_are_retried_once_the_other_transport_errors_as_before(clock):
    calls = []
    with pytest.raises(fc.FMPNoAnswer):
        _http(_raises(requests.exceptions.ReadTimeout("t"), calls), clock)
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(fc.FMPNoAnswer):
        _http(_raises(requests.exceptions.ConnectionError("dns"), calls), clock)
    assert len(calls) == 4


def test_http_statuses_are_classified(clock):
    with pytest.raises(fc.FMPNoAnswer):
        _http(lambda *a, **k: _Resp(status=503), clock)
    with pytest.raises(fc.FMPError) as e:
        _http(lambda *a, **k: _Resp(status=429), clock)
    assert not isinstance(e.value, fc.FMPNoAnswer)


# ---------------------------------------------------------------------- the shared pause is bounded
@pytest.fixture
def rearmed(clock):
    """Other threads re-arm the gate for ever."""
    clock.after_sleep = lambda: fc._gate_arm(30)
    fc._gate_arm(30)
    return clock


def test_a_pause_that_is_always_rearmed_does_not_hold_a_call_for_ever(rearmed):
    start, fired = rearmed.now, []
    assert fc.fmp_list_call(lambda: fired.append(rearmed.now) or [1]) == [1]
    assert fired[0] - start <= fc._GATE_MAX_WAIT_S + 3
    start = rearmed.now
    _http(lambda *a, **k: _Resp([]), rearmed)
    assert rearmed.now - start <= fc._GATE_MAX_WAIT_S + 3


def test_a_huge_retry_after_is_capped(clock):
    answers = iter([_Resp(status=429, headers={"Retry-After": "86400"}), _Resp([])])
    start = clock.now
    _http(lambda *a, **k: next(answers), clock)
    assert 300 <= clock.now - start <= 305


# ---------------------------------------------------------------------- fail fast
def _policy(name="test", **kw):
    return fc.FailFastPolicy(name, **{**dict(per_call_s=6, total_failed_s=6, gate_wait_s=2, cool_off_s=10), **kw})


def test_fail_fast_retries_no_answer_once_within_seconds(clock):
    """(A rate limit keeps its patience: ``test_fmp_rate_limit_is_normal``.)"""
    calls, start = [], clock.now
    with fc.fmp_fail_fast(_policy()), pytest.raises(fc.FMPNoAnswer):
        fc.fmp_list_call(lambda: calls.append(1))
    assert len(calls) == 2 and clock.now - start <= 6


def test_fail_fast_bounds_the_wall_clock_of_a_call_that_hangs(monkeypatch):
    """fmpsdk's own read timeout is 30 s and cannot be set per call: the first try has it, every later one is
    limited on the wall clock."""
    monkeypatch.setattr(fc, "RETRY_READ_S", 0.5)
    monkeypatch.setattr(fc, "_FMPSDK_TIMEOUT_S", 0.4)
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {})
    release = threading.Event()
    policy = _policy("hang", per_call_s=0.5, total_failed_s=0.5, gate_wait_s=0.1, cool_off_s=30)
    waits = iter([0.5])                                    # the first try ends with fmpsdk's own timeout
    t0 = real_time.monotonic()
    with fc.fmp_fail_fast(policy):
        with pytest.raises(fc.FMPNoAnswer):
            fc.fmp_list_call(lambda: release.wait(next(waits, 20)) or None, endpoint="quote")
        t1 = real_time.monotonic()
        for _ in range(50):                                # the other symbols of the pass
            with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
                fc.fmp_list_call(lambda: release.wait(20), endpoint="quote")
        t2 = real_time.monotonic()
        assert fc.fmp_list_call(lambda: [1], endpoint="another") == [1]      # the ledger is per endpoint
    release.set()
    assert t1 - t0 < 3 and t2 - t1 < 0.5


def test_fail_fast_gives_the_first_try_the_callers_timeout_and_the_retry_a_bounded_one(clock):
    seen = []
    with fc.fmp_fail_fast(_policy()), pytest.raises(fc.FMPNoAnswer):
        _http(_raises(requests.exceptions.ReadTimeout("t"), seen), clock, timeout=60)
    assert seen == [60, fc.RETRY_READ_S]


def test_the_retries_of_a_json_read_share_one_deadline(clock):
    start = clock.now

    def get():
        def slow(*a, **k):
            clock.now += 4
            return _Resp(ValueError("<html>"))
        return _http(slow, clock)
    with fc.fmp_fail_fast(_policy()), pytest.raises(fc.FMPNoAnswer):
        fc.fmp_json_call(get, expect=list, endpoint="x")
    assert clock.now - start <= 10                          # one call that ran over, never two full ones


def test_the_endpoint_is_asked_again_after_the_cool_off_and_a_success_clears_it(clock):
    def slow_dead():
        clock.now += 7
        return None
    with fc.fmp_fail_fast(_policy()):
        for sym in ("A", "B"):
            with pytest.raises(fc.FMPNoAnswer):
                fc.fmp_list_call(slow_dead, endpoint="quote", symbol=sym)
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            fc.fmp_list_call(lambda: [1], endpoint="quote")
        clock.now += 11
        assert fc.fmp_list_call(lambda: [1], endpoint="quote") == [1]
        assert fc.fmp_list_call(lambda: [2], endpoint="quote") == [2]


def test_fail_fast_ends_with_its_scope_and_the_inner_policy_wins(clock):
    outer, inner = _policy("outer"), _policy("inner")
    assert fc.current_fail_fast() is None
    with fc.fmp_fail_fast(outer):
        with fc.fmp_fail_fast(inner):
            assert fc.current_fail_fast() is inner
        assert fc.current_fail_fast() is outer
    assert fc.current_fail_fast() is None
    with pytest.raises(fc.FMPError):
        fc.fmp_list_call(lambda: LIMIT)
    assert sum(clock.sleeps) >= 105                         # outside: the long patience again


def test_a_healthy_slow_call_is_never_charged(clock):
    def slow_ok():
        clock.now += 5
        return [1]
    with fc.fmp_fail_fast(_policy()):
        for _ in range(20):
            assert fc.fmp_list_call(slow_ok, endpoint="quote") == [1]


def test_a_hermetic_run_is_refused_first_whatever_the_policy(clock):
    with fc.hermetic_fmp_history(), fc.fmp_fail_fast(_policy()), pytest.raises(fc.FMPHermeticViolation) as e:
        fc.fmp_list_call(lambda: [1], endpoint="quote")
    assert not isinstance(e.value, VendorUnavailable) and clock.sleeps == []


# ---------------------------------------------------------------------- one bad name or an outage
def _tally(total):
    return fc.NoAnswerTally("test inputs", total, 0.10)


def test_a_few_names_without_an_answer_are_not_an_outage():
    t = _tally(100)
    for i in range(100):
        if i % 12 == 0:                                     # 9 of 100, never two in a row
            t.no_answer(f"S{i}", fc.FMPNoAnswer("x"))
        else:
            t.answered()
    t = _tally(10)                                          # 2 of a small universe: still two names
    t.no_answer("A", fc.FMPNoAnswer("x")), t.answered(), t.no_answer("B", fc.FMPNoAnswer("x"))


def test_three_in_a_row_are_an_outage_at_once():
    t = _tally(600)
    t.no_answer("A", fc.FMPNoAnswer("x")), t.no_answer("B", fc.FMPNoAnswer("x"))
    with pytest.raises(fc.FMPNoAnswer, match="outage.*3 in a row"):
        t.no_answer("C", fc.FMPNoAnswer("x"))


def test_a_share_above_the_limit_is_an_outage():
    t = _tally(20)
    with pytest.raises(fc.FMPNoAnswer, match="outage.*3 of 20"):
        for i in range(20):
            t.no_answer(f"S{i}", fc.FMPNoAnswer("x")) if i % 3 == 0 else t.answered()


@pytest.mark.parametrize("total", [1, 2])
def test_a_tiny_list_with_no_answer_at_all_is_an_outage(total):
    t = _tally(total)
    with pytest.raises(fc.FMPNoAnswer, match="outage"):
        for i in range(total):
            t.no_answer(f"S{i}", fc.FMPNoAnswer("x"))


def test_the_policy_reaches_the_intraday_fetch_pool(monkeypatch, clock):
    """The bars a stop is evaluated on are fetched in a ThreadPoolExecutor, which copies no context."""
    import importlib
    from datetime import datetime, timedelta, timezone
    mod = importlib.import_module("ba2_providers.ohlcv.FMPOHLCVProvider")
    p = object.__new__(mod.FMPOHLCVProvider)
    p.api_key = "k"
    seen = []

    def fake(url, params=None, **k):
        seen.append(fc.current_fail_fast())
        return _Resp([])
    monkeypatch.setattr(fc, "fmp_http_get", fake)
    end = datetime(2026, 12, 22, tzinfo=timezone.utc)
    policy = _policy()
    with fc.fmp_fail_fast(policy):
        p._fetch_intraday_data("AAA", end - timedelta(days=30), end, "5min")
    assert len(seen) > 1 and set(seen) == {policy}
    seen.clear()
    p._fetch_intraday_data("AAA", end - timedelta(days=30), end, "5min")
    assert set(seen) == {None}                              # outside: the ordinary patience


def test_an_endpoint_that_serves_only_error_pages_is_refused_too(clock):
    """HTTP 200 with an HTML body: ``fmp_http_get`` sees an answer, ``fmp_json_call`` does not."""
    def get(sym):
        def slow(*a, **k):
            clock.now += 4
            return _Resp(ValueError("<html>"))
        return lambda: fc.fmp_http_get("u", endpoint="x", symbol=sym, sleep=clock.sleep, getter=slow)
    with fc.fmp_fail_fast(_policy()):
        for sym in ("A", "B"):
            with pytest.raises(fc.FMPNoAnswer, match="not JSON"):
                fc.fmp_json_call(get(sym), expect=list, endpoint="x", symbol=sym)
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            fc.fmp_json_call(get("C"), expect=list, endpoint="x", symbol="C")

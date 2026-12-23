"""A rate limit is normal operation; only a DEAD FMP fails fast (decided 2026-12-22).

FMP throttles the platform every day at the open: 858 rate-limit lines on dev on 2026-12-21, 15:40:31 to
16:07, all of them 429 / "Limit Reach", no timeout and no 5xx, up to attempt 3 of 4, and EVERY call succeeded.
So a rate-limited call keeps the backoff it had before the fail-fast work (commit b51eacdc): same attempts,
same patience, in every caller. The last test replays such an open on a virtual clock.
"""
from __future__ import annotations

import pytest
import requests

from ba2_providers import fmp_common as fc
from .fmp_open_simulation import HARSH_OPEN, OPEN_2026_12_21, SLOW_OPEN, simulate_open

LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}
PATIENT = [None, fc.FAIL_FAST_PRICE, fc.FAIL_FAST_AFTERMARKET, fc.FAIL_FAST_EXIT]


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
    monkeypatch.setattr(fc, "_ERROR_GATE_UNTIL", 0.0)
    monkeypatch.setattr(fc.time, "sleep", c.sleep)
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {})
    return c


@pytest.fixture
def logs(monkeypatch):
    seen = {"error": [], "warning": [], "debug": []}
    for level in seen:
        monkeypatch.setattr(fc.logger, level, lambda m, *a, _l=level, **k: seen[_l].append(str(m)))
    return seen


def _under(policy, fn):
    if policy is None:
        return fn()
    with fc.fmp_fail_fast(policy):
        return fn()


def _http(clock, answers, **kw):
    return fc.fmp_http_get("https://example.invalid", endpoint="quote", symbol=kw.pop("symbol", "AAA"),
                           sleep=clock.sleep, getter=lambda *a, **k: next(answers), **kw)


# ---------------------------------------------------------------------- the patience of b51eacdc, everywhere
@pytest.mark.parametrize("policy", PATIENT, ids=lambda p: p.name if p else "analysis")
def test_a_429_keeps_four_attempts_and_fifty_seconds_in_every_caller(policy, clock):
    t0 = clock.now
    ok = _under(policy, lambda: _http(clock, iter([_Resp(status=429)] * 3 + [_Resp([1])])))
    assert ok.json() == [1] and clock.now - t0 >= 5 + 15 + 30
    with pytest.raises(fc.FMPError) as e:
        _under(policy, lambda: _http(clock, iter([_Resp(status=429)] * 4)))
    assert not isinstance(e.value, fc.FMPNoAnswer)


@pytest.mark.parametrize("policy", PATIENT, ids=lambda p: p.name if p else "analysis")
def test_limit_reach_keeps_its_three_long_retries_in_every_caller(policy, clock):
    answers = iter([LIMIT, LIMIT, LIMIT, [1]])
    t0 = clock.now
    assert _under(policy, lambda: fc.fmp_list_call(lambda: next(answers), endpoint="e")) == [1]
    assert clock.now - t0 >= 15 + 30 + 60
    answers = iter([_Resp(LIMIT)] * 3 + [_Resp([1])])
    t0 = clock.now
    assert _under(policy, lambda: fc.fmp_json_call(lambda: next(answers), expect=list, endpoint="e")) == [1]
    assert clock.now - t0 >= 5 + 15 + 30


@pytest.mark.parametrize("policy", PATIENT, ids=lambda p: p.name if p else "analysis")
def test_a_pause_armed_by_a_rate_limit_is_waited_out_in_every_caller(policy, clock):
    fc._gate_arm(30)
    t0, fired = clock.now, []
    _under(policy, lambda: fc.fmp_list_call(lambda: fired.append(clock.now) or [1], endpoint="e"))
    assert fired[0] - t0 >= 30


def test_a_retry_after_of_two_minutes_is_honoured(clock):
    t0 = clock.now
    _http(clock, iter([_Resp(status=429, headers={"Retry-After": "120"}), _Resp([])]))
    assert clock.now - t0 >= 120


def test_a_page_keeps_its_short_budget(clock):
    t0 = clock.now
    with pytest.raises(fc.FMPError):
        _under(fc.FAIL_FAST_PAGE, lambda: _http(clock, iter([_Resp(status=429)] * 4)))
    assert clock.now - t0 <= 10


# ---------------------------------------------------------------------- never a dead endpoint
@pytest.mark.parametrize("policy", [*PATIENT[1:], fc.FAIL_FAST_PAGE], ids=lambda p: p.name)
def test_rate_limits_never_get_an_endpoint_refused_and_are_named(policy, clock, logs):
    for i in range(12):
        with pytest.raises(fc.FMPError, match="rate limited"):
            _under(policy, lambda: _http(clock, iter([_Resp(status=429)] * 4), symbol=f"S{i}"))
        with pytest.raises(fc.FMPError, match="rate limited"):
            _under(policy, lambda: fc.fmp_list_call(lambda: LIMIT, endpoint="quote", symbol=f"S{i}"))
    assert fc._FAIL_FAST_LEDGER == {}
    said = " ".join(sum(logs.values(), []))
    assert "rate limited" in said and "not answering" not in said and "did not answer" not in said


def test_a_rate_limit_answer_is_proof_of_life(clock):
    p = fc.FailFastPolicy("t", per_call_s=5, total_failed_s=5, gate_wait_s=1, cool_off_s=30)

    def dead():
        clock.now += 4                              # an error page after 4 s: not a timeout
        return None
    with fc.fmp_fail_fast(p):
        with pytest.raises(fc.FMPNoAnswer):
            fc.fmp_list_call(dead, endpoint="e", symbol="A")
        answers = iter([LIMIT, [1]])
        assert fc.fmp_list_call(lambda: next(answers), endpoint="e", symbol="B") == [1]
        with pytest.raises(fc.FMPNoAnswer):
            fc.fmp_list_call(dead, endpoint="e", symbol="A")            # counted from zero again
        assert fc.fmp_list_call(lambda: [2], endpoint="e", symbol="C") == [2]


# ---------------------------------------------------------------------- the bounded pause costs nobody a call
def test_a_try_made_because_the_wait_was_cut_short_does_not_use_up_an_attempt(clock):
    """b51eacdc waited for ever on a pause others keep re-arming; now a call tries after a while. If it is
    still throttled then, that try is free: it keeps all its attempts for when the pause is over."""
    rearm = {"on": True}
    clock.after_sleep = lambda: fc._gate_arm(30) if rearm["on"] else None
    fc._gate_arm(30)
    t0, calls = clock.now, []

    def get(*a, **k):
        calls.append(clock.now)
        if clock.now - t0 > 1700:                                       # a storm of half an hour
            rearm["on"] = False
        return _Resp([1]) if clock.now - t0 > 1700 else _Resp(status=429)
    assert fc.fmp_http_get("u", endpoint="x", sleep=clock.sleep, getter=get).json() == [1]
    assert len(calls) > 4 and calls[0] - t0 <= fc._GATE_MAX_WAIT_S + 3


def test_a_transport_error_of_others_does_not_hold_a_live_price(clock):
    fc._error_gate_arm(30)
    t0, fired = clock.now, []
    _under(fc.FAIL_FAST_PRICE, lambda: fc.fmp_list_call(lambda: fired.append(clock.now) or [1], endpoint="e"))
    assert fired[0] - t0 <= 2.5
    fc._error_gate_arm(30)
    t0 = clock.now
    fc.fmp_list_call(lambda: fired.append(clock.now) or [1], endpoint="e")
    assert fired[-1] - t0 >= 25                                         # an analysis waits, as before


# ---------------------------------------------------------------------- dead: refusal and its log
def _hang(clock, seconds=60):
    def get(*a, timeout=None, **k):
        clock.now += min(seconds, timeout)
        raise requests.exceptions.ReadTimeout("t")
    return get


def _dead(clock, symbol, endpoint="e"):
    with pytest.raises(fc.FMPNoAnswer):
        fc.fmp_http_get("u", endpoint=endpoint, symbol=symbol, sleep=clock.sleep, getter=_hang(clock))


def test_one_slow_symbol_does_not_get_the_endpoint_refused_for_the_others(clock):
    def error(*a, **k):
        clock.now += 11
        return _Resp(status=503)
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        for _ in range(4):
            with pytest.raises(fc.FMPNoAnswer):
                fc.fmp_http_get("u", endpoint="e", symbol="SLOW", sleep=clock.sleep, getter=error)
        assert _http_ok(clock, "FINE")
        for s in ("SLOW", "SLOW2"):
            with pytest.raises(fc.FMPNoAnswer):
                fc.fmp_http_get("u", endpoint="e", symbol=s, sleep=clock.sleep, getter=error)
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            _http_ok(clock, "FINE")


def test_after_the_cool_off_one_more_failure_is_enough(clock):
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        _dead(clock, "A"), _dead(clock, "B")
        clock.now += 31
        _dead(clock, "C")                                               # asked again, still dead
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            _http_ok(clock, "D")
        clock.now += 31
        assert _http_ok(clock, "E") and fc._FAIL_FAST_LEDGER == {}      # an answer clears it


def _http_ok(clock, symbol):
    return fc.fmp_http_get("u", endpoint="e", symbol=symbol, sleep=clock.sleep, getter=lambda *a, **k: _Resp([1]))


def test_a_timeout_repeated_on_an_endpoint_gets_it_refused(clock):
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        _dead(clock, "A")
        assert _FAIL(fc) == 1
        _dead(clock, "A")
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            _http_ok(clock, "B")


def _FAIL(mod):
    return len(mod._FAIL_FAST_LEDGER)


def test_a_dead_fmp_is_one_error_per_pass_and_endpoint(clock, logs):
    def a_pass():
        with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
            for i in range(20):
                for endpoint in ("earnings", "bars"):
                    _dead(clock, f"S{i}", endpoint)
                with fc.fmp_fail_fast(fc.FAIL_FAST_PRICE):
                    _dead(clock, f"S{i}", "quote")
    a_pass()
    assert len(logs["error"]) == 3 and {e for e in ("earnings", "bars", "quote")
                                        if any(e in m for m in logs["error"])} == {"earnings", "bars", "quote"}
    a_pass()
    assert len(logs["error"]) == 6                                      # the next pass says it again, once each


def test_prices_read_one_by_one_outside_a_pass_do_not_flood_either(clock, logs):
    for i in range(50):
        with fc.fmp_fail_fast(fc.FAIL_FAST_PRICE):
            _dead(clock, f"S{i}", "quote")
    assert len(logs["error"]) <= 2


# ---------------------------------------------------------------------- slow but answering
class _Vendor:
    """Answers after the given seconds (``"429"`` at once); a caller whose read timeout is shorter gets a timeout."""

    def __init__(self, clock, *script):
        self.clock, self.script, self.limits = clock, list(script), []

    def __call__(self, *a, timeout, **k):
        self.limits.append(timeout)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if step == "429":
            return _Resp(status=429)
        self.clock.now += min(step, timeout)
        if step > timeout:
            raise requests.exceptions.ReadTimeout("t")
        return _Resp([1])


@pytest.fixture
def inline(monkeypatch, clock):
    """``_run_within`` on the virtual clock (its real thread: the simulated open and the hanging-call tests)."""
    def within(fn, seconds):
        t0 = clock.now
        try:
            got = fn()
        finally:
            if clock.now - t0 > seconds:
                clock.now = t0 + seconds
                raise fc._CallTimeout("t")
        return got
    monkeypatch.setattr(fc, "_run_within", within)


def _ask(clock, vendor, policy, endpoint="quote", symbol="AAA", timeout=15):
    with fc.fmp_fail_fast(policy):
        return fc.fmp_http_get("u", endpoint=endpoint, symbol=symbol, sleep=clock.sleep, getter=vendor,
                               timeout=timeout).json()


@pytest.mark.parametrize("policy,timeout", [(fc.FAIL_FAST_PRICE, 15), (fc.FAIL_FAST_AFTERMARKET, 10),
                                            (fc.FAIL_FAST_EXIT, 60)], ids=lambda v: getattr(v, "name", v))
def test_the_first_try_has_the_callers_own_read_timeout(policy, timeout, clock, inline):
    v = _Vendor(clock, timeout - 1)
    assert _ask(clock, v, policy, timeout=timeout) == [1] and v.limits == [timeout]


@pytest.mark.parametrize("script", [(99, 12), ("429", 12), (99, "429", 12), ("429", 99, "429", 99, 12)])
def test_a_slow_answer_after_a_timeout_or_a_rate_limit_is_not_lost(script, clock, inline):
    assert _ask(clock, _Vendor(clock, *script), fc.FAIL_FAST_PRICE) == [1]


def test_the_retry_catches_an_answer_slower_than_the_callers_own_timeout(clock, inline):
    """An extended-hours quote gives up after 10 s; b51eacdc then had three more tries, there is one now."""
    v = _Vendor(clock, 11, 12)
    assert _ask(clock, v, fc.FAIL_FAST_AFTERMARKET, timeout=10) == [1] and v.limits == [10, 15]


def test_a_429_proves_fmp_alive_for_the_call_itself(clock, inline):
    """Two timeouts are a dead endpoint only if nothing was answered between them."""
    v = _Vendor(clock, 99, "429", 99, 1)
    assert _ask(clock, v, fc.FAIL_FAST_EXIT, timeout=60) == [1]
    assert v.limits[2] == 60                                            # the full read timeout again
    assert fc.fmp_http_get("u", endpoint="e", sleep=clock.sleep, timeout=60,
                           getter=_Vendor(clock, 99, "429", 99, 1)).json() == [1]        # an analysis too


def test_the_short_budget_starts_once_the_endpoint_was_refused(clock, inline):
    v = _Vendor(clock, 99)
    with pytest.raises(fc.FMPNoAnswer):
        _ask(clock, v, fc.FAIL_FAST_PRICE)                              # 15 s, then 15 s
    with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
        _ask(clock, v, fc.FAIL_FAST_PRICE, symbol="BBB")
    clock.now += fc.FAIL_FAST_PRICE.cool_off_s + 1
    with pytest.raises(fc.FMPNoAnswer):
        _ask(clock, v, fc.FAIL_FAST_PRICE, symbol="CCC")                # probation
    assert v.limits[:2] == [15, 15] and max(v.limits[2:]) <= fc.FAIL_FAST_PRICE.per_call_s


def test_a_page_has_the_short_budget_at_once(clock, inline):
    v = _Vendor(clock, 99)
    with pytest.raises(fc.FMPNoAnswer):
        _ask(clock, v, fc.FAIL_FAST_PAGE, timeout=60)
    assert max(v.limits) <= fc.FAIL_FAST_PAGE.per_call_s


def test_an_fmpsdk_call_that_took_its_whole_timeout_counts_as_one(clock, inline):
    """fmpsdk returns None for a timeout and for a refused connection; only the first is evidence of a dead endpoint."""
    def slow_none():
        clock.now += 35
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        with pytest.raises(fc.FMPNoAnswer):
            fc.fmp_list_call(slow_none, endpoint="e", symbol="A")
        with pytest.raises(fc.FMPNoAnswer, match="cool-off"):
            fc.fmp_list_call(lambda: [1], endpoint="e", symbol="B")


def test_old_failures_expire(clock, inline):
    v = _Vendor(clock, 99)
    with pytest.raises(fc.FMPNoAnswer):
        _ask(clock, v, fc.FAIL_FAST_EXIT)
    clock.now += 86400                                                  # nobody asked since yesterday
    v = _Vendor(clock, 99, 12)
    assert _ask(clock, v, fc.FAIL_FAST_EXIT) == [1] and v.limits == [15, 15]
    for symbol in ("A", "B"):                                           # failures spread over days never add up
        with pytest.raises(fc.FMPNoAnswer):
            with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
                fc.fmp_list_call(lambda: None, endpoint="z", symbol=symbol)
        clock.now += 86400
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        assert fc.fmp_list_call(lambda: [1], endpoint="z", symbol="C") == [1]


def test_waiting_out_a_rate_limit_is_not_unanswered_time_in_a_json_read(clock, inline):
    """The get inside waited 50 s for the throttle, then an error page came: the retry still has its budget."""
    html = _Resp(ValueError("<html>"))
    answers = iter([_Resp(status=429), _Resp(status=429), _Resp(status=429), html, _Resp([1])])

    def get():
        return fc.fmp_http_get("u", endpoint="e", sleep=clock.sleep, getter=lambda *a, **k: next(answers))
    fc._FAIL_FAST_LEDGER[("price", "e")] = entry = fc._DeadEntry()      # on probation: the short budget
    entry.seconds, entry.until, entry.timeouts = 99.0, clock.now - 1, 2
    with fc.fmp_fail_fast(fc.FAIL_FAST_PRICE):
        assert fc.fmp_json_call(get, expect=list, endpoint="e") == [1]


# ---------------------------------------------------------------------- the open of 2026-12-21
@pytest.mark.parametrize("seed", range(10))
def test_no_call_fails_during_a_throttled_open(seed):
    out = simulate_open(fc, OPEN_2026_12_21, seed=seed)
    assert out.failed == [] and out.calls == OPEN_2026_12_21.calls
    assert out.rate_limited > 300 and out.throttled_minutes >= 15                 # it really was throttled
    assert {p for p, _ in out.by_path} >= {"analysis", "price", "exit", "aftermarket"}


def test_a_far_harsher_open_loses_fewer_calls_than_before():
    """300 requests a minute for the same load: b51eacdc lost 39 calls (seed 0)."""
    out = simulate_open(fc, HARSH_OPEN)
    assert out.rate_limited > 500 and len(out.failed) < 39


@pytest.mark.parametrize("seed", range(5))
def test_no_call_is_lost_while_fmp_is_slow_and_throttled(seed):
    """A fifth of the answers take 4-12 s and timeouts alternate with the rate limits; the real ``_run_within``."""
    out = simulate_open(fc, SLOW_OPEN, seed=seed)
    assert out.failed == [] and out.throttled_minutes >= 15

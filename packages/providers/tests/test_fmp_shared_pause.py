"""One process, one FMP quota: ``fmp_list_call`` / ``fmp_json_call`` share the gate of ``fmp_http_get`` (2026-12-22).

Before, a 429 seen by ``fmp_http_get`` paused only the other ``fmp_http_get`` callers: the statements and
the earnings calls (fmpsdk, through ``fmp_list_call``) kept hitting the limit, and their own "Limit Reach"
answers paused nobody. The call's own patience (15 + 30 + 60 s) is unchanged.
"""
from __future__ import annotations

import pytest

from ba2_providers import fmp_common as fc

LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class _Resp:
    status_code, headers, content = 200, {}, b"[]"

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        return None


@pytest.fixture
def clock(monkeypatch):
    """Virtual time for the gate and the sleeps; ``clock.sleeps`` records every wait."""
    class Clock:
        now = 0.0
        sleeps: list = []

        def sleep(self, s):
            self.sleeps.append(s)
            self.now += s
    c = Clock()
    c.sleeps = []
    monkeypatch.setattr(fc, "_now", lambda: c.now)
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)
    monkeypatch.setattr(fc.time, "sleep", c.sleep)
    return c


def test_a_list_call_waits_out_a_cooldown_armed_by_someone_else(clock):
    fc._gate_arm(15)
    fired_at = []
    assert fc.fmp_list_call(lambda: fired_at.append(clock.now) or [1]) == [1]
    assert 15 <= fired_at[0] <= 20


def test_a_rate_limited_list_call_pauses_the_other_requests(clock):
    answers = iter([LIMIT, [1]])
    remaining = []

    def fn():
        remaining.append(fc.gate_remaining_seconds())
        return next(answers)

    seen_during_backoff = []
    real = clock.sleep

    def sleep(s):
        seen_during_backoff.append(fc.gate_remaining_seconds())
        real(s)

    assert fc.fmp_list_call(fn, sleep=sleep) == [1]
    assert remaining == [0.0, 0.0]                      # nobody fires while the gate is armed, us included
    assert seen_during_backoff[0] == 15


@pytest.mark.parametrize("answer", [LIMIT, "Limit Reach", {"error": "Too many requests"}])
def test_the_own_patience_is_unchanged_and_the_shared_pause_never_exceeds_fmp_http_gets(clock, answer):
    calls = []
    with pytest.raises(fc.FMPError):
        fc.fmp_list_call(lambda: calls.append(clock.now) or answer)
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    assert len(calls) == 4 and gaps[0] >= 15 and gaps[1] >= 30 and gaps[2] >= 60
    assert fc.gate_remaining_seconds() <= 30             # the longest pause fmp_http_get itself imposes


@pytest.mark.parametrize("answer,sleeps", [(None, [5]), ({"Error Message": "Invalid API KEY."}, [15, 30, 60])])
def test_a_failure_that_is_not_a_rate_limit_does_not_stop_the_others(clock, answer, sleeps):
    with pytest.raises(fc.FMPError):
        fc.fmp_list_call(lambda: answer)
    assert fc.gate_remaining_seconds() == 0.0 and clock.sleeps == sleeps


def test_an_http_200_rate_limit_body_arms_the_gate_too(clock):
    answers = iter([_Resp(LIMIT), _Resp([1])])
    armed = []

    def get():
        armed.append(fc.gate_remaining_seconds())
        return fc.fmp_http_get("https://example.invalid", endpoint="x", getter=lambda *a, **k: next(answers))

    seen = []
    real = clock.sleep

    def sleep(s):
        seen.append(fc.gate_remaining_seconds())
        real(s)

    assert fc.fmp_json_call(get, expect=list, sleep=sleep) == [1]
    assert seen[0] == 5 and armed == [0.0, 0.0]


def test_a_list_call_429_pauses_fmp_http_get(clock):
    with pytest.raises(fc.FMPError):
        fc.fmp_list_call(lambda: LIMIT, delays=(1,))
    armed_for = fc.gate_remaining_seconds()
    assert armed_for > 0
    start, fired = clock.now, []
    fc.fmp_http_get("https://example.invalid", endpoint="x", sleep=clock.sleep,
                    getter=lambda *a, **k: fired.append(clock.now) or _Resp([]))
    assert fired[0] - start >= armed_for


def test_no_retries_asked_for_still_fails_cleanly(clock):
    with pytest.raises(fc.FMPError):
        fc.fmp_list_call(lambda: LIMIT, delays=())
    with pytest.raises(fc.FMPError):
        fc.fmp_json_call(lambda: _Resp(LIMIT), expect=list, delays=())

"""Concurrent analyses on a slow or dead bulk earnings calendar: ONE asks, the others use its result (2026-12-22)."""
from __future__ import annotations

import threading
import time
from datetime import date

import pytest

from ba2_providers import fmp_common as fc
from ba2_providers.fundamentals.details import fmp_live_earnings_cache as lec

TODAY = date(2026, 12, 22)


@pytest.fixture
def warned(monkeypatch):
    seen = []
    monkeypatch.setattr(lec.logger, "warning", lambda m, *a, **k: seen.append(str(m)))
    return seen


def _run(cache, calendar, n=8, policy=None):
    """``n`` symbols already remembered, read at the same moment; returns (symbols refetched, seconds)."""
    for i in range(n):
        cache._entries[f"S{i}"] = ([{"s": i}], TODAY)
    refetched, gate = [], threading.Barrier(n)

    def one(i):
        gate.wait()
        if policy:
            with fc.fmp_fail_fast(policy):
                cache.get(f"S{i}", lambda: refetched.append(i) or [1], calendar, fresh_today=False)
        else:
            cache.get(f"S{i}", lambda: refetched.append(i) or [1], calendar, fresh_today=False)
    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    t0 = time.monotonic()
    [t.start() for t in threads], [t.join(20) for t in threads]
    return refetched, time.monotonic() - t0


def test_a_slow_calendar_is_read_once_for_all_the_callers(warned):
    calls = []

    def calendar(a, b):
        calls.append(1)
        time.sleep(0.3)
        return [{"symbol": "OTHER", "date": TODAY.isoformat()}]
    refetched, took = _run(lec.LiveEarningsHistoryCache(today_fn=lambda: TODAY), calendar)
    assert len(calls) == 1 and refetched == [] and took < 1.5


def test_a_dead_calendar_is_waited_for_once_and_warned_once(warned):
    calls = []

    def calendar(a, b):
        calls.append(1)
        time.sleep(0.3)
        raise fc.FMPNoAnswer("dead")
    cache = lec.LiveEarningsHistoryCache(today_fn=lambda: TODAY)
    refetched, took = _run(cache, calendar)
    assert len(calls) == 1 and len(refetched) == 8 and took < 1.5 and len(warned) == 1
    _run(cache, calendar)
    assert len(calls) == 1 and len(warned) == 1             # the memo window


def test_an_exit_pass_does_not_wait_for_another_callers_slow_calendar(warned):
    cache = lec.LiveEarningsHistoryCache(today_fn=lambda: TODAY)
    release, entered = threading.Event(), threading.Event()

    def calendar(a, b):
        entered.set()
        release.wait(10)
        raise fc.FMPNoAnswer("dead")
    cache._entries["LEAD"] = cache._entries["EXIT"] = ([1], TODAY)
    lead = threading.Thread(target=lambda: cache.get("LEAD", lambda: [1], calendar, fresh_today=False))
    lead.start()
    entered.wait(5)
    fast = fc.FailFastPolicy("t", per_call_s=0.3, total_failed_s=0.3, gate_wait_s=0.1, cool_off_s=5)
    t0 = time.monotonic()
    with fc.fmp_fail_fast(fast):
        assert cache.get("EXIT", lambda: ["fresh"], calendar, fresh_today=False) == ["fresh"]
    took = time.monotonic() - t0
    release.set(), lead.join(5)
    assert took < 1


def test_a_calendar_given_up_by_an_exit_pass_is_asked_again_sooner(warned):
    t = {"now": 0.0}
    cache = lec.LiveEarningsHistoryCache(today_fn=lambda: TODAY, clock=lambda: t["now"])
    calls = []

    def calendar(a, b):
        calls.append(1)
        raise fc.FMPNoAnswer("dead")

    def read():
        cache._entries["A"] = ([1], TODAY)
        cache.get("A", lambda: [1], calendar, fresh_today=False)
    with fc.fmp_fail_fast(fc.FAIL_FAST_EXIT):
        read()
    t["now"] = lec.CALENDAR_RETRY_FAIL_FAST_SECONDS + 1     # it was given a few seconds only
    read()
    assert len(calls) == 2
    t["now"] += lec.CALENDAR_RETRY_FAIL_FAST_SECONDS + 1    # a full-patience failure keeps the long window
    read()
    assert len(calls) == 2

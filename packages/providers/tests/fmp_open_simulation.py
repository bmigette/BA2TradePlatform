"""A throttled market open on a virtual clock, against the REAL ``fmp_http_get`` / ``fmp_list_call``.

Calibrated on the dev log of 2026-12-21 (15:40:31-16:07): FMP counts requests per fixed minute; ~13 screens of 8
workers burst through ~1,100 history chunks, then the analyses, live prices and exit reads of the next half hour keep
running at about the quota. On commit b51eacdc this gives the log's order of magnitude (858 rate-limit lines there, up
to attempt 3 of 4) and no failed call.

Every worker is a real thread, but exactly one runs at a time: a ``sleep`` hands the baton to the thread that wakes
next, so a run is deterministic and half an hour takes seconds. Works on any version of ``fmp_common`` (it is also the
tool that compares two commits)."""
from __future__ import annotations

import contextlib
import heapq
import itertools
import logging
import random
import threading
import types
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Dict, List, Tuple

import requests

LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


@dataclass(frozen=True)
class Open:
    quota_per_minute: int
    screens: int
    chunks_per_screen: int
    analysis_threads: int
    analyses_per_thread: int
    minutes: int
    other_apps_per_minute: int = 0        # prod and options share the key
    slow_share: float = 0.0               # of the served requests: answered only after 4-12 s
    timeout_share: float = 0.0            # of the requests: never answered (not twice in a row for one call)

    @property
    def calls(self) -> int:
        per_analysis = len(ANALYSIS_CALLS)
        return (self.screens * self.chunks_per_screen + self.analysis_threads * self.analyses_per_thread * per_analysis
                + self.minutes * len(LIVE_CALLS))


#: One analysis: direct HTTP reads, fmpsdk reads, and the account price it decides on.
ANALYSIS_CALLS = [("http", None, "insider-trading"), ("http", None, "price-target"), ("list", None, "income_statement"),
                  ("list", None, "balance_sheet_statement"), ("list", None, "historical_earning_calendar"),
                  ("http", "FAIL_FAST_PRICE", "quote")]
#: What the live loops read once a minute: entry pricing, sizing, validation (prices), the account refresh and the
#: exit pass (exit policy), the penny monitor (aftermarket, bars).
LIVE_CALLS = [("http", "FAIL_FAST_PRICE", "quote"), ("json", "FAIL_FAST_PRICE", "quote"),
              ("list", "FAIL_FAST_PRICE", "quote"), ("http", "FAIL_FAST_EXIT", "historical-price-full"),
              ("list", "FAIL_FAST_EXIT", "historical_earning_calendar"), ("json", "FAIL_FAST_EXIT", "historical-chart"),
              ("http", "FAIL_FAST_AFTERMARKET", "batch-aftermarket-quote")]
#: The read timeout each caller passes (b51eacdc and now); fmpsdk's own limit is 5 + 30 s.
READ_TIMEOUT = {"quote": 15, "batch-aftermarket-quote": 10}
FMPSDK_LIMIT = 35

#: Throttled for 22-24 minutes. 30 seeds, 367,050 calls: b51eacdc loses 23 of them (live prices and exit reads), at
#: ~1,200 rate-limit lines an open; 89fa5991 (fail fast on rate limits) lost 6,387, i.e. ~213 per OPEN; now 0, at ~830.
OPEN_2026_12_21 = Open(quota_per_minute=750, screens=13, chunks_per_screen=85, analysis_threads=14,
                       analyses_per_thread=130, minutes=30, other_apps_per_minute=250)
#: The same open on a vendor that is also SLOW: a fifth of the answers take 4-12 s, and timeouts alternate with the rate
#: limits. (More threads: slow answers alone would take the load off the quota.) Throttled for 25-29 minutes. 20 seeds,
#: 296,300 calls: b51eacdc loses 4,428 (nearly all fmpsdk timeouts read as "no data"; 45 live reads); now 0.
SLOW_OPEN = replace(OPEN_2026_12_21, slow_share=0.2, timeout_share=0.03, analysis_threads=50, analyses_per_thread=45)
#: Far worse than anything seen: b51eacdc loses ~39 calls here.
HARSH_OPEN = Open(quota_per_minute=300, screens=13, chunks_per_screen=85, analysis_threads=16,
                  analyses_per_thread=60, minutes=30, other_apps_per_minute=40)


@dataclass
class Outcome:
    calls: int = 0
    failed: List[Tuple[str, str, str]] = field(default_factory=list)
    rate_limited: int = 0
    by_attempt: Counter = field(default_factory=Counter)
    by_path: Dict[Tuple[str, str], int] = field(default_factory=Counter)
    longest: Dict[str, float] = field(default_factory=dict)
    minutes: float = 0.0
    throttled_minutes: float = 0.0          # first to last rate-limited answer


class _Baton:
    """Virtual time for real threads, one running at a time."""

    def __init__(self):
        self.now, self._heap, self._seq = 0.0, [], itertools.count()
        self._back, self._live = threading.Semaphore(0), 0

    def spawn(self, fn, at: float):
        wake = threading.Semaphore(0)

        def body():
            wake.acquire()
            try:
                fn()
            finally:
                self._live -= 1
                self._back.release()
        self._live += 1
        t = threading.Thread(target=body, daemon=True)
        t.start()
        heapq.heappush(self._heap, (at, next(self._seq), wake))

    def sleep(self, seconds: float):
        wake = threading.Semaphore(0)
        heapq.heappush(self._heap, (self.now + max(0.0, seconds), next(self._seq), wake))
        self._back.release()
        wake.acquire()

    def run(self):
        while self._live:
            at, _n, wake = heapq.heappop(self._heap)
            self.now = max(self.now, at)
            wake.release()
            self._back.acquire()


def _thread_class(baton):
    """``threading.Thread`` on this clock, so that ``fmp_common``'s real ``_run_within`` runs unchanged: ``join``
    waits virtual seconds, and an abandoned thread goes on until its own read timeout."""
    class Thread:
        def __init__(self, target, name=None, daemon=None):
            self._target, self._done = target, False

        def start(self):
            def body():
                try:
                    self._target()
                finally:
                    self._done = True
            baton.spawn(body, baton.now)

        def join(self, seconds):
            end = baton.now + seconds
            while not self._done and baton.now < end:
                baton.sleep(min(0.1, end - baton.now))

        def is_alive(self):
            return not self._done
    return Thread


class _Resp:
    headers, content = {}, b"[1]"

    def __init__(self, limited):
        self.status_code = 429 if limited else 200

    def json(self):
        return [1]

    def raise_for_status(self):
        return None


def simulate_open(fc, scenario: Open, *, seed: int = 0) -> Outcome:
    baton, rng, out = _Baton(), random.Random(seed), Outcome()
    window = {"id": -1, "used": 0}
    lines: Counter = Counter()
    throttle: List[float] = []

    def vendor(endpoint, limit, may_time_out) -> str:
        """One request: ``ok``, ``limited`` (over the minute's quota) or ``timeout`` (after ``limit`` seconds)."""
        baton.sleep(rng.uniform(0.2, 0.9))
        if may_time_out and rng.random() < scenario.timeout_share:
            baton.sleep(limit)
            return "timeout"
        minute = int(baton.now // 60)
        if minute != window["id"]:
            window.update(id=minute, used=scenario.other_apps_per_minute)
        window["used"] += 1
        limited = window["used"] > scenario.quota_per_minute
        out.rate_limited += limited
        if limited:
            throttle.append(baton.now)
        if limited:
            return "limited"
        # A served history chunk is slow anyway (log: ~6 s).
        slow = (rng.uniform(4, 12) if rng.random() < scenario.slow_share else
                rng.uniform(2, 8) if endpoint == "historical-price-full" else 0.0)
        baton.sleep(min(slow, limit))
        return "ok" if slow < limit else "timeout"

    def scope(policy):
        if policy is None or not hasattr(fc, "fmp_fail_fast"):
            return contextlib.nullcontext()
        return fc.fmp_fail_fast(getattr(fc, policy))

    def call(kind, policy, endpoint, symbol):
        tries, last, t0 = [0], [""], baton.now

        def answer(limit):
            tries[0] += 1
            last[0] = vendor(endpoint, limit, last[0] != "timeout")
            if last[0] == "limited":
                lines[tries[0]] += 1
            return last[0]

        def getter(*a, timeout, **k):
            what = answer(timeout)
            if what == "timeout":
                raise requests.exceptions.ReadTimeout("simulated")
            return _Resp(what == "limited")

        def http():
            return fc.fmp_http_get("https://example.invalid", endpoint=endpoint, symbol=symbol, sleep=baton.sleep,
                                   timeout=READ_TIMEOUT.get(endpoint, 60), getter=getter)

        def sdk():
            return {"ok": [1], "limited": LIMIT, "timeout": None}[answer(FMPSDK_LIMIT)]
        path = {None: "analysis"}.get(policy, (policy or "").replace("FAIL_FAST_", "").lower())
        out.calls += 1
        out.by_path[(path, endpoint)] += 1
        try:
            with scope(policy):
                if kind == "http" or (kind == "json" and not hasattr(fc, "fmp_json_call")):
                    got = http().json()
                elif kind == "json":
                    got = fc.fmp_json_call(http, expect=list, endpoint=endpoint, symbol=symbol, sleep=baton.sleep)
                else:
                    got = fc.fmp_list_call(sdk, endpoint=endpoint, symbol=symbol, sleep=baton.sleep)
            if got != [1]:                                  # b51eacdc: a timeout read as "no data"
                out.failed.append((path, endpoint, f"wrong answer {got!r}"))
        except fc.FMPError as e:
            out.failed.append((path, endpoint, str(e)[:120]))
        out.longest[path] = max(out.longest.get(path, 0.0), baton.now - t0)

    def screen_worker(queue):
        while queue:
            call("http", None, "historical-price-full", queue.pop())

    def analyst(n):
        for i in range(scenario.analyses_per_thread):
            for kind, policy, endpoint in ANALYSIS_CALLS:
                call(kind, policy, endpoint, f"A{n}-{i}")

    def live(n, spec):
        for i in range(scenario.minutes):
            call(*spec, f"L{n}-{i}")
            baton.sleep(max(0.0, (i + 1) * 60 + rng.uniform(0, 5) - (baton.now - 1000)))

    saved = {k: getattr(fc, k) for k in ("_now", "_GATE_UNTIL", "_ERROR_GATE_UNTIL", "_threading",
                                         "_FAIL_FAST_LEDGER") if hasattr(fc, k)}
    state, previous = random.getstate(), logging.root.manager.disable
    random.seed(seed)
    logging.disable(logging.CRITICAL)
    try:
        baton.now = 1000.0 + rng.uniform(0, 20)
        fc._now, fc._GATE_UNTIL = (lambda: baton.now), 0.0
        if "_ERROR_GATE_UNTIL" in saved:
            fc._ERROR_GATE_UNTIL = 0.0
        if "_FAIL_FAST_LEDGER" in saved:                 # the real _run_within, its thread on the virtual clock
            fc._FAIL_FAST_LEDGER = {}
            fc._threading = types.SimpleNamespace(Thread=_thread_class(baton), Lock=threading.Lock)
        start = baton.now
        for s in range(scenario.screens):
            queue = [f"C{s}-{i}" for i in range(scenario.chunks_per_screen)]
            for _ in range(8):
                baton.spawn(lambda q=queue: screen_worker(q), start + rng.uniform(0, 15))
        for n in range(scenario.analysis_threads):
            baton.spawn(lambda n=n: analyst(n), start + rng.uniform(5, 90))
        for n, spec in enumerate(LIVE_CALLS):
            baton.spawn(lambda n=n, spec=spec: live(n, spec), start + rng.uniform(0, 10))
        baton.run()
        out.minutes = (baton.now - start) / 60
        out.throttled_minutes = (max(throttle) - min(throttle)) / 60 if throttle else 0.0
    finally:
        for k, v in saved.items():
            setattr(fc, k, v)
        random.setstate(state)
        logging.disable(previous)
    out.by_attempt = lines
    return out

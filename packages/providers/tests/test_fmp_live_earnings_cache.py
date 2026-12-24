"""LIVE earnings-history reuse (fmp_live_earnings_cache): one FMP fetch per symbol until it reports.

Prod 2026-12-21: a Senate basket analysis fetched the same per-symbol earnings history twice per symbol
(past earnings + consensus) for ~600 symbols, every run. These pin the reuse rule and that backtests
never take the live path."""
import sys
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest

from ba2_providers.fundamentals.details import fmp_live_earnings_cache as cache_mod
from ba2_providers.fundamentals.details.FMPCompanyDetailsProvider import FMPCompanyDetailsProvider

prov_mod = sys.modules["ba2_providers.fundamentals.details.FMPCompanyDetailsProvider"]
D = date(2026, 12, 21)


def QUIET(start, end):
    """A readable market calendar on which the symbol under test does not report."""
    return [{'symbol': 'ZZZQ', 'date': str(D)}]


class Clock:
    def __init__(self):
        self.day, self.t = D, 0.0


def _cache(clock):
    return cache_mod.LiveEarningsHistoryCache(today_fn=lambda: clock.day, clock=lambda: clock.t)


def _fetcher(calls, payload='hist'):
    def fetch():
        calls.append(1)
        return [payload, len(calls)]
    return fetch


def test_same_day_second_read_reuses_the_history():
    clock, calls = Clock(), []
    c = _cache(clock)
    cal = QUIET
    first = c.get('aapl', _fetcher(calls), cal, fresh_today=False)
    second = c.get('AAPL', _fetcher(calls), cal, fresh_today=True)
    assert first is second and len(calls) == 1


def test_next_day_past_earnings_reused_when_the_symbol_did_not_report():
    clock, calls = Clock(), []
    c = _cache(clock)
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=False)
    clock.day, clock.t = D + timedelta(days=1), 10_000
    c.get('AAPL', _fetcher(calls), lambda a, b: [{'symbol': 'MSFT', 'date': str(D)}], fresh_today=False)
    assert len(calls) == 1


def test_a_report_since_the_fetch_forces_a_refetch():
    clock, calls = Clock(), []
    c = _cache(clock)
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=False)
    clock.day, clock.t = D + timedelta(days=1), 10_000
    c.get('AAPL', _fetcher(calls), lambda a, b: [{'symbol': 'aapl', 'date': str(D + timedelta(days=1))}],
          fresh_today=False)
    assert len(calls) == 2


def test_a_report_due_today_is_never_served_from_cache():
    clock, calls = Clock(), []
    c = _cache(clock)
    cal = lambda a, b: [{'symbol': 'AAPL', 'date': str(D)}]
    c.get('AAPL', _fetcher(calls), cal, fresh_today=False)
    c.get('AAPL', _fetcher(calls), cal, fresh_today=False)
    assert len(calls) == 2


def test_consensus_only_reuses_a_fetch_from_today():
    clock, calls = Clock(), []
    c = _cache(clock)
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=False)
    clock.day, clock.t = D + timedelta(days=1), 10_000
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=True)
    assert len(calls) == 2


def test_older_than_max_age_is_refetched():
    clock, calls = Clock(), []
    c = _cache(clock)
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=False)
    clock.day, clock.t = D + timedelta(days=cache_mod.MAX_AGE_DAYS + 1), 10_000
    c.get('AAPL', _fetcher(calls), QUIET, fresh_today=False)
    assert len(calls) == 2


def test_unreadable_calendar_reuses_nothing_and_warns(monkeypatch):
    warned = []
    monkeypatch.setattr(cache_mod.logger, 'warning', lambda m, *a, **k: warned.append(m))
    clock, calls = Clock(), []
    c = _cache(clock)

    def broken(a, b):
        raise RuntimeError('429')
    c.get('AAPL', _fetcher(calls), broken, fresh_today=False)
    c.get('AAPL', _fetcher(calls), broken, fresh_today=False)
    assert len(calls) == 2 and warned


def test_the_calendar_is_read_once_per_hour():
    clock, calls, cal_calls = Clock(), [], []

    def cal(a, b):
        cal_calls.append((a, b))
        return QUIET(a, b)
    c = _cache(clock)
    for sym in ('A', 'B', 'C'):
        c.get(sym, _fetcher(calls), cal, fresh_today=False)
    for sym in ('A', 'B', 'C'):
        c.get(sym, _fetcher(calls), cal, fresh_today=False)
    assert len(calls) == 3 and len(cal_calls) == 1
    assert cal_calls[0] == (D - timedelta(days=cache_mod.MAX_AGE_DAYS), D)


# ---- provider wiring ----------------------------------------------------------------------------

def _provider():
    p = FMPCompanyDetailsProvider.__new__(FMPCompanyDetailsProvider)
    p.api_key = "fake-key"
    return p


ROWS = [
    {"date": "2026-10-30", "eps": 1.5, "epsEstimated": 1.4, "time": "amc", "fiscalDateEnding": "2026-09-30"},
    {"date": "2027-01-29", "eps": None, "epsEstimated": 1.7, "time": "amc", "fiscalDateEnding": "2026-12-31"},
]


@pytest.fixture
def live_cache(monkeypatch):
    c = cache_mod.LiveEarningsHistoryCache(today_fn=lambda: D)
    monkeypatch.setattr(prov_mod, 'LIVE_EARNINGS_HISTORY', c)
    prov_mod.reset_past_earnings_parse_cache()
    yield c
    prov_mod.reset_past_earnings_parse_cache()


def test_live_past_earnings_and_consensus_share_one_fmp_fetch(live_cache):
    p = _provider()
    with patch.object(prov_mod.fmpsdk, 'historical_earning_calendar', return_value=ROWS) as hist, \
         patch.object(prov_mod.fmpsdk, 'earning_calendar', return_value=QUIET(None, None)) as cal:
        past = p.get_past_earnings('AAPL', 'quarterly', datetime(2026, 12, 21), 4, format_type='dict')
        cons = p.get_quarterly_eps_consensus('AAPL')
    assert hist.call_count == 1 and cal.call_count == 1
    assert [e['reported_eps'] for e in past['earnings']] == [1.5]
    assert [q['eps_avg'] for q in cons['quarters']] == [1.7]


def test_backtest_reads_never_touch_the_live_cache(live_cache, monkeypatch):
    monkeypatch.setattr(prov_mod, '_is_ttl_frozen', lambda: True)
    seen = []
    monkeypatch.setattr(prov_mod, 'fmp_history_disk_cached', lambda ns, sym, fn, *a, **k: seen.append(ns) or fn())
    p = _provider()
    with patch.object(prov_mod.fmpsdk, 'historical_earning_calendar', return_value=ROWS) as hist, \
         patch.object(prov_mod.fmpsdk, 'earning_calendar', return_value=QUIET(None, None)) as cal:
        p.get_past_earnings('AAPL', 'quarterly', datetime(2026, 12, 21), 4, format_type='dict')
        p.get_past_earnings('AAPL', 'quarterly', datetime(2026, 12, 21), 4, format_type='dict')
    assert hist.call_count == 2 and cal.call_count == 0 and seen == ['past_earnings_quarterly'] * 2
    assert live_cache._entries == {}


def test_an_empty_calendar_is_unreadable_not_nobody_reported(monkeypatch):
    """The whole market over 8 days is never empty: an empty answer is a failed read, so nothing is reused."""
    clock, calls, warned = Clock(), [], []
    monkeypatch.setattr(cache_mod.logger, 'warning', lambda m, *a, **k: warned.append(m))
    c = _cache(clock)
    c.get('AAPL', _fetcher(calls), lambda a, b: [], fresh_today=False)
    clock.day, clock.t = D + timedelta(days=1), 10_000
    c.get('AAPL', _fetcher(calls), lambda a, b: [], fresh_today=False)
    assert len(calls) == 2 and warned


@pytest.mark.parametrize('empty', [[], None])
def test_an_empty_history_is_never_remembered(empty):
    clock, calls = Clock(), []
    c = _cache(clock)
    cal = lambda a, b: [{'symbol': 'MSFT', 'date': str(D)}]

    def fetch():
        calls.append(1)
        return empty if len(calls) == 1 else ['real']
    assert c.get('AAPL', fetch, cal, fresh_today=False) == empty
    assert c.get('AAPL', fetch, cal, fresh_today=False) == ['real']


def test_a_failing_calendar_is_not_asked_again_for_every_symbol():
    """The calendar read carries its own 105 s of retries: asked once per symbol, a failing one stalled a 600-symbol analysis."""
    clock, calls, asked = Clock(), [], []
    c = _cache(clock)

    def broken(a, b):
        asked.append(1)
        raise RuntimeError('down')
    for sym in ('A', 'B', 'C'):
        c.get(sym, _fetcher(calls), broken, fresh_today=False)
    for sym in ('A', 'B', 'C'):
        c.get(sym, _fetcher(calls), broken, fresh_today=False)
    assert len(asked) == 1 and len(calls) == 6          # nothing reused, nothing stalled
    clock.t += cache_mod.CALENDAR_RETRY_SECONDS + 1
    c.get('A', _fetcher(calls), QUIET, fresh_today=False)
    assert len(calls) == 6                              # healthy again: reused

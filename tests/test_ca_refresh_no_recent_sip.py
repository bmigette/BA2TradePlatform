"""The corporate-actions refresh must not ask Alpaca for bars inside the last 15 minutes.

``corporate_actions.decide_events`` asks its raw fetcher for ``[first - lookback, today + 1 day)``; the fetcher's request
ends one second before NY midnight of tomorrow, which is in the future. The free market-data plan refuses any SIP request
that reaches into the last 15 minutes (HTTP 403 "subscription does not permit querying recent SIP data"), so every symbol
with a new corporate action errored, was left unchecked, and its live history top-ups were refused (2026-12-17: 109 of
7,870 symbols). The host's fetcher therefore stops at the last finished calendar day (NY): ``end_exclusive <= NY today``.
"""
from datetime import date

import pandas as pd

from ba2_trade_platform.core import account_history


class _FakeBars:
    calls = []

    def __init__(self, key, secret):
        pass

    def daily(self, symbol, start, end_exclusive):
        _FakeBars.calls.append((symbol, start, end_exclusive))
        return pd.DataFrame()


class _FakeCA:
    def __init__(self, key, secret):
        pass


def _fetcher(monkeypatch, today):
    import ba2_providers.ohlcv.alpaca_history.live_fetch as lf
    import ba2_providers.ohlcv.alpaca_history.corporate_actions as ca
    monkeypatch.setattr(lf, "AlpacaLiveBars", _FakeBars)
    monkeypatch.setattr(ca, "AlpacaCorporateActions", _FakeCA)
    monkeypatch.setattr(account_history, "_ny_today", lambda: today)
    _FakeBars.calls.clear()
    _, fetch = account_history._refresh_clients([{"id": 1, "api_key": "k", "api_secret": "s"}])
    return fetch


def test_end_in_the_future_is_capped_at_ny_today(monkeypatch):
    fetch = _fetcher(monkeypatch, date(2026, 12, 17))
    fetch("ZONE", date(2026, 11, 1), date(2026, 12, 18))      # decide_events: today + 1 day
    assert _FakeBars.calls == [("ZONE", date(2026, 11, 1), date(2026, 12, 17))]


def test_end_in_the_past_is_unchanged(monkeypatch):
    fetch = _fetcher(monkeypatch, date(2026, 12, 17))
    fetch("ZONE", date(2026, 11, 1), date(2026, 12, 10))
    assert _FakeBars.calls == [("ZONE", date(2026, 11, 1), date(2026, 12, 10))]

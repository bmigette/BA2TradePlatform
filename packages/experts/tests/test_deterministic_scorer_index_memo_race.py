"""fetch_index_closes must survive concurrent live analyses invalidating the same memo key.

Live, the first pass of a New York session runs many symbols' analyses on worker threads at
once. Each finds yesterday's SPY memo entry stale and drops it; the second thread's plain
``del`` then raised ``KeyError: ('SPY', 'live', 600)`` and that symbol's analysis failed
(prod: one or two symbols a day at 16:00 CET). The memo is a cache: a key another thread
already removed is not an error.
"""
from collections import OrderedDict

import pandas as pd

from ba2_experts.DeterministicScorer import data


class _VanishingMemo(OrderedDict):
    """``get`` returns a stale hit that another thread removes before this one drops it."""

    def __init__(self, key, stale_hit):
        super().__init__()
        self._key = key
        self._stale_hit = stale_hit

    def get(self, key, default=None):
        if key == self._key:
            return self._stale_hit
        return super().get(key, default)


def test_stale_hit_already_removed_by_another_thread_is_a_miss(monkeypatch):
    key = (data.INDEX_SYMBOL, "live", data.OHLCV_LOOKBACK_DAYS)
    stale = ("fingerprint-of-yesterday", pd.Series([1.0]))
    monkeypatch.setattr(data, "_INDEX_CLOSES_MEMO", _VanishingMemo(key, stale))
    # No coverage entry -> the hit is not fresh -> the memo entry is dropped, then refetched.
    monkeypatch.setattr(data, "_OHLCV_COVERAGE", {})
    monkeypatch.setattr(data, "_fetch_ohlcv_entry", lambda *a, **k: (None, None))

    assert data.fetch_index_closes(providers=None, as_of=None) is None


def test_hit_evicted_before_move_to_end_still_returns_and_refills(monkeypatch):
    """Between a fresh ``get`` and ``move_to_end`` another thread may evict the key."""
    key = (data.INDEX_SYMBOL, "2026-01-02 00:00:00", data.OHLCV_LOOKBACK_DAYS)
    closes = pd.Series([1.0, 2.0])

    class _Entry:
        class view:
            fingerprint = "fp"

    monkeypatch.setattr(data, "_INDEX_CLOSES_MEMO", _VanishingMemo(key, ("fp", closes)))
    monkeypatch.setattr(data, "_OHLCV_COVERAGE", {data._ohlcv_key(data.INDEX_SYMBOL,
                                                                  data.OHLCV_LOOKBACK_DAYS): _Entry})
    monkeypatch.setattr(data, "_index_frame_serves", lambda *a, **k: True)

    from datetime import datetime
    out = data.fetch_index_closes(providers=None, as_of=datetime(2026, 1, 2))
    assert out is closes

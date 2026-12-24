"""The LIVE consensus uses the configured ``price_target_window_days``, like the backtest that chose it (2026-12-22).

Live had a hard-coded 90 days while deployed instances carry 150 or 180: same code, same rows, different targets on half the
recommendations (369 of 709 moved by more than 2 % on the paper instances)."""
import sys
from datetime import datetime, timedelta, timezone

import pytest

from ba2_experts.FMPRating import FMPRating

NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)


def _row(days_ago, target):
    return {"publishedDate": (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d"), "priceTarget": target,
            "adjPriceTarget": target}


HISTORY = [_row(10, 100.0), _row(40, 110.0), _row(120, 160.0), _row(170, 190.0)]


def _live(monkeypatch, window):
    mod = sys.modules["ba2_experts.FMPRating"]
    e = FMPRating.__new__(FMPRating)
    e._gather_symbol = "AAPL"
    if window is not None:
        e._gather_window_days = window
    e._gather_max_analyst_age = 0
    monkeypatch.setattr(mod, "replay_now", lambda as_of: NOW)
    monkeypatch.setattr(e, "_fetch_price_target_consensus", lambda s: {"targetConsensus": 1.0}, raising=False)
    monkeypatch.setattr(e, "_fetch_upgrade_downgrade", lambda s: [], raising=False)
    monkeypatch.setattr(e, "_fetch_price_target_history", lambda s: HISTORY, raising=False)
    monkeypatch.setattr(e, "_get_current_price", lambda s: 100.0, raising=False)
    return e._gather(None, None)["consensus_data"]


@pytest.mark.parametrize("window,count,consensus", [(90, 2, 105.0), (150, 3, 370 / 3), (180, 4, 140.0)])
def test_the_live_consensus_covers_the_configured_window(monkeypatch, window, count, consensus):
    got = _live(monkeypatch, window)
    assert got["targetCount"] == count and got["targetConsensus"] == pytest.approx(consensus, abs=0.01)
    assert got == FMPRating._consensus_target_as_of(HISTORY, NOW, window)       # exactly the backtest's figure

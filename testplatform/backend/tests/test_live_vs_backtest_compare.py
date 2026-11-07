"""tools/live_vs_backtest.py: the comparison pairs live and backtest rows the way the report promises."""
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "live_vs_backtest", Path(__file__).resolve().parents[3] / "tools" / "live_vs_backtest.py")
lvb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lvb)


class _Live:
    """The LiveInstance fields compare() reads."""
    id, alias, expert = 9, "ed", "FMPEarningsDrift"
    rm_runs = [{"run_date": "2026-09-09 13:31:47", "context": "{}",
                "decisions": '[{"symbol": "NX", "outcome": "REFUSED_UNFUNDED", "reason": "no budget"}]'}]
    analyses = [{"symbol": "ZZZ", "status": "MarketAnalysisStatus.SKIPPED", "created_at": "2026-09-11 13:50:00",
                 "state": '{"skipped": true, "skip_reason": "Insufficient available balance: below threshold"}'}]
    recommendations = [
        # 2026-09-09 13:31 UTC = 09:31 New York
        {"symbol": "ANAB", "recommended_action": "OrderRecommendation.BUY", "confidence": 80.0,
         "expected_profit_percent": 12.0, "price_at_date": 56.40, "subtype": "AnalysisUseCase.ENTER_MARKET",
         "created_at": "2026-09-09 13:31:45"},
        {"symbol": "NX", "recommended_action": "OrderRecommendation.BUY", "confidence": 70.0,
         "expected_profit_percent": 9.0, "price_at_date": 22.22, "subtype": "AnalysisUseCase.ENTER_MARKET",
         "created_at": "2026-09-09 13:31:46"},
        {"symbol": "ANAB", "recommended_action": "OrderRecommendation.HOLD", "confidence": 50.0,
         "expected_profit_percent": 0.0, "price_at_date": 58.0, "subtype": "AnalysisUseCase.OPEN_POSITIONS",
         "created_at": "2026-09-10 13:31:46"},
    ]
    transactions = [
        {"symbol": "ANAB", "quantity": 3.0, "side": "OrderDirection.BUY", "open_price": 56.5, "close_price": 60.0,
         "open_date": "2026-09-09 13:40:00", "close_date": "2026-09-15 15:00:00", "status": "CLOSED",
         "close_reason": "take_profit"},
        {"symbol": "NX", "quantity": 10.0, "side": "OrderDirection.BUY", "open_price": 22.3, "close_price": None,
         "open_date": "2026-09-09 13:40:00", "close_date": None, "status": "OPENED", "close_reason": None},
    ]


def test_trades_pair_by_symbol_and_entry_session_and_keep_the_unmatched():
    results = {"trades": [
        {"symbol": "ANAB", "entry_time": "2026-09-10T09:55:00", "entry_price": 56.9, "size": 3,
         "exit_time": "2026-09-15T10:05:00", "exit_price": 60.1, "exit_reason": "take_profit", "pnl": 9.6},
        {"symbol": "ZZZ", "entry_time": "2026-09-11T09:55:00", "entry_price": 10.0, "size": 5,
         "exit_time": None, "exit_price": None, "exit_reason": "open_at_end", "pnl": 0.0},
    ], "total_return": 1.0, "max_drawdown": -0.5, "total_trades": 2, "win_rate": 50.0, "final_equity": 1010.0}
    bt_recs = [{"symbol": "ANAB", "recommended_action": "BUY", "confidence": 79.0, "expected_profit_percent": 12.0,
                "price_at_date": 56.5, "subtype": "ENTER_MARKET", "created_at": "2026-09-09 09:50:00"}]
    out = lvb.compare(_Live(), "2026-09-09", "2026-11-06", results, bt_recs)
    s = out["summary"]
    assert s["trades"] == {"live": 2, "bt": 2, "matched": 1, "live_only": 1, "bt_only": 1,
                           "live_pnl": 10.5, "bt_pnl": 9.6}
    anab = next(r for r in out["trades"] if r["symbol"] == "ANAB")
    assert anab["live"]["open"] == "2026-09-09" and anab["bt"]["open"] == "2026-09-10"   # +-1 session
    # recommendations: entry passes only; ANAB on both sides with the same action, NX live-only
    assert s["recommendations"] == {"live": 2, "bt_stored": 1, "both": 1, "same_action": 1, "live_only": 1,
                                    "bt_only": 0}
    # each unmatched trade says why: live skipped ZZZ for want of balance; the backtest refused NX
    zzz = next(r for r in out["trades"] if r["symbol"] == "ZZZ")
    assert zzz["why"] == "live: analysis SKIPPED: Insufficient available balance: below threshold"
    nx = next(r for r in out["trades"] if r["symbol"] == "NX")
    assert nx["why"].startswith("backtest: ") and "no BUY" in nx["why"]
    row = next(r for r in out["recommendations"] if r["symbol"] == "ANAB")
    assert row["price_diff_pct"] == round((56.5 / 56.40 - 1) * 100, 3)


def test_live_timestamps_are_new_york_sessions():
    assert lvb._session("2026-11-07 02:30:00") == "2026-11-06"     # 21:30 New York the evening before
    assert lvb._session("2026-09-09 13:31:31.945688") == "2026-09-09"

"""Every enter path that builds an equity sizing candidate hands it the fired rule's share cap.

``trade_cycle.build_entry_candidate(share_cap=fired_entry_share_cap(evaluator))`` is what carries a stock
member's ``structure_share`` cap into the shared sizing loop. The three callers (live TradeManager, the
backtest daily_engine, the offline decision replay) must all pass it, or live and backtest would size the
same rule differently. Source-level pin (the behaviour is pinned in tests/test_member_share_cap_*.py).
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_SITES = [
    "ba2_trade_platform/core/TradeManager.py",
    "testplatform/backend/app/services/backtest/daily_engine.py",
    "testplatform/backend/app/services/replay/decision_pass.py",
]


def test_every_candidate_builder_passes_the_share_cap():
    for rel in _SITES:
        src = (_ROOT / rel).read_text(encoding="utf-8")
        calls = re.findall(r"build_entry_candidate\((.*?)\)\s*\n", src, flags=re.S)
        calls = [c for c in calls if "recommendation" in c]
        assert calls, rel
        for call in calls:
            assert "lot_size=fired_entry_lot_size(evaluator)" in call, (rel, call)
            assert "share_cap=fired_entry_share_cap(evaluator)" in call, (rel, call)

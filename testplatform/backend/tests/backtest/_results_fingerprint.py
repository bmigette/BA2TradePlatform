"""Full-precision fingerprint of a ``run_daily_backtest`` results dict (multi-expert plan 2026-12-10).

Equity-golden style: every float through repr, trades in a canonical order, the curve point by point.
DB-assigned ids are deliberately excluded."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict

TRADE_FIELDS = ("symbol", "direction", "entry_time", "exit_time", "size", "entry_price", "exit_price",
                "pnl", "pnl_pct", "bars_held", "exit_reason")
SUMMARY_FIELDS = ("total_trades", "total_return", "max_drawdown", "annualized_return", "final_equity")


def _r(x: Any) -> Any:
    if x is None:
        return None
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return repr(float(x))
    return str(x)


def results_fingerprint(results: Dict[str, Any], *, with_curve: bool = True) -> Dict[str, Any]:
    trades = sorted(({f: _r(t[f]) for f in TRADE_FIELDS} for t in results["trades"]),
                    key=lambda row: json.dumps(row, sort_keys=True))
    payload: Dict[str, Any] = {"trades": trades, **{k: _r(results[k]) for k in SUMMARY_FIELDS}}
    if with_curve:
        payload["curve"] = [[str(p["date"]), _r(p["equity"])] for p in results["equity_curve"]]
    payload["sha256"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return payload

"""Several experts on ONE BacktestAccount, through the REAL engine (multi-expert plan 2026-12-10).

Each member: instance_id, label, a factory(instance_id, price_source) -> expert, its share/reserve/priority, and
either an entry ruleset built here (entry_actions for TP/SL brackets, exit_rules for an OPEN_POSITIONS ruleset) or
bypass=True (FactorRanker-style). The members are seeded in the order given; ``sort_by_priority`` reproduces the
handler's order (Task 10)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

STARTING_CASH = 100_000.0


def business_days(start: date, n: int) -> List[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bar_rows(days, closes):
    rows = []
    for i, (d, c) in enumerate(zip(days, closes)):
        o = closes[i - 1] if i else c
        rows.append({"Date": d, "Open": o, "High": round(max(o, c) * 1.002, 4),
                     "Low": round(min(o, c) * 0.998, 4), "Close": c, "Volume": 1_000_000})
    return rows


def build(members: List[Dict[str, Any]], bars: Dict[str, list], *, start: datetime, end: datetime,
          account_id: int, shared_book: bool, multi_block: bool, sort_by_priority: bool = False,
          extra_config: Dict[str, Any] = None):
    from app.services.backtest.backtest_account import BacktestAccount
    from app.services.backtest.backtest_db import (backtest_trading_db, seed_account_definition,
                                                   seed_expert_instance)
    from app.services.backtest.daily_engine import DailyBacktestEngine
    from app.services.backtest.default_rulesets import (seed_enter_long_ruleset,
                                                        seed_open_positions_ruleset,
                                                        seed_ruleset_from_tree)
    from app.services.backtest.price_source import AsOfPriceSource
    from app.services.backtest.seam_wiring import wire_backtest_seams
    from tests.backtest._no_atr import NoAtrIndicatorProvider

    cfg = {"starting_cash": STARTING_CASH, "commission_per_trade": 0.0, "slippage_bps": 0.0,
           "fill_model": "next_bar_open"}
    resolver = wire_backtest_seams()
    ctx = backtest_trading_db(f"multi-expert-{account_id}")
    ctx.__enter__()
    seed_account_definition(account_id, cfg)
    ps = AsOfPriceSource(ohlcv_provider=None)
    for sym, rows in bars.items():
        ps.load_bars(sym, rows)
    account = BacktestAccount(account_id, ps, cfg)
    resolver.register_account(account_id, account)
    if shared_book:
        account.enable_shared_book()            # exists from Task 4
    experts = []
    for m in members:
        iid = m["instance_id"]
        if m.get("bypass"):
            enter_id = seed_enter_long_ruleset(name=f"me-bypass-{iid}")
            open_id = None
        elif m.get("entry_actions"):
            enter_id = seed_ruleset_from_tree(None, name=f"me-enter-{iid}", entry_actions=m["entry_actions"])
            open_id = seed_open_positions_ruleset(m["exit_rules"], name=f"me-exit-{iid}") if m.get("exit_rules") else None
        else:
            enter_id = seed_enter_long_ruleset(name=f"me-enter-{iid}")
            open_id = seed_open_positions_ruleset(m["exit_rules"], name=f"me-exit-{iid}") if m.get("exit_rules") else None
        seed_expert_instance(account_id=account_id, expert_class_name=m["label"], enter_market_ruleset_id=enter_id,
                             open_positions_ruleset_id=open_id, virtual_equity_pct=m["pct"], instance_id=iid,
                             priority=m["priority"])
        expert = m["factory"](iid, ps)
        settings = {"allow_automated_trade_opening": (True, "bool"), "enable_buy": (True, "bool"),
                    "overalloc_min_res_pct": (float(m["reserve"]), "float")}
        settings.update(m.get("settings", {}))
        expert.save_settings(settings)
        resolver.register_expert(iid, expert)
        experts.append((m, (expert, iid, {}, None if m.get("bypass") else enter_id)))
    if sort_by_priority:
        experts.sort(key=lambda e: (-e[0]["priority"], e[0]["instance_id"]))
    config = {"start_date": start, "end_date": end, "seed": 42,
              "enabled_instruments": sorted({s for m in members for s in m["symbols"]})}
    if multi_block:
        config["multi_expert"] = {"members": [
            {"instance_id": m["instance_id"], "label": m["label"], "symbols": list(m["symbols"]),
             "priority": m["priority"], "virtual_equity_pct": m["pct"],
             "overalloc_min_res_pct": m["reserve"], "member_config": dict(m.get("member_config", {}))}
            for m in members]}
    config.update(extra_config or {})
    engine = DailyBacktestEngine(account=account, experts=[e for _m, e in experts], price_source=ps,
                                 config=config, indicator_provider=NoAtrIndicatorProvider())
    return engine, account, ps, ctx

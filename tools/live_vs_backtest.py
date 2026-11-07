#!/usr/bin/env python
"""Backtest a LIVE expert instance over the period it ran live, and compare the two, trade by trade.

    # 1. what data the period needs and what the cache lacks (read-only, changes nothing; exit 2 on gaps)
    python tools/live_vs_backtest.py check --instance 9
    # 2. (manual, when check lists gaps) download them: daily + 5-minute bars and the expert's history files
    python tools/live_vs_backtest.py fetch --instance 9
    # 3. run the backtest and write the comparison
    python tools/live_vs_backtest.py run --instance 9 --out <dir>

WHAT THE BACKTEST IS. Built from the live instance itself, not from a stored backtest row:
  * the expert class and the instance's live settings (typed through the expert's own definitions);
  * the instance's ENTER_MARKET and OPEN_POSITIONS rulesets copied VERBATIM (Ruleset + EventAction rows in link
    order): the backtest evaluates exactly the rules live runs (``verbatim_rulesets``);
  * the live entry / management schedules (days and times) on the 5-minute clock;
  * entries restricted, per session, to the symbols the live instance analysed that session (its ENTER_MARKET
    MarketAnalysis rows; ``entry_symbols_by_date``), so a difference is a decision/rule/sizing difference and not
    a screener difference. Open positions are managed every scheduled session;
  * starting capital = the expert's available balance at its first live risk-manager run (``--capital`` overrides);
  * OHLCV from the FMP cache (the vendor live reads); estimates from the live app setting
    ``data_provider_estimates``.

WHAT IT COMPARES (``run`` writes compare.md + compare.json):
  * per (session, symbol): the live recommendation vs the backtest's (action, confidence, expected profit,
    price);
  * per position: live transactions vs backtest round trips (matched by symbol and entry session +-1): entry
    date/price/qty, exit date/price/reason, P&L; plus live-only and backtest-only trades;
  * totals.
Every unmatched or differing row says which side has it; reasons a live trade cannot be reproduced (broker
rejection, manual close, shared account cash) are out of the backtest's reach and stay visible as live-only.

LIMITS. The backtest gives the expert only its own capital slice (live shares account cash and the account's
other experts); broker events (partial fills, rejections) exist only in the live column; a period that starts
with open live positions is NOT supported yet (the backtest starts flat), so the default start is the
instance's first live day.

Read-only on the live DB (sqlite mode=ro). The backtest writes no test-platform row; its trading DB is kept
in --out for inspection.
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo("America/New_York")
DEFAULT_LIVE_DB = os.path.expanduser(r"~\Documents\ba2_trade_platform-prod\db.sqlite")


# --------------------------------------------------------------------------------------------- live side
def _ro(path):
    return sqlite3.connect(f"file:{os.path.expanduser(path)}?mode=ro", uri=True)


def _json(v):
    if v in (None, ""):
        return None
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except ValueError:
        return v


def _utc(ts):
    """A live DB timestamp (naive UTC) -> aware UTC datetime."""
    s = str(ts)
    dt = datetime.fromisoformat(s[:26] if "." in s else s[:19])
    return dt.replace(tzinfo=timezone.utc)


def _session(ts) -> str:
    """The New York session date of a live timestamp."""
    return _utc(ts).astimezone(NY).date().isoformat()


class LiveInstance:
    """Everything the comparison needs from the live trade DB, read once, read-only."""

    def __init__(self, live_db: str, instance_id: int):
        self.db, self.id = live_db, instance_id
        con = _ro(live_db)
        row = con.execute("select expert, account_id, virtual_equity_pct, enter_market_ruleset_id, "
                          "open_positions_ruleset_id, alias, enabled from expertinstance where id=?",
                          (instance_id,)).fetchone()
        if row is None:
            sys.exit(f"instance {instance_id} not found in {live_db}")
        (self.expert, self.account_id, self.virtual_equity_pct, enter_rs, open_rs, self.alias,
         self.enabled) = row
        self.raw_settings = {}
        for key, s, f, j in con.execute("select key, value_str, value_float, value_json from expertsetting "
                                        "where instance_id=?", (instance_id,)):
            jv = _json(j)
            self.raw_settings[key] = jv if jv not in (None, {}, "") else (f if f is not None else s)
        self.rulesets = {"enter": self._ruleset(con, enter_rs), "open": self._ruleset(con, open_rs)}
        self.analyses = [dict(zip(("id", "symbol", "subtype", "status", "created_at", "state"), r)) for r in con.execute(
            "select id, symbol, subtype, status, created_at, state from marketanalysis where expert_instance_id=? "
            "order by created_at", (instance_id,))]
        cols = ("id", "market_analysis_id", "symbol", "recommended_action", "confidence",
                "expected_profit_percent", "price_at_date", "target_price", "subtype", "created_at")
        # The recommendation row's own subtype is not filled live: the pass is its analysis's subtype.
        self.recommendations = [dict(zip(cols, r)) for r in con.execute(
            "select r.id, r.market_analysis_id, r.symbol, r.recommended_action, r.confidence, "
            "r.expected_profit_percent, r.price_at_date, r.target_price, coalesce(r.subtype, m.subtype), r.created_at "
            "from expertrecommendation r left join marketanalysis m on m.id = r.market_analysis_id "
            "where r.instance_id=? order by r.created_at", (instance_id,))]
        tcols = ("id", "symbol", "quantity", "side", "open_price", "close_price", "open_date", "close_date",
                 "status", "close_reason", "take_profit", "stop_loss", "asset_class")
        self.transactions = [dict(zip(tcols, r)) for r in con.execute(
            f"select {', '.join(tcols)} from 'transaction' where expert_id=? order by open_date, id",
            (instance_id,))]
        self.rm_runs = [dict(zip(("run_date", "context", "decisions"), r)) for r in con.execute(
            "select run_date, context, decisions from risk_manager_run where expert_instance_id=? order by run_date",
            (instance_id,))]
        self.margin_enabled, self.margin_factor = False, None
        for key, s_, j_, f_ in con.execute("select key, value_str, value_json, value_float from accountsetting "
                                           "where account_id=? and key in ('margin_enabled','margin_factor')",
                                           (self.account_id,)):
            v = _json(j_)
            v = v if v not in (None, {}, "") else (f_ if f_ is not None else s_)
            if key == "margin_enabled":
                self.margin_enabled = str(v).strip().lower() in ("1", "true", "yes", "on")
            else:
                self.margin_factor = float(v) if v is not None else None
        est = con.execute("select value_str from appsetting where key='data_provider_estimates'").fetchone()
        self.estimates_source = (est[0] if est and est[0] else "fmp")

    @staticmethod
    def _ruleset(con, ruleset_id):
        if ruleset_id is None:
            return None
        rs = con.execute("select name, description from ruleset where id=?", (ruleset_id,)).fetchone()
        if rs is None:
            sys.exit(f"ruleset {ruleset_id} not found")
        eas = con.execute(
            "select e.name, e.triggers, e.actions, e.extra_parameters, e.continue_processing "
            "from ruleset_eventaction_link l join eventaction e on e.id = l.eventaction_id "
            "where l.ruleset_id=? order by l.order_index", (ruleset_id,)).fetchall()
        return {"name": rs[0], "description": rs[1], "live_ruleset_id": ruleset_id,
                "event_actions": [{"name": n, "triggers": _json(t) or {}, "actions": _json(a) or {},
                                   "extra_parameters": _json(x) or {}, "continue_processing": bool(c)}
                                  for n, t, a, x, c in eas]}

    def settings(self):
        """Live settings typed through the expert's own definitions (unknown keys passed through)."""
        from ba2_experts import get_expert_class
        defs = get_expert_class(self.expert).get_settings_definitions()
        out = {}
        for key, v in self.raw_settings.items():
            t = (defs.get(key) or {}).get("type")
            if v is None:
                continue
            try:
                if t == "bool":
                    v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
                elif t == "int":
                    v = int(float(v))
                elif t == "float":
                    v = float(v)
            except (TypeError, ValueError):
                pass
            out[key] = v
        return out

    def entry_symbols_by_session(self):
        by = defaultdict(set)
        for a in self.analyses:
            if str(a["subtype"]).upper().endswith("ENTER_MARKET"):
                by[_session(a["created_at"])].add(a["symbol"].upper())
        return {d: sorted(s) for d, s in sorted(by.items())}

    def virtual_balance(self, account_equity: float, broker_multiplier: float):
        """The expert's virtual balance as live computes it (``get_virtual_balance``): the account's tradable
        balance -- equity, times min(margin_factor, broker multiplier) when margin is on -- times
        virtual_equity_pct. Returns (value, how)."""
        factor = 1.0
        if self.margin_enabled:
            if self.margin_factor is None:
                sys.exit("margin is on for the live account but margin_factor is not set")
            factor = min(self.margin_factor, broker_multiplier)
        value = account_equity * factor * float(self.virtual_equity_pct) / 100.0
        how = (f"account equity ${account_equity:,.2f} x margin {factor:g} "
               f"(margin {'on' if self.margin_enabled else 'off'}, factor {self.margin_factor}, broker x{broker_multiplier:g})"
               f" x {self.virtual_equity_pct:g}% = ${value:,.2f}")
        return value, how

    def traded_symbols(self):
        return sorted({t["symbol"].upper() for t in self.transactions if t["symbol"]})


# --------------------------------------------------------------------------------------------- window / data
def _window(live: LiveInstance, args):
    sessions = list(live.entry_symbols_by_session())
    if not sessions:
        sys.exit(f"instance {live.id} has no ENTER_MARKET analysis in {live.db}")
    start = args.start or sessions[0]
    end = args.end or max([sessions[-1]] + [_session(t["close_date"]) for t in live.transactions if t["close_date"]]
                          + [_session(t["open_date"]) for t in live.transactions if t["open_date"]])
    held_at_start = [t for t in live.transactions if t["open_date"] and _session(t["open_date"]) < start
                     and (not t["close_date"] or _session(t["close_date"]) >= start)]
    if held_at_start:
        sys.exit(f"{len(held_at_start)} live positions are open at --start {start} (first: {held_at_start[0]['symbol']} "
                 f"opened {held_at_start[0]['open_date']}); the backtest starts flat, so start on or before the "
                 f"instance's first live day ({sessions[0]})")
    return start, end


def _needed_symbols(live, start, end):
    by = {d: s for d, s in live.entry_symbols_by_session().items() if start <= d <= end}
    syms = set().union(*by.values()) if by else set()
    syms |= set(live.traded_symbols())
    return sorted(syms), by


def needed_until(live, by_session, end):
    """{symbol: last session its data must reach}: its last live entry analysis, or the window end when live
    traded it (a position must be priced until it closes, and the backtest's own may close later)."""
    out = {}
    for d, syms in by_session.items():
        for sym in syms:
            out[sym] = max(out.get(sym, d), d)
    for sym in live.traded_symbols():
        out[sym] = end
    return out


def _cache_folder():
    from ba2_common.config import CACHE_FOLDER
    return CACHE_FOLDER


def _ohlcv_last(path):
    import pandas as pd
    if not os.path.exists(path):
        return None
    df = pd.read_parquet(path)
    idx = df.index if "Date" not in df.columns else df["Date"]
    return str(idx.max())[:10] if len(df) else None


def history_namespaces(live):
    """The fmp_history namespaces this expert reads with these settings (the replay requirement adapters,
    ``ba2_experts.replay_dependencies``); None when the expert has no adapter (then the age check is skipped)."""
    from ba2_common.core.replay.dependencies import KIND_HISTORY, Window
    from ba2_experts import replay_dependencies as rd
    adapter = getattr(rd, "_ADAPTERS", {}).get(live.expert)
    if adapter is None:
        return None
    now = datetime.now(timezone.utc)
    reqs = adapter(live.settings(), ["AAPL"], Window(start=None, end=now))
    return sorted({r.namespace for r in reqs if r.kind == KIND_HISTORY})


def data_gaps(symbols, end, namespaces=None, interval_needed=("1d", "5min"), until=None):
    """{symbol: [problems]}: FMP OHLCV files that do not reach ``end``, and (``namespaces``) the expert's
    history files written before ``end`` (a hermetic backtest ignores file age, so an old file would silently
    serve old data)."""
    base = os.path.join(_cache_folder(), "FMPOHLCVProvider")
    hist = os.path.join(_cache_folder(), "fmp_history")
    gaps = {}
    for sym in symbols:
        probs = []
        end_sym = (until or {}).get(sym, end)
        for iv in interval_needed:
            last = _ohlcv_last(os.path.join(base, f"{sym}_{iv}.parquet"))
            if last is None:
                probs.append(f"no {iv} file")
            elif last < end_sym:
                probs.append(f"{iv} ends {last} (needed through {end_sym})")
        stale = []
        for ns in namespaces or ():
            path = os.path.join(hist, f"{ns}__{sym}.json")
            if not os.path.exists(path):
                stale.append(f"{ns} (missing)")
            elif datetime.fromtimestamp(os.path.getmtime(path)).date().isoformat() < end_sym:
                stale.append(ns)
        if stale:
            probs.append(f"history files written before {end}: {','.join(sorted(stale))}")
        if probs:
            gaps[sym] = probs
    return gaps


# --------------------------------------------------------------------------------------------- backtest
def build_config(live: LiveInstance, start, end, symbols, by_session, capital, spread_bps, backtest_id):
    from app.services.backtest.daily_backtest_handler import _build_config
    settings = live.settings()
    payload = {
        "backtest_id": backtest_id, "name": f"LIVECMP-inst{live.id}",
        "experts": [{"class": live.expert, "settings": settings}],
        # The intraday clock's end bound is the exact timestamp (midnight of end_date): end + 1 day keeps the last
        # session in the window.
        "start_date": start, "end_date": (date.fromisoformat(end) + timedelta(days=1)).isoformat(),
        "enabled_instruments": symbols,
        "initial_capital": capital, "commission": 0.0, "slippage": 0.0, "fill_model": "next_bar_open",
        "spread_bps": spread_bps, "seed": 42,
        "execution_interval": "5min",
        "ohlcv_history_source": "fmp", "estimates_source": live.estimates_source,
    }
    for key, live_key in (("run_schedule_override", "execution_schedule_enter_market"),
                          ("manage_schedule_override", "execution_schedule_open_positions")):
        sched = settings.get(live_key)
        if isinstance(sched, dict):
            payload[key] = {"days": sched.get("days"), "times": sched.get("times")}
    cfg = _build_config(payload)
    for key in ("run_schedule_override", "manage_schedule_override", "execution_interval"):
        if key in payload:
            cfg[key] = payload[key]
    cfg["verbatim_rulesets"] = {"1": {"enter": live.rulesets["enter"], "open": live.rulesets["open"]}}
    cfg["entry_symbols_by_date"] = by_session
    cfg["persist_trading_db"] = True
    return cfg


def basis_refused(cfg):
    """Symbols the engine's intraday/daily basis preflight would refuse for ``cfg`` (mismatched, stale or too thin
    intraday coverage), judged exactly as ``run_daily_backtest`` judges them."""
    from app.services.backtest import intraday_basis_preflight as pf
    from ba2_providers.ohlcv import cross_interval_basis as cib
    interval = pf.interval_to_check(cfg)
    if interval is None:
        return []
    lo, hi = cib.judged_window(cfg["start_date"], cfg["end_date"], int(cfg["warmup_days"]))
    rep = pf.scan(cfg["enabled_instruments"], interval, lo, hi, workers=4, job_kind=pf.job_kind_of(cfg))
    return sorted({r.symbol for r in rep.mismatched} | {x for x, _ in rep.stale} | {r.symbol for r in rep.coverage_refused})


def _bt_db_path(backtest_id):
    import tempfile
    return os.path.join(tempfile.gettempdir(), "ba2_backtest_dbs", f"run_{backtest_id}.sqlite")


def rm_decisions(runs, session_of):
    """{(session, symbol): "OUTCOME: reason"} from risk_manager_run rows (live or backtest)."""
    out = {}
    for run in runs:
        for d in (_json(run["decisions"]) or []):
            if isinstance(d, dict) and d.get("symbol"):
                out.setdefault((session_of(run["run_date"]), d["symbol"].upper()),
                               f"{d.get('outcome')}: {d.get('reason')}")
    return out


def bt_rm_runs(db_path):
    con = _ro(db_path)
    return [dict(zip(("run_date", "context", "decisions"), r)) for r in con.execute(
        "select run_date, context, decisions from risk_manager_run order by run_date")]


def bt_recommendations(db_path):
    con = _ro(db_path)
    cols = ("symbol", "recommended_action", "confidence", "expected_profit_percent", "price_at_date",
            "target_price", "subtype", "created_at")
    return [dict(zip(cols, r)) for r in con.execute(f"select {', '.join(cols)} from expertrecommendation")]


# --------------------------------------------------------------------------------------------- comparison
def _action(v):
    return str(v or "").split(".")[-1].upper()


def close_on(symbol, session):
    """The FMP daily close of ``symbol`` on the last bar at or before ``session`` (None if none)."""
    import pandas as pd
    path = os.path.join(_cache_folder(), "FMPOHLCVProvider", f"{symbol}_1d.parquet")
    if not os.path.exists(path):
        return None
    df = pd.read_parquet(path)
    if "Date" in df.columns:
        df = df.set_index("Date")
    df = df[df.index <= pd.Timestamp(session) + pd.Timedelta(hours=23)]
    col = "Close" if "Close" in df.columns else "close"
    return float(df[col].iloc[-1]) if len(df) else None


def compare(live: LiveInstance, start, end, results, bt_recs, mark=None, bt_rm=None):
    """``mark(symbol, session)`` prices a live position still open at ``end`` (the backtest marks its own open
    positions at the last price, so both sides' P&L then include open trades)."""
    # recommendations: (session, symbol) -> first ENTER rec of the session
    def keyed(recs, ts_field, live_side):
        out = {}
        for r in recs:
            if not str(r.get("subtype") or "").upper().endswith("ENTER_MARKET"):
                continue
            d = _session(r[ts_field]) if live_side else str(r[ts_field])[:10]
            if start <= d <= end:
                out.setdefault((d, r["symbol"].upper()), r)
        return out

    lr, br = keyed(live.recommendations, "created_at", True), keyed(bt_recs, "created_at", False)
    # The backtest stores an entry pass's recommendation only when it is actionable (a HOLD is not written
    # unless the expert evaluates HOLD entries): an analysed symbol with no backtest row was "no BUY".
    rec_rows = []
    for k in sorted(set(lr) | set(br)):
        a, b = lr.get(k), br.get(k)
        if b is None and a is not None and _action(a["recommended_action"]) == "HOLD":
            rec_rows.append({"session": k[0], "symbol": k[1],
                             "live": {f: a[f] for f in ("recommended_action", "confidence",
                                                        "expected_profit_percent", "price_at_date")},
                             "bt": {"recommended_action": "HOLD (not stored)", "confidence": None,
                                    "expected_profit_percent": None, "price_at_date": None},
                             "same_action": True})
            continue
        row = {"session": k[0], "symbol": k[1],
               "live": None if a is None else {f: a[f] for f in ("recommended_action", "confidence",
                                                                  "expected_profit_percent", "price_at_date")},
               "bt": None if b is None else {f: b[f] for f in ("recommended_action", "confidence",
                                                                "expected_profit_percent", "price_at_date")}}
        if a and b:
            row["same_action"] = _action(a["recommended_action"]) == _action(b["recommended_action"])
            if a["price_at_date"] and b["price_at_date"]:
                row["price_diff_pct"] = round((b["price_at_date"] / a["price_at_date"] - 1) * 100, 3)
        rec_rows.append(row)

    # trades
    bt_trades = [t for t in (results.get("trades") or []) if t.get("symbol")]
    live_trades = [t for t in live.transactions if t["open_date"] and start <= _session(t["open_date"]) <= end]
    used, trade_rows = set(), []
    for t in live_trades:
        d0 = date.fromisoformat(_session(t["open_date"]))
        match = None
        for j, b in enumerate(bt_trades):
            if j in used or b["symbol"].upper() != t["symbol"].upper():
                continue
            bd = date.fromisoformat(str(b["entry_time"])[:10])
            if abs((bd - d0).days) <= 1:
                match = j
                break
        live_pnl, close_price, close_reason = None, t["close_price"], t["close_reason"]
        still_open = not t["close_date"] or _session(t["close_date"]) > end
        if still_open and mark is not None and t["open_price"] is not None:
            close_price, close_reason = mark(t["symbol"], end), "open_at_end"
        if close_price is not None and t["open_price"] is not None and t["quantity"]:
            sign = -1 if str(t["side"] or "").upper().endswith("SELL") else 1
            live_pnl = round(sign * (close_price - t["open_price"]) * float(t["quantity"]), 2)
        row = {"symbol": t["symbol"], "live": {"open": _session(t["open_date"]), "open_price": t["open_price"],
                                               "qty": t["quantity"],
                                               "close": None if still_open else _session(t["close_date"]),
                                               "close_price": close_price, "close_reason": close_reason,
                                               "status": t["status"], "pnl": live_pnl}}
        if match is not None:
            used.add(match)
            b = bt_trades[match]
            row["bt"] = {"open": str(b["entry_time"])[:10], "open_price": b["entry_price"], "qty": b["size"],
                         "close": str(b.get("exit_time"))[:10] if b.get("exit_time") else None,
                         "close_price": b.get("exit_price"), "close_reason": b.get("exit_reason"),
                         "pnl": round(b.get("pnl") or 0.0, 2)}
        trade_rows.append(row)
    for j, b in enumerate(bt_trades):
        if j not in used:
            trade_rows.append({"symbol": b["symbol"], "live": None,
                               "bt": {"open": str(b["entry_time"])[:10], "open_price": b["entry_price"],
                                      "qty": b["size"], "close": str(b.get("exit_time"))[:10] if b.get("exit_time")
                                      else None, "close_price": b.get("exit_price"),
                                      "close_reason": b.get("exit_reason"), "pnl": round(b.get("pnl") or 0.0, 2)}})

    live_rm = rm_decisions(live.rm_runs, _session)
    # A live analysis that was SKIPPED (e.g. "Insufficient available balance": the shared account had no room for
    # this expert) explains a backtest-only trade better than the absence of a risk-manager decision.
    for a in live.analyses:
        if str(a["status"]).upper().endswith("SKIPPED"):
            st = _json(a.get("state")) or {}
            reason = st.get("skip_reason") if isinstance(st, dict) else None
            live_rm.setdefault((_session(a["created_at"]), a["symbol"].upper()),
                               f"analysis SKIPPED: {reason or 'no reason recorded'}")
    bt_rm = bt_rm or {}
    for r in trade_rows:
        if r.get("live") and not r.get("bt"):
            sess, sym = r["live"]["open"], r["symbol"].upper()
            held = next((b for b in bt_trades if b["symbol"].upper() == sym
                         and str(b["entry_time"])[:10] < sess <= str(b.get("exit_time") or "9999")[:10]), None)
            brec = br.get((sess, sym))
            if held is not None:
                why = f"already held in the backtest since {str(held['entry_time'])[:10]}"
            elif (sess, sym) in bt_rm:
                why = bt_rm[(sess, sym)]
            elif brec is None:
                why = "no BUY from the backtest's analysis on that session"
            else:
                why = "BUY in the backtest but no risk-manager decision (rules did not fire)"
            r["why"] = "backtest: " + why
        elif r.get("bt") and not r.get("live"):
            r["why"] = "live: " + live_rm.get((r["bt"]["open"], r["symbol"].upper()),
                                              "no risk-manager decision on that session (no BUY, or not analysed)")

    def total(side):
        return round(sum((r[side] or {}).get("pnl") or 0.0 for r in trade_rows if r.get(side)), 2)

    summary = {
        "recommendations": {"live": len(lr), "bt_stored": len(br),
                            "both": sum(1 for r in rec_rows if r["live"] and r["bt"]),
                            "same_action": sum(1 for r in rec_rows if r.get("same_action")),
                            "live_only": sum(1 for r in rec_rows if r["live"] and not r["bt"]),
                            "bt_only": sum(1 for r in rec_rows if r["bt"] and not r["live"])},
        "trades": {"live": len(live_trades), "bt": len(bt_trades),
                   "matched": sum(1 for r in trade_rows if r.get("live") and r.get("bt")),
                   "live_only": sum(1 for r in trade_rows if r.get("live") and not r.get("bt")),
                   "bt_only": sum(1 for r in trade_rows if r.get("bt") and not r.get("live")),
                   "live_pnl": total("live"), "bt_pnl": total("bt")},
        "bt": {k: results.get(k) for k in ("total_return", "max_drawdown", "total_trades", "win_rate",
                                           "final_equity")},
    }
    return {"summary": summary, "recommendations": rec_rows, "trades": trade_rows}


def render_md(live, start, end, capital, cfg_note, cmp):
    s = cmp["summary"]
    lines = [f"# Live vs backtest: instance {live.id} ({live.alias}, {live.expert})", "",
             f"Window {start} .. {end}; starting capital ${capital:,.2f}; {cfg_note}", "",
             "## Summary", "",
             f"- Recommendations (entry passes): live {s['recommendations']['live']}, backtest "
             f"{s['recommendations']['bt_stored']} stored (BUY/SELL only), both {s['recommendations']['both']} "
             f"(same action {s['recommendations']['same_action']}), live only {s['recommendations']['live_only']}, "
             f"backtest only {s['recommendations']['bt_only']}",
             f"- Trades: live {s['trades']['live']}, backtest {s['trades']['bt']}, matched {s['trades']['matched']}, "
             f"live only {s['trades']['live_only']}, backtest only {s['trades']['bt_only']}",
             f"- P&L: live ${s['trades']['live_pnl']:,.2f} vs backtest ${s['trades']['bt_pnl']:,.2f} "
             f"(backtest total return {s['bt']['total_return']}%, max DD {s['bt']['max_drawdown']}%)", "",
             "## Trades", "",
             "| Symbol | Live open | Live price | Live qty | Live close | Live reason | Live P&L | BT open | BT price | "
             "BT qty | BT close | BT reason | BT P&L | Why unmatched |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in cmp["trades"]:
        a, b = r.get("live") or {}, r.get("bt") or {}
        lines.append("| " + " | ".join(str(x) if x is not None else "" for x in (
            r["symbol"], a.get("open"), a.get("open_price"), a.get("qty"), a.get("close"), a.get("close_reason"),
            a.get("pnl"), b.get("open"), b.get("open_price"), b.get("qty"), b.get("close"), b.get("close_reason"),
            b.get("pnl"), r.get("why"))) + " |")
    diff = [r for r in cmp["recommendations"] if not (r["live"] and r["bt"] and r.get("same_action"))]
    lines += ["", f"## Recommendations that differ ({len(diff)})", "",
              "| Session | Symbol | Live action | Live conf | Live price | BT action | BT conf | BT price |",
              "|---|---|---|---|---|---|---|---|"]
    for r in diff:
        a, b = r["live"] or {}, r["bt"] or {}
        lines.append("| " + " | ".join(str(x) if x is not None else "" for x in (
            r["session"], r["symbol"], _action(a.get("recommended_action")) if a else "", a.get("confidence"),
            a.get("price_at_date"), _action(b.get("recommended_action")) if b else "", b.get("confidence"),
            b.get("price_at_date"))) + " |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("check", "fetch", "run"))
    ap.add_argument("--instance", type=int, required=True)
    ap.add_argument("--live-db", default=DEFAULT_LIVE_DB)
    ap.add_argument("--start", default=None, help="first session (default: the instance's first live analysis)")
    ap.add_argument("--end", default=None, help="last session (default: its last analysis / trade)")
    ap.add_argument("--capital", type=float, default=None,
                    help="the expert's starting capital, stated directly (overrides the computation below)")
    ap.add_argument("--account-equity", type=float, default=None,
                    help="the live ACCOUNT's equity at --start; the expert's capital is then computed as live does: "
                         "equity x min(margin_factor, broker multiplier) x virtual_equity_pct")
    ap.add_argument("--broker-multiplier", type=float, default=2.0,
                    help="the broker's stock buying-power multiplier at --start (Alpaca Reg-T: 1 under $2k equity, "
                         "2 from $2k, 4 from $25k day-trading equity); default 2")
    ap.add_argument("--spread-bps", type=float, default=0.0)
    ap.add_argument("--out", default=None, help="run: output directory")
    ap.add_argument("--exclude-gaps", action="store_true",
                    help="run: drop the symbols `check` still lists (data the vendor no longer serves, e.g. a "
                         "delisting) from the backtest, instead of refusing; they are listed in the report and "
                         "their live rows stay live-only")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(ROOT / "testplatform"))
    from ba2test_launcher import _enter_backend
    _enter_backend()

    live = LiveInstance(args.live_db, args.instance)
    start, end = _window(live, args)
    symbols, by_session = _needed_symbols(live, start, end)
    print(f"instance {live.id} {live.alias} ({live.expert}): {start} .. {end}, {len(by_session)} entry sessions, "
          f"{len(symbols)} symbols, {len(live.transactions)} live transactions", flush=True)

    namespaces = history_namespaces(live)
    until = needed_until(live, by_session, end)
    if args.cmd == "check":
        print(f"history namespaces {live.expert} reads: {namespaces}")
        gaps = data_gaps(symbols, end, namespaces, until=until)
        for sym, probs in sorted(gaps.items()):
            print(f"  {sym}: {'; '.join(probs)}")
        print(f"{len(gaps)} of {len(symbols)} symbols lack data through {end}"
              + ("; run `fetch`" if gaps else ""))
        return 2 if gaps else 0

    if args.cmd == "fetch":
        lst = Path(os.path.expanduser("~")) / f".live_vs_backtest_inst{live.id}_symbols.txt"
        lst.write_text("\n".join(symbols), encoding="utf-8")
        launcher = [sys.executable, str(ROOT / "testplatform" / "ba2test_launcher.py")]
        warm_start = (date.fromisoformat(start) - timedelta(days=400)).isoformat()
        fetch_end = (date.fromisoformat(end) + timedelta(days=1)).isoformat()   # the fetch end is exclusive
        steps = [
            launcher + ["fetch-cache", "--provider", "fmp", "--timeframes", "1d", "--symbols", f"@{lst}",
                        "--start", warm_start, "--end", fetch_end],
            launcher + ["fetch-cache", "--provider", "fmp", "--timeframes", "5min", "--symbols", f"@{lst}",
                        "--start", (date.fromisoformat(start) - timedelta(days=10)).isoformat(), "--end", fetch_end],
            launcher + ["prewarm", "--symbols", f"@{lst}", "--experts", live.expert, "--start", warm_start,
                        "--end", end, "--estimates-source", live.estimates_source],
        ]
        for cmd in steps:
            print("+ " + " ".join(cmd), flush=True)
            rc = subprocess.run(cmd).returncode
            if rc != 0:
                return rc
        return 0

    # run
    if args.capital:
        capital, cap_session = args.capital, "--capital"
    elif args.account_equity:
        capital, cap_session = live.virtual_balance(args.account_equity, args.broker_multiplier)
    else:
        sys.exit("state the expert's starting capital: --account-equity <live account equity at --start> "
                 "(computed like live's virtual balance) or --capital <amount>")
    print(f"starting capital: {cap_session}", flush=True)
    gaps = data_gaps(symbols, end, namespaces, until=until)
    traded_gaps = sorted(set(gaps) & set(live.traded_symbols()))
    if gaps and (not args.exclude_gaps or traded_gaps):
        sys.exit(f"{len(gaps)} symbols lack data (first: {next(iter(gaps.items()))}); run `check`/`fetch`"
                 + (f"; live TRADED {traded_gaps}, which cannot be excluded" if traded_gaps else
                    "; or pass --exclude-gaps"))
    excluded = sorted(gaps)
    if excluded:
        print(f"excluding {len(excluded)} symbols without data: {', '.join(excluded)}", flush=True)
        symbols = [x for x in symbols if x not in gaps]
        by_session = {d: [x for x in syms if x not in gaps] for d, syms in by_session.items()}
    out = Path(args.out or f"live_vs_backtest_inst{live.id}")
    out.mkdir(parents=True, exist_ok=True)
    backtest_id = 970_000_000 + live.id
    cfg = build_config(live, start, end, symbols, by_session, capital, args.spread_bps, backtest_id)
    refused = basis_refused(cfg)
    if refused:
        traded_refused = sorted(set(refused) & set(live.traded_symbols()))
        if traded_refused or not args.exclude_gaps:
            sys.exit(f"the engine's intraday basis check refuses {refused}"
                     + (f"; live TRADED {traded_refused}, which cannot be excluded (repair their 5-minute cache)"
                        if traded_refused else "; pass --exclude-gaps to run without them"))
        print(f"excluding {len(refused)} symbols the intraday basis check refuses: {', '.join(refused)}", flush=True)
        for x in refused:
            gaps[x] = ["refused by the intraday/daily basis check"]
        excluded = sorted(gaps)
        symbols = [x for x in symbols if x not in gaps]
        by_session = {d: [x for x in syms if x not in gaps] for d, syms in by_session.items()}
        cfg = build_config(live, start, end, symbols, by_session, capital, args.spread_bps, backtest_id)
    import logging
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    prior = logging.root.manager.disable
    logging.disable(logging.INFO)
    try:
        results = run_daily_backtest(cfg)
    finally:
        logging.disable(prior)
    db_path = _bt_db_path(backtest_id)
    bt_recs = bt_recommendations(db_path) if os.path.exists(db_path) else []
    # The backtest's risk_manager_run rows are stamped with the wall clock, not the simulated session: match them
    # by order to the backtest's own entry sessions is not possible, so read the session from each decision's
    # recommendation instead (the run happens on the session its recommendations were made).
    bt_rm = {}
    if os.path.exists(db_path):
        # The backtest's risk_manager_run.run_date is the wall clock, not the simulated session. Each decision
        # carries the symbol and the price it was sized at, which is the recommendation's price_at_date: the
        # session is the one of that symbol's entry recommendation with the closest price.
        recs_by_symbol = defaultdict(list)
        for r in bt_recs:
            if str(r.get("subtype") or "").upper().endswith("ENTER_MARKET") and r.get("price_at_date"):
                recs_by_symbol[r["symbol"].upper()].append((str(r["created_at"])[:10], float(r["price_at_date"])))
        for run in bt_rm_runs(db_path):
            for d in (_json(run["decisions"]) or []):
                if not (isinstance(d, dict) and d.get("symbol")):
                    continue
                cands = recs_by_symbol.get(d["symbol"].upper(), [])
                if not cands:
                    continue
                price = float(d.get("price") or 0.0)
                sess = min(cands, key=lambda c: abs(c[1] - price))[0]
                bt_rm.setdefault((sess, d["symbol"].upper()), f"{d.get('outcome')}: {d.get('reason')}")
    cmp = compare(live, start, end, results, bt_recs, mark=close_on, bt_rm=bt_rm)
    cmp["summary"]["excluded_symbols_without_data"] = {k: gaps[k] for k in excluded}
    note = (f"capital from {cap_session}; estimates {live.estimates_source}; FMP history; 5-minute clock; "
            f"{len(excluded)} symbols excluded for missing data ({', '.join(excluded) or 'none'}); "
            f"spread {args.spread_bps} bps; live rulesets {live.rulesets['enter']['live_ruleset_id']}/"
            f"{(live.rulesets['open'] or {}).get('live_ruleset_id')} verbatim")
    (out / "compare.json").write_text(json.dumps(cmp, indent=1, default=str), encoding="utf-8")
    (out / "compare.md").write_text(render_md(live, start, end, capital, note, cmp), encoding="utf-8")
    (out / "backtest_results.json").write_text(json.dumps(
        {k: v for k, v in results.items() if k not in ("equity_curve", "drawdown_curve")}, indent=1, default=str),
        encoding="utf-8")
    if os.path.exists(db_path):
        import shutil
        shutil.copy2(db_path, out / "backtest_trading.sqlite")
    print(json.dumps(cmp["summary"], indent=1, default=str))
    print(f"wrote {out / 'compare.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

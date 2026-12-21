"""What the DAILY-clock engine can represent for SHORT-TENOR short puts (fast_premium lane, 2026-12-21).

``O_CSP``'s own launcher rules, decoded with only the take-profit on (``opt_tp`` at 70 % of the credit
captured), run END TO END through ``DailyBacktestEngine.run()`` on a synthetic chain: spot flat at 100,
one 95 put whose expiry is ``n`` = 1, 2, 3 or 4 trading days after the decision bar D0 (Monday
2024-03-04), the entry window pinned to exactly that contract. The premium bar has open == close (the
Alpha Vantage store's shape: its "open" IS the day's last print). The timeline these tests pin
(``next_bar_open``, the fill model of every option grid):

* DTE is counted from the DECISION LABEL N(D0) = D1, the session the order fills in
  (``TradeActions._OptionEntryAction._today``, the BT/live parity anchor), so the expiry n trading
  days after D0 is a DTE ``n - 1`` selection;
* the decision on bar D stages a DAY limit; the SAME bar's fill pass prices it at the NEXT trading
  day's open premium (``BacktestAccount._option_fill_day``) -- or never, if that print does not clear
  the limit (the order then dies in the next bar's DAY sweep);
* a close decided on bar X is likewise filled at bar X+1's open premium;
* expiry settles on the expiry bar's close (``DailyBacktestEngine._apply_option_expiry``), AFTER the
  manage pass, so a close decided on the expiry bar cannot fill (there is no later premium bar).

Hence, per tenor (selection DTE ``k = n - 1``):

* ``k = 0`` (expires on the fill day): REFUSED by the credit entry's return-on-collateral gate
  (``option_economics``: 0 days cannot be annualised, unknown is not a pass). No 0DTE CSP can open.
* ``k = 1``: filled at D1's open; D1 is the first managed bar but on an open == close store its mark
  IS the fill premium (0 % captured), and a close decided on D2 = expiry cannot fill: always held to
  settlement, every exit inert.
* ``k >= 2``: D2's mark can show the decay; a close decided there fills at D3's open, on or before the
  expiry day. ``k = 2`` is the shortest tenor whose take-profit (or loss stop) can act.

And the price trap: the entry is a SELL limit quoted at the decision bar's premium, so it fills only
if the next print has NOT decayed below it (``test_a_decaying_premium_never_fills_the_sell_limit``):
at a 1-5 DTE tenor overnight theta alone is tens of percent, so on real data the entries that do fill
are skewed toward days the premium ROSE (the underlying moved toward the strike).

Run from the backend dir:
    ./venv/bin/python -m pytest tests/backtest/test_short_tenor_engine.py -q
"""
from __future__ import annotations

from tests.backtest._spread_cfg import LEGACY_ZERO_SPREAD as _LEGACY_ZERO_SPREAD
from tests.backtest._no_atr import NoAtrIndicatorProvider
import importlib.util
import os
import sys
import tempfile
from datetime import date, datetime, timedelta

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import OrderRecommendation, OrderStatus, Recommendation

_LAUNCHER_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))), "ba2test_launcher.py")


def _launcher():
    spec = importlib.util.spec_from_file_location("lch_short_tenor_engine", _LAUNCHER_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["lch_short_tenor_engine"] = m
    try:
        spec.loader.exec_module(m)
    except SystemExit:
        pass
    return m


SYMBOL = "STEN"
START = datetime(2024, 3, 4)            # a Monday: trading day n after it is calendar day n (n <= 4)
END = datetime(2024, 3, 15)             # two holiday-free weeks
STRIKE = 95.0
TP_CAPTURED = 70
CFG = {**_LEGACY_ZERO_SPREAD, "starting_cash": 100_000.0, "commission_per_trade": 0.0,
       "slippage_bps": 0.0, "fill_model": "next_bar_open"}


def _weekdays(start: date, end: date):
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _weekdays(START.date(), END.date())
D0, D1, D2, D3 = DAYS[:4]


def _occ(expiry: date) -> str:
    return f"{SYMBOL}{expiry:%y%m%d}P{int(STRIKE * 1000):08d}"


class _Scenario:
    """One run: the put's expiry (``n`` trading days after D0), its premium path, the spot path."""

    def __init__(self, n, premium, spot=lambda d: 100.0):
        self.n, self.expiry, self.premium, self.spot = n, DAYS[n], premium, spot
        self.occ = _occ(self.expiry)


def _flat_then_decayed(d: date) -> float:
    """1.00 on the decision day and the fill day, then 0.10 (90 % of the credit captured)."""
    return 1.00 if d <= D1 else 0.10


class _PlainBuyExpert(MarketExpertInterface):
    bypasses_classic_rm = False

    def __init__(self, id: int):
        super().__init__(id)
        self._settings_cache = {}

    @classmethod
    def description(cls) -> str:
        return "Stub BUY expert for the short-tenor engine test."

    def render_market_analysis(self, market_analysis) -> str:
        return ""

    def run_analysis(self, symbol, market_analysis) -> None:
        return None

    def analyze_as_of(self, as_of, context):
        try:
            price = context.account.get_instrument_current_price(SYMBOL)
        except Exception:  # noqa: BLE001
            price = None
        return Recommendation(
            signal=OrderRecommendation.BUY, confidence=95.0,
            current_price=price if price is not None else 100.0,
            details="buy", expected_profit_percent=25.0, raw_outputs={})


def _rules(m, n: int):
    """O_CSP's own rules through the GA decode: only ``opt_tp`` kept (70 % captured), the entry box
    pinned to exactly ``n`` days to expiry."""
    import copy

    from app.services.strategy_param_space import authored_genome, collect_param_space, decode_params

    strat = m._build_strategy("O_CSP", "short-tenor", "FMPRating")
    genome = authored_genome(strat, collect_param_space(strat))
    genome["exit:opt_tp:enabled"] = 1
    genome["cond:tp:value"] = TP_CAPTURED
    decoded = decode_params(strat, genome)
    entry = copy.deepcopy(decoded["entry_rules"])
    for rule in entry:
        conds = (rule.get("conditions") or {}).get("conditions")
        if conds:
            rule["conditions"]["conditions"] = [
                c for c in conds if c.get("field") in {"has_no_position", "bullish"}]
    for action in entry[0]["actions"]:
        # DTE is counted from the DECISION LABEL N(D0) = D1, the fill session (TradeActions
        # ``_today``), so an expiry n trading days after D0 is selected at DTE n - 1.
        action["option_dte_min"] = action["option_dte_max"] = n - 1
    exits = [r for r in decoded["exit_rules"] if r["id"] == "opt_tp"]
    assert len(exits) == 1
    return entry, exits


def _harness(sc: _Scenario, *, entry_rules, exit_rules, account_id):
    from app.services.backtest.backtest_account import BacktestAccount
    from app.services.backtest.backtest_db import (
        backtest_trading_db, seed_account_definition, seed_expert_instance)
    from app.services.backtest.daily_engine import DailyBacktestEngine
    from app.services.backtest.default_rulesets import (
        seed_entry_ruleset_from_rules, seed_exit_ruleset_from_rules)
    from app.services.backtest.options_cache import OptionsHistoryCache
    from app.services.backtest.options_provider import HistoricalOptionsProvider
    from app.services.backtest.price_source import AsOfPriceSource
    from app.services.backtest.seam_wiring import wire_backtest_seams

    tmpdir = tempfile.mkdtemp(prefix="short-tenor-")
    cache_db = os.path.join(tmpdir, "options_cache.sqlite")
    cache = OptionsHistoryCache(cache_db)
    p0 = sc.premium(D0)
    cache.write_chain_rows(SYMBOL, D0.isoformat(), [{
        "occ_symbol": sc.occ, "option_type": "put", "strike": STRIKE, "expiry": sc.expiry.isoformat(),
        "bid": p0, "ask": p0, "last": p0, "iv": 0.60, "delta": -0.20, "open_interest": 5000}])
    cache.write_bar_rows([{
        "occ_symbol": sc.occ, "date": d.isoformat(), "open": sc.premium(d), "high": sc.premium(d),
        "low": sc.premium(d), "close": sc.premium(d), "volume": 500, "underlying": SYMBOL,
        "option_type": "put", "strike": STRIKE, "expiry": sc.expiry.isoformat(), "iv": 0.60,
        "delta": -0.20} for d in DAYS if d <= sc.expiry])
    provider = HistoricalOptionsProvider(cache_db, risk_free_rate=0.045)

    resolver = wire_backtest_seams()
    ctx = backtest_trading_db(f"short-tenor-{account_id}")
    ctx.__enter__()
    seed_account_definition(account_id, CFG)
    enter_id = seed_entry_ruleset_from_rules(entry_rules, name=f"st-enter-{account_id}")
    open_id = seed_exit_ruleset_from_rules(exit_rules, name=f"st-open-{account_id}")
    seed_expert_instance(account_id=account_id, expert_class_name="_ShortTenorExpert",
                         enter_market_ruleset_id=enter_id,
                         open_positions_ruleset_id=open_id, instance_id=account_id)
    ps = AsOfPriceSource(ohlcv_provider=None)
    ps.load_bars(SYMBOL, [{"Date": d, "Open": sc.spot(d), "High": sc.spot(d) + 0.1,
                           "Low": sc.spot(d) - 0.1, "Close": sc.spot(d), "Volume": 1_000_000}
                          for d in DAYS])
    ps.set_clock(START)
    account = BacktestAccount(account_id, ps, CFG, options_provider=provider)
    resolver.register_account(account_id, account)
    expert = _PlainBuyExpert(account_id)
    expert.save_settings({"allow_automated_trade_opening": (True, "bool"),
                          "allow_automated_trade_modification": (True, "bool"),
                          "enable_buy": (True, "bool")})
    resolver.register_expert(account_id, expert)
    config = {"start_date": START, "end_date": END, "enabled_instruments": [SYMBOL],
              "seed": 42, "entry_action": entry_rules[0]["actions"][0]}
    engine = DailyBacktestEngine(
        account=account, experts=[(expert, account_id, expert.settings, enter_id)],
        price_source=ps, config=config, indicator_provider=NoAtrIndicatorProvider())
    return engine, account, ctx


def _run(sc: _Scenario, account_id: int):
    """-> (account, every order row, the run's equity cash at the end)."""
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    from ba2_common.core.trade_store import orders_where

    entry_rules, exit_rules = _rules(_launcher(), sc.n)
    engine, account, ctx = _harness(sc, entry_rules=entry_rules, exit_rules=exit_rules,
                                    account_id=account_id)
    try:
        with hermetic_providers():
            engine.run()
        return account, list(orders_where(account_id=account_id)), float(account.get_balance())
    finally:
        ctx.__exit__(None, None, None)


def _executed(orders, contract, side):
    return [o for o in orders if o.contract_symbol == contract and o.parent_order_id is None
            and o.status in OrderStatus.get_executed_statuses() and o.side.value.lower() == side]


def _px(o) -> float:
    return float(o.open_price if getattr(o, "open_price", None) is not None else o.limit_price)


_RESULTS: dict = {}


def _result(n, premium=_flat_then_decayed, spot=lambda d: 100.0, key=None):
    key = key or n
    if key not in _RESULTS:
        _RESULTS[key] = _run(_Scenario(n, premium, spot), 9700 + len(_RESULTS))
    return _RESULTS[key]


# ------------------------------------------------------------------ the lifecycle per tenor
def _closes(orders, contract):
    """Executed BUY-to-close orders a RULE sent (the expiry pass books a synthetic 0.00 buy tagged
    ``option_expiry_close``: that is the settlement, not an exit)."""
    return [o for o in _executed(orders, contract, "buy")
            if "option_expiry_close" not in (o.comment or "")]


def _settled(orders, contract):
    return [o for o in _executed(orders, contract, "buy")
            if "option_expiry_close" in (o.comment or "")]


def test_a_0dte_entry_is_refused_by_the_return_on_collateral_gate():
    """n = 1: the only contract expires on the fill day (DTE 0 from the decision label). The credit
    entry's return-on-collateral gate cannot annualise 0 days and refuses: nothing is ever staged."""
    _, orders, cash = _result(1)
    assert [o for o in orders if o.contract_symbol] == []
    assert cash == pytest.approx(CFG["starting_cash"])


@pytest.mark.parametrize("n", [2, 3, 4])
def test_the_entry_fills_at_the_next_days_open_premium(n):
    _, orders, _ = _result(n)
    sold = _executed(orders, _occ(DAYS[n]), "sell")
    assert len(sold) == 1, f"n={n}: {[(o.contract_symbol, o.side, o.status) for o in orders]}"
    assert _px(sold[0]) == pytest.approx(1.00)


def test_dte_1_is_always_held_to_settlement():
    """n = 2 (DTE 1): D1's mark equals the fill (0 % captured); the take-profit decided on D2 = the
    expiry day finds no later premium bar, its DAY order expires, and the put settles worthless at
    D2's close: the whole credit is kept (2 contracts x 1.00 x 100)."""
    _, orders, cash = _result(2)
    occ = _occ(DAYS[2])
    assert _closes(orders, occ) == []
    tp = [o for o in orders if o.contract_symbol == occ and o.side.value.lower() == "buy"
          and o.status not in OrderStatus.get_executed_statuses()]
    assert tp and all("day order expired" in (o.comment or "") for o in tp), "the TP was never decided"
    assert len(_settled(orders, occ)) == 1
    assert cash == pytest.approx(CFG["starting_cash"] + 200.0)


@pytest.mark.parametrize("n", [3, 4])
def test_from_dte_2_the_take_profit_buys_back_before_expiry(n):
    """D2's mark (0.10) shows 90 % captured > 70: the close fills at D3's open, 0.10 -- on or before
    the expiry day, so the take-profit acts and nothing is left to settle."""
    _, orders, cash = _result(n)
    occ = _occ(DAYS[n])
    bought = _closes(orders, occ)
    assert len(bought) == 1, f"n={n}: {[(o.side, o.status, o.limit_price) for o in orders]}"
    assert _px(bought[0]) == pytest.approx(0.10)
    assert _settled(orders, occ) == []
    assert cash == pytest.approx(CFG["starting_cash"] + 2 * (1.00 - 0.10) * 100)


def test_an_itm_short_tenor_put_is_assigned_at_expiry():
    """n = 2 (DTE 1), the spot falls to 90 on the expiry day (the 95 put is 5 ITM): physical
    assignment at the strike, as for any CSP (the stock is liquidated at the next open)."""
    spot = lambda d: 100.0 if d < D2 else 90.0                         # noqa: E731
    _, orders, _ = _result(2, premium=lambda d: 1.00, spot=spot, key="itm2")
    assert len(_executed(orders, _occ(D2), "sell")) == 1
    shares = [o for o in orders if o.contract_symbol is None and o.side.value.lower() == "buy"
              and o.status in OrderStatus.get_executed_statuses()]
    assert shares, "the ITM put was not assigned"
    assert sum(float(o.filled_qty or o.quantity) for o in shares) == pytest.approx(200.0)


def test_a_decaying_premium_never_fills_the_sell_limit():
    """The entry is a SELL limit at the decision bar's premium (zero modelled spread here, so no
    concession): a next-day print of 0.60 does not clear 1.00, the DAY order expires unfilled."""
    _, orders, cash = _result(3, premium=lambda d: 1.00 if d == D0 else 0.60, key="decay3")
    occ = _occ(DAYS[3])
    entries = [o for o in orders if o.contract_symbol == occ and o.side.value.lower() == "sell"]
    assert entries, "no entry order was staged"
    assert _executed(orders, occ, "sell") == []
    assert cash == pytest.approx(CFG["starting_cash"])

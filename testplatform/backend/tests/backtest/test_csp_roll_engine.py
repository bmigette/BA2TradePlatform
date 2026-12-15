"""``O_CSP`` with the OUT roll on, END TO END THROUGH ``DailyBacktestEngine.run()``.

Design: docs/plans/2026-12-15-csp-roll-design.md. The unit pins live in
``packages/common/tests/test_csp_roll.py``; THIS file runs the chain the launcher emits:

  the launcher's O_CSP rules, decoded with the OUT toggle on (``exit:csp_roll_out:enabled = 1``)
    -> the engine sells a 90 put (10 % OTM of 100, the entry's own [25, 45] DTE box)
    -> the underlying drops to 92, the put reaches 14 DTE and ``csp_roll_out`` fires
    -> ``roll_short_put_out`` buys the 90 put back at 3.00 and sells the 85 put (10 % OTM of
       92, the SAME box measured from the roll day) at 3.60: ONE ticket, a 0.60 CREDIT, on the
       SAME transaction -- and ``opt_dte``, which matched on the same bar, is superseded
    -> the max-loss stamp is re-derived from the fills: (85 - (2.00 - 3.00 + 3.60)) x 100
    -> the 85 put reaches 14 DTE: the roll rule fires again (one roll made <= the authored 1) but the
       box finds NO later expiry, so the roll is REFUSED and the walk FALLS THROUGH to
       ``opt_dte``, which closes the HELD 85 put -- the fall-through the design promises.

Only ``csp_roll_out`` and ``opt_dte`` are kept: every other exit carries its own on/off gene
(the roll rules: ``exit:csp_roll_out|up:enabled``), so this is a point in the searched space. Both read the one shared
``cond:dte:value`` gene, pinned at 14.

Run from the backend dir:
    ./venv/bin/python -m pytest tests/backtest/test_csp_roll_engine.py -q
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
    spec = importlib.util.spec_from_file_location("lch_csp_roll_engine", _LAUNCHER_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["lch_csp_roll_engine"] = m
    try:
        spec.loader.exec_module(m)
    except SystemExit:
        pass
    return m


SYMBOL = "CSPR"
START = datetime(2024, 1, 2)
END = datetime(2024, 3, 22)
ACCOUNT_ID = 951

P1_EXPIRY = START.date() + timedelta(days=35)     # inside [25, 45] at entry
P2_EXPIRY = START.date() + timedelta(days=63)     # inside [25, 45] measured from the roll day
P1 = f"CSPR{P1_EXPIRY:%y%m%d}P00090000"
P2 = f"CSPR{P2_EXPIRY:%y%m%d}P00085000"
DROP_DAY = START.date() + timedelta(days=14)
ROLL_DTE = 14

CFG = {
    **_LEGACY_ZERO_SPREAD, "starting_cash": 100_000.0,
    "commission_per_trade": 0.0,
    "slippage_bps": 0.0,
    "fill_model": "next_bar_open",
}


def _weekdays(start: date, end: date):
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _weekdays(START.date(), END.date())


def _spot_on(d: date) -> float:
    return 100.0 if d < DROP_DAY else 92.0


def _p1_premium(d: date) -> float:
    """2.00 while the spot is 100, 3.00 once it is 92: flat on each side, so the entry and the
    roll each fill at the price they were quoted at (next_bar_open)."""
    return 2.00 if d < DROP_DAY else 3.00


def _p2_premium(d: date) -> float:
    return 3.60


CONTRACTS = {P1: (90.0, P1_EXPIRY, _p1_premium, -0.30), P2: (85.0, P2_EXPIRY, _p2_premium, -0.35)}


def _bars(rows):
    return [{"Date": d, "Open": o, "High": h, "Low": lo, "Close": c, "Volume": 1_000_000}
            for (d, o, h, lo, c) in rows]


def _chain_rows():
    return [{"occ_symbol": occ, "option_type": "put", "strike": strike,
             "expiry": expiry.isoformat(), "bid": px(START.date()), "ask": px(START.date()),
             "last": px(START.date()), "iv": 0.30, "delta": delta, "open_interest": 5000}
            for occ, (strike, expiry, px, delta) in CONTRACTS.items()]


def _bar_rows():
    rows = []
    for occ, (strike, expiry, px_of, delta) in CONTRACTS.items():
        for d in DAYS:
            if d > expiry:
                continue
            px = px_of(d)
            rows.append({"occ_symbol": occ, "date": d.isoformat(), "open": px,
                         "high": px + 0.05, "low": max(0.01, px - 0.05), "close": px,
                         "volume": 500, "underlying": SYMBOL, "option_type": "put",
                         "strike": strike, "expiry": expiry.isoformat(),
                         "iv": 0.30, "delta": delta})
    return rows


class _PlainBuyExpert(MarketExpertInterface):
    bypasses_classic_rm = False

    def __init__(self, id: int):
        super().__init__(id)
        self._settings_cache = {}

    @classmethod
    def description(cls) -> str:
        return "Stub BUY expert for the CSP roll engine test."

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


def _rules(m, keep=("csp_roll_out", "opt_dte")):
    """O_CSP's OWN launcher rules, decoded through the GA's decode with the out roll on."""
    import copy

    from app.services.strategy_param_space import (
        authored_genome, collect_param_space, decode_params)

    strat = m._build_strategy("O_CSP", "csp-roll", "FMPRating")
    genome = authored_genome(strat, collect_param_space(strat))
    genome["exit:csp_roll_out:enabled"] = 1
    genome["cond:dte:value"] = ROLL_DTE
    decoded = decode_params(strat, genome)
    entry = copy.deepcopy(decoded["entry_rules"])
    for rule in entry:
        conds = (rule.get("conditions") or {}).get("conditions")
        if conds:
            rule["conditions"]["conditions"] = [
                c for c in conds if c.get("field") in {"has_no_position", "bullish"}]
    for action in entry[0]["actions"]:
        # the authored box (percent_otm 10, [25, 45] DTE): pinned explicitly so a template
        # change shows up here, not as a silently different contract
        assert (action["option_strike_method"], action["option_strike_param"]) == ("percent_otm", 10.0)
        assert (action["option_dte_min"], action["option_dte_max"]) == (25, 45)
    exits = [r for r in decoded["exit_rules"] if r["id"] in keep]
    assert [r["id"] for r in exits] == list(keep), (
        "the roll must precede the DTE close in the decoded ruleset")
    return entry, exits


def _harness(*, entry_rules, exit_rules, entry_action, account_id):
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

    tmpdir = tempfile.mkdtemp(prefix="csp-roll-")
    cache_db = os.path.join(tmpdir, "options_cache.sqlite")
    cache = OptionsHistoryCache(cache_db)
    cache.write_chain_rows(SYMBOL, START.date().isoformat(), _chain_rows())
    cache.write_bar_rows(_bar_rows())
    provider = HistoricalOptionsProvider(cache_db, risk_free_rate=0.045)

    resolver = wire_backtest_seams()
    ctx = backtest_trading_db(f"csp-roll-{account_id}")
    ctx.__enter__()

    seed_account_definition(account_id, CFG)
    enter_id = seed_entry_ruleset_from_rules(entry_rules, name=f"csp-enter-{account_id}")
    open_id = seed_exit_ruleset_from_rules(exit_rules, name=f"csp-open-{account_id}")
    seed_expert_instance(account_id=account_id, expert_class_name="_CspRollExpert",
                         enter_market_ruleset_id=enter_id,
                         open_positions_ruleset_id=open_id, instance_id=account_id)

    ps = AsOfPriceSource(ohlcv_provider=None)
    ps.load_bars(SYMBOL, _bars([(d, _spot_on(d), _spot_on(d) + 0.1, _spot_on(d) - 0.1,
                                 _spot_on(d)) for d in DAYS]))
    ps.set_clock(START)

    account = BacktestAccount(account_id, ps, CFG, options_provider=provider)
    resolver.register_account(account_id, account)
    expert = _PlainBuyExpert(account_id)
    expert.save_settings({"allow_automated_trade_opening": (True, "bool"),
                          "allow_automated_trade_modification": (True, "bool"),
                          "enable_buy": (True, "bool")})
    resolver.register_expert(account_id, expert)

    config = {"start_date": START, "end_date": END, "enabled_instruments": [SYMBOL],
              "seed": 42, "entry_action": entry_action}
    engine = DailyBacktestEngine(
        account=account, experts=[(expert, account_id, expert.settings, enter_id)],
        price_source=ps, config=config, indicator_provider=NoAtrIndicatorProvider())
    return engine, account, ctx


def _run(account_id, keep):
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    from ba2_common.core.trade_store import orders_where

    m = _launcher()
    entry_rules, exit_rules = _rules(m, keep)
    engine, account, ctx = _harness(
        entry_rules=entry_rules, exit_rules=exit_rules,
        entry_action=entry_rules[0]["actions"][0], account_id=account_id)
    try:
        with hermetic_providers():
            engine.run()
        yield account, list(orders_where(account_id=account_id))
    finally:
        ctx.__exit__(None, None, None)


@pytest.fixture(scope="module")
def run_result():
    yield from _run(ACCOUNT_ID, ("csp_roll_out", "opt_dte"))


@pytest.fixture(scope="module")
def debit_run():
    """The SAME chain, but the market makes every roll a DEBIT: the spot falls to 88 (the 90 put
    finishes ITM), the 90 put costs 3.00 to buy back and the 85 put pays only 2.50. ``opt_dte``
    is toggled OFF (its own gene), so with the roll refused the put is held to expiry and
    ASSIGNED -- the other fall-through the design promises."""
    global _spot_on, _p2_premium
    saved = (_spot_on, _p2_premium, dict(CONTRACTS))
    _spot_on = lambda d: 100.0 if d < DROP_DAY else 88.0       # noqa: E731
    _p2_premium = lambda d: 2.50                                # noqa: E731
    CONTRACTS[P2] = (85.0, P2_EXPIRY, _p2_premium, -0.35)
    try:
        yield from _run(ACCOUNT_ID + 1, ("csp_roll_out",))
    finally:
        _spot_on, _p2_premium = saved[0], saved[1]
        CONTRACTS.clear()
        CONTRACTS.update(saved[2])


def _executed(orders, contract, side=None):
    return [o for o in orders if o.contract_symbol == contract
            and o.status in OrderStatus.get_executed_statuses()
            and (side is None or o.side.value.lower() == side)]


def test_the_put_is_sold_then_rolled_OUT_for_a_credit_on_the_same_transaction(run_result):
    _, orders = run_result
    sold = _executed(orders, P1, "sell")
    assert sold, f"the CSP entry never filled: {[o.contract_symbol for o in orders]}"
    txn_id = sold[0].transaction_id
    rolls = [o for o in orders if o.option_strategy == "csp_roll" and o.parent_order_id is None]
    assert len(rolls) == 1, f"expected ONE roll ticket, got {[(o.id, o.status) for o in rolls]}"
    roll = rolls[0]
    assert roll.status in OrderStatus.get_executed_statuses()
    assert roll.transaction_id == txn_id
    assert float(roll.limit_price) == pytest.approx(-0.60), "3.00 buy-back - 3.60 sale = a credit"
    legs = sorted((o.contract_symbol, o.side.value.lower()) for o in orders
                  if o.parent_order_id == roll.id)
    assert legs == sorted([(P1, "buy"), (P2, "sell")])
    assert (roll.data or {})["csp_roll_kind"] == "out"


def test_the_max_loss_stamp_is_re_derived_from_the_fills(run_result):
    _, orders = run_result
    entry = next(o for o in orders if o.contract_symbol == P1 and o.parent_order_id is None
                 and o.option_strategy == "cash_secured_put")
    # credits banked: 2.00 - 3.00 + 3.60 = 2.60; the held strike is 85
    assert (entry.data or {})["max_loss_per_contract"] == pytest.approx((85.0 - 2.60) * 100)


def test_the_second_roll_is_refused_and_FALLS_THROUGH_to_the_dte_close(run_result):
    from ba2_common.core.models import Transaction
    from ba2_common.core.db import get_instance
    from ba2_common.core.types import TransactionStatus

    _, orders = run_result
    bought_back = _executed(orders, P2, "buy")
    assert bought_back, "the held 85 put was never closed: the refused roll did not fall through"
    closes = [o for o in bought_back if o.parent_order_id is None]
    assert closes and all(o.option_strategy != "csp_roll" for o in closes)
    txn = get_instance(Transaction, bought_back[0].transaction_id)
    assert txn.status == TransactionStatus.CLOSED
    # nothing is left on the books: one put sold, rolled once, closed
    net = {}
    for o in orders:
        if o.contract_symbol and o.status in OrderStatus.get_executed_statuses():
            q = float(o.filled_qty or o.quantity)
            net[o.contract_symbol] = net.get(o.contract_symbol, 0.0) + (
                q if o.side.value.lower() == "buy" else -q)
    assert all(abs(v) < 1e-9 for v in net.values()), net


def test_a_DEBIT_roll_is_refused_every_bar_and_the_put_is_ASSIGNED(debit_run):
    _, orders = debit_run
    assert _executed(orders, P1, "sell"), "the CSP entry never filled"
    assert not [o for o in orders if o.option_strategy == "csp_roll"], (
        "a roll ticket was sent although every roll was a debit")
    shares = [o for o in orders if o.contract_symbol is None and o.option_strategy is None
              and o.status in OrderStatus.get_executed_statuses()
              and o.side.value.lower() == "buy"]
    assert sum(float(o.filled_qty or 0) for o in shares) == pytest.approx(200.0), (
        "the ITM put was not assigned (2 contracts -> 200 shares)")

"""A stock-entry style member (O_CC / O_PP) is capped at its share of the sleeve WHERE STOCK IS SIZED.

The rule-time ``structure_share`` condition cannot see the same-cycle stock candidates (an equity
entry is a quantity-0 candidate until the classic risk manager sizes the batch), so ten 5% covered-
call candidates would all pass it. The cap is therefore also a ceiling inside
``TradeRiskManagement._calculate_order_quantities`` -- the one sizing loop both the live enter path
and the backtest batch pass run -- counting what the pass has already granted the member.

Pinned here: the clamp, the refusal (never a silent skip), the round-lot interaction, unmeasurable ->
refused, and that a candidate WITHOUT a cap is sized exactly as before and never touches the share code.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

import ba2_common.core.OptionRiskManagement as orm
from ba2_common.core import TradeRiskManagement as trm
from ba2_common.core.types import OrderDirection

try:
    from ba2_common.core.entry_tag import MEMBER_SHARE_CAP_KEY
except ImportError:          # pre-change code: the inactive-path tests must still run against it
    MEMBER_SHARE_CAP_KEY = "member_share_cap"

EID = 7
CC, PP, WHEEL = 15, 16, 14           # member tags (values are arbitrary here)
EQUITY = 100_000.0


class _Rec:
    expected_profit_percent = 10.0
    confidence = 80.0


class _Order:
    def __init__(self, symbol, data=None):
        self.id = None
        self.symbol = symbol
        self.side = OrderDirection.BUY
        self.quantity = None
        self.stop_price = None
        self.data = data or {}


class _Expert:
    id = EID

    def __init__(self):
        self._settings = {}

    def get_setting_with_interface_default(self, name, log_warning=True):
        if name == "use_atr_stop":
            return False
        return self._settings.get(name)

    def _get_enabled_instruments_config(self):
        return {}

    def get_virtual_balance(self):
        return EQUITY


class _Account:
    def __init__(self, prices, equity=EQUITY):
        self._prices = dict(prices)
        self.equity = equity

    def get_instrument_current_price(self, symbols):
        return {s: self._prices[s] for s in symbols if s in self._prices}

    def get_fractionable(self, symbols):
        return {s: None for s in symbols}

    def get_account_snapshot(self):
        return SimpleNamespace(equity=self.equity)


def cap_data(tag, pct, lot=100):
    d = {MEMBER_SHARE_CAP_KEY: {"entry_tag": tag, "pct": pct}}
    if lot:
        d["lot_size"] = lot
    return d


def size(symbols, prices, data, *, per_instrument=20_000.0, balance=EQUITY, expert=None,
         account=None):
    mgr = object.__new__(trm.TradeRiskManagement)
    mgr.logger = logging.getLogger("test")
    mgr.indicator_provider = None
    mgr.as_of = None
    account = account or _Account(prices)
    pairs = [(_Order(s, data=(data or {}).get(s)), _Rec()) for s in symbols]
    traces = {}
    mgr._calculate_order_quantities(pairs, balance, per_instrument, {}, account,
                                    expert or _Expert(), traces=traces, context={})
    return ({o.symbol: o.quantity for o, _ in pairs},
            {o.symbol: traces.get(id(o), {}) for o, _ in pairs})


class World:
    """The data seams of the share snapshot (as test_structure_share_cache.World)."""

    def __init__(self, monkeypatch):
        self.structures, self.tags, self.lots, self.stock = [], {}, [], []
        monkeypatch.setattr(orm, "sleeve_structures", lambda eid: (list(self.structures), []))
        monkeypatch.setattr(orm, "transaction_entry_tag", lambda tid: self.tags.get(tid))
        monkeypatch.setattr(orm, "assigned_stock_lots", lambda eid: list(self.lots))
        monkeypatch.setattr(orm, "member_stock_lots", lambda eid: list(self.stock))
        monkeypatch.setattr(orm, "_live_transactions", lambda eid: None)
        monkeypatch.setattr(orm, "sleeve_equity", lambda account, eid: EQUITY)


@pytest.fixture
def world(monkeypatch):
    orm.reset_state()
    yield World(monkeypatch)
    orm.reset_state()


def stock_lot(txn_id, price=100.0, qty=100.0):
    return SimpleNamespace(id=txn_id, symbol="AAPL", open_price=price, quantity=qty)


# ---------------------------------------------------------------------------
# the counting function
# ---------------------------------------------------------------------------
def test_a_stock_members_share_is_the_cost_of_the_lots_it_opened(world):
    world.stock = [stock_lot(1, 100.0, 100), stock_lot(2, 50.0, 200)]
    world.tags = {1: CC, 2: CC}
    snap = orm.member_share_snapshot(_Account({}), EID)
    h = orm.member_headroom(snap, CC, 40.0, granted=0.0)
    assert h.committed == 20_000.0
    assert h.room == pytest.approx(40_000.0 - 20_000.0)
    assert h.unmeasurable == ()


def test_wheel_assigned_stock_is_not_counted_toward_the_covered_call_member(world):
    """An assigned lot carries the WHEEL's tag; it counts for the wheel (as before), never for CC."""
    world.lots = [stock_lot(900, 100.0, 100)]            # csp_assignment lot, wheel-tagged
    world.stock = [stock_lot(1, 100.0, 100)]             # the CC member's own buy
    world.tags = {900: WHEEL, 1: CC}
    snap = orm.member_share_snapshot(_Account({}), EID)
    assert orm.member_headroom(snap, CC, 60.0).committed == 10_000.0
    assert orm.member_headroom(snap, WHEEL, 60.0).committed == 10_000.0   # unchanged: it counts for the wheel


def test_a_lot_is_counted_once(world):
    """A lot can be in the assigned list OR the stock-entry list, never both."""
    from ba2_common.core.types import TXN_ORIGIN_CSP_ASSIGNMENT  # noqa: F401  (the discriminator)
    world.lots = [stock_lot(900)]
    world.stock = []
    world.tags = {900: WHEEL}
    snap = orm.member_share_snapshot(_Account({}), EID)
    assert orm.member_headroom(snap, WHEEL, 60.0).committed == 10_000.0


def test_a_lot_without_a_cost_basis_is_unmeasurable_never_zero(world):
    world.stock = [stock_lot(1, price=None, qty=100)]
    world.tags = {1: CC}
    snap = orm.member_share_snapshot(_Account({}), EID)
    h = orm.member_headroom(snap, CC, 40.0)
    assert h.room is None and h.unmeasurable, h


def test_granted_shrinks_the_room(world):
    world.stock = [stock_lot(1, 100.0, 100)]
    world.tags = {1: CC}
    snap = orm.member_share_snapshot(_Account({}), EID)
    assert orm.member_headroom(snap, CC, 40.0, granted=25_000.0).room == pytest.approx(5_000.0)


# ---------------------------------------------------------------------------
# the sizing pass
# ---------------------------------------------------------------------------
SYMS = ["A", "B", "C", "D", "E", "F"]
PRICES = {s: 50.0 for s in SYMS}      # one 100-share lot = $5,000; per-instrument cap $20,000 = 400 sh


def test_same_cycle_covered_call_candidates_stop_at_the_cap(world, caplog):
    """Six candidates, each able to take $20k. A 30% cap ($30k) funds A fully, B partially, then refuses."""
    data = {s: cap_data(CC, 30.0) for s in SYMS}
    with caplog.at_level(logging.INFO, logger="test"):
        qty, traces = size(SYMS, PRICES, data)
    assert qty["A"] == 400                                  # $20,000
    assert qty["B"] == 200                                  # clamped to the $10,000 left (whole lots)
    assert all(qty[s] == 0 for s in "CDEF"), qty
    spent = sum(qty[s] * PRICES[s] for s in SYMS)
    assert spent <= 30_000.0 + 1e-9
    assert traces["B"]["binding"] == "member_share"
    assert traces["C"]["binding"] == "member_share"
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "member share" in text.lower() and "REFUSED" in text


def test_the_cap_counts_what_the_member_already_holds(world):
    world.stock = [stock_lot(1, 100.0, 200)]                # $20k already held, tagged CC
    world.tags = {1: CC}
    data = {s: cap_data(CC, 30.0) for s in SYMS[:3]}
    qty, _ = size(SYMS[:3], PRICES, data)
    assert qty["A"] == 200 and qty["B"] == 0 and qty["C"] == 0     # only $10k of room


def test_a_lot_that_does_not_fit_the_room_is_refused_not_rounded_up(world, caplog):
    world.stock = [stock_lot(1, 100.0, 270)]                # $27k held; room under 30% = $3,000 < one $5,000 lot
    world.tags = {1: CC}
    with caplog.at_level(logging.WARNING, logger="test"):
        qty, traces = size(["A"], PRICES, {"A": cap_data(CC, 30.0)})
    assert qty["A"] == 0
    assert traces["A"]["binding"] == "member_share"
    assert any("A" in r.getMessage() and "REFUSED" in r.getMessage() for r in caplog.records)


def test_the_cap_binds_only_its_own_member(world):
    data = {"A": cap_data(CC, 20.0), "B": cap_data(PP, 20.0), "C": cap_data(CC, 20.0)}
    qty, _ = size(["A", "B", "C"], PRICES, data)
    assert qty["A"] == 400 and qty["B"] == 400 and qty["C"] == 0   # CC full after A ($20k); PP has its own room


def test_a_cap_looser_than_the_instrument_cap_changes_nothing(world):
    data = {s: cap_data(CC, 100.0) for s in SYMS[:2]}
    qty, traces = size(SYMS[:2], PRICES, data)
    base, _ = size(SYMS[:2], PRICES, {s: {"lot_size": 100} for s in SYMS[:2]})
    assert qty == base
    assert traces["A"].get("binding") != "member_share"


def test_an_unmeasurable_member_share_refuses_the_entry_loudly(world, caplog):
    world.stock = [stock_lot(1, price=None, qty=100)]
    world.tags = {1: CC}
    with caplog.at_level(logging.ERROR, logger="test"):
        qty, traces = size(["A"], PRICES, {"A": cap_data(CC, 30.0)})
    assert qty["A"] == 0
    assert traces["A"]["binding"] == "member_share"
    assert any("UNMEASURABLE" in r.getMessage() for r in caplog.records)


def test_risk_atr_sizing_honours_the_cap_too(world):
    expert = _Expert()
    expert._settings = {"sizing_mode": "risk_atr", "risk_per_trade_pct": 50.0,
                        "min_stop_loss_pct": 5.0, "atr_multiplier": 2.0}
    data = {s: cap_data(CC, 30.0) for s in SYMS}
    qty, _ = size(SYMS, PRICES, data, expert=expert)
    spent = sum(qty[s] * PRICES[s] for s in SYMS)
    assert 0 < spent <= 30_000.0 + 1e-9, qty


# ---------------------------------------------------------------------------
# opt-in only: a batch WITHOUT a cap is sized exactly as before, and never touches the share code
# ---------------------------------------------------------------------------
def test_a_batch_without_a_cap_is_sized_as_before_and_never_reads_the_share_book(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the member share code ran for a candidate that carries no cap")
    for name in ("member_share_snapshot", "member_headroom"):
        monkeypatch.setattr(orm, name, boom, raising=False)
    qty, traces = size(SYMS, PRICES, {s: {"lot_size": 100} for s in SYMS})
    # per-instrument cap $20k: 400 shares each, balance $100k funds five of six, the sixth gets the rest
    assert [qty[s] for s in SYMS] == [400, 400, 400, 400, 400, 0]
    assert all("member_share_room" not in t for t in traces.values())
    qty2, _ = size(SYMS, PRICES, {})
    assert [qty2[s] for s in SYMS] == [400, 400, 400, 400, 400, 0]


def test_an_empty_or_absent_data_dict_is_not_a_cap(monkeypatch):
    monkeypatch.setattr(orm, "member_share_snapshot",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")), raising=False)
    qty, _ = size(["A"], PRICES, {"A": None})
    assert qty["A"] == 400

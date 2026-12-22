"""A stock split under an allocator protection: the stored prices are rescaled exactly once, or nothing is placed.

Before 2026-12-22 a 1-for-10 reverse split made the shrink resize cancel the stop the broker had moved to 80 and
place one at 8, with the status reading PROTECTED. Real service, real TastyTradeAccount methods, fake broker, fake
split calendar (no request).
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ba2_trade_platform.core import allocator_protection as ap
from ba2_trade_platform.core import allocator_protection_service as aps
from ba2_trade_platform.core import allocator_split_basis as sb
from ba2_trade_platform.core.allocator_protection_models import AllocatorProtectionBasis, AllocatorProtectionOrder
from ba2_trade_platform.core.db import get_db
from ba2_trade_platform.services import split_calendar_store as store
from tests.allocator_protection_fakes import FakeTastyBroker, make_account, patch_equity

T = ap.TpTarget
TODAY = sb.trading_day(datetime.now(timezone.utc))
YESTERDAY = TODAY - timedelta(days=1)


class Calendar:
    """FMP's split calendar plus the heatmap's stored copy of it."""

    def __init__(self):
        self.events, self.stored, self.age_days, self.fails, self.fetches = [], [], 0, False, 0

    def split_inputs(self, symbols, reload=True):
        if self.stored is None:
            return store.SplitInputs({}, {}, {}, tuple(symbols))
        at = datetime.now(timezone.utc) - timedelta(days=self.age_days)
        return store.SplitInputs({s: list(self.stored) for s in symbols}, {}, {s: at for s in symbols}, ())

    def fetch(self, symbol):
        self.fetches += 1
        if self.fails:
            raise RuntimeError("HTTP 429")
        return list(self.events)

    def lists(self, day, ratio):
        self.events, self.stored = [(day, ratio)], [day]


@pytest.fixture
def calendar(monkeypatch):
    c = Calendar()
    monkeypatch.setattr(store, "split_inputs", c.split_inputs)
    monkeypatch.setattr(store, "queue_due", lambda symbols: 0)
    monkeypatch.setattr(sb, "_fetch", c.fetch)
    sb._FAILED_AT.clear()
    sb._ANSWERS.clear()
    return c


@pytest.fixture
def broker():
    b = FakeTastyBroker()
    b.positions["ABC"] = Decimal(100)
    b.prices["ABC"] = 10.0
    return b


@pytest.fixture
def acct(broker, monkeypatch, calendar):
    monkeypatch.setattr(aps, "SHRINK_CONFIRM_SECONDS", 0)
    monkeypatch.setattr(aps, "AUTO_ACTION_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(aps, "log_activity", lambda *a, **k: None)
    with patch_equity(broker):
        yield make_account(broker)


def protect(acct, sl=8.0, targets=(), days_ago=10):
    """A protection saved ``days_ago``: 100 shares at 10."""
    assert aps.save_protection(acct, "ABC", sl, list(targets)).ok
    then = aps._now() - timedelta(days=days_ago)
    p = get()
    with get_db() as session:
        session.get(AllocatorProtectionBasis, p.id).basis_at = then
        for s in aps.get_slices(p.id):
            session.get(AllocatorProtectionOrder, s.id).placed_at = then
        session.commit()
    return p


def get():
    return aps.get_protection(1, "ABC")


def resting(broker):
    """[(quantity, stop, take-profit)] resting at the broker."""
    live = ("Live", "Received")
    out = [(int(r["member"].size), float(r["member"].stop_trigger), None) for r in broker.singles.values()
           if r["member"].status.value in live]
    for r in broker.complex.values():
        stop = next(m for m in r["members"] if m.stop_trigger is not None)
        limit = next(m for m in r["members"] if m.stop_trigger is None)
        if stop.status.value in live:
            out.append((int(stop.size), float(stop.stop_trigger), float(limit.price)))
    return sorted(out, key=lambda o: (o[0], o[1], o[2] or 0.0))


def status(broker):
    return aps.status_for(get(), float(broker.positions["ABC"]))


def split(broker, ratio, adjust_orders=True):
    """The broker applies a split to the position, the price and (usually) the resting orders."""
    broker.positions["ABC"] = Decimal(str(float(broker.positions["ABC"]) * ratio))
    broker.prices["ABC"] = broker.prices["ABC"] / ratio
    if adjust_orders:
        for m in [r["member"] for r in broker.singles.values()] + [m for r in broker.complex.values()
                                                                  for m in r["members"]]:
            m.size = Decimal(int(float(m.size) * ratio))
            if m.stop_trigger is not None:
                m.stop_trigger = Decimal(str(round(float(m.stop_trigger) / ratio, 4)))


def refresh(acct, times=3):
    for _ in range(times):
        report = aps.reconcile_account(acct)
    return report


@pytest.mark.parametrize("adjust", [True, False])
def test_a_reverse_split_rescales_the_stop_once(acct, broker, calendar, adjust):
    protect(acct)
    split(broker, 0.1, adjust)
    calendar.lists(TODAY, 0.1)
    refresh(acct, 1)
    refresh(acct, 5)
    assert resting(broker) == [(10, 80.0, None)]
    p = get()
    assert (p.sl_price, p.alert_code) == (80.0, None)
    assert status(broker).code == ap.STATUS_PROTECTED
    basis = aps.get_basis(p.id)
    assert "x0.1" in basis.note and "SL 8" in basis.note and "SL 80" in basis.note


def test_a_forward_split_rescales_stop_targets_and_share_counts(acct, broker, calendar):
    protect(acct, sl=8.0, targets=[T(14.0, 0.5)])
    split(broker, 2.0, adjust_orders=False)            # the old orders rest at 8 with the price at 5
    calendar.lists(YESTERDAY, 2.0)
    refresh(acct, 4)
    assert resting(broker) == [(100, 4.0, None), (100, 4.0, 7.0)]
    target = get().tp_targets[0]
    assert (target["price"], target["fraction"], target["planned"]) == (7.0, 0.5, 100.0)


def test_the_status_is_never_protected_between_the_rescale_and_the_new_orders(acct, broker, calendar, monkeypatch):
    protect(acct)
    split(broker, 0.1)
    calendar.lists(TODAY, 0.1)
    broker.prices["ABC"] = 10.0                         # the quote is still on the old basis: 80 is above it
    refresh(acct, 5)
    assert get().sl_price == 80.0 and get().auto_failures == 0
    assert status(broker).code != ap.STATUS_PROTECTED and status(broker).alarm
    assert len(resting(broker)) == 1, "the broker's own adjusted order is kept meanwhile"
    broker.prices["ABC"] = 100.0
    refresh(acct, 2)
    assert resting(broker) == [(10, 80.0, None)]


def test_a_listed_split_the_broker_has_not_applied_places_nothing(acct, broker, calendar):
    protect(acct)
    calendar.lists(TODAY, 0.1)                          # position still 100 @ 10
    before = resting(broker)
    report = refresh(acct)
    assert resting(broker) == before
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED and get().sl_price == 8.0
    assert "ABC" in report.alarms
    assert status(broker).code == ap.STATUS_UNPROTECTED and status(broker).alarm
    result = aps.replace_protection(acct, "ABC")        # the operator's Resize is refused too, orders kept
    assert not result.ok and resting(broker) == before
    split(broker, 0.1)                                  # then the broker applies it
    refresh(acct, 3)
    assert resting(broker) == [(10, 80.0, None)] and get().alert_code is None


def test_an_unconfirmable_change_is_settled_by_saving_the_prices_again(acct, broker, calendar):
    protect(acct)
    split(broker, 0.1)
    broker.positions["ABC"] = Decimal(7)                # a sale on the split day: 100 x 0.1 is not 7
    calendar.lists(TODAY, 0.1)
    refresh(acct)
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED
    assert aps.save_protection(acct, "ABC", 75.0, []).ok
    refresh(acct)
    assert resting(broker) == [(7, 75.0, None)]
    assert status(broker).code == ap.STATUS_PROTECTED and get().alert_code is None


def test_a_broker_side_price_change_with_no_listed_split_is_refused(acct, broker, calendar):
    protect(acct)
    split(broker, 0.1)
    before = resting(broker)
    refresh(acct)
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED and resting(broker) == before


def test_orders_the_broker_cancelled_for_the_split_leave_rescaled_prices(acct, broker, calendar):
    protect(acct)
    split(broker, 0.1)
    for oid in list(broker.singles):
        broker.external_cancel_single(oid)
    calendar.lists(TODAY, 0.1)
    refresh(acct, 1)
    refresh(acct, 1)
    assert get().sl_price == 80.0 and resting(broker) == []          # a lost order is never re-placed on its own
    assert get().alert_code == ap.CODE_LOST_CANCELLED
    assert aps.replace_protection(acct, "ABC").ok                    # the operator's Resize: at 80, not 8
    assert resting(broker) == [(10, 80.0, None)]


def test_a_refused_new_order_never_restores_a_pre_split_price(acct, broker, calendar, monkeypatch):
    protect(acct, targets=[T(14.0, 1.0)])
    split(broker, 0.1)
    calendar.lists(TODAY, 0.1)
    real = type(acct).place_protective_oco

    def refuse(self, **kw):
        raise ap.ProtectionRefused("no")
    monkeypatch.setattr(type(acct), "place_protective_oco", refuse)
    refresh(acct, 1)
    assert [stop for _q, stop, _tp in resting(broker)] == [80.0]
    monkeypatch.setattr(type(acct), "place_protective_oco", real)


# --- ordinary days ----------------------------------------------------------------------------------------------

def test_an_ordinary_day_reads_no_calendar_from_the_vendor_and_changes_nothing(acct, broker, calendar):
    protect(acct)
    orders, before = resting(broker), get().model_dump()
    refresh(acct)
    assert calendar.fetches == 0 and resting(broker) == orders and get().model_dump() == before
    assert status(broker).code == ap.STATUS_PROTECTED


@pytest.mark.parametrize("stored,fails", [([], False), (None, False), ([], True)])
def test_selling_half_is_a_shrink_not_a_split(acct, broker, calendar, stored, fails):
    calendar.stored, calendar.fails = stored, fails
    protect(acct)
    broker.positions["ABC"] = Decimal(50)
    refresh(acct)
    assert resting(broker) == [(50, 8.0, None)] and get().alert_code is None


def test_doubling_the_position_by_hand_is_growth(acct, broker, calendar):
    protect(acct)
    broker.positions["ABC"] = Decimal(200)
    refresh(acct)
    assert resting(broker) == [(100, 8.0, None), (100, 8.0, None)]


def test_a_big_change_with_no_readable_calendar_waits_and_recovers(acct, broker, calendar):
    calendar.stored, calendar.fails = None, True
    protect(acct)
    broker.positions["ABC"] = Decimal(10)
    before = resting(broker)
    refresh(acct)
    assert resting(broker) == before and get().alert_code == ap.CODE_SPLIT_UNCONFIRMED
    assert calendar.fetches == 1, "a failed read is not repeated on every refresh"
    calendar.stored, calendar.fails = [], False
    refresh(acct)
    assert resting(broker) == [(10, 8.0, None)] and get().alert_code is None


def test_an_unreadable_calendar_never_blocks_an_ordinary_change(acct, broker, calendar):
    calendar.stored, calendar.fails = None, True
    protect(acct)
    broker.positions["ABC"] = Decimal(110)
    refresh(acct)
    assert resting(broker) == [(10, 8.0, None), (100, 8.0, None)] and calendar.fetches == 0


@pytest.mark.parametrize("broken", ["refresh", "stored"])
def test_a_calendar_that_raises_does_not_stop_the_reconcile_of_the_others(acct, broker, calendar, monkeypatch, broken):
    def boom(*a, **k):
        raise RuntimeError("calendar store broken")
    protect(acct)
    broker.positions["XYZ"], broker.prices["XYZ"] = Decimal(10), 50.0
    assert aps.save_protection(acct, "XYZ", 45.0, []).ok
    calendar.fails = True
    monkeypatch.setattr(sb, "refresh_calendar", boom) if broken == "refresh" else \
        monkeypatch.setattr(store, "split_inputs", boom)
    broker.positions["ABC"], broker.positions["XYZ"] = Decimal(110), Decimal(12)
    report = refresh(acct)
    assert report.failed_symbols == []
    assert resting(broker) == [(2, 45.0, None), (10, 8.0, None), (10, 45.0, None), (100, 8.0, None)]
    if broken == "stored":                      # unknown split state: as when the calendar cannot be read
        broker.positions["ABC"] = Decimal(11)
        refresh(acct)
        assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED


def test_a_listed_split_is_asked_about_once_a_day(acct, broker, calendar):
    protect(acct)
    calendar.lists(TODAY, 0.1)
    refresh(acct, 10)                                   # listed, the broker has not applied it
    assert calendar.fetches == 1 and get().alert_code == ap.CODE_SPLIT_UNCONFIRMED
    split(broker, 0.1)
    refresh(acct)
    assert calendar.fetches == 1 and resting(broker) == [(10, 80.0, None)], "recognised from the cached ratio"


def test_yesterdays_answer_is_not_used_on_the_split_day(calendar):
    before = TODAY - timedelta(days=10)
    assert sb.read_calendar("ABC", before, YESTERDAY, suspicious=True) == [] and calendar.fetches == 1
    assert sb.read_calendar("ABC", before, YESTERDAY, suspicious=True) == [] and calendar.fetches == 1
    calendar.events = [(TODAY, 0.1)]                    # FMP gained it overnight; the stored calendar has not
    assert sb.read_calendar("ABC", before, TODAY, suspicious=True) == [(TODAY, 0.1)] and calendar.fetches == 2


def test_an_answer_that_misses_a_newly_listed_date_is_read_again(calendar):
    before = TODAY - timedelta(days=10)
    assert sb.read_calendar("ABC", before, TODAY, suspicious=True) == []
    calendar.lists(TODAY, 0.1)
    assert sb.read_calendar("ABC", before, TODAY, suspicious=False) == [(TODAY, 0.1)] and calendar.fetches == 2


def test_a_postponed_split_leaves_the_window_when_fmp_moves_its_date(acct, broker, calendar):
    protect(acct)
    calendar.stored, calendar.age_days = [TODAY], 0.5   # the stored copy still has the old date
    calendar.events = [(TODAY + timedelta(days=7), 0.1)]
    refresh(acct, 5)
    assert calendar.fetches == 1 and get().alert_code is None and status(broker).code == ap.STATUS_PROTECTED


def test_the_read_goes_past_the_shared_memo_and_refreshes_it(monkeypatch):
    from ba2_common import config
    from ba2_providers import fmp_common, symbol_info
    payload = {"historical": [{"date": "2026-12-21", "numerator": 1, "denominator": 10}]}
    calls = []
    monkeypatch.setattr(config, "get_app_setting", lambda key, default=None: "k")
    monkeypatch.setattr(symbol_info, "_get_json", lambda path, *a, **k: calls.append(path) or payload)
    key = store._memo_key("BRK-B")
    fmp_common.fmp_live_cache_put(key, {"historical": []}, symbol_info.CACHE_TTL_SECONDS)
    assert sb._fetch("BRK.B") == [(date(2026, 12, 21), 0.1)]
    assert calls == ["historical-price-full/stock_split/BRK-B"]
    assert fmp_common.fmp_live_cache_get(key, symbol_info.CACHE_TTL_SECONDS) == payload


def test_a_sale_is_never_refused_because_of_a_split(acct, broker, calendar):
    protect(acct)
    calendar.lists(TODAY, 0.1)
    refresh(acct)
    assert aps.before_sale(acct, "ABC", 100) is None
    assert resting(broker) == []
    prepared = aps.prepare_for_trade(acct, ["ABC"])
    assert prepared.blocked == {}


def test_a_protection_from_before_the_basis_table_uses_its_newest_order(acct, broker, calendar):
    p = protect(acct)
    with get_db() as session:
        session.delete(session.get(AllocatorProtectionBasis, p.id))
        session.commit()
    split(broker, 0.1)
    calendar.lists(TODAY, 0.1)
    refresh(acct, 3)
    assert resting(broker) == [(10, 80.0, None)]


def test_deleting_the_protection_deletes_its_basis(acct, broker, calendar):
    p = protect(acct)
    assert aps.delete_protection(acct, "ABC").ok
    assert aps.get_basis(p.id) is None


# --- the rule itself --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("before,held,ratio,day,expected", [
    (100, 10, 0.1, TODAY, sb.SPLIT), (105, 10.5, 0.1, TODAY, sb.SPLIT), (105, 10, 0.1, TODAY, sb.SPLIT),
    (100, 100, 0.1, TODAY, sb.UNCONFIRMED), (100, 50, 0.1, TODAY, sb.UNCONFIRMED),
    (18, 27, 1.5, TODAY, sb.SPLIT), (100, 110, 1.1, TODAY, sb.SPLIT),
    (5, 5, 1.1, TODAY, sb.UNCONFIRMED),               # 5 -> 5.5 or not applied yet: cannot tell on the day
    (5, 5.5, 1.1, YESTERDAY, sb.SPLIT),
    (100, 100, 1.281, YESTERDAY, sb.UNCONFIRMED),     # a spin-off FMP lists as a split
    (100, 10, None, TODAY, sb.UNCONFIRMED), (None, 10, 0.1, TODAY, sb.UNCONFIRMED),
    (100, 100, 0.1, TODAY + timedelta(days=1), sb.OK), (100, 100, 0.1, TODAY - timedelta(days=30), sb.OK)])
def test_decide(before, held, ratio, day, expected):
    verdict = sb.decide(basis_day=TODAY - timedelta(days=10), today=TODAY, calendar=[(day, ratio)],
                        shares_before=before, shares_held=held, suspicious=True, order_moved=False)
    assert verdict.state == expected


def test_a_save_in_the_new_york_evening_counts_for_that_day():
    assert sb.trading_day(datetime(2026, 12, 22, 2, 0)) == date(2026, 12, 21)


# --- a listed split that never happens --------------------------------------------------------------------------

MONDAY = date(2026, 12, 14)


class Clock:
    def __init__(self, monkeypatch):
        monkeypatch.setattr(aps, "_now", lambda: self.now)
        self.at(MONDAY - timedelta(days=5), 15)

    def at(self, day, hour, minute=5):
        """New York wall time (EST)."""
        self.now = datetime(day.year, day.month, day.day, hour, minute) + timedelta(hours=5)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def sessions(acct, clock, days, times=1):
    """An evening refresh on each of the next ``days`` calendar days from the split date."""
    for n in range(days):
        clock.at(MONDAY + timedelta(days=n), 17)
        refresh(acct, times)


def test_a_split_that_never_happens_ends_after_three_sessions(acct, broker, calendar, clock):
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, 0.1)
    clock.at(MONDAY, 0)
    refresh(acct, 1)                                                # just after midnight: the price is noted
    assert aps.get_basis(get().id).watch_price == 10.0
    broker.prices["ABC"] = 10.9
    sessions(acct, clock, 2)
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED and status(broker).alarm
    sessions(acct, clock, 3)
    assert (get().alert_code, get().sl_price) == (None, 8.0) and status(broker).code == ap.STATUS_PROTECTED
    assert "not applied" in aps.get_basis(get().id).note
    assert aps.replace_protection(acct, "ABC").ok and resting(broker) == [(100, 8.0, None)]     # e.g. a GTC renewal
    broker.positions["ABC"] = Decimal(50)                           # an ordinary sale afterwards
    refresh(acct, 3)
    assert resting(broker) == [(50, 8.0, None)]


def test_a_split_applied_late_is_still_recognised(acct, broker, calendar, clock):
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, 0.1)
    clock.at(MONDAY, 0)
    refresh(acct, 1)
    sessions(acct, clock, 4)
    assert get().alert_code is None
    split(broker, 0.1, adjust_orders=False)
    refresh(acct, 3)
    assert resting(broker) == [(10, 80.0, None)]


@pytest.mark.parametrize("doubt", ["price jumped", "close jumped", "price not seen in time", "small ratio", "order moved"])
def test_any_doubt_stays_unconfirmed(acct, broker, calendar, clock, monkeypatch, doubt):
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, 1.1 if doubt == "small ratio" else 1.281)      # a spin-off FMP lists as a split
    clock.at(MONDAY, 9 if doubt == "price not seen in time" else 0)
    refresh(acct, 1)
    if doubt == "price jumped":
        broker.prices["ABC"] = 10.0 / 1.281
    elif doubt == "close jumped":
        real = type(acct).get_positions

        def with_close(self):
            out = real(self)
            for p in out:
                p.lastday_price = 7.8
            return out
        monkeypatch.setattr(type(acct), "get_positions", with_close)
    elif doubt == "order moved":
        for r in broker.singles.values():
            r["member"].stop_trigger = Decimal("6.25")
    sessions(acct, clock, 8)
    if doubt == "small ratio":                                      # 100 -> 110 expected: plainly not applied, but
        assert aps.get_basis(get().id).ignored_day is None          # 10% is an ordinary move
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED and status(broker).alarm


def ignored_split(acct, calendar, clock, ratio):
    """100 shares at 10 with a split listed for Monday that never happened; the protection is back to normal."""
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, ratio)
    clock.at(MONDAY, 0)
    refresh(acct, 1)
    sessions(acct, clock, 4)
    assert aps.get_basis(get().id).ignored_day == "2026-12-14"


@pytest.mark.parametrize("ratio,shares", [(0.5, 50), (2.0, 200)])
def test_a_trade_of_exactly_an_ignored_ratio_is_not_a_split(acct, broker, calendar, clock, ratio, shares):
    ignored_split(acct, calendar, clock, ratio)
    broker.positions["ABC"] = Decimal(shares)                       # bought or sold by hand, the price did not move
    refresh(acct, 3)
    assert get().sl_price == 8.0 and get().alert_code is None
    assert sum(q for q, stop, _tp in resting(broker)) == shares and {s for _q, s, _t in resting(broker)} == {8.0}


def test_a_real_split_after_an_ignored_one_uses_its_own_ratio(acct, broker, calendar, clock):
    ignored_split(acct, calendar, clock, 1.5)
    tuesday = MONDAY + timedelta(days=8)
    calendar.events, calendar.stored = [(MONDAY, 1.5), (tuesday, 0.1)], [MONDAY, tuesday]
    clock.at(tuesday, 10)
    split(broker, 0.1)
    refresh(acct, 3)
    assert resting(broker) == [(10, 80.0, None)] and get().alert_code is None


def test_a_late_split_whose_price_cannot_be_read_is_not_guessed(acct, broker, calendar, clock, monkeypatch):
    ignored_split(acct, calendar, clock, 0.1)
    split(broker, 0.1, adjust_orders=False)
    before = resting(broker)
    real = type(acct).get_positions
    monkeypatch.setattr(type(acct), "get_positions", lambda self: [
        setattr(p, "current_price", None) or p for p in real(self)])
    monkeypatch.setattr(aps, "_read_price", lambda *_a: (_ for _ in ()).throw(aps.BrokerReadError("no quote")))
    refresh(acct, 3)
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED and resting(broker) == before


def test_waiting_for_a_listed_split_asks_the_broker_nothing_more(acct, broker, calendar, clock, monkeypatch):
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, 1.281)
    calls = []
    real = type(acct).get_positions
    monkeypatch.setattr(type(acct), "get_positions", lambda self: calls.append("positions") or real(self))
    monkeypatch.setattr(aps, "_read_price", lambda *_a: calls.append("price") or 10.0)
    clock.at(MONDAY, 0)
    refresh(acct, 1)
    broker.prices["ABC"] = 7.8                                      # a spin-off: it stays UNCONFIRMED for good
    sessions(acct, clock, 8)
    assert get().alert_code == ap.CODE_SPLIT_UNCONFIRMED
    assert calls == ["positions"] * 9, "one position read per pass, no price request"


def test_saving_again_forgets_the_ignored_split(acct, broker, calendar, clock):
    protect(acct, days_ago=0)
    calendar.lists(MONDAY, 0.1)
    clock.at(MONDAY, 0)
    refresh(acct, 1)
    sessions(acct, clock, 4)
    assert aps.get_basis(get().id).ignored_day == "2026-12-14"
    assert aps.save_protection(acct, "ABC", 9.0, []).ok
    row = aps.get_basis(get().id)
    assert (row.ignored_day, row.watch_day, row.watch_price) == (None, None, None)

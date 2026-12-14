"""The pure verdicts of ``ba2_common.core.ohlcv_topup_guard.verify_topup`` (APH, 2026-09-28).

The provider-level behaviour (full re-fetch, refusal, byte-identical append) is pinned in
``packages/providers/tests/test_ohlcv_topup_across_split.py``.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from ba2_common.core import ohlcv_topup_guard as g
from ba2_common.core.split_basis import CalendarSplit


def _bars(start: str, n: int, close0: float = 100.0, seed: int = 3) -> pd.DataFrame:
    days = pd.bdate_range(start, periods=n)
    rng = np.random.default_rng(seed)
    c = close0 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = c * (1 + rng.normal(0, 0.003, n))
    return pd.DataFrame({"Date": days, "Open": o, "High": np.maximum(o, c) * 1.01,
                         "Low": np.minimum(o, c) * 0.99, "Close": c,
                         "Volume": rng.integers(1_000_000, 2_000_000, n).astype(float)})


def _scaled(df: pd.DataFrame, k: float, before=None) -> pd.DataFrame:
    out = df.copy()
    rows = slice(None) if before is None else out["Date"] < pd.Timestamp(before)
    for col in ("Open", "High", "Low", "Close"):
        out.loc[rows, col] = out.loc[rows, col] * k
    out.loc[rows, "Volume"] = out.loc[rows, "Volume"] / k
    return out


TRUTH = _bars("2026-01-02", 120)
LAST = 80                                   # the cache holds TRUTH[:LAST]
SPLIT = TRUTH["Date"].iloc[100].date()      # a 2:1 split among the new bars
CAL = [CalendarSplit(SPLIT, 2.0)]


def _vendor(frame: pd.DataFrame) -> pd.DataFrame:
    """The vendor's answer from the first of the last TOPUP_OVERLAP_BARS cached days on."""
    return frame.iloc[LAST - g.TOPUP_OVERLAP_BARS:].reset_index(drop=True)


def test_plain_topup_agrees():
    v = g.verify_topup(TRUTH.iloc[:LAST], _vendor(TRUTH.iloc[:LAST + 10]), [])
    assert v.verdict == g.VERDICT_AGREE and v.appendable and v.shared == g.TOPUP_OVERLAP_BARS
    assert v.provisional_days == ()


def test_tz_aware_vendor_dates_match_naive_cache():
    vendor = _vendor(TRUTH.iloc[:LAST + 3]).copy()
    vendor["Date"] = vendor["Date"].dt.tz_localize("UTC")
    assert g.verify_topup(TRUTH.iloc[:LAST], vendor, []).verdict == g.VERDICT_AGREE


def test_aph_shape_vendor_rebased_is_a_basis_change_confirmed_by_the_calendar():
    """Cached bars as traded before the split (x2), vendor bars adjusted: every overlap bar is the
    cached one x0.5 -> replace, never append."""
    cached = _scaled(TRUTH.iloc[:LAST], 2.0)
    v = g.verify_topup(cached, _vendor(TRUTH), CAL, symbol="APH")
    assert v.verdict == g.VERDICT_BASIS_CHANGE and v.needs_full_refetch and not v.appendable
    assert v.factor == pytest.approx(0.5, rel=1e-6)
    assert "calendar split(s)" in v.reason and SPLIT.isoformat() in v.reason


def test_a_split_like_rescale_without_a_calendar_event_is_still_a_basis_change():
    """CRWD shape: the vendor applied a 4:1 early; nothing on the calendar in the window yet."""
    cached = _scaled(TRUTH.iloc[:LAST], 4.0)
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]), [])
    assert v.verdict == g.VERDICT_BASIS_CHANGE and v.factor == pytest.approx(0.25)
    assert "split-like ratio 4:1" in v.reason


def test_a_cache_that_already_straddles_a_split_is_a_basis_change():
    """Older overlap bars stale (x2), newer ones agree: appended across a split earlier."""
    split_in_overlap = TRUTH["Date"].iloc[LAST - 2].date()
    cached = _scaled(TRUTH.iloc[:LAST], 2.0, before=split_in_overlap)
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]),
                       [CalendarSplit(split_in_overlap, 2.0)])
    assert v.verdict == g.VERDICT_BASIS_CHANGE and v.factor == pytest.approx(0.5)


def test_a_uniform_rescale_that_is_no_split_is_refused():
    cached = _scaled(TRUTH.iloc[:LAST], 1.07)
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]), [])
    assert v.verdict == g.VERDICT_UNEXPLAINED and not v.appendable and not v.needs_full_refetch


def test_a_non_uniform_mismatch_is_refused():
    cached = TRUTH.iloc[:LAST].copy()
    i = LAST - 3
    cached.loc[i, ["Open", "High", "Low", "Close"]] = cached.loc[i, ["Open", "High", "Low", "Close"]] * 0.5
    cached.loc[LAST - 1, "Close"] = cached.loc[LAST - 1, "Close"] * 1.2
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]), [])
    assert v.verdict == g.VERDICT_UNEXPLAINED
    assert TRUTH["Date"].iloc[i].date().isoformat() in v.reason


def test_a_provisional_snapshot_is_not_a_disagreement():
    """AAOI 2026-09-21 shape: the last cached bar was cached mid-session."""
    cached = TRUTH.iloc[:LAST].copy()
    last = cached.index[-1]
    o = cached.loc[last, "Open"]
    cached.loc[last, ["High", "Low", "Close"]] = [o, o, o]
    cached.loc[last, "Volume"] = cached.loc[last, "Volume"] * 0.05
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]), [])
    assert v.verdict == g.VERDICT_AGREE
    assert v.provisional_days == (TRUTH["Date"].iloc[LAST - 1].date(),)


def test_a_calendar_split_the_vendor_has_not_adjusted_yet_is_refused():
    """Vendor lag: pre-split bars still as traded (= the cache), then the as-traded x0.5 step."""
    vendor_view = _scaled(TRUTH, 2.0, before=SPLIT)
    cached = vendor_view.iloc[:LAST]
    v = g.verify_topup(cached, _vendor(vendor_view), CAL)
    assert v.verdict == g.VERDICT_VENDOR_UNADJUSTED and not v.appendable
    assert not v.needs_full_refetch and "has not adjusted" in v.reason


def test_a_small_calendar_split_crossed_with_an_agreeing_overlap_is_refused():
    """A 5% stock dividend cannot be told from an ordinary day, so an agreeing overlap proves the
    vendor did not adjust for it."""
    vendor_view = _scaled(TRUTH, 1.05, before=SPLIT)
    v = g.verify_topup(vendor_view.iloc[:LAST], _vendor(vendor_view), [CalendarSplit(SPLIT, 1.05)])
    assert v.verdict == g.VERDICT_VENDOR_UNADJUSTED and "too small" in v.reason


def test_a_calendar_split_crossed_without_a_step_is_a_full_refetch():
    """The vendor's bars are continuous across the ex-date and agree with the cache: the vendor is
    on one basis, and only a full re-fetch proves the older cached bars are too."""
    v = g.verify_topup(TRUTH.iloc[:LAST], _vendor(TRUTH), CAL)
    assert v.verdict == g.VERDICT_CALENDAR_SPLIT and v.needs_full_refetch


def test_a_split_sized_step_with_the_calendar_unreadable_is_refused():
    vendor_view = _scaled(TRUTH, 2.0, before=SPLIT)
    v = g.verify_topup(vendor_view.iloc[:LAST], _vendor(vendor_view), None, calendar_failed=True)
    assert v.verdict == g.VERDICT_UNVERIFIABLE_STEP and not v.appendable
    # ... but a provider WITHOUT a calendar (None, not failed) keeps the overlap-only verdict.
    assert g.verify_topup(vendor_view.iloc[:LAST], _vendor(vendor_view), None).verdict == g.VERDICT_AGREE


def test_no_shared_session_is_refused():
    v = g.verify_topup(TRUTH.iloc[:LAST], TRUTH.iloc[LAST:LAST + 5], [])
    assert v.verdict == g.VERDICT_NO_OVERLAP and not v.appendable


def test_verify_replacement():
    probe = _vendor(TRUTH.iloc[:LAST + 5])
    days = [d.date() for d in TRUTH["Date"].iloc[LAST - g.TOPUP_OVERLAP_BARS:LAST]]
    g.verify_replacement(probe, TRUTH, days)                      # reproduces it: fine
    with pytest.raises(g.OHLCVTopUpRefused, match="lacks the session"):
        g.verify_replacement(probe, TRUTH.drop(index=LAST - 2), days)
    with pytest.raises(g.OHLCVTopUpRefused, match="disagrees"):
        g.verify_replacement(probe, _scaled(TRUTH, 1.3), days)


def test_the_refusal_is_never_absorbed():
    from ba2_common.core.failure_modes import is_never_absorbed
    assert is_never_absorbed(g.OHLCVTopUpRefused("x"))


def test_split_like_ratio():
    assert g._split_like_ratio(0.5, g.SPLIT_RATIO_TOL) == "2:1"
    assert g._split_like_ratio(2 / 3, g.SPLIT_RATIO_TOL) == "3:2"
    assert g._split_like_ratio(1.5, g.SPLIT_RATIO_TOL) == "2:3"
    assert g._split_like_ratio(10.0, g.SPLIT_RATIO_TOL) == "1:10"
    assert g._split_like_ratio(1.07, g.SPLIT_RATIO_TOL) is None


def _snapshot_with_open_off(rel: float):
    """The last cached bar: a flat partial-day snapshot whose open is ``rel`` away from the vendor's."""
    cached = TRUTH.iloc[:LAST].copy()
    last = cached.index[-1]
    vendor_open = TRUTH.loc[last, "Open"]
    o = vendor_open * (1 + rel)
    lo, hi = TRUTH.loc[last, "Low"], TRUTH.loc[last, "High"]
    assert lo <= o <= hi, "fixture: the snapshot open must sit inside the vendor's range"
    cached.loc[last, ["Open", "High", "Low", "Close"]] = [o, o, o, o]
    cached.loc[last, "Volume"] = cached.loc[last, "Volume"] * 0.05
    return cached


@pytest.mark.parametrize("rel", [0.006, 0.007, 0.0097, -0.006, -0.0097])
def test_a_provisional_snapshot_whose_open_is_a_first_print_is_replaced_not_refused(rel):
    """MXL/VSXY/GKOS/SIMO 2026-10-01: the snapshot's open was 0.6-1.0% off the vendor's official open."""
    cached = _snapshot_with_open_off(rel)
    v = g.verify_topup(cached, _vendor(TRUTH.iloc[:LAST + 5]), [])
    assert v.verdict == g.VERDICT_AGREE
    assert v.provisional_days == (TRUTH["Date"].iloc[LAST - 1].date(),)


def test_an_open_beyond_the_provisional_tolerance_is_still_refused():
    last = TRUTH.iloc[LAST - 1]
    rel = 0.05
    cached = TRUTH.iloc[:LAST].copy()
    i = cached.index[-1]
    o = float(last.Open) * (1 + rel)
    cached.loc[i, ["Open", "High", "Low", "Close"]] = [o, o, o, o]
    vendor = TRUTH.iloc[:LAST + 5].copy()
    # widen the vendor's day range so the open is inside it: only the 5% open gap can refuse it
    vendor.loc[vendor.index[LAST - 1], "High"] = o * 1.02
    v = g.verify_topup(cached, _vendor(vendor), [])
    assert v.verdict == g.VERDICT_UNEXPLAINED


def test_a_relaxed_open_never_hides_a_split():
    """A 2:1 rebase of the last bars is still a basis change, not a provisional snapshot."""
    cached = TRUTH.iloc[:LAST].copy()
    v = g.verify_topup(cached, _vendor(_scaled(TRUTH.iloc[:LAST + 5], 0.5, before=SPLIT)), CAL)
    assert v.verdict != g.VERDICT_AGREE


# --------------------------------------------------------------------------- SNDK 2026-12-14
# The 8082 instance cached SNDK's eve-of-split bar AS TRADED: 2026-11-13..11-18 already adjusted
# for the 8-for-1 split effective 2026-11-20 (~100), 2026-11-19 not (811.47/846.76/753.27/755.16).
# The vendor now serves 11-19 adjusted (= cached / 8). The overlap's only disagreement is its
# NEWEST bar, rescaled by exactly the calendar split whose ex-date is the next session: the cached
# tail is mixed-basis, so the history must be REPLACED, not refused forever (20 failed analyses).
# Cached bars copied from the backup SNDK_1d.parquet.bak-20261214-presplit-bar; the vendor's
# post-split bars (11-20 on) are synthetic.
SNDK_SPLIT = date(2026, 11, 20)
SNDK_CAL = [CalendarSplit(SNDK_SPLIT, 8.0)]
_SNDK_CACHED_ROWS = [   # Date, O, H, L, C, Volume (as cached)
    ("2026-11-12", 110.92, 119.15, 108.68, 117.18, 106097416),
    ("2026-11-13", 114.48, 117.44, 106.06, 110.63, 98096056),
    ("2026-11-16", 103.53, 104.81, 99.88, 101.14, 100515304),
    ("2026-11-17", 101.23, 102.68, 93.67, 99.66, 125916424),
    ("2026-11-18", 100.73, 101.65, 94.23, 97.03, 103506816),
    ("2026-11-19", 811.47, 846.76, 753.27, 755.16, 119852712),   # as traded: NOT adjusted
]
_SNDK_VENDOR_ADJUSTED_1119 = ("2026-11-19", 101.43, 105.85, 94.16, 94.40, 119852712)
_SNDK_VENDOR_NEW = [   # synthetic post-split sessions
    ("2026-11-20", 95.10, 98.20, 93.40, 97.55, 110000000),
    ("2026-11-23", 97.80, 99.90, 95.10, 96.20, 98000000),
    ("2026-11-24", 96.00, 97.40, 92.80, 93.10, 101000000),
]


def _frame(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"]).assign(
        Date=lambda d: pd.to_datetime(d["Date"]))


def _sndk_cached() -> pd.DataFrame:
    return _frame(_SNDK_CACHED_ROWS)


def _sndk_vendor(extra_new=_SNDK_VENDOR_NEW) -> pd.DataFrame:
    """The vendor's answer from the first of the last TOPUP_OVERLAP_BARS cached days on."""
    rows = _SNDK_CACHED_ROWS[-g.TOPUP_OVERLAP_BARS:-1] + [_SNDK_VENDOR_ADJUSTED_1119] + list(extra_new)
    return _frame(rows)


def test_sndk_presplit_newest_bar_matching_the_calendar_split_is_a_full_refetch():
    v = g.verify_topup(_sndk_cached(), _sndk_vendor(), SNDK_CAL, symbol="SNDK")
    assert v.verdict == g.VERDICT_PRESPLIT_TAIL
    assert v.needs_full_refetch and not v.appendable
    assert v.factor == pytest.approx(0.125, rel=2e-3)
    assert v.shared == g.TOPUP_OVERLAP_BARS
    # the reason names the split and the bars
    assert "SNDK" in v.reason and "2026-11-20 x8" in v.reason
    assert "2026-11-19 cached O/H/L/C 811.47/846.76/753.27/755.16" in v.reason
    assert "101.43/105.85/94.16/94.4" in v.reason
    assert "2026-11-13..2026-11-18" in v.reason          # the older overlap that agrees


def test_presplit_tail_of_several_bars_is_a_full_refetch():
    """Two eve-of-split bars cached as traded: the newest RUN, not just the newest bar."""
    cal = [CalendarSplit(SPLIT, 2.0)]
    vendor = TRUTH.iloc[: TRUTH.index[TRUTH["Date"] == pd.Timestamp(SPLIT)][0] + 3]
    end = TRUTH.index[TRUTH["Date"] == pd.Timestamp(SPLIT)][0]      # cache ends the session before
    cached = _scaled(TRUTH.iloc[:end], 2.0, before=SPLIT)
    cached.iloc[: end - 2, 1:5] = TRUTH.iloc[: end - 2, 1:5].to_numpy()  # older bars adjusted
    cached["Volume"] = TRUTH["Volume"].iloc[:end].to_numpy()
    v = g.verify_topup(cached, vendor.iloc[end - g.TOPUP_OVERLAP_BARS:], cal)
    assert v.verdict == g.VERDICT_PRESPLIT_TAIL and v.factor == pytest.approx(0.5)


def test_presplit_tail_without_a_calendar_split_is_refused():
    """x0.125 is split-like (8:1), but with no calendar event nothing proves the tail is pre-split."""
    for splits, failed in (([], False), (None, False), (None, True)):
        v = g.verify_topup(_sndk_cached(), _sndk_vendor(), splits, calendar_failed=failed)
        assert v.verdict == g.VERDICT_UNEXPLAINED, (splits, failed)
        assert not v.needs_full_refetch and not v.appendable


def test_presplit_tail_whose_ratio_is_not_the_calendars_is_refused():
    for ratio in (2.0, 4.0, 10.0):
        v = g.verify_topup(_sndk_cached(), _sndk_vendor(), [CalendarSplit(SNDK_SPLIT, ratio)])
        assert v.verdict == g.VERDICT_UNEXPLAINED, ratio


def test_presplit_tail_whose_split_is_not_the_next_session_is_refused():
    # ex-date two sessions after the tail: the vendor holds 11-20 and 11-23 before it
    v = g.verify_topup(_sndk_cached(), _sndk_vendor(), [CalendarSplit(date(2026, 11, 24), 8.0)])
    assert v.verdict == g.VERDICT_UNEXPLAINED
    # ex-date ON (or before) the cached tail: those bars are post-split by the calendar's own word
    for d in (date(2026, 11, 19), date(2026, 11, 18)):
        v = g.verify_topup(_sndk_cached(), _sndk_vendor(), [CalendarSplit(d, 8.0)])
        assert v.verdict == g.VERDICT_UNEXPLAINED, d


def test_presplit_tail_before_the_vendor_has_an_ex_date_bar_is_refused():
    """Nothing after the tail yet: the split is not proven to be the next session (retried later)."""
    v = g.verify_topup(_sndk_cached(), _sndk_vendor(extra_new=[]), SNDK_CAL)
    assert v.verdict == g.VERDICT_UNEXPLAINED


def test_presplit_tail_with_a_disagreeing_older_bar_is_refused():
    cached = _sndk_cached()
    cached.loc[cached["Date"] == pd.Timestamp("2026-11-17"), "Close"] = 92.10   # inside its run's k=1
    v = g.verify_topup(cached, _sndk_vendor(), SNDK_CAL)
    assert v.verdict == g.VERDICT_UNEXPLAINED and "2026-11-17" in v.reason


def test_presplit_tail_not_uniformly_rescaled_is_refused():
    cached = _sndk_cached()
    cached.loc[cached.index[-1], "Close"] = 700.0      # open says x0.125, the close does not
    v = g.verify_topup(cached, _sndk_vendor(), SNDK_CAL)
    assert v.verdict == g.VERDICT_UNEXPLAINED


def test_newest_run_rescaled_by_no_split_is_still_refused():
    """A non-split-sized newest-run mismatch stays UNEXPLAINED even with a calendar split next."""
    cached = _sndk_cached()
    last = cached.index[-1]
    adj = np.array(_SNDK_VENDOR_ADJUSTED_1119[1:5], dtype=float)
    cached.loc[last, ["Open", "High", "Low", "Close"]] = adj * 1.07
    v = g.verify_topup(cached, _sndk_vendor(), SNDK_CAL)
    assert v.verdict == g.VERDICT_UNEXPLAINED


def test_presplit_tail_full_refetch_must_still_reproduce_the_probe():
    probe = _sndk_vendor()
    days = [d.date() for d in _sndk_cached()["Date"].iloc[-g.TOPUP_OVERLAP_BARS:]]
    g.verify_replacement(probe, probe, days)
    with pytest.raises(g.OHLCVTopUpRefused, match="disagrees"):
        g.verify_replacement(probe, _sndk_cached().iloc[-g.TOPUP_OVERLAP_BARS:], days)

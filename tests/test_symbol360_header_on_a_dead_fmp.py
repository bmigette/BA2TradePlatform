"""Symbol 360 header: the profile and the quote fail apart, and neither holds the page for minutes (2026-12-22)."""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from ba2_providers import fmp_common as fc
from ba2_providers import symbol_snapshot as snap
from ba2_trade_platform.ui.pages import symbol360 as page


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(page, "get_app_setting", lambda k: "k")
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {})
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)
    p = fc.FAIL_FAST_PAGE
    monkeypatch.setattr(page, "FAIL_FAST_PAGE", replace(p, per_call_s=0.4, total_failed_s=0.4, gate_wait_s=0.1,
                                                        cool_off_s=10, retry_pause_s=0.01))


def _vendor(monkeypatch, quote, profile):
    monkeypatch.setattr(snap.fmpsdk, "quote", lambda apikey, symbol: quote())
    monkeypatch.setattr(snap.fmpsdk, "company_profile", lambda apikey, symbol: profile())


Q, P = [{"symbol": "AAA", "price": 5.0}], [{"symbol": "AAA", "companyName": "A Inc"}]


def test_a_failed_profile_does_not_hide_the_quote(monkeypatch):
    _vendor(monkeypatch, lambda: Q, lambda: None)
    assert page._fetch_header("AAA") == {"quote": Q[0], "profile": None}


def test_a_failed_quote_does_not_hide_the_profile(monkeypatch):
    _vendor(monkeypatch, lambda: None, lambda: P)
    assert page._fetch_header("AAA") == {"quote": None, "profile": P[0]}


def test_both_failed_is_an_error_not_an_unknown_symbol(monkeypatch):
    _vendor(monkeypatch, lambda: None, lambda: None)
    with pytest.raises(fc.FMPNoAnswer):
        page._fetch_header("AAA")
    _vendor(monkeypatch, lambda: [], lambda: [])
    monkeypatch.setattr(fc, "_FAIL_FAST_LEDGER", {})
    assert page._fetch_header("NOPE") is None


def test_every_card_runs_under_the_page_policy():
    """The page renders when ALL cards are done, so one patient card would hold it."""
    seen = []
    assert page._fetch_card(lambda s: seen.append(fc.current_fail_fast()) or s, "AAA") == "AAA"
    assert seen == [page.FAIL_FAST_PAGE] and fc.current_fail_fast() is None
    import inspect
    assert "asyncio.to_thread(_fetch_card, fetch_fn, symbol)" in inspect.getsource(page)


def test_a_hanging_fmp_holds_the_header_for_seconds(monkeypatch):
    release = threading.Event()
    _vendor(monkeypatch, lambda: release.wait(20), lambda: release.wait(20))
    t0 = time.monotonic()
    for card in (page._fetch_header, page._fetch_rvol):
        with pytest.raises(fc.FMPNoAnswer):
            page._fetch_card(card, "AAA")
    took = time.monotonic() - t0
    release.set()
    assert took < 2 * 0.4 + 1

"""PEAD must use the last REPORTED quarter. FMP lists a report due today with ``eps`` null; the provider spells that 0, which
scored as a total miss (SUE -25 on a real row) and pushed the name to the bottom of the ranking on its report day."""
from datetime import datetime, timezone
from unittest.mock import patch
import sys

import pytest

import ba2_providers.fundamentals.details.FMPCompanyDetailsProvider  # noqa: F401
from ba2_experts.FactorRanker import data as fr

prov_mod = sys.modules["ba2_providers.fundamentals.details.FMPCompanyDetailsProvider"]
AS_OF = datetime(2026, 11, 9, 15, 0, tzinfo=timezone.utc)
ROWS = [{"date": "2026-11-09", "symbol": "QLYS", "eps": None, "epsEstimated": 1.8, "time": "amc"},
        {"date": "2026-08-04", "symbol": "QLYS", "eps": 1.9, "epsEstimated": 1.7, "time": "amc"},
        {"date": "2026-05-05", "symbol": "QLYS", "eps": 0.0, "epsEstimated": 0.1, "time": "amc"}]


class Details:
    def __init__(self, rows):
        prov_mod.reset_past_earnings_parse_cache()
        self.parsed = [dict(e) for _, e in prov_mod._parse_past_earnings_rows("QLYS", "quarterly", rows)]

    def get_past_earnings(self, sym, freq, as_of, lookback_periods=1, format_type="dict"):
        return {"earnings": self.parsed[:lookback_periods]}

    def get_earnings_estimates(self, *a, **k):
        return {"error": "none"}


def _pead(rows):
    details = Details(rows)
    with patch.object(fr, "_routed_details", lambda d: details):
        return fr.fetch_pead_inputs(["QLYS"], as_of=AS_OF)


def test_the_unreported_row_of_today_is_skipped():
    got = _pead(ROWS)["QLYS"]
    assert (got["actual"], got["estimate"]) == (1.9, 1.7)
    assert got["days_since"] == pytest.approx(97, abs=1)


def test_a_reported_zero_is_a_real_result():
    got = _pead(ROWS[2:])["QLYS"]
    assert (got["actual"], got["estimate"]) == (0.0, 0.1)


def test_nothing_reported_drops_the_symbol():
    assert _pead(ROWS[:1]) == {}


def test_the_parser_says_which_rows_are_reported():
    prov_mod.reset_past_earnings_parse_cache()
    parsed = prov_mod._parse_past_earnings_rows("QLYS", "quarterly", ROWS)
    assert [e["reported"] for _, e in parsed] == [False, True, True]
    assert parsed[0][1]["reported_eps"] == 0          # unchanged for every other reader

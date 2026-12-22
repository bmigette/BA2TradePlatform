"""One symbol FMP did not answer for must not fail a whole ranking / basket; an outage must (2026-12-22)."""
from __future__ import annotations

import importlib
import logging
from datetime import datetime, timezone

import pandas as pd
import pytest

from ba2_experts.FactorRanker import data as fr
from ba2_providers.fmp_common import FMPError, FMPNoAnswer

AS_OF = datetime(2026, 6, 2, tzinfo=timezone.utc)
SYMS = [f"S{i:02d}" for i in range(40)]


class Details:
    """Valid answers, except ``dead`` symbols on the methods in ``on`` (all when None)."""

    def __init__(self, dead=(), exc=FMPNoAnswer, on=None):
        self.dead, self.exc, self.on, self.asked = set(dead), exc, on, []

    def _go(self, method, sym):
        self.asked.append(sym)
        if sym in self.dead and (self.on is None or method in self.on):
            raise self.exc(f"{method} {sym}")

    def get_income_statement(self, sym, *a, **k):
        self._go("income", sym)
        return {"statements": [{"eps": 5.0, "net_income": 10.0, "gross_profit": 50.0,
                                "weighted_average_shares_outstanding": 10.0}]}

    def get_balance_sheet(self, sym, *a, **k):
        self._go("balance", sym)
        return {"statements": [{"total_shareholder_equity": 100.0, "total_assets": 200.0,
                                "cash_and_cash_equivalents": 1.0, "short_term_debt": 0.0, "long_term_debt": 0.0}]}

    def get_cashflow_statement(self, sym, *a, **k):
        self._go("cashflow", sym)
        return {"statements": [{"free_cash_flow": 20.0, "operating_cash_flow": 15.0}]}

    def get_past_earnings(self, sym, *a, **k):
        self._go("earnings", sym)
        return {"earnings": [{"reported_eps": 1.2, "estimated_eps": 1.0, "report_date": "2026-04-01"}]}

    def get_earnings_estimates(self, sym, *a, **k):
        self._go("estimates", sym)
        return {"estimates": [{"estimated_eps_high": 1.4, "estimated_eps_low": 0.6}]}


class Prices:
    def __init__(self, dead=()):
        self.dead, self.asked = set(dead), []

    def get_ohlcv_data(self, sym, **k):
        self.asked.append(sym)
        if sym in self.dead:
            raise FMPNoAnswer(sym)
        return pd.DataFrame({"Close": [10.0, 11.0]})


def _value(details, prices=None):
    return fr.fetch_value_inputs(SYMS, as_of=AS_OF, details=details, ohlcv_provider=prices or Prices())


FETCHERS = {
    "value": _value,
    "quality": lambda d: fr.fetch_quality_inputs(SYMS, as_of=AS_OF, details=d),
    "pead": lambda d: fr.fetch_pead_inputs(SYMS, as_of=AS_OF, details=d),
}


@pytest.fixture
def warned(monkeypatch):
    seen = []
    monkeypatch.setattr(fr.logger, "warning", lambda m, *a, **k: seen.append(str(m)))
    return seen


@pytest.mark.parametrize("name", sorted(FETCHERS))
def test_factorranker_drops_the_one_symbol_without_an_answer(name, warned):
    out = FETCHERS[name](Details(dead=["S07", "S20"]))
    assert set(SYMS) - set(out) == {"S07", "S20"}
    assert len([m for m in warned if "did not answer" in m]) == 2


@pytest.mark.parametrize("name", sorted(FETCHERS))
def test_factorranker_fails_on_an_outage_without_asking_for_every_symbol(name, warned):
    d = Details(dead=SYMS)
    with pytest.raises(FMPNoAnswer, match="outage"):
        FETCHERS[name](d)
    assert len(set(d.asked)) == 3


@pytest.mark.parametrize("name", sorted(FETCHERS))
def test_factorranker_fails_above_the_screeners_share_limit(name, warned):
    with pytest.raises(FMPNoAnswer, match="outage"):
        FETCHERS[name](Details(dead=SYMS[::5]))             # 20 %, never two in a row


@pytest.mark.parametrize("name", sorted(FETCHERS))
def test_factorranker_still_fails_at_once_on_a_quota_error(name, warned):
    d = Details(dead=["S05"], exc=FMPError)
    with pytest.raises(FMPError) as e:
        FETCHERS[name](d)
    assert not isinstance(e.value, FMPNoAnswer) and d.asked[-1] == "S05"


def test_pead_keeps_a_symbol_whose_estimates_alone_were_not_answered(warned):
    out = FETCHERS["pead"](Details(dead=["S07"], on={"estimates"}))
    assert out["S07"]["actual"] == 1.2 and out["S07"]["estimate_std"] is None
    with pytest.raises(FMPNoAnswer, match="earnings estimates: FMP outage"):
        FETCHERS["pead"](Details(dead=SYMS, on={"estimates"}))


def test_dead_prices_are_an_outage_too(warned):
    ok = fr.fetch_close_prices(SYMS, as_of=AS_OF, ohlcv_provider=Prices(dead=["S07"]))
    assert set(SYMS) - set(ok) == {"S07"}
    for read in (lambda p: fr.fetch_close_prices(SYMS, as_of=AS_OF, ohlcv_provider=p),
                 lambda p: _value(Details(), p)):
        p = Prices(dead=SYMS)
        with pytest.raises(FMPNoAnswer, match="3 in a row"):
            read(p)
        assert len(p.asked) == 3


# ------------------------------------------------------------------------------ Senate basket
def _senate(monkeypatch, dead, exc=FMPNoAnswer):
    mod = importlib.import_module("ba2_experts.FMPSenateTraderWeight")
    asked = []

    def fake(providers, sym, as_of, method):
        asked.append(sym)
        if sym in dead:
            raise exc(sym)
        return {"earnings": [], "estimates": []}
    monkeypatch.setattr(mod, "fetch_estimator_inputs", fake)
    e = mod.FMPSenateTraderWeight.__new__(mod.FMPSenateTraderWeight)
    e.logger = logging.getLogger("t")
    return mod, asked, lambda syms: e._model_estimator_inputs(
        None, syms, None, {"expected_profit_mode": "model", "model_target_method": "consensus"})


def test_senate_basket_drops_the_one_symbol_and_goes_on(monkeypatch):
    mod, _asked, read = _senate(monkeypatch, {"S07"})
    out = read(SYMS)
    assert out["S07"] is mod._ESTIMATES_UNAVAILABLE and len(out) == len(SYMS)
    assert sum(v is mod._ESTIMATES_UNAVAILABLE for v in out.values()) == 1


def test_senate_basket_fails_on_an_outage_and_on_a_quota_error(monkeypatch):
    _mod, asked, read = _senate(monkeypatch, set(SYMS))
    with pytest.raises(FMPNoAnswer, match="outage"):
        read(SYMS)
    assert len(asked) == 3
    _mod, asked, read = _senate(monkeypatch, {"S05"}, exc=FMPError)
    with pytest.raises(FMPError):
        read(SYMS)


def test_a_single_symbol_senate_analysis_without_an_answer_fails(monkeypatch):
    _mod, _asked, read = _senate(monkeypatch, {"AAPL"})
    with pytest.raises(FMPNoAnswer):
        read(["AAPL"])

"""Multi-expert spec parsing and refusals (plan Task 6; design docs/plans/2026-12-10-multi-expert-backtest-design.md)."""
import copy

import pytest

RUN = {"execution_interval": "5min", "ohlcv_history_source": "alpaca", "estimates_source": "fmp",
       "account_settings": {"commission_per_trade": 0.0, "slippage_bps": 0.0, "fill_model": "next_bar_open"},
       "seed": 42}


def _spec(**over):
    base = {"start": "2025-01-02", "end": "2025-06-30", "initial_cash": 100000.0, "margin_factor": 1.0,
            "run": copy.deepcopy(RUN),
            "members": [{"source": {"backtest": {"id": 11}}, "virtual_equity_pct": 60, "overalloc_min_res_pct": 0,
                         "priority": 2},
                        {"source": {"live": {"db": "C:/x/db.sqlite", "instance_id": 5}},
                         "virtual_equity_pct": 60, "overalloc_min_res_pct": 20, "priority": 1, "label": "wheel"}]}
    base.update(over)
    return base


def test_a_valid_spec_reports_its_total_and_oversubscription():
    from app.services.backtest.multi_expert import parse_spec
    spec = parse_spec(_spec())
    assert spec.total_share_pct == 120.0 and spec.oversubscribed is True
    assert [m.label for m in spec.members] == ["member-1", "wheel"]
    assert [m.index for m in spec.members] == [1, 2]


def test_a_spec_within_100_percent_is_not_oversubscribed():
    from app.services.backtest.multi_expert import parse_spec
    raw = _spec()
    raw["members"][1]["virtual_equity_pct"] = 40
    spec = parse_spec(raw)
    assert spec.total_share_pct == 100.0 and spec.oversubscribed is False


@pytest.mark.parametrize("field,value", [("virtual_equity_pct", 101), ("virtual_equity_pct", -1),
                                         ("overalloc_min_res_pct", 100.5), ("priority", 0), ("priority", True),
                                         ("priority", 1.5), ("priority", float("inf")),
                                         ("virtual_equity_pct", float("nan")), ("overalloc_min_res_pct", "5")])
def test_a_share_reserve_or_priority_out_of_range_refuses(field, value):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][0][field] = value
    with pytest.raises(MultiExpertRefused, match=f"member 1 {field}"):
        parse_spec(raw)


@pytest.mark.parametrize("field", ["source", "virtual_equity_pct", "overalloc_min_res_pct", "priority"])
def test_a_member_missing_a_field_refuses_by_member_and_name(field):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    del raw["members"][1][field]
    with pytest.raises(MultiExpertRefused, match=f"member 2.*{field}"):
        parse_spec(raw)


def test_a_levered_account_refuses_with_the_unlevered_rule():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    with pytest.raises(MultiExpertRefused, match="initial_cash"):
        parse_spec(_spec(margin_factor=2.0))


@pytest.mark.parametrize("cash", [0, -5.0, float("nan"), "100000", True])
def test_a_non_positive_initial_cash_refuses(cash):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    with pytest.raises(MultiExpertRefused, match="initial_cash"):
        parse_spec(_spec(initial_cash=cash))


@pytest.mark.parametrize("missing", ["start", "end", "initial_cash", "margin_factor", "run", "members"])
def test_a_missing_key_refuses_by_name(missing):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    del raw[missing]
    with pytest.raises(MultiExpertRefused, match=missing):
        parse_spec(raw)


@pytest.mark.parametrize("missing", ["execution_interval", "ohlcv_history_source", "estimates_source",
                                     "account_settings", "seed"])
def test_a_run_block_missing_a_key_refuses_by_name(missing):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    del raw["run"][missing]
    with pytest.raises(MultiExpertRefused, match=f"run block.*{missing}"):
        parse_spec(raw)


def test_an_empty_member_list_refuses():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    with pytest.raises(MultiExpertRefused, match="members"):
        parse_spec(_spec(members=[]))


def test_a_source_must_name_exactly_one_kind():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][0]["source"] = {"backtest": {"id": 1}, "live": {"db": "x", "instance_id": 1}}
    with pytest.raises(MultiExpertRefused, match="source"):
        parse_spec(raw)


@pytest.mark.parametrize("source", [{"backtest": {}}, {"backtest": {"id": True}}, {"backtest": {"id": 0}},
                                    {"backtest": {"id": 1, "extra": 2}}, {"live": {"db": "x"}},
                                    {"live": {"instance_id": 1}}, {"live": {"db": "", "instance_id": 1}},
                                    {"live": {"db": "x", "instance_id": "1"}}, {"stored": {"id": 1}}])
def test_a_source_must_carry_exactly_its_kinds_fields(source):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][1]["source"] = source
    with pytest.raises(MultiExpertRefused, match="member 2.*source"):
        parse_spec(raw)


def test_a_repeated_backtest_source_refuses_naming_both_members():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][1]["source"] = {"backtest": {"id": 11}}
    with pytest.raises(MultiExpertRefused, match="member 2.*member 1"):
        parse_spec(raw)


def test_a_repeated_live_source_refuses_after_path_normalisation(tmp_path):
    import os
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    db = str(tmp_path / "db.sqlite")
    other = os.path.join(str(tmp_path), "sub", "..", "db.sqlite")
    if os.name == "nt":
        other = other.upper()
    raw["members"][0]["source"] = {"live": {"db": db, "instance_id": 5}}
    raw["members"][1]["source"] = {"live": {"db": other, "instance_id": 5}}
    with pytest.raises(MultiExpertRefused, match="member 2.*member 1"):
        parse_spec(raw)


def test_the_same_live_db_with_another_instance_is_not_a_repeat(tmp_path):
    from app.services.backtest.multi_expert import parse_spec
    raw = _spec()
    db = str(tmp_path / "db.sqlite")
    raw["members"][0]["source"] = {"live": {"db": db, "instance_id": 4}}
    raw["members"][1]["source"] = {"live": {"db": db, "instance_id": 5}}
    assert len(parse_spec(raw).members) == 2


@pytest.mark.parametrize("over", [{"start": "2025-13-01"}, {"end": "not-a-date"}, {"start": 20250102},
                                  {"start": "2025-06-30", "end": "2025-01-02"},
                                  {"start": "2025-06-30", "end": "2025-06-30"}])
def test_an_invalid_or_inverted_window_refuses(over):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    with pytest.raises(MultiExpertRefused, match="start|end"):
        parse_spec(_spec(**over))


def test_the_window_is_kept_as_iso_dates():
    from app.services.backtest.multi_expert import parse_spec
    spec = parse_spec(_spec())
    assert (spec.start, spec.end) == ("2025-01-02", "2025-06-30")


def test_the_run_block_and_sources_never_alias_the_callers_dicts():
    from app.services.backtest.multi_expert import parse_spec
    raw = _spec()
    spec = parse_spec(raw)
    raw["run"]["account_settings"]["slippage_bps"] = 99.0
    raw["members"][0]["source"]["backtest"]["id"] = 999
    assert spec.run["account_settings"]["slippage_bps"] == 0.0
    assert spec.members[0].source == {"backtest": {"id": 11}}


@pytest.mark.parametrize("label", [5, None, ["x"], ""])
def test_a_non_string_or_empty_label_refuses(label):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][1]["label"] = label
    with pytest.raises(MultiExpertRefused, match="member 2.*label"):
        parse_spec(raw)

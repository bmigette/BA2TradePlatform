"""One ticker per company (owner 2026-10-21): the rename verdicts, the OHLCV / fundamentals merge, plan / apply / check, and the
universe code that drops the old ticker.  Design: docs/plans/2026-12-09-single-ticker-renames.md."""
from __future__ import annotations

import csv
import gzip
import json
import os

import numpy as np
import pandas as pd
import pytest

from ba2_providers import rename_merge_fmp as fm
from ba2_providers.ohlcv.alpaca_history import rename_build as rb
from ba2_providers.ohlcv.alpaca_history import renames as rn

NO_EVENTS = ([], [])


def bars(start, n, *, price=10.0, step=0.1, freq="B", vol=1000):
    dates = pd.bdate_range(start, periods=n) if freq == "B" else pd.date_range(start, periods=n, freq=freq)
    c = price + step * np.arange(n)
    return pd.DataFrame({"Date": dates, "Open": c - 0.05, "High": c + 0.2, "Low": c - 0.2, "Close": c,
                         "Volume": np.full(n, vol, dtype="int64"), "effective_date": dates})


def link(old, new, day, oc="C1", nc="C1"):
    return {"process_date": day, "old": old, "new": new, "old_cusip": oc, "new_cusip": nc}


def judge(old_1d, new_1d, *, old_ev=NO_EVENTS, new_ev=NO_EVENTS, links=None, old_5m=None, new_5m=None, new_cut=False, new="NEW"):
    return rn.judge_pair("OLD", new, links=links or [link("OLD", new, "2024-06-01")], old_1d=old_1d, new_1d=new_1d,
                         old_5m=old_5m, new_5m=new_5m, old_events=old_ev, new_events=new_ev, new_cut=new_cut)


# ------------------------------------------------------------------------------------------------------------ verdicts
def test_identical_overlap_is_a_duplicate_and_leaves_the_new_files_unchanged():
    full = bars("2020-01-01", 300)
    v = judge(full.iloc[:200], full)
    assert v["verdict"] == "duplicate" and v["overlap_1d"]["common"] == 200
    assert rn.merged_frames("duplicate", full.iloc[:200], full, NO_EVENTS, NO_EVENTS, "1d") is None


def test_a_split_only_the_new_ticker_applies_is_normalized_away():
    """The split table maps an event to the LAST ticker covering its date: the old file can be on a stale basis (AGAE/AIFA 1:6)."""
    raw = bars("2020-01-01", 300)
    new = raw.copy()
    before = new["Date"] < pd.Timestamp("2020-06-01")
    for c in ("Open", "High", "Low", "Close"):
        new.loc[before, c] = new.loc[before, c] / 2.0
    new.loc[before, "Volume"] = new.loc[before, "Volume"] * 2
    v = judge(raw.iloc[:250], new, new_ev=([("2020-06-01", 2.0)], []))
    assert v["verdict"] == "duplicate", v["reason"]
    assert judge(raw.iloc[:250], new)["verdict"] == "overlap_mismatch"     # without the event the bars do not agree


def test_a_spinoff_only_the_new_ticker_applies_scales_prices_not_volume():
    raw = bars("2020-01-01", 100)
    new = raw.copy()
    before = new["Date"] < pd.Timestamp("2020-03-02")
    for c in ("Open", "High", "Low", "Close"):
        new.loc[before, c] = new.loc[before, c] / 1.6
    assert judge(raw.iloc[:80], new, new_ev=([], [("2020-03-02", 1.6)]))["verdict"] == "duplicate"


def test_different_series_are_refused():
    v = judge(bars("2020-01-01", 100, price=10), bars("2020-01-01", 120, price=11))
    assert v["verdict"] == "overlap_mismatch" and v["overlap_1d"]["price_mismatch"] == 100


def test_an_old_bar_the_new_series_lacks_is_a_coverage_gap():
    full = bars("2020-01-01", 120)
    assert judge(full.iloc[:100], full.drop(index=50))["verdict"] == "coverage_gap"


def test_high_low_mismatch_is_tolerated_only_on_repaired_or_vendor_event_days_plus_two():
    full = bars("2020-01-01", 120)
    new = full.copy()
    rows = [10, 20, 30]
    new.loc[rows, "High"] += 1.0
    days = {new.loc[i, "Date"].strftime("%Y-%m-%d") for i in rows}
    assert judge(full.iloc[:100], new)["verdict"] == "overlap_mismatch"                       # 3 > MAX_DAILY_HL_OTHER
    v = rn.judge_pair("OLD", "NEW", links=[link("OLD", "NEW", "2024-06-01")], old_1d=full.iloc[:100], new_1d=new, old_5m=None,
                      new_5m=None, old_events=NO_EVENTS, new_events=NO_EVENTS, new_cut=False, repair_days=days)
    assert v["verdict"] == "duplicate" and v["overlap_1d"]["hl_mismatch_repaired"] == 3
    two = full.copy()
    two.loc[[10, 20], "Low"] -= 1.0
    assert judge(full.iloc[:100], two)["verdict"] == "duplicate"                              # two re-fetch corrections: recorded
    oc = full.copy()
    oc.loc[10, "Close"] += 0.01
    assert judge(full.iloc[:100], oc)["verdict"] == "overlap_mismatch"                        # a daily Close never
    vend = bars("2021-04-12", 10)
    vnew = vend.copy()
    vnew.loc[vnew["Date"] == pd.Timestamp("2021-04-19"), "High"] += 1                          # a KNOWN_VENDOR_EVENT_DAYS outage day
    vnew.loc[[0, 1, 2], "Low"] -= 1
    assert judge(vend, vnew)["verdict"] == "overlap_mismatch"
    vnew.loc[[2], "Low"] += 1
    assert judge(vend, vnew)["verdict"] == "duplicate"


def test_old_bars_before_the_new_start_are_prepended_unless_the_new_series_was_cut():
    full = bars("2020-01-01", 300)
    v = judge(full.iloc[:250], full.iloc[40:])
    assert v["verdict"] == "merge_prepend" and v["prepended_1d"] == 40
    merged = rn.merged_frames("merge_prepend", full.iloc[:250], full.iloc[40:], NO_EVENTS, NO_EVENTS, "1d")
    assert len(merged) == 300 and merged["Date"].is_monotonic_increasing and list(merged.columns) == rn.finish(full, "1d").columns.tolist()
    cut = judge(full.iloc[:250], full.iloc[40:], new_cut=True)
    assert cut["verdict"] == "duplicate" and cut["old_bars_not_carried"] == 40


def test_adjacent_series_with_the_same_cusip_are_concatenated_on_the_new_basis():
    old, new = bars("2024-01-02", 20, price=10), bars("2024-01-30", 20, price=6)       # 2024-01-29 is the old last bar
    v = judge(old, new, new_ev=([("2024-03-01", 2.0)], []))       # a 2:1 split after both (new built on it): rebases the old bars too
    assert v["verdict"] == "concat", v["reason"]
    m = rn.merged_frames("concat", old, new, NO_EVENTS, ([("2024-03-01", 2.0)], []), "1d")
    assert len(m) == 40 and m["Close"].iloc[0] == pytest.approx(old["Close"].iloc[0] / 2.0)
    assert m["Volume"].iloc[0] == old["Volume"].iloc[0] * 2


def test_concat_refusals():
    old = bars("2024-01-02", 20, price=10)
    assert judge(old, bars("2024-03-01", 20, price=10))["verdict"] == "no_overlap_gap"            # SVII -> NUCL
    assert judge(old, bars("2024-01-30", 20, price=10),
                 links=[link("OLD", "NEW", "2024-01-30", "C1", "C2")])["verdict"] == "cusip_changed_no_overlap"   # RAAQ -> IQMX
    assert judge(old, bars("2024-01-30", 20, price=20))["verdict"] == "seam_jump"


def test_successor_without_bars_otc_form_and_missing_5min():
    old = bars("2020-01-01", 50)
    assert judge(old, None, new="ABBNY")["verdict"] == "otc_destination"
    assert judge(old, None, new="LESLQ")["verdict"] == "otc_destination"
    assert judge(old, None, new="SAIQ")["verdict"] == "successor_missing"          # a 4-letter ticker ending Q is a listed name
    assert rn.is_otc_destination("208ESC012") and not rn.is_otc_destination("HUCK")
    five = bars("2020-01-01 09:30", 10, freq="5min")
    assert judge(old, old, old_5m=five)["verdict"] == "successor_5min_missing"


def test_5min_bars_are_compared_too():
    d = bars("2020-01-01", 50)
    five = bars("2020-01-01 09:30", 200, freq="5min")
    other = five.copy()
    other.loc[:4, "Close"] += 1                                                                   # 5 tape corrections: tolerated
    assert judge(d, d, old_5m=five.iloc[:150], new_5m=five)["verdict"] == "duplicate"
    assert judge(d, d, old_5m=five.iloc[:150], new_5m=other)["verdict"] == "duplicate"
    other.loc[5, "Close"] += 1
    assert judge(d, d, old_5m=five.iloc[:150], new_5m=other)["verdict"] == "overlap_mismatch_5min"


def test_chain_walk_and_cusip_continuity():
    acts = [{"name_changes": [
        {"old_symbol": "SVII", "new_symbol": "SVIIF", "old_cusip": "A", "new_cusip": "A", "process_date": "2025-10-21"},
        {"old_symbol": "SVIIF", "new_symbol": "NUCL", "old_cusip": "B", "new_cusip": "B", "process_date": "2026-02-25"},
        {"old_symbol": "TEVA", "new_symbol": "TEVA", "old_cusip": "X", "new_cusip": "Y", "process_date": "2026-09-14"}]}]
    links = rn.name_change_links(acts)
    assert "TEVA" not in links                                                         # a CUSIP-only change moves no ticker
    ch = rn.chain("SVII", links, "2025-10-20")
    assert [x["new"] for x in ch] == ["SVIIF", "NUCL"]
    v = rn.judge_pair("SVII", "NUCL", links=ch, old_1d=bars("2020-01-01", 5), new_1d=bars("2020-01-01", 5), old_5m=None,
                      new_5m=None, old_events=NO_EVENTS, new_events=NO_EVENTS, new_cut=False)
    assert v["verdict"] == "chain_cusip_break"


def test_old_ticker_bounds_cover_earlier_and_later_reuse():
    links = {"GRAF": [link("GRAF", "VLDR", "2020-10-01"), link("GRAF", "TONT", "2026-07-27")],
             "GOLD": [link("GOLD", "B", "2025-05-09")], "AMRK": [link("AMRK", "GOLD", "2025-12-02")]}
    assert rn.old_ticker_bounds("GRAF", {"old_first": "2024-08-16", "process_date": "2026-07-27"}, links, {}) == ("2024-08-16", None)
    assert rn.old_ticker_bounds("GOLD", {"old_first": "2016-01-04", "process_date": "2025-05-09"}, links, {}) == (None, "2025-12-02")
    assert rn.old_ticker_bounds("X", {"old_first": "2016-01-04", "process_date": "2025-05-09"}, {}, {"X": {}}) == ("2016-01-04", None)


def test_collision_when_two_old_tickers_reach_one_new(tmp_path):
    cache = _tiny_cache(tmp_path, pairs=[("AAA", "NEW1"), ("BBB", "NEW1")], same_series=True)
    res = rn.judge_all(cache["hist"], cache["actions"], cache["split_table"])
    assert {r["verdict"] for r in res} == {"successor_collision"}


# ------------------------------------------------------------------------------------------------------------ decisions
def test_refusals_need_a_reviewed_decision(tmp_path):
    verdicts = [{"old": "A", "new": "B", "verdict": "no_overlap_gap", "reason": "x"},
                {"old": "C", "new": "D", "verdict": "duplicate", "reason": "x"},
                {"old": "E", "new": "EY", "verdict": "otc_destination", "reason": "x"}]
    assert len(rn.unacknowledged(verdicts, [])) == 1
    p = tmp_path / "d.json"
    entry = {"old": "A", "new": "B", "verdict": "no_overlap_gap", "decision": "keep_separate", "reason": "r", "added": "2026-12-09",
             "reviewed_by": "pending owner"}
    p.write_text(json.dumps({"entries": [entry]}))
    assert "pending" in rn.unacknowledged(verdicts, rn.load_decisions(str(p)))[0]
    p.write_text(json.dumps({"entries": [dict(entry, reviewed_by="owner 2026-12-10")]}))
    assert rn.unacknowledged(verdicts, rn.load_decisions(str(p))) == []
    p.write_text(json.dumps({"entries": [dict(entry, reviewed_by="owner", verdict="seam_jump")]}))
    assert "now says" in rn.unacknowledged(verdicts, rn.load_decisions(str(p)))[0]
    p.write_text(json.dumps({"entries": [dict(entry, decision="exclude")]}))
    with pytest.raises(rn.RenameError):
        rn.load_decisions(str(p))
    p.write_text(json.dumps({"entries": [dict(entry, decision="accept_prices_skip_fundamentals")]}))     # only for fmp_cik_mismatch
    with pytest.raises(rn.RenameError):
        rn.load_decisions(str(p))


def test_committed_decisions_file_is_valid():
    rn.load_decisions()


# ------------------------------------------------------------------------------------------------------------ fundamentals
def test_list_merge_union_new_wins_bounds_and_symbol_rewrite():
    old = [{"symbol": "OLD", "date": "2019-12-31", "revenue": 1}, {"symbol": "OLD", "date": "2020-12-31", "revenue": 2},
           {"symbol": "OLD", "date": "2017-12-31", "revenue": 0}]
    new = [{"symbol": "NEW", "date": "2021-12-31", "revenue": 3}, {"symbol": "NEW", "date": "2020-12-31", "revenue": 99}]
    merged, c = fm.merge_payload("income_statement_annual", old, new, bounds=("2018-01-01", None), old_symbol="OLD", new_symbol="NEW")
    assert [r["date"] for r in merged] == ["2021-12-31", "2020-12-31", "2019-12-31"]          # the vendor's descending order kept
    assert merged[1]["revenue"] == 99 and merged[2]["symbol"] == "NEW"
    assert c == {"added": 1, "conflicts": 1, "out_of_bounds": 1}


def test_event_lists_dedupe_on_the_whole_record():
    a = {"symbol": "OLD", "date": "2020-01-02", "gradingCompany": "X", "action": "up", "newGrade": "Buy", "previousGrade": "Hold"}
    b = dict(a, symbol="NEW")
    merged, c = fm.merge_payload("analyst_grades", [a, dict(a, date="2020-02-02")], [b], bounds=(None, None), old_symbol="OLD", new_symbol="NEW")
    assert len(merged) == 2 and c["added"] == 1 and c["conflicts"] == 0


def test_historical_and_av_payloads_and_sentinels():
    old = {"symbol": "OLD", "historical": [{"date": "2012-04-30", "numerator": 3, "denominator": 2}]}
    new = {"symbol": "NEW", "historical": [{"date": "2021-07-20", "numerator": 2, "denominator": 1}]}
    merged, c = fm.merge_payload("mc_stock_split", old, new, bounds=(None, None), old_symbol="OLD", new_symbol="NEW")
    assert merged["symbol"] == "NEW" and len(merged["historical"]) == 2 and c["added"] == 1
    assert fm.merge_payload("mc_stock_split", [], new, bounds=(None, None), old_symbol="OLD", new_symbol="NEW")[0] == new
    av_old = {"fetched_on": "2026-11-01", "estimates": {"symbol": "OLD", "estimates": [{"date": "2026-12-31", "horizon": "fiscal year"}]},
              "earnings": {"symbol": "OLD", "annualEarnings": [{"fiscalDateEnding": "2019-12-31"}], "quarterlyEarnings": []}}
    merged, c = fm.merge_payload("av_eps_consensus", av_old, [], bounds=(None, None), old_symbol="OLD", new_symbol="NEW")
    assert merged["earnings"]["symbol"] == "NEW" and merged["fetched_on"] == "2026-11-01" and c["added"] == 2
    with pytest.raises(fm.MergeRefusal):
        fm.merge_payload("brand_new_family", [], [], bounds=(None, None), old_symbol="OLD", new_symbol="NEW")


def test_cik_identity():
    assert fm.cik_identity({"1415404"}, {"1920406"}) is not None                      # SATS / ECHO in FMP
    assert fm.cik_identity({"1"}, {"1", "2"}) is None and fm.cik_identity(set(), {"2"}) is None
    assert fm.payload_ciks("income_statement_annual", [{"cik": "0001415404"}]) == {"1415404"}


def test_screener_fundamentals_frame_merge():
    old = pd.DataFrame({"date": ["2020-01-03", "2020-01-02", "2019-12-31"], "market_cap": [3, 2, 1]})
    new = pd.DataFrame({"date": ["2026-06-30", "2020-01-03"], "market_cap": [9, 8]})
    merged, c = fm.merge_frame(old, new, (None, None))
    assert merged["date"].tolist() == ["2026-06-30", "2020-01-03", "2020-01-02", "2019-12-31"] and merged["market_cap"].tolist()[1] == 8
    assert c["added"] == 2
    with pytest.raises(fm.MergeRefusal):
        fm.merge_frame(old, new.rename(columns={"market_cap": "x"}), (None, None))


# ------------------------------------------------------------------------------------------------------------ plan / apply / check
def _tiny_cache(tmp_path, pairs=(("SCVL", "SHOE"),), same_series=True, new_cik="0000001"):
    """A cache root + daily store: each (old, new) pair is a rename on 2026-06-12 whose old series ends 2026-06-11."""
    root = tmp_path / "cache"
    hist = root / rn.HISTORY_DIRNAME
    meta = hist / "_meta"
    meta.mkdir(parents=True)
    store = tmp_path / "store"
    (store / "corporate_actions").mkdir(parents=True)
    run_id = "20261104T000000Z-abcdef12"
    full = bars("2026-01-01", 140)
    last_old = full[full["Date"] < pd.Timestamp("2026-06-12")]
    rows, ncs = [], []
    for old, new in pairs:
        last_old.to_parquet(hist / f"{old}_1d.parquet", index=False)
        (full if same_series else bars("2026-01-01", 140, price=50)).to_parquet(hist / f"{new}_1d.parquet", index=False)
        rows.append({"old": old, "new": new, "process_date": "2026-06-12", "old_last_bar": str(last_old["Date"].iloc[-1].date()),
                     "new_in_store": "yes", "new_in_5min": "no", "run_id": run_id})
        ncs.append({"old_symbol": old, "new_symbol": new, "old_cusip": "C", "new_cusip": "C", "process_date": "2026-06-12"})
    with open(meta / "rename_successors.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    split_table = {"run_id": run_id, "splits": {}, "spinoffs": {}, "breaks": {}}
    (meta / "split_table.json").write_text(json.dumps(split_table))
    (meta / "build_manifest.json").write_text(json.dumps({"split_table": {"run_id": run_id}, "built_at": "2026-11-05T00:00:00Z"}))
    with gzip.open(store / "corporate_actions" / "ym=2026-06.json.gz", "wt", encoding="utf-8") as f:
        json.dump({"name_changes": ncs}, f)
    fmp = root / "fmp_history"
    fmp.mkdir()
    for old, new in pairs:
        (fmp / f"income_statement_annual__{old}.json").write_text(json.dumps(
            [{"symbol": old, "date": "2020-12-31", "cik": "0000001"}, {"symbol": old, "date": "2019-12-31", "cik": "0000001"}]))
        (fmp / f"income_statement_annual__{new}.json").write_text(json.dumps([{"symbol": new, "date": "2020-12-31", "cik": new_cik}]))
        (fmp / f"price_target__{old}.json").write_text("[]")
    fund = root / "screener_fundamentals" / "market_cap"
    fund.mkdir(parents=True)
    for old, new in pairs:
        pd.DataFrame({"date": ["2020-01-02"], "market_cap": [5]}).to_parquet(fund / f"{old}.parquet", index=False)
        (fund / f"{old}.parquet.meta.json").write_text(json.dumps({"fetched_from": "2019-09-03"}))
    from ba2_providers.ohlcv.alpaca_history.split_table import read_corporate_actions
    return {"root": str(root), "hist": str(hist), "store": str(store), "split_table": split_table,
            "actions": read_corporate_actions(str(store))}


def test_plan_apply_check_end_to_end(tmp_path):
    c = _tiny_cache(tmp_path)
    out = tmp_path / "out"
    with pytest.raises(rn.RenameError):
        rb.plan(c["root"], c["store"], os.path.join(c["root"], "inside"), exclusions_path=str(tmp_path / "none.json"), log=lambda m: None)
    rep = rb.plan(c["root"], c["store"], str(out), decisions_path=str(tmp_path / "none.json"), exclusions_path=str(tmp_path / "none.json"), log=lambda m: None)
    assert rep["verdicts"] == {"duplicate": 1} and rep["old_tickers_dropped"] == ["SCVL"] and rep["unacknowledged"] == []
    assert os.listdir(c["hist"]).count("SCVL_1d.parquet") == 1                                     # plan never touches the cache
    merged = json.loads((out / "fmp_history" / "income_statement_annual__SHOE.json").read_text())
    assert [r["date"] for r in merged] == ["2020-12-31", "2019-12-31"] and merged[1]["symbol"] == "SHOE"
    assert not (out / "fmp_history" / "price_target__SHOE.json").exists()                          # a sentinel never creates a new file
    assert (out / "screener_fundamentals" / "market_cap" / "SHOE.parquet").exists()
    rb.apply(str(out), c["root"], decisions_path=str(tmp_path / "none.json"), log=lambda m: None)
    assert not os.path.exists(os.path.join(c["hist"], "SCVL_1d.parquet"))
    assert rn.renamed_old_tickers(rn.load_rename_table(c["root"])) == {"SCVL": "SHOE"}
    assert rb.check(c["root"]) == []
    with open(os.path.join(c["root"], "fmp_history", "income_statement_annual__SHOE.json"), "w") as f:
        f.write("[]")                                                                              # a later warm-up overwrote it
    assert any("changed since the merge" in p for p in rb.check(c["root"]))


def test_apply_refuses_when_the_cache_changed_since_the_plan(tmp_path):
    c = _tiny_cache(tmp_path)
    out = tmp_path / "out"
    rb.plan(c["root"], c["store"], str(out), decisions_path=str(tmp_path / "none.json"), exclusions_path=str(tmp_path / "none.json"), log=lambda m: None)
    bars("2026-01-01", 141).to_parquet(os.path.join(c["hist"], "SHOE_1d.parquet"), index=False)
    with pytest.raises(rn.RenameError, match="changed since the plan"):
        rb.apply(str(out), c["root"], decisions_path=str(tmp_path / "none.json"), log=lambda m: None)


def test_apply_refuses_unacknowledged_refusals(tmp_path):
    c = _tiny_cache(tmp_path, same_series=False)
    out = tmp_path / "out"
    rep = rb.plan(c["root"], c["store"], str(out), decisions_path=str(tmp_path / "none.json"), exclusions_path=str(tmp_path / "none.json"), log=lambda m: None)
    assert rep["verdicts"] == {"overlap_mismatch": 1} and len(rep["unacknowledged"]) == 1
    with pytest.raises(rn.RenameError, match="without a reviewed decision"):
        rb.apply(str(out), c["root"], decisions_path=str(tmp_path / "none.json"), log=lambda m: None)


# ------------------------------------------------------------------------------------------------------------ universe code
def _install_table(root, renames):
    p = rn.table_path(str(root))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump({"format": rn.TABLE_FORMAT, "run_id": "r1", "renames": [{"old": o, "new": n} for o, n in renames], "not_merged": [],
                   "files": {}, "move_out": []}, f)


def test_drop_renamed_keeps_order_and_reports():
    table = {"renames": [{"old": "SQ", "new": "XYZ"}]}
    assert rn.drop_renamed(["AAPL", "SQ", "XYZ"], table) == (["AAPL", "XYZ"], {"SQ": "XYZ"})
    assert rn.drop_renamed(["SQ"], None) == (["SQ"], {})


def test_metric_store_universe_drops_old_tickers_on_alpaca_only(tmp_path, monkeypatch):
    import ba2_common.config as cfg
    from ba2_providers.screener import metric_store as ms
    monkeypatch.setattr(cfg, "CACHE_FOLDER", str(tmp_path))
    assert ms.drop_renamed_universe(["SQ", "XYZ"], "alpaca") == (["SQ", "XYZ"], {}, "none")
    _install_table(tmp_path, [("SQ", "XYZ")])
    kept, dropped, ident = ms.drop_renamed_universe(["SQ", "XYZ"], "alpaca")
    assert kept == ["XYZ"] and dropped == {"SQ": "XYZ"} and ident.startswith("r1 sha256:")
    assert ms.drop_renamed_universe(["SQ", "XYZ"], "fmp") == (["SQ", "XYZ"], {}, "n/a")


def test_panel_refuses_an_exclusion_naming_an_old_ticker_and_fingerprints_the_table(tmp_path):
    from ba2_providers.screener import live_sim as ls, live_sim_build as lb
    excl = tmp_path / "excl.json"
    excl.write_text(json.dumps({"entries": [{"symbol": "IAC", "kind": "exclude", "reason": "spliced", "added": "2026-10-20",
                                             "reviewed_by": "owner"}]}))
    logs = []
    assert lb.apply_rename_table(str(tmp_path), ["IAC", "PPLI"], "alpaca", str(excl), logs.append)[1] == {}
    assert "WARNING no rename table" in logs[0]
    _install_table(tmp_path, [("IAC", "PPLI")])
    with pytest.raises(ls.SimulationRefusal, match="old ticker"):
        lb.apply_rename_table(str(tmp_path), ["IAC", "PPLI"], "alpaca", str(excl), logs.append)
    excl.write_text(json.dumps({"entries": [{"symbol": "PPLI", "kind": "exclude", "reason": "spliced", "added": "2026-12-09",
                                             "reviewed_by": "owner"}]}))
    syms, dropped, table = lb.apply_rename_table(str(tmp_path), ["IAC", "PPLI"], "alpaca", str(excl), logs.append)
    assert syms == ["PPLI"] and dropped == {"IAC": "PPLI"}
    args = (str(tmp_path), ["PPLI"], "2020-01-01", "2020-12-31", 5, None, str(excl))
    assert lb.source_fingerprint(*args, history_source="alpaca") != lb.source_fingerprint(
        *args, history_source="alpaca", rename_table_sha256=table["sha256"])
    assert lb.apply_rename_table(str(tmp_path), ["IAC"], "fmp", str(excl), logs.append) == (["IAC"], {}, None)


def test_gate_certificate_covers_the_rename_table(tmp_path):
    from ba2_providers.ohlcv.alpaca_history import verify as vf
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "build_manifest.json").write_text(json.dumps({"split_table": {"run_id": "r"}, "built_at": "t"}))
    (meta / "suspensions.json").write_text("{}")
    vf.write_gate_certificate(str(meta), {"structure": {"status": vf.STATUS_PASS}})
    vf.read_gate_certificate(str(meta))
    (meta / "rename_table.json").write_text("{}")                                                  # installed after the gate ran
    with pytest.raises(vf.GateCertificateError, match="rename-merge"):
        vf.read_gate_certificate(str(meta))
    vf.write_gate_certificate(str(meta), {"structure": {"status": vf.STATUS_PASS}})
    assert vf.read_gate_certificate(str(meta))["rename_table_sha256"]


def test_cik_mismatch_refuses_unless_reviewed_to_merge_prices_only(tmp_path):
    """SATS/ECHO (owner 2026-12-09): identical bars, FMP CIKs differ -> drop the old ticker, keep the new one's fundamentals."""
    c = _tiny_cache(tmp_path, new_cik="0000002")
    none = str(tmp_path / "none.json")
    rep = rb.plan(c["root"], c["store"], str(tmp_path / "o1"), decisions_path=none, exclusions_path=none, log=lambda m: None)
    assert rep["verdicts"] == {"fmp_cik_mismatch": 1} and rep["unacknowledged"]
    dec = tmp_path / "dec.json"
    dec.write_text(json.dumps({"entries": [{"old": "SCVL", "new": "SHOE", "verdict": "fmp_cik_mismatch",
                                            "decision": "accept_prices_skip_fundamentals", "reason": "r", "added": "2026-12-09",
                                            "reviewed_by": "owner 2026-12-09"}]}))
    out = tmp_path / "o2"
    rep = rb.plan(c["root"], c["store"], str(out), decisions_path=str(dec), exclusions_path=none, log=lambda m: None)
    assert rep["verdicts"] == {"duplicate": 1} and rep["old_tickers_dropped"] == ["SCVL"] and rep["unacknowledged"] == []
    assert not (out / "fmp_history").exists() and not (out / "screener_fundamentals").exists()
    table = json.loads((out / rn.HISTORY_DIRNAME / "_meta" / rn.RENAME_TABLE_NAME).read_text())
    assert table["renames"][0]["fundamentals_merge"] == "skipped" and "fmp_cik_mismatch" in table["renames"][0]["fundamentals_reason"]
    assert table["move_out"] == [f"{rn.HISTORY_DIRNAME}/SCVL_1d.parquet"]

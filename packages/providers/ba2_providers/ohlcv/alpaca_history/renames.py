"""ONE TICKER PER COMPANY in backtests (owner decision 2026-10-21): the verified rename table and the OHLCV side of the merge.

Design and runbook: docs/plans/2026-12-09-single-ticker-renames.md.  CLI: ``tools/merge_renames.py`` (``plan`` writes the merged
layout into an OUTPUT dir with a report; ``apply`` installs it into a cache; ``check`` re-verifies an installed table).

WHY.  Alpaca keys history by the CURRENT ticker: as of the store's asof a renamed company's whole history sits under the NEW
ticker, while the OLD ticker's series (fetched separately) ENDS at the rename.  The built cache therefore holds the company twice
before the rename (SCVL and SHOE, both from 2016).  FMP is inconsistent per company (fundamentals sometimes only under the old
ticker).  A backtest must see ONE ticker per company: the NEW one, carrying the merged history; the old ticker leaves the universe.

CANDIDATES.  The split-table step's ``_meta/rename_successors.csv`` (``split_table.rename_successor_rows``): every store symbol whose
last real daily bar lies <= 15 days before an Alpaca ``name_changes`` action of that symbol; ``new`` = the chain's final ticker.
The chain links (with CUSIPs) are re-read from the store's pinned corporate actions (``name_change_links``).

VERDICTS (per candidate, from the BUILT cache; nothing is guessed, every refusal is listed with its reason).  "Normalized" = the old
bars rebased onto the new ticker's adjustment basis (``rebase_to``): the split table maps every split / spin-off to the LAST symbol
whose bars cover its date, so the old file can lack events the new one applies (AGAE/AIFA 1:6, NCR/VYX's NATL spin-off); prices are
multiplied by F_old(t) / F_new(t) (split x spin-off factors with date > t), volume by S_new(t) / S_old(t) (split part only).
  ACCEPTED (the old ticker is dropped, the new one carries the company):
    duplicate      the bars overlap and are IDENTICAL after normalization (Open and Close within REL_TOL; High/Low too except on a
                   day ``bar_repairs.csv`` lists for either ticker: the repair's FMP witness is per ticker; volume within rounding), the
                   new series covers every old bar from its first day on; the old 5-minute bars (if any) are identical on the common
                   bars too.  Tolerated and recorded in the evidence (the two tickers were FETCHED at different times, and Alpaca corrects
                   its tape): daily High/Low on a day either ticker's build repaired or a KNOWN_VENDOR_EVENT_DAYS outage day (EQR/VMRK
                   2021-04-19: the old fetch held a partial-session bar), plus at most MAX_DAILY_HL_OTHER other daily High/Low days; at
                   most max(5, 1e-4 x common) differing 5-minute bars (DOMO/HUCK 2 of 148,259).  Daily Open/Close never.  The new files
                   are unchanged.
    merge_prepend  as ``duplicate``, and the OLD series starts earlier than the new one (USEG/BSIN): the old bars before the new
                   first day (rebased) are prepended to the new files.  Not when the new series was cut on purpose (a split-table
                   series break or a ``reused_tickers.json`` drop of the NEW symbol): then the earlier bars are another company's and
                   the verdict stays ``duplicate`` (counted as ``old_bars_not_carried``).
    concat         NO common bar, the new series starts right after the old one (at most CONCAT_MAX_MISSING_SESSIONS NYSE sessions
                   missing between them), every chain link keeps the CUSIP, and the seam is continuous (new first Open / rebased old
                   last Close within SEAM_MAX_LOG): new files = rebased old bars + new bars (CDAY -> DAY).
  NOT A RENAME (nothing to merge, listed): otc_destination  the successor is not in the store and its ticker is an OTC / bankruptcy
                   form (5 letters ending F or Y, ending Q, or not alphabetic: ABB -> ABBNY, CONN -> 208ESC012): a delisting.
  REFUSED (both tickers keep their files and stay separate; a REVIEWED entry in ``rename_decisions.json`` must acknowledge each, else
  ``apply`` refuses): successor_missing (no daily bars under the new ticker: the download step fetches it, runs 4/5),
  successor_5min_missing (old has 5-minute bars, new has none: run 4), chain_cusip_break (a link's old CUSIP is not the previous link's
  new CUSIP), successor_collision (two old tickers end at one new ticker), no_overlap_gap (no common bar and more sessions missing:
  SVII -> NUCL), cusip_changed_no_overlap (no common bar to prove a SPAC merger's continuity), seam_jump, coverage_gap (an old bar
  inside the new range has no new bar), overlap_mismatch (prices differ after normalization: PRMW/PRMB, LBYAV/LBTYA, VIAC/PARA),
  overlap_mismatch_5min, fmp_cik_mismatch (the FMP fundamentals of the two tickers name different CIKs: one ticker's FMP data is
  another company's; decided in ``ba2_providers.rename_merge_fmp``), fmp_unknown_namespace, fmp_merge_refused (a payload shape the
  fundamentals merge does not know).

TABLE.  ``<cache>/AlpacaHistoryOHLCVProvider/_meta/rename_table.json`` (installed by ``apply``): ``renames`` = the accepted pairs
(old, new, process_date, verdict, ...), ``not_merged`` = every other candidate with its verdict, and the sha256 of every file the
merge wrote.  The universe code reads ONLY this file (``load_rename_table`` / ``drop_renamed``): the metric-store build and the
screener panel drop the old tickers (counted, recorded, logged), and the panel refuses a reviewed exclusion that names one.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

from ba2_providers.ohlcv.alpaca_history.build import PRICE_COLUMNS, cumulative_factor, finish
from ba2_providers.ohlcv.alpaca_history.split_table import _kind, _norm_symbol

RENAME_TABLE_NAME = "rename_table.json"
RENAME_SUCCESSORS_NAME = "rename_successors.csv"
DECISIONS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rename_decisions.json")
HISTORY_DIRNAME = "AlpacaHistoryOHLCVProvider"
TABLE_FORMAT = 1

REL_TOL = 1e-6                     # normalized Open/Close/High/Low equality (both files come from the same raw bars)
MAX_DAILY_HL_OTHER = 2            # daily High/Low-only mismatches tolerated outside repaired / known vendor-event days (recorded)
MAX_5MIN_BAD_SHARE = 1e-4          # 5-minute bars that differ (tape corrections between two fetches): tolerated up to
MAX_5MIN_BAD_MIN = 5               #   max(MAX_5MIN_BAD_MIN, share x common bars), recorded; the DAILY Open/Close must be identical
VOLUME_REL_TOL = 1e-4              # normalized volume (rounded to whole shares after adjustment, then rebased): reported only
CONCAT_MAX_MISSING_SESSIONS = 3    # concat: NYSE sessions allowed between the old last bar and the new first bar
SEAM_MAX_LOG = math.log(1.15)      # concat: |ln(new first Open / rebased old last Close)| above this is a jump, not a seam

ACCEPTED = ("duplicate", "merge_prepend", "concat")
KEEP_SEPARATE, SKIP_FUNDAMENTALS = "keep_separate", "accept_prices_skip_fundamentals"
DECISIONS = (KEEP_SEPARATE, SKIP_FUNDAMENTALS)
NOT_A_RENAME = ("otc_destination",)


class RenameError(RuntimeError):
    """An input is missing or inconsistent, or an apply/check would install an unverified state: the step stops."""


# ---------------------------------------------------------------------------------------------------------------- inputs
def name_change_links(corporate_actions: Iterable[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """old ticker -> its ticker-changing ``name_changes`` actions (process_date, new, old_cusip, new_cusip), date order.  A
    CUSIP-only change (old == new) moves no ticker and is skipped (``build_rename_map``'s rule)."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for month in corporate_actions:
        for nc in _kind(month, "name_changes"):
            old, new = _norm_symbol(nc["old_symbol"]), _norm_symbol(nc["new_symbol"])
            if old == new:
                continue
            out.setdefault(old, []).append({"process_date": nc["process_date"], "old": old, "new": new,
                                            "old_cusip": nc.get("old_cusip"), "new_cusip": nc.get("new_cusip")})
    for v in out.values():
        v.sort(key=lambda r: r["process_date"])
    return out


def chain(old: str, links: Mapping[str, Sequence[Mapping[str, Any]]], not_before: str) -> List[Dict[str, Any]]:
    """The links old -> ... -> final ticker taken on/after ``not_before`` (the old series' last bar), the same walk as
    ``split_table.rename_successors``: each next link must be dated AFTER the previous one."""
    out: List[Dict[str, Any]] = []
    cur, at = old, None
    for _ in range(25):
        nxt = next((r for r in links.get(cur, ()) if (r["process_date"] >= not_before if at is None else r["process_date"] > at)), None)
        if nxt is None:
            return out
        out.append(dict(nxt))
        cur, at = nxt["new"], nxt["process_date"]
    raise RenameError(f"rename chain of {old} does not end (cycle?)")


def is_otc_destination(symbol: str) -> bool:
    """An OTC / bankruptcy ticker form, i.e. a DELISTING destination, not a listed rename: 5 letters ending F (foreign
    ordinary), Y (ADR) or Q (bankruptcy: LESL -> LESLQ), or not alphabetic (CONN -> 208ESC012).  A 4-letter ticker ending Q is a
    listed name (COLA -> SAIQ)."""
    s = symbol.replace("-", "")
    return (not s.isalpha()) or (len(s) == 5 and s[-1] in "FYQ")


def read_rename_successors(meta_dir: str) -> List[Dict[str, str]]:
    """The split-table step's ``rename_successors.csv`` as strings (never pandas: the ticker NA would become NaN)."""
    path = os.path.join(meta_dir, RENAME_SUCCESSORS_NAME)
    if not os.path.isfile(path):
        raise RenameError(f"{path} not found: run the split-table step (python tools/prepare_history.py --source alpaca --steps split-table)")
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    need = {"old", "new", "process_date", "old_last_bar", "run_id"}
    if rows and not need <= set(rows[0]):
        raise RenameError(f"{path}: columns {sorted(need - set(rows[0]))} missing")
    return rows


def read_bar_repair_days(meta_dir: str) -> Dict[str, Set[str]]:
    """symbol -> the days whose daily High/Low the build repaired (``bar_repairs.csv``); absent file = none."""
    path = os.path.join(meta_dir, "bar_repairs.csv")
    out: Dict[str, Set[str]] = {}
    if not os.path.isfile(path):
        return out
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["symbol"], set()).add(r["date"][:10])
    return out


def read_reused(meta_dir: str) -> Dict[str, Any]:
    path = os.path.join(meta_dir, "reused_tickers.json")
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("reused") or {}


def read_frame(cache_dir: str, symbol: str, interval: str) -> Optional[pd.DataFrame]:
    p = os.path.join(cache_dir, f"{symbol}_{interval}.parquet")
    if not os.path.isfile(p):
        return None
    df = pd.read_parquet(p)
    df["Date"] = pd.to_datetime(df["Date"])
    return df.sort_values("Date").reset_index(drop=True)


# ---------------------------------------------------------------------------------------------------------------- rules
def rebase_to(frame: pd.DataFrame, own: Tuple[Sequence, Sequence], target: Tuple[Sequence, Sequence]) -> pd.DataFrame:
    """``frame`` (built on ``own`` = (splits, spinoffs)) put on the ``target`` basis: prices x F_own(t) / F_target(t) (split x
    spin-off factors dated after t), volume x S_target(t) / S_own(t) (split part only), like ``build.adjust``."""
    out = frame.copy()
    day = out["Date"].dt.normalize()
    s_own, s_tgt = cumulative_factor(day, own[0]), cumulative_factor(day, target[0])
    f_own, f_tgt = s_own * cumulative_factor(day, own[1]), s_tgt * cumulative_factor(day, target[1])
    for c in PRICE_COLUMNS:
        out[c] = out[c].to_numpy(dtype="float64") * f_own / f_tgt
    out["Volume"] = out["Volume"].to_numpy(dtype="float64") * s_tgt / s_own
    return out


def compare_overlap(old_rebased: pd.DataFrame, new: pd.DataFrame, repair_days: Set[str] = frozenset()) -> Dict[str, Any]:
    """Bar-by-bar comparison of the rebased old bars with the new bars on their common timestamps.  Open/Close must agree
    within REL_TOL; High/Low too except on ``repair_days``; Volume within rounding (1 share x the rebase factor + 1)."""
    a = old_rebased.set_index("Date")
    b = new.set_index("Date")
    common = a.index.intersection(b.index)
    res: Dict[str, Any] = {"common": int(len(common)), "price_mismatch": 0, "hl_mismatch_unrepaired": 0, "hl_mismatch_repaired": 0,
                           "volume_mismatch": 0, "max_rel_diff": 0.0, "first_mismatch": None}
    if not len(common):
        return res
    a, b = a.loc[common], b.loc[common]

    def rel(c: str) -> np.ndarray:
        x, y = a[c].to_numpy(dtype="float64"), b[c].to_numpy(dtype="float64")
        return np.abs(x - y) / np.maximum(np.abs(y), 1e-12)

    oc = np.maximum(rel("Open"), rel("Close"))
    hl = np.maximum(rel("High"), rel("Low"))
    bad_oc = oc > REL_TOL
    bad_hl = (hl > REL_TOL) & ~bad_oc
    days = np.array([d.strftime("%Y-%m-%d") for d in common])
    from ba2_providers.ohlcv.alpaca_history.verify import KNOWN_VENDOR_EVENT_DAYS
    excused = set(repair_days) | set(KNOWN_VENDOR_EVENT_DAYS)        # ticker-specific repairs; the vendor's outage days (re-fetched since)
    repaired = np.isin(days, list(excused))
    va, vb = a["Volume"].to_numpy(dtype="float64"), b["Volume"].to_numpy(dtype="float64")
    vol_bad = np.abs(va - vb) > 2.0 + np.abs(vb) * VOLUME_REL_TOL   # daily volume is rounded after adjustment: counted, not refused
    res.update(price_mismatch=int(bad_oc.sum()), hl_mismatch_unrepaired=int((bad_hl & ~repaired).sum()),
               hl_mismatch_repaired=int((bad_hl & repaired).sum()), volume_mismatch=int(vol_bad.sum()),
               max_rel_diff=float(np.nanmax(oc)) if len(oc) else 0.0)
    bad = bad_oc | (bad_hl & ~repaired)
    if bad.any():
        res["first_mismatch"] = str(common[int(np.argmax(bad))])
    return res


def missing_sessions_between(last: pd.Timestamp, first: pd.Timestamp) -> int:
    """NYSE regular sessions strictly between two bar days."""
    from ba2_common.core.market_calendar import regular_session_dates
    if first <= last:
        return 0
    days = regular_session_dates(last.date(), first.date())
    return max(0, len([d for d in days if last.date() < d < first.date()]))


def judge_pair(old: str, new: str, *, links: Sequence[Mapping[str, Any]], old_1d: Optional[pd.DataFrame], new_1d: Optional[pd.DataFrame],
               old_5m: Optional[pd.DataFrame], new_5m: Optional[pd.DataFrame], old_events: Tuple[Sequence, Sequence],
               new_events: Tuple[Sequence, Sequence], new_cut: bool, repair_days: Set[str] = frozenset()) -> Dict[str, Any]:
    """The verdict of one candidate (module docstring).  Pure: frames in, a dict out (``verdict``, ``reason`` and the evidence).
    ``new_cut``: the NEW series was truncated on purpose (series break / reused-ticker drop), so old bars before its start are
    another company's and are never prepended."""
    ev: Dict[str, Any] = {"old": old, "new": new, "links": [dict(x) for x in links]}
    ev["cusip_changed"] = any(x.get("old_cusip") != x.get("new_cusip") for x in links)

    def out(verdict: str, reason: str, **kw: Any) -> Dict[str, Any]:
        return {**ev, **kw, "verdict": verdict, "reason": reason}

    if not links or links[-1]["new"] != new:
        return out("chain_cusip_break", f"no name-change chain {old} -> {new} in the corporate actions")
    for a, b in zip(links, links[1:]):
        if a.get("new_cusip") != b.get("old_cusip"):
            return out("chain_cusip_break", f"link {a['old']}->{a['new']} ends at CUSIP {a.get('new_cusip')} but the next starts at {b.get('old_cusip')}")
    if old_1d is None or old_1d.empty:
        return out("old_missing", f"{old} has no built daily file")
    ev.update(old_first=str(old_1d["Date"].iloc[0].date()), old_last=str(old_1d["Date"].iloc[-1].date()), old_bars=int(len(old_1d)))
    if new_1d is None or new_1d.empty:
        if is_otc_destination(new):
            return out("otc_destination", f"{new} is an OTC/bankruptcy ticker form with no exchange bars: {old} was delisted, not renamed")
        return out("successor_missing", f"{new} has no built daily file: fetch it (prepare_history download runs 4/5) and rebuild")
    ev.update(new_first=str(new_1d["Date"].iloc[0].date()), new_last=str(new_1d["Date"].iloc[-1].date()), new_bars=int(len(new_1d)))
    old_r = rebase_to(old_1d, old_events, new_events)
    cmp = compare_overlap(old_r, new_1d, repair_days)
    ev["overlap_1d"] = cmp
    if old_5m is not None and not old_5m.empty and (new_5m is None or new_5m.empty):
        return out("successor_5min_missing", f"{old} has 5-minute bars, {new} has none: fetch the successor's 5-minute bars (download run 4)")
    if cmp["common"] == 0:
        n0, o1 = new_1d["Date"].iloc[0], old_1d["Date"].iloc[-1]
        if n0 <= o1:
            return out("coverage_gap", "the two series interleave without a common bar")
        miss = missing_sessions_between(o1, n0)
        ev["missing_sessions"] = miss
        if miss > CONCAT_MAX_MISSING_SESSIONS:
            return out("no_overlap_gap", f"no common bar and {miss} sessions between {o1.date()} and {n0.date()}: continuity cannot be verified")
        if ev["cusip_changed"]:
            return out("cusip_changed_no_overlap", "the CUSIP changes and there is no common bar to prove the series continue")
        seam = float(new_1d["Open"].iloc[0]) / float(old_r["Close"].iloc[-1])
        ev["seam_ratio"] = round(seam, 6)
        if not (seam > 0 and abs(math.log(seam)) <= SEAM_MAX_LOG):
            return out("seam_jump", f"new first Open / old last Close = {seam:.4f}: not a continuous seam")
        return out("concat", f"adjacent series ({miss} sessions between), same CUSIP, seam {seam:.4f}")
    if cmp["price_mismatch"] or cmp["hl_mismatch_unrepaired"] > MAX_DAILY_HL_OTHER:
        return out("overlap_mismatch", f"{cmp['price_mismatch']} Open/Close and {cmp['hl_mismatch_unrepaired']} High/Low mismatches on "
                                       f"{cmp['common']} common days after normalization (max rel diff {cmp['max_rel_diff']:.3g}, first {cmp['first_mismatch']})")
    n0 = new_1d["Date"].iloc[0]
    inside = old_1d["Date"][(old_1d["Date"] >= n0)]
    lacking = int((~inside.isin(new_1d["Date"])).sum())
    if lacking:
        return out("coverage_gap", f"{lacking} old daily bars inside the new range have no new bar")
    before = int((old_1d["Date"] < n0).sum())
    if old_5m is not None and not old_5m.empty:
        c5 = compare_overlap(rebase_to(old_5m, old_events, new_events), new_5m)
        ev["overlap_5min"] = c5
        if c5["price_mismatch"] + c5["hl_mismatch_unrepaired"] > max(MAX_5MIN_BAD_MIN, int(MAX_5MIN_BAD_SHARE * c5["common"])):
            return out("overlap_mismatch_5min", f"{c5['price_mismatch']} Open/Close and {c5['hl_mismatch_unrepaired']} High/Low mismatches on "
                                                f"{c5['common']} common 5-minute bars (first {c5['first_mismatch']})")
        f5 = new_5m["Date"].iloc[0]
        in5 = old_5m["Date"][old_5m["Date"] >= f5]
        ev["old_5min_bars_without_new"] = int((~in5.isin(new_5m["Date"])).sum())
    if before == 0:
        return out("duplicate", f"identical on {cmp['common']} common days; the new series covers the old one")
    if new_cut:
        return out("duplicate", f"identical on {cmp['common']} common days; {before} older bars of {old} are not carried: "
                                f"{new}'s series was cut on purpose (series break / reused ticker)", old_bars_not_carried=before)
    return out("merge_prepend", f"identical on {cmp['common']} common days; {before} older daily bars of {old} are prepended",
               prepended_1d=before)


def merged_frames(verdict: str, old_f: Optional[pd.DataFrame], new_f: Optional[pd.DataFrame], old_events: Tuple[Sequence, Sequence],
                  new_events: Tuple[Sequence, Sequence], interval: str) -> Optional[pd.DataFrame]:
    """The new ticker's file after the merge, or None when it does not change (``duplicate``, or nothing to carry).  merge_prepend /
    concat: the rebased old bars strictly before the new file's first bar, then the new bars, in the build's file layout."""
    if verdict not in ("merge_prepend", "concat") or old_f is None or old_f.empty:
        return None
    first_new = new_f["Date"].iloc[0] if new_f is not None and not new_f.empty else None
    carry = old_f if first_new is None else old_f[old_f["Date"] < first_new]
    if carry.empty:
        return None
    parts = [finish(rebase_to(carry, old_events, new_events), interval)]
    if new_f is not None and not new_f.empty:
        parts.append(finish(new_f, interval))
    out = pd.concat(parts, ignore_index=True)
    if out["Date"].duplicated().any():
        raise RenameError(f"merged {interval} frame has duplicate bars")
    return out


# ---------------------------------------------------------------------------------------------------------------- table
def judge_all(cache_dir: str, corporate_actions: Iterable[Mapping[str, Any]], split_table: Mapping[str, Any],
              log: Callable[[str], None] = lambda m: None) -> List[Dict[str, Any]]:
    """Every candidate of ``rename_successors.csv`` judged against the built cache ``cache_dir``.  A new ticker reached by two
    accepted old tickers makes both ``successor_collision``."""
    meta = os.path.join(cache_dir, "_meta")
    rows = read_rename_successors(meta)
    links = name_change_links(corporate_actions)
    repairs = read_bar_repair_days(meta)
    reused = read_reused(meta)
    breaks = split_table.get("breaks") or {}

    def events(sym: str) -> Tuple[List, List]:
        return ([(d, float(f)) for d, f in (split_table.get("splits") or {}).get(sym, [])],
                [(d, float(f)) for d, f in (split_table.get("spinoffs") or {}).get(sym, [])])

    out = []
    for r in rows:
        old, new = r["old"], r["new"]
        ch = chain(old, links, r["old_last_bar"])
        nf = read_frame(cache_dir, new, "1d")
        cut = bool(breaks.get(new)) or new in reused
        res = judge_pair(old, new, links=ch, old_1d=read_frame(cache_dir, old, "1d"), new_1d=nf,
                         old_5m=read_frame(cache_dir, old, "5min"), new_5m=read_frame(cache_dir, new, "5min"),
                         old_events=events(old), new_events=events(new), new_cut=cut,
                         repair_days=repairs.get(old, set()) | repairs.get(new, set()))
        res.update(process_date=r["process_date"], old_last_bar=r["old_last_bar"], successors_run_id=r["run_id"])
        log(f"renames: {old} -> {new}: {res['verdict']} ({res['reason']})")
        out.append(res)
    by_new: Dict[str, List[Dict[str, Any]]] = {}
    for res in out:
        if res["verdict"] in ACCEPTED:
            by_new.setdefault(res["new"], []).append(res)
    for new, group in by_new.items():
        if len(group) > 1:
            olds = sorted(g["old"] for g in group)
            for g in group:
                g.update(verdict="successor_collision", reason=f"{new} is the successor of several old tickers {olds}")
    return out


def old_ticker_bounds(old: str, verdict: Mapping[str, Any], links: Mapping[str, Sequence[Mapping[str, Any]]],
                      reused: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The dates [lower, upper) within which data published under the OLD ticker belongs to THIS company.  lower: the old series'
    first bar when the old ticker held an earlier company (an earlier name change away from it, e.g. GRAF -> VLDR 2020, or a
    reused-ticker drop by the build); upper: a LATER name change that gave the old ticker to another company (AMRK -> GOLD after
    GOLD -> B).  None = unbounded."""
    first = verdict.get("old_first")
    earlier = any(x["process_date"] < (first or "") for x in links.get(old, ()))
    lower = first if (earlier or old in reused) else None
    later = sorted(x["process_date"] for v in links.values() for x in v if x["new"] == old and x["process_date"] > verdict["process_date"])
    return lower, (later[0] if later else None)


def load_decisions(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """The REVIEWED acknowledgements of refused candidates (``rename_decisions.json``): each entry needs old, new, verdict (the
    refusal it acknowledges), decision, reason, added, reviewed_by.  Decisions: ``keep_separate`` (both tickers keep their own
    data, the old one ends at the rename like a delisting) and, for ``fmp_cik_mismatch`` only, ``accept_prices_skip_fundamentals``
    (the bars proved one series: the old ticker is dropped like a duplicate, but its fundamentals are NOT merged; the new ticker
    keeps its own).  Same rules as screener/panel_exclusions.json: a reviewed_by starting with 'pending' REFUSES ``apply``."""
    p = path or DECISIONS_PATH
    if not os.path.isfile(p):
        return []
    with open(p, encoding="utf-8") as f:
        entries = json.load(f)["entries"]
    seen = set()
    for e in entries:
        miss = [k for k in ("old", "new", "verdict", "decision", "reason", "added", "reviewed_by") if not e.get(k)]
        if miss:
            raise RenameError(f"rename decision {e!r} lacks {miss}")
        if e["decision"] not in DECISIONS:
            raise RenameError(f"rename decision {e!r}: decision must be one of {DECISIONS} (an exclusion belongs in screener/panel_exclusions.json)")
        if e["decision"] == SKIP_FUNDAMENTALS and e["verdict"] != "fmp_cik_mismatch":
            raise RenameError(f"rename decision {e!r}: {SKIP_FUNDAMENTALS} only acknowledges fmp_cik_mismatch")
        key = (e["old"].upper(), e["new"].upper())
        if key in seen:
            raise RenameError(f"rename decisions list {key} twice")
        seen.add(key)
    return entries


def reviewed_decision(decisions: Sequence[Mapping[str, Any]], old: str, new: str, verdict: str) -> Optional[Mapping[str, Any]]:
    """The REVIEWED (not pending) decision for exactly this old, new and verdict, or None."""
    for e in decisions:
        if (e["old"].upper(), e["new"].upper(), e["verdict"]) == (old, new, verdict) and not str(e["reviewed_by"]).lower().startswith("pending"):
            return e
    return None


def unacknowledged(verdicts: Sequence[Mapping[str, Any]], decisions: Sequence[Mapping[str, Any]]) -> List[str]:
    """Refused candidates without a matching REVIEWED decision (same old, new AND verdict), and decisions still pending review."""
    dec = {(e["old"].upper(), e["new"].upper()): e for e in decisions}
    problems = []
    for v in verdicts:
        if v["verdict"] in ACCEPTED or v["verdict"] in NOT_A_RENAME:
            continue
        e = dec.get((v["old"], v["new"]))
        if e is None:
            problems.append(f"{v['old']} -> {v['new']}: {v['verdict']} ({v['reason']}) has no entry in rename_decisions.json")
        elif e["verdict"] != v["verdict"]:
            problems.append(f"{v['old']} -> {v['new']}: the reviewed decision acknowledges {e['verdict']!r}, the data now says {v['verdict']!r}")
        elif str(e["reviewed_by"]).lower().startswith("pending"):
            problems.append(f"{v['old']} -> {v['new']}: decision pending review ({e['reviewed_by']})")
    return problems


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def table_path(cache_folder: str) -> str:
    return os.path.join(cache_folder, HISTORY_DIRNAME, "_meta", RENAME_TABLE_NAME)


def load_rename_table(cache_folder: str) -> Optional[Dict[str, Any]]:
    """The INSTALLED table of ``<cache_folder>/AlpacaHistoryOHLCVProvider/_meta/rename_table.json``, or None when there is none
    (a cache built before the merge: the caller logs that renames are not applied).  A malformed table raises."""
    p = table_path(cache_folder)
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        t = json.load(f)
    if t.get("format") != TABLE_FORMAT or not isinstance(t.get("renames"), list):
        raise RenameError(f"{p}: not a rename table of format {TABLE_FORMAT}")
    t["sha256"] = sha256_file(p)
    return t


def renamed_old_tickers(table: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """old ticker -> new ticker of the ACCEPTED renames of an installed table (empty without a table)."""
    if not table:
        return {}
    return {str(r["old"]).upper(): str(r["new"]).upper() for r in table["renames"]}


def drop_renamed(symbols: Iterable[str], table: Optional[Mapping[str, Any]]) -> Tuple[List[str], Dict[str, str]]:
    """``symbols`` (order kept) without the OLD tickers of the table's accepted renames, and {dropped old: new}.  The new ticker is
    NOT added: the universe decides membership; a universe listing only the old ticker loses the company (reported by the caller)."""
    old = renamed_old_tickers(table)
    kept, dropped = [], {}
    for s in symbols:
        u = str(s).upper()
        if u in old:
            dropped[u] = old[u]
        else:
            kept.append(s)
    return kept, dropped


def table_identity(table: Optional[Mapping[str, Any]]) -> str:
    """A short identity for logs/manifests: ``none`` or ``<run_id> sha256:<12>``."""
    if not table:
        return "none"
    return f"{table.get('run_id')} sha256:{str(table.get('sha256'))[:12]}"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

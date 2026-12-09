"""The FUNDAMENTALS side of the single-ticker merge (owner decision 2026-10-21; design docs/plans/2026-12-09-single-ticker-renames.md).

For an ACCEPTED rename (``ba2_providers.ohlcv.alpaca_history.renames``) the data FMP / Alpha Vantage published under the OLD ticker is
merged into the NEW ticker's cache files, so a backtest that trades the company under its new ticker sees the whole history:
  * ``<cache>/fmp_history/<namespace>__<SYM>.json``  (every per-symbol namespace of ``LIST_NAMESPACES``, ``HISTORICAL_NAMESPACES``
    and ``av_eps_consensus``);
  * ``<cache>/screener_fundamentals/{shares,float,market_cap}/<SYM>.parquet`` (+ ``.meta.json``) and ``splits/<SYM>.json``.

RULES (pure functions; ``merge_payload`` / ``merge_frame``)
  * UNION by key, the NEW ticker's record wins a key both sides hold (the vendor's current view); every such conflict whose records
    differ is COUNTED per namespace (``conflicts``), never silent.  Keys: the period date for statements / estimates / grade
    snapshots / prices / splits (``date``; AV ``(date, horizon)`` / ``fiscalDateEnding``); the whole record (minus ``symbol``) for
    event lists (insider filings, analyst grade changes, price targets, congress trades).
  * OLD records are taken only inside the dates where the old ticker named THIS company (``renames.old_ticker_bounds``): from the old
    series' first bar when the ticker held an earlier company (GRAF 2018-2020 = Graf Industrial / Velodyne), and before a later
    reuse of the ticker by another company.  A record without a usable date is then dropped too (counted).
  * A record's ``symbol`` (and a payload's top-level ``symbol``) that names the old ticker is rewritten to the new one.
  * An EMPTY-list sentinel (``[]`` = checked, no data) is a payload with no record.  Nothing is written when the merge adds no
    record to the new file; a new file is never created holding only a sentinel (it would claim the new ticker was checked).
  * IDENTITY (``cik_identity``): the CIKs named by the two tickers' statements (``cik``) and insider filings (``companyCik``) must
    intersect when both sides name one; disjoint CIK sets refuse the pair (``fmp_cik_mismatch``: one ticker's FMP data is another
    company's, e.g. a successor ticker FMP still serves for an older issuer).
  * A per-symbol file of a namespace this module does not know REFUSES the pair (``fmp_unknown_namespace``): a new family must be
    given its key here before a merge may skip or mangle it.  ``NOT_PER_SYMBOL`` lists the families keyed by something else.

KNOWN GAP (listed in the plan): the market-wide congress feeds (``congress_{house,senate}_latest__ALL*``) keep the old ticker on
trades disclosed before the rename; they are not rewritten here.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

#: namespace -> (date fields tried in order, key fields; None = the whole record minus ``symbol``)
LIST_NAMESPACES: Dict[str, Tuple[Tuple[str, ...], Optional[Tuple[str, ...]]]] = {
    "income_statement_annual": (("date",), ("date",)),
    "balance_sheet_annual": (("date",), ("date",)),
    "cashflow_statement_annual": (("date",), ("date",)),
    "earnings_estimates_quarterly": (("date",), ("date",)),
    "grades_historical": (("date",), ("date",)),
    "past_earnings_quarterly": (("date",), ("date",)),
    "historical_price_full": (("date",), ("date",)),
    "analyst_grades": (("date",), None),
    "price_target": (("publishedDate",), None),
    "insider_v2": (("transactionDate", "filingDate"), None),
    "insider": (("transactionDate", "filingDate"), None),
    "congress_house_trades": (("transactionDate", "disclosureDate"), None),
    "congress_senate_trades": (("transactionDate", "disclosureDate"), None),
}
#: ``{"symbol": S, "historical": [{"date": ...}, ...]}`` payloads, keyed by date
HISTORICAL_NAMESPACES = ("mc_stock_split", "mc_stock_dividend")
AV_NAMESPACE = "av_eps_consensus"
#: fmp_history families whose ``__<suffix>`` is NOT a ticker (a trader, a parameter set, ALL)
NOT_PER_SYMBOL = ("congress_trader_history", "congress_trader_roster", "congress_confidence_scores", "congress_skill_scores",
                  "congress_house_latest", "congress_senate_latest", "congress_scalper_scores", "handler_all")
CIK_NAMESPACES = {"income_statement_annual": "cik", "balance_sheet_annual": "cik", "cashflow_statement_annual": "cik",
                  "insider_v2": "companyCik", "insider": "companyCik"}
FUND_PARQUET_KINDS = {"shares": "outstanding", "float": "float_shares", "market_cap": "market_cap"}


class MergeRefusal(RuntimeError):
    """The fundamentals of a pair cannot be merged without a guess (unknown family, schema change)."""


def _day(rec: Mapping[str, Any], fields: Sequence[str]) -> Optional[str]:
    for f in fields:
        v = rec.get(f)
        if v:
            s = str(v)[:10]
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                return s
    return None


def _in_bounds(day: Optional[str], bounds: Tuple[Optional[str], Optional[str]]) -> bool:
    lo, hi = bounds
    if lo is None and hi is None:
        return True
    if day is None:
        return False
    return (lo is None or day >= lo) and (hi is None or day < hi)


def _key(rec: Mapping[str, Any], key_fields: Optional[Sequence[str]]) -> str:
    if key_fields is not None:
        return json.dumps([rec.get(k) for k in key_fields], default=str)
    return json.dumps({k: v for k, v in rec.items() if k != "symbol"}, sort_keys=True, default=str)


def _strip(rec: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in rec.items() if k != "symbol"}


def merge_records(old: Sequence[Mapping[str, Any]], new: Sequence[Mapping[str, Any]], *, date_fields: Sequence[str],
                  key_fields: Optional[Sequence[str]], bounds: Tuple[Optional[str], Optional[str]], old_symbol: str,
                  new_symbol: str) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """New records first (unchanged), then the old records whose key the new side lacks and whose date lies in ``bounds``; the
    result sorted like the new side (descending when its first date is later than its last, the vendor's usual order; the old
    side decides when the new one holds fewer than two records).
    Returns (records, counts {added, conflicts, out_of_bounds})."""
    new_l = [dict(r) for r in new if isinstance(r, Mapping)]
    have = {}
    for r in new_l:
        have.setdefault(_key(r, key_fields), r)
    added, conflicts, oob = [], 0, 0
    for r in old:
        if not isinstance(r, Mapping):
            continue
        k = _key(r, key_fields)
        if k in have:
            if _strip(have[k]) != _strip(r):
                conflicts += 1
            continue
        if not _in_bounds(_day(r, date_fields), bounds):
            oob += 1
            continue
        rr = dict(r)
        if rr.get("symbol") == old_symbol:
            rr["symbol"] = new_symbol
        added.append(rr)
        have[k] = rr
    merged = new_l + added
    ref = new_l if len(new_l) > 1 else [r for r in old if isinstance(r, Mapping)]
    days = [_day(r, date_fields) or "" for r in ref]
    desc = len(days) > 1 and days[0] > days[-1]
    merged.sort(key=lambda r: _day(r, date_fields) or "", reverse=desc)
    return merged, {"added": len(added), "conflicts": conflicts, "out_of_bounds": oob}


def merge_payload(namespace: str, old: Any, new: Any, *, bounds: Tuple[Optional[str], Optional[str]], old_symbol: str,
                  new_symbol: str) -> Tuple[Any, Dict[str, int]]:
    """The new ticker's merged payload of one namespace (``new`` None = no file) and the counts.  Raises MergeRefusal on a
    namespace or payload shape this module does not know."""
    kw = dict(bounds=bounds, old_symbol=old_symbol, new_symbol=new_symbol)
    if namespace in LIST_NAMESPACES:
        if not isinstance(old, list) or not (new is None or isinstance(new, list)):
            raise MergeRefusal(f"{namespace}: expected list payloads, got {type(old).__name__} / {type(new).__name__}")
        dates, keys = LIST_NAMESPACES[namespace]
        return merge_records(old, new or [], date_fields=dates, key_fields=keys, **kw)
    if namespace in HISTORICAL_NAMESPACES:
        if old == [] or (isinstance(old, dict) and not old.get("historical")):
            return new, {"added": 0, "conflicts": 0, "out_of_bounds": 0}
        if not isinstance(old, dict) or not (new is None or new == [] or isinstance(new, dict)):
            raise MergeRefusal(f"{namespace}: expected {{symbol, historical}} payloads")
        base = dict(new) if isinstance(new, dict) else {}
        recs, c = merge_records(old.get("historical") or [], base.get("historical") or [], date_fields=("date",), key_fields=("date",), **kw)
        base.update(symbol=new_symbol, historical=recs)
        for k, v in old.items():
            base.setdefault(k, v)
        return base, c
    if namespace == AV_NAMESPACE:
        if old == [] or old is None:
            return new, {"added": 0, "conflicts": 0, "out_of_bounds": 0}
        if not isinstance(old, dict) or not (new is None or new == [] or isinstance(new, dict)):
            raise MergeRefusal(f"{namespace}: expected {{fetched_on, estimates, earnings}} payloads")
        base = json.loads(json.dumps(new)) if isinstance(new, dict) else {"fetched_on": old.get("fetched_on")}
        total = {"added": 0, "conflicts": 0, "out_of_bounds": 0}
        for part, lists in (("estimates", (("estimates", ("date",), ("date", "horizon")),)),
                            ("earnings", (("annualEarnings", ("fiscalDateEnding",), ("fiscalDateEnding",)),
                                          ("quarterlyEarnings", ("fiscalDateEnding",), ("fiscalDateEnding",))))):
            o_part = old.get(part) if isinstance(old.get(part), dict) else {}
            n_part = base.get(part) if isinstance(base.get(part), dict) else {}
            if not o_part and not n_part:
                continue
            for name, dfields, kfields in lists:
                recs, c = merge_records(o_part.get(name) or [], n_part.get(name) or [], date_fields=dfields, key_fields=kfields, **kw)
                n_part[name] = recs
                for k in total:
                    total[k] += c[k]
            n_part["symbol"] = new_symbol
            base[part] = n_part
        return base, total
    raise MergeRefusal(f"fmp_history namespace {namespace!r} has no merge rule (add it to rename_merge_fmp)")


def _norm_cik(v: Any) -> Optional[str]:
    s = str(v or "").strip().lstrip("0")
    return s or None


def payload_ciks(namespace: str, payload: Any) -> set:
    field = CIK_NAMESPACES.get(namespace)
    if field is None or not isinstance(payload, list):
        return set()
    return {c for c in (_norm_cik(r.get(field)) for r in payload if isinstance(r, Mapping)) if c}


def cik_identity(old_ciks: set, new_ciks: set) -> Optional[str]:
    """None when the tickers may be one company, else the refusal reason (both name CIKs and none is shared)."""
    if old_ciks and new_ciks and not (old_ciks & new_ciks):
        return f"FMP CIKs differ: old {sorted(old_ciks)} vs new {sorted(new_ciks)}"
    return None


def namespaces_of(fmp_dir: str, symbol: str, listing: Optional[Iterable[str]] = None) -> List[str]:
    """The fmp_history families holding a ``<family>__<SYMBOL>.json`` file (``listing``: the directory's names, to scan once)."""
    suffix = f"__{symbol.upper()}.json"
    names = listing if listing is not None else os.listdir(fmp_dir)
    return sorted(n[: -len(suffix)] for n in names if n.endswith(suffix) and not n.startswith(NOT_PER_SYMBOL))


def known_namespace(ns: str) -> bool:
    return ns in LIST_NAMESPACES or ns in HISTORICAL_NAMESPACES or ns == AV_NAMESPACE


def _read_json(path: str) -> Any:
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def judge_fmp(fmp_dir: str, old: str, new: str, listing: Optional[Iterable[str]] = None) -> Optional[Tuple[str, str]]:
    """(verdict, reason) when the pair's fundamentals refuse the merge, else None."""
    names = list(listing) if listing is not None else os.listdir(fmp_dir)
    olds, news = namespaces_of(fmp_dir, old, names), namespaces_of(fmp_dir, new, names)
    unknown = sorted({ns for ns in olds + news if not known_namespace(ns)})
    if unknown:
        return "fmp_unknown_namespace", f"fmp_history families without a merge rule: {unknown}"
    oc, nc = set(), set()
    for ns in CIK_NAMESPACES:
        oc |= payload_ciks(ns, _read_json(os.path.join(fmp_dir, f"{ns}__{old}.json")))
        nc |= payload_ciks(ns, _read_json(os.path.join(fmp_dir, f"{ns}__{new}.json")))
    why = cik_identity(oc, nc)
    return ("fmp_cik_mismatch", why) if why else None


def _has_records(namespace: str, payload: Any) -> bool:
    if payload is None or payload == []:
        return False
    if namespace in HISTORICAL_NAMESPACES:
        return bool(isinstance(payload, dict) and payload.get("historical"))
    if namespace == AV_NAMESPACE:
        return isinstance(payload, dict) and any(isinstance(payload.get(p), dict) and any(
            isinstance(v, list) and v for v in payload[p].values()) for p in ("estimates", "earnings"))
    return bool(payload)


def merge_fmp_history(fmp_dir: str, old: str, new: str, bounds: Tuple[Optional[str], Optional[str]], write: Callable[[str, Any], None],
                      listing: Optional[Iterable[str]] = None) -> Dict[str, Dict[str, int]]:
    """Merge every per-symbol family of ``old`` into ``new``; ``write(name, payload)`` receives each CHANGED new file (``name`` =
    ``<family>__<NEW>.json``).  Returns per family the counts plus ``written`` (0/1)."""
    names = list(listing) if listing is not None else os.listdir(fmp_dir)
    report: Dict[str, Dict[str, int]] = {}
    for ns in namespaces_of(fmp_dir, old, names):
        o = _read_json(os.path.join(fmp_dir, f"{ns}__{old}.json"))
        n = _read_json(os.path.join(fmp_dir, f"{ns}__{new}.json"))
        merged, c = merge_payload(ns, o, n, bounds=bounds, old_symbol=old, new_symbol=new)
        c = dict(c, written=0)
        if c["added"] and _has_records(ns, merged):
            write(f"{ns}__{new}.json", merged)
            c["written"] = 1
        report[ns] = c
    return report


# ------------------------------------------------------------------------------------------ screener fundamentals
def merge_frame(old: pd.DataFrame, new: Optional[pd.DataFrame], bounds: Tuple[Optional[str], Optional[str]]) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """Union of two date-keyed frames (``date`` column, YYYY-MM-DD strings), the new rows win, old rows only inside ``bounds``; the
    row order follows the new frame (ascending / descending)."""
    if new is not None and list(new.columns) != list(old.columns):
        raise MergeRefusal(f"screener fundamentals columns differ: old {list(old.columns)} vs new {list(new.columns)}")
    nd = set(new["date"].astype(str).str[:10]) if new is not None else set()
    od = old["date"].astype(str).str[:10]
    ok = od.map(lambda d: _in_bounds(d, bounds))
    add = old[(~od.isin(nd)) & ok]
    counts = {"added": int(len(add)), "out_of_bounds": int((~ok & ~od.isin(nd)).sum()), "conflicts": 0}
    ref = new if new is not None and len(new) > 1 else old
    desc = len(ref) > 1 and str(ref["date"].iloc[0]) > str(ref["date"].iloc[-1])
    parts = [p for p in (new, add) if p is not None and len(p)]
    out = pd.concat(parts, ignore_index=True) if parts else old.iloc[0:0]
    out = out.sort_values("date", ascending=not desc, kind="stable").reset_index(drop=True)
    return out, counts


def merge_screener_fundamentals(fund_dir: str, old: str, new: str, bounds: Tuple[Optional[str], Optional[str]],
                                write_bytes: Callable[[str, bytes], None]) -> Dict[str, Dict[str, int]]:
    """shares / float / market_cap parquet (+ their ``.meta.json``, the new one's kept, ``n`` updated) and the splits JSON of
    ``old`` merged into ``new``; ``write_bytes(relpath, data)`` receives each changed file (relpath under screener_fundamentals)."""
    import io
    report: Dict[str, Dict[str, int]] = {}
    for kind in FUND_PARQUET_KINDS:
        po, pn = os.path.join(fund_dir, kind, f"{old}.parquet"), os.path.join(fund_dir, kind, f"{new}.parquet")
        if not os.path.isfile(po):
            continue
        o = pd.read_parquet(po)
        n = pd.read_parquet(pn) if os.path.isfile(pn) else None
        if o.empty:
            report[kind] = {"added": 0, "out_of_bounds": 0, "conflicts": 0, "written": 0}
            continue
        merged, c = merge_frame(o, n, bounds)
        c["written"] = 0
        if c["added"]:
            buf = io.BytesIO()
            merged.to_parquet(buf, index=False)
            write_bytes(os.path.join(kind, f"{new}.parquet"), buf.getvalue())
            meta = _read_json(pn + ".meta.json") if n is not None else _read_json(po + ".meta.json")
            meta = dict(meta or {})
            if "n" in meta:
                meta["n"] = int(len(merged))
            meta["renamed_from"] = old
            write_bytes(os.path.join(kind, f"{new}.parquet.meta.json"), json.dumps(meta).encode("utf-8"))
            c["written"] = 1
        report[kind] = c
    so, sn = os.path.join(fund_dir, "splits", f"{old}.json"), os.path.join(fund_dir, "splits", f"{new}.json")
    o = _read_json(so)
    if isinstance(o, dict) and o.get("historical"):
        n = _read_json(sn)
        merged, c = merge_payload("mc_stock_split", o, n if isinstance(n, dict) else None, bounds=bounds, old_symbol=old, new_symbol=new)
        c = dict(c, written=0)
        if c["added"]:
            write_bytes(os.path.join("splits", f"{new}.json"), json.dumps(merged).encode("utf-8"))
            c["written"] = 1
        report["splits"] = c
    return report

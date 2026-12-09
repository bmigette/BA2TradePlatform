"""I/O of the single-ticker merge: ``plan`` (verdicts + the merged layout into an OUTPUT dir + a report), ``apply`` (install an
overlay into a cache) and ``check`` (re-verify an installed merge).  Rules: ``renames.py`` (OHLCV, table) and
``ba2_providers.rename_merge_fmp`` (fundamentals).  CLI: ``tools/merge_renames.py``.  Design: docs/plans/2026-12-09-single-ticker-renames.md.

OVERLAY LAYOUT (``plan --out OUT``; nothing under the cache is written by ``plan``)
  OUT/AlpacaHistoryOHLCVProvider/<NEW>_1d.parquet, <NEW>_5min.parquet   merged files of ``merge_prepend`` / ``concat`` pairs
  OUT/fmp_history/<family>__<NEW>.json                                  merged fundamentals (only files the merge changes)
  OUT/screener_fundamentals/{shares,float,market_cap}/<NEW>.parquet(.meta.json), splits/<NEW>.json
  OUT/AlpacaHistoryOHLCVProvider/_meta/rename_table.json                the table (written LAST): verdicts, bounds, the overlay files
                                                                        with their sha256, the old OHLCV files ``apply`` moves out, and
                                                                        the stat token of every cache file the plan read
  OUT/rename_report.json, OUT/rename_report.csv                         counts, per-pair rows, unacknowledged refusals, review notes
APPLY copies the overlay files into the cache (atomic, the table last), and MOVES every old ticker's ``<OLD>_1d/_5min.parquet`` to
``<cache>/AlpacaHistoryOHLCVProvider/_meta/renamed_out/<run_id>/`` (reversible; the old fundamentals files stay: no universe lists
the old ticker any more).  It REFUSES when a refused candidate lacks a reviewed ``rename_decisions.json`` entry, or when any cache
file the plan read changed since (re-run ``plan``).  CHECK fails when an installed file no longer has its recorded sha256 (a later
prewarm / fetch overwrote a merged file: re-run plan + apply) or a moved old file is back.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
from collections import Counter
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ba2_providers import rename_merge_fmp as fm
from ba2_providers.ohlcv.alpaca_history import renames as rn
from ba2_providers.ohlcv.alpaca_history.build import parquet_bytes
from ba2_providers.ohlcv.alpaca_history.split_build import atomic_write, sha256_files
from ba2_providers.ohlcv.alpaca_history.split_table import corporate_action_paths, read_corporate_actions

REPORT_COLUMNS = ["old", "new", "process_date", "verdict", "cusip_changed", "old_first", "old_last", "new_first", "new_last",
                  "common_1d", "common_5min", "prepended_1d", "fmp_files_written", "fund_files_written", "fmp_records_added",
                  "fmp_conflicts", "bounds_lower", "bounds_upper", "reason"]


class _SkipFundamentals(Exception):
    """A reviewed ``accept_prices_skip_fundamentals`` decision: the pair merges its prices only."""


def _stat(path: str) -> Optional[str]:
    try:
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return None


def _read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _panel_entries(path: Optional[str]) -> List[Dict[str, Any]]:
    if path is None:
        from ba2_providers.screener.live_sim_build import EXCLUSIONS_PATH
        path = EXCLUSIONS_PATH
    return _read_json(path)["entries"] if os.path.isfile(path) else []


def plan(cache_root: str, daily_store: str, out: str, *, decisions_path: Optional[str] = None,
         exclusions_path: Optional[str] = None, universe_files: Sequence[str] = (),
         log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Judge every candidate against the built cache under ``cache_root`` and write the merged layout + report into ``out``
    (must not be inside the cache).  Returns the report dict; ``report["unacknowledged"]`` non-empty = ``apply`` would refuse."""
    hist = os.path.join(cache_root, rn.HISTORY_DIRNAME)
    meta = os.path.join(hist, "_meta")
    out_abs, cache_abs = os.path.abspath(out), os.path.abspath(cache_root)
    if os.path.commonpath([out_abs, cache_abs]) == cache_abs:
        raise rn.RenameError(f"--out {out} lies inside the cache {cache_root}: plan never writes into a cache (use apply)")
    if os.path.isdir(out) and os.listdir(out):
        raise rn.RenameError(f"--out {out} is not empty: give a new directory")
    st_path = os.path.join(meta, "split_table.json")
    split_table = _read_json(st_path)
    manifest = _read_json(os.path.join(meta, "build_manifest.json"))
    succ = rn.read_rename_successors(meta)
    ids = {r["run_id"] for r in succ}
    if ids and ids != {split_table["run_id"]}:
        raise rn.RenameError(f"rename_successors.csv run_id {sorted(ids)} != split table {split_table['run_id']}: rerun split-table")
    if manifest["split_table"]["run_id"] != split_table["run_id"]:
        raise rn.RenameError(f"the built cache comes from split table {manifest['split_table']['run_id']}, not {split_table['run_id']}: rebuild")
    actions = read_corporate_actions(daily_store)
    links = rn.name_change_links(actions)
    reused = rn.read_reused(meta)
    log(f"renames: judging {len(succ)} candidates of {meta}/rename_successors.csv")
    verdicts = rn.judge_all(hist, actions, split_table, log=log)

    fmp_dir = os.path.join(cache_root, "fmp_history")
    fund_dir = os.path.join(cache_root, "screener_fundamentals")
    fmp_listing = os.listdir(fmp_dir) if os.path.isdir(fmp_dir) else []
    decisions = rn.load_decisions(decisions_path)
    for v in verdicts:
        if v["verdict"] in rn.ACCEPTED:
            bad = fm.judge_fmp(fmp_dir, v["old"], v["new"], fmp_listing) if fmp_listing else None
            if not bad:
                continue
            e = rn.reviewed_decision(decisions, v["old"], v["new"], bad[0])
            if e is not None and e["decision"] == rn.SKIP_FUNDAMENTALS:
                v.update(fundamentals_merge="skipped", fundamentals_reason=f"{bad[0]}: {bad[1]}; reviewed: {e['reason']} ({e['reviewed_by']})")
                log(f"renames: {v['old']} -> {v['new']}: {v['verdict']}, fundamentals NOT merged ({bad[0]}, reviewed decision)")
                continue
            v.update(verdict=bad[0], reason=bad[1])
            log(f"renames: {v['old']} -> {v['new']}: {bad[0]} ({bad[1]})")

    os.makedirs(out, exist_ok=True)
    files: Dict[str, str] = {}
    read_tokens: Dict[str, Optional[str]] = {}

    def put(rel: str, data: bytes) -> None:
        atomic_write(os.path.join(out, rel), data)
        files[rel.replace(os.sep, "/")] = hashlib.sha256(data).hexdigest()

    split_events = lambda s: ([(d, float(f)) for d, f in split_table["splits"].get(s, [])],          # noqa: E731
                              [(d, float(f)) for d, f in split_table["spinoffs"].get(s, [])])
    accepted, moved = [], []
    for v in verdicts:
        if v["verdict"] not in rn.ACCEPTED:
            continue
        old, new = v["old"], v["new"]
        staged: Dict[str, bytes] = {}           # a pair's files are written only when its whole merge succeeded

        def stage(rel: str, data: bytes) -> None:
            staged[rel] = data

        tokens: Dict[str, Optional[str]] = {}
        for name in (f"{old}_1d.parquet", f"{old}_5min.parquet", f"{new}_1d.parquet", f"{new}_5min.parquet"):
            tokens[f"{rn.HISTORY_DIRNAME}/{name}"] = _stat(os.path.join(hist, name))
        pair_moved = []
        for interval in ("1d", "5min"):
            mf = rn.merged_frames(v["verdict"], rn.read_frame(hist, old, interval), rn.read_frame(hist, new, interval),
                                  split_events(old), split_events(new), interval)
            if mf is not None:
                stage(f"{rn.HISTORY_DIRNAME}/{new}_{interval}.parquet", parquet_bytes(mf))
                v[f"merged_{interval}_bars"] = int(len(mf))
            if os.path.isfile(os.path.join(hist, f"{old}_{interval}.parquet")):
                pair_moved.append(f"{rn.HISTORY_DIRNAME}/{old}_{interval}.parquet")
        lower, upper = rn.old_ticker_bounds(old, v, links, reused)
        v["bounds"] = [lower, upper]
        for ns in fm.namespaces_of(fmp_dir, old, fmp_listing) + fm.namespaces_of(fmp_dir, new, fmp_listing):
            for s in (old, new):
                tokens[f"fmp_history/{ns}__{s}.json"] = _stat(os.path.join(fmp_dir, f"{ns}__{s}.json"))
        for kind in list(fm.FUND_PARQUET_KINDS) + ["splits"]:
            ext = ".json" if kind == "splits" else ".parquet"
            for s in (old, new):
                tokens[f"screener_fundamentals/{kind}/{s}{ext}"] = _stat(os.path.join(fund_dir, kind, f"{s}{ext}"))
        try:
            if v.get("fundamentals_merge") == "skipped":
                raise _SkipFundamentals()
            v["fmp"] = fm.merge_fmp_history(fmp_dir, old, new, (lower, upper),
                                            lambda name, payload: stage(f"fmp_history/{name}", json.dumps(payload).encode("utf-8")),
                                            fmp_listing) if fmp_listing else {}
            v["fundamentals"] = fm.merge_screener_fundamentals(fund_dir, old, new, (lower, upper),
                                                               lambda rel, data: stage(f"screener_fundamentals/{rel}", data)) if os.path.isdir(fund_dir) else {}
        except _SkipFundamentals:
            v["fmp"], v["fundamentals"] = {}, {}
        except fm.MergeRefusal as e:
            v.update(verdict="fmp_merge_refused", reason=str(e))
            log(f"renames: {old} -> {new}: fmp_merge_refused ({e})")
            continue
        for rel, data in staged.items():
            put(rel, data)
        read_tokens.update(tokens)
        moved.extend(pair_moved)
        accepted.append(v)

    problems = rn.unacknowledged(verdicts, decisions)
    old_map = {v["old"]: v["new"] for v in accepted}
    review: List[str] = []
    for e in _panel_entries(exclusions_path):
        s = str(e["symbol"]).upper()
        if s in old_map:
            review.append(f"panel_exclusions.json entry {s} ({e.get('kind', 'exclude')}) names an old ticker renamed to {old_map[s]}: "
                          f"move it to {old_map[s]} or remove it (the panel build refuses it once the table is installed)")
    universe_notes: Dict[str, Any] = {}
    for uf in universe_files:
        with open(uf, encoding="utf-8-sig") as f:
            syms = {t.strip().upper() for line in f for t in line.split() if t.strip() and not t.startswith("#")}
        both = sorted(o for o, n in old_map.items() if o in syms and n in syms)
        only_old = sorted(o for o, n in old_map.items() if o in syms and n not in syms)
        universe_notes[uf] = {"old_and_new": both, "old_only": only_old}
        for o in only_old:
            review.append(f"{uf} lists {o} but not its new ticker {old_map[o]}: the company leaves that universe unless {old_map[o]} is added")

    run_id = f"{rn.now_utc().replace('-', '').replace(':', '')}-{split_table['run_id'][-8:]}"
    table = {
        "format": rn.TABLE_FORMAT, "run_id": run_id, "created_at": rn.now_utc(),
        "rule": "one ticker per company (owner 2026-10-21): the old ticker of each accepted rename leaves the universe; the new ticker "
                "carries the merged history (docs/plans/2026-12-09-single-ticker-renames.md)",
        "inputs": {"split_table_run_id": split_table["run_id"], "split_table_sha256": rn.sha256_file(st_path),
                   "rename_successors_sha256": rn.sha256_file(os.path.join(meta, rn.RENAME_SUCCESSORS_NAME)),
                   "build_built_at": manifest.get("built_at"), "corporate_actions_sha256": sha256_files(corporate_action_paths(daily_store)),
                   "decisions_sha256": rn.sha256_file(decisions_path or rn.DECISIONS_PATH) if os.path.isfile(decisions_path or rn.DECISIONS_PATH) else None},
        "renames": [{k: v.get(k) for k in ("old", "new", "process_date", "verdict", "reason", "cusip_changed", "old_first", "old_last",
                                            "new_first", "new_last", "bounds", "links", "fundamentals_merge", "fundamentals_reason")}
                    for v in accepted],
        "not_merged": [{k: v.get(k) for k in ("old", "new", "process_date", "verdict", "reason", "cusip_changed")} for v in verdicts
                       if v["verdict"] not in rn.ACCEPTED],
        "files": dict(sorted(files.items())), "move_out": sorted(moved), "read_tokens": dict(sorted(read_tokens.items())),
    }
    counts = Counter(v["verdict"] for v in verdicts)
    rows = []
    for v in verdicts:
        fmp = v.get("fmp") or {}
        fund = v.get("fundamentals") or {}
        rows.append({"old": v["old"], "new": v["new"], "process_date": v.get("process_date"), "verdict": v["verdict"],
                     "cusip_changed": v.get("cusip_changed"), "old_first": v.get("old_first"), "old_last": v.get("old_last"),
                     "new_first": v.get("new_first"), "new_last": v.get("new_last"),
                     "common_1d": (v.get("overlap_1d") or {}).get("common"), "common_5min": (v.get("overlap_5min") or {}).get("common"),
                     "prepended_1d": v.get("prepended_1d"), "fmp_files_written": sum(c["written"] for c in fmp.values()) if fmp else None,
                     "fund_files_written": sum(c["written"] for c in fund.values()) if fund else None,
                     "fmp_records_added": sum(c["added"] for c in fmp.values()) if fmp else None,
                     "fmp_conflicts": sum(c["conflicts"] for c in fmp.values()) if fmp else None,
                     "bounds_lower": (v.get("bounds") or [None, None])[0], "bounds_upper": (v.get("bounds") or [None, None])[1],
                     "reason": v["reason"]})
    report = {"run_id": run_id, "cache": cache_root, "out": out, "candidates": len(verdicts), "verdicts": dict(sorted(counts.items())),
              "accepted": len(accepted), "old_tickers_dropped": sorted(old_map), "old_ohlcv_files_moved_out": len(moved),
              "overlay_files": len(files),
              "ohlcv_files_merged": sum(1 for k in files if k.startswith(rn.HISTORY_DIRNAME)),
              "fmp_files_merged": sum(1 for k in files if k.startswith("fmp_history/")),
              "fmp_records_added": sum(r["fmp_records_added"] or 0 for r in rows),
              "fundamentals_files_merged": sum(1 for k in files if k.startswith("screener_fundamentals/") and not k.endswith(".meta.json")),
              "unacknowledged": problems, "review": review, "universe_files": universe_notes, "pairs": verdicts}
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REPORT_COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    atomic_write(os.path.join(out, "rename_report.csv"), buf.getvalue().encode("utf-8"))
    atomic_write(os.path.join(out, "rename_report.json"), json.dumps(report, indent=1, default=str).encode("utf-8"))
    atomic_write(os.path.join(out, rn.HISTORY_DIRNAME, "_meta", rn.RENAME_TABLE_NAME), json.dumps(table, indent=1, default=str).encode("utf-8"))
    log(f"renames: {len(verdicts)} candidates: {dict(sorted(counts.items()))}; {len(accepted)} accepted, {len(files)} overlay files, "
        f"{len(moved)} old OHLCV files to move out; {len(problems)} unacknowledged refusals; {len(review)} review notes")
    return report


def apply(overlay: str, cache_root: str, *, decisions_path: Optional[str] = None, log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Install a planned overlay into ``cache_root`` (module docstring).  Returns {copied, moved, table}."""
    tpath = os.path.join(overlay, rn.HISTORY_DIRNAME, "_meta", rn.RENAME_TABLE_NAME)
    table = _read_json(tpath)
    if table.get("format") != rn.TABLE_FORMAT:
        raise rn.RenameError(f"{tpath}: not a rename table of format {rn.TABLE_FORMAT}")
    problems = rn.unacknowledged(table["not_merged"], rn.load_decisions(decisions_path))
    if problems:
        raise rn.RenameError(f"apply REFUSED: {len(problems)} refused rename candidate(s) without a reviewed decision; first: {problems[0]}")
    changed = [rel for rel, tok in table["read_tokens"].items() if _stat(os.path.join(cache_root, rel)) != tok]
    if changed:
        raise rn.RenameError(f"apply REFUSED: {len(changed)} cache file(s) changed since the plan (first {changed[0]}): re-run plan")
    for rel, sha in table["files"].items():
        src = os.path.join(overlay, rel)
        if rn.sha256_file(src) != sha:
            raise rn.RenameError(f"overlay file {src} does not match the table's sha256: re-run plan")
    for rel in table["files"]:
        with open(os.path.join(overlay, rel), "rb") as f:
            atomic_write(os.path.join(cache_root, rel), f.read())
    dest = os.path.join(cache_root, rn.HISTORY_DIRNAME, "_meta", "renamed_out", table["run_id"])
    moved = 0
    for rel in table["move_out"]:
        src = os.path.join(cache_root, rel)
        if os.path.isfile(src):
            os.makedirs(dest, exist_ok=True)
            shutil.move(src, os.path.join(dest, os.path.basename(rel)))
            moved += 1
    with open(tpath, "rb") as f:
        atomic_write(rn.table_path(cache_root), f.read())
    log(f"renames: applied {table['run_id']}: {len(table['files'])} files installed, {moved} old OHLCV files moved to {dest}")
    return {"copied": len(table["files"]), "moved": moved, "table": rn.table_path(cache_root)}


def check(cache_root: str) -> List[str]:
    """Problems of the INSTALLED merge (empty = intact): a merged file whose sha256 changed, a moved old file that is back."""
    table = rn.load_rename_table(cache_root)
    if table is None:
        return [f"no rename table at {rn.table_path(cache_root)}"]
    out = []
    for rel, sha in table["files"].items():
        p = os.path.join(cache_root, rel)
        if not os.path.isfile(p):
            out.append(f"{rel}: missing")
        elif rn.sha256_file(p) != sha:
            out.append(f"{rel}: changed since the merge (a later fetch overwrote it): re-run plan + apply")
    for rel in table["move_out"]:
        if os.path.isfile(os.path.join(cache_root, rel)):
            out.append(f"{rel}: the old ticker's file is back (a rebuild wrote it): re-run plan + apply")
    return out

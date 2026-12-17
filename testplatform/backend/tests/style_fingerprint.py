"""Fingerprint of a built style: the exact rules and gene space it produces (helper for the
mandatory-exit tests; ``tests/fixtures/style_fingerprints.json`` was generated from the code
BEFORE the mandatory-exit capability existed, so a match proves an existing style is unchanged)."""
from __future__ import annotations

import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "testplatform"))

import ba2test_launcher as L  # noqa: E402


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def build(path: str, style: str):
    """-> (strategy, space) for the style, exactly as an O_STYLE optimize job builds them."""
    from app.services.strategy_param_space import collect_param_space

    L._STYLE_ACTIVE = L._load_style_spec(path, style)
    spec = L._EXPERT_OPT["DeterministicScorer"]
    cfg = L._pin_style_dead_genes("O_STYLE", {
        **spec["expert_params"], **L._rm_opt_for("O_STYLE"),
        **{f"schedule:{k}": v for k, v in L._SCHEDULE_DAY_OPT.items()}})
    strat = L._build_strategy("O_STYLE", "t", "DeterministicScorer")
    model = {k: v for k, v in cfg.items() if not k.startswith("schedule:")}
    sched = {k[9:]: v for k, v in cfg.items() if k.startswith("schedule:")}
    return strat, collect_param_space(strat, expert_cfg=model, schedule_cfg=sched)


def fingerprint(path: str, style: str) -> dict:
    try:
        strat, space = build(path, style)
        return {"entry_rules": _sha(strat.entry_rules), "exit_rules": _sha(strat.exit_rules),
                "id_maps": _sha(strat.style_id_maps), "space": _sha(space), "n_genes": len(space)}
    finally:
        L._STYLE_ACTIVE = None

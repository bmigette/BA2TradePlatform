"""``ba2-test multi-expert run --spec spec.json --out report.json`` (plan Task 16).

The CLI only reads the spec, calls ``multi_expert.run_multi_expert`` and writes the report; the run itself is
covered by ``tests/backtest/test_multi_expert_report.py``. Here ``run_multi_expert`` is stubbed.

Loaded BY FILE PATH (not ``import ba2test_launcher``): the shared venv's editable finder maps that name to the MAIN
checkout (see test_launcher_exclude_symbols.py). ``main`` runs ``_enter_backend``, which chdirs and re-points the
ba2_common DB, so both are restored after each call (as test_launcher_options_store.py does).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # testplatform/backend
_LAUNCHER = os.path.normpath(os.path.join(_ROOT, "..", "ba2test_launcher.py"))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_spec = importlib.util.spec_from_file_location("ba2test_launcher_multiexpert", _LAUNCHER)
L = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(L)


def _main(argv):
    import ba2_common.core.db as bdb

    cwd, db_file = os.getcwd(), bdb._db_file
    try:
        return L.main(list(argv))
    finally:
        os.chdir(cwd)
        bdb._db_file = db_file


def test_multi_expert_run_writes_the_report(tmp_path, monkeypatch):
    from app.services.backtest import multi_expert as M

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"members": []}))
    seen = {}

    def fake(raw, *, db):
        seen["raw"] = raw
        return {"combined": {"total_return": 1.5}, "notes": []}

    monkeypatch.setattr(M, "run_multi_expert", fake)
    out = tmp_path / "report.json"
    assert _main(["multi-expert", "run", "--spec", str(spec), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["combined"]["total_return"] == 1.5
    assert seen["raw"] == {"members": []}


def test_relative_paths_resolve_against_the_callers_directory(tmp_path, monkeypatch):
    """``_enter_backend`` chdirs into backend/; a relative --spec/--out is the user's cwd, not backend/."""
    from app.services.backtest import multi_expert as M

    (tmp_path / "spec.json").write_text("{}")
    monkeypatch.setattr(M, "run_multi_expert", lambda raw, *, db: {"combined": {"total_return": 0.0}})
    monkeypatch.chdir(tmp_path)
    assert _main(["multi-expert", "run", "--spec", "spec.json", "--out", "report.json"]) == 0
    assert (tmp_path / "report.json").exists()


def test_a_refused_spec_exits_2_without_a_report(tmp_path, monkeypatch, capsys):
    from app.services.backtest import multi_expert as M

    def refuse(raw, *, db):
        raise M.MultiExpertRefused("member 1: margin_factor")

    monkeypatch.setattr(M, "run_multi_expert", refuse)
    spec = tmp_path / "spec.json"
    spec.write_text("{}")
    out = tmp_path / "report.json"
    assert _main(["multi-expert", "run", "--spec", str(spec), "--out", str(out)]) == 2
    assert not out.exists()
    assert "REFUSED: member 1: margin_factor" in capsys.readouterr().err

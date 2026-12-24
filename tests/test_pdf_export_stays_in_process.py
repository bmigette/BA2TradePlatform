"""Exporting a PDF must not start a second platform.

``run.cpu_bound`` spawns a process on Windows; the child re-imports ``main.py`` as ``__mp_main__``, whose guard then ran the whole
``initialize_system()`` again (second scheduler and worker queue on the same live DB)."""
import ast
import asyncio
from pathlib import Path

from ba2_trade_platform.ui.components import market_analysis_content as mac

ROOT = Path(__file__).resolve().parents[1]


def test_the_export_runs_in_this_process(monkeypatch):
    calls = []

    async def io_bound(fn, *args):
        calls.append((fn, args))
        return "x.pdf"

    async def cpu_bound(*a, **k):
        raise AssertionError("spawns a process")

    class Note:
        def __init__(self, *a, **k): pass
        def dismiss(self): pass
    monkeypatch.setattr(mac.run, "io_bound", io_bound)
    monkeypatch.setattr(mac.run, "cpu_bound", cpu_bound)
    monkeypatch.setattr(mac.ui, "notification", Note)
    monkeypatch.setattr(mac.ui, "download", lambda p: calls.append(p))
    asyncio.run(mac.export_to_pdf(5))
    assert calls == [(mac.export_market_analysis_pdf, (5,)), "x.pdf"]


def test_a_spawned_child_never_starts_the_platform():
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    guards = [n for n in tree.body if isinstance(n, ast.If) and "__name__" in ast.dump(n.test)]
    assert guards and all("__mp_main__" not in ast.dump(g.test) for g in guards)

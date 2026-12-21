"""The web server keeps LISTENING when accepting one connection fails.

Prod 8081, 2026-12-21: asyncio's Windows proactor closes the LISTENING socket for good when one
AcceptEx completes with an OSError (a phone dropping mid-handshake). The process -- trading jobs
included -- kept running, but the web UI was gone until a restart.
"""
import asyncio
import socket
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows proactor only')

from uvicorn.importer import import_from_string  # noqa: E402

from ba2_trade_platform.ui import resilient_loop  # noqa: E402


class ScriptedProactor(resilient_loop.ResilientIocpProactor):
    """Each base accept returns the next scripted outcome (an exception or a result)."""

    def __init__(self, outcomes):
        super().__init__()
        self.outcomes = list(outcomes)
        self.issued = []

    def _base_accept(self, listener):
        fut = self._loop.create_future()
        self.issued.append(fut)
        outcome = self.outcomes.pop(0)
        if outcome == 'pending':
            return fut
        if isinstance(outcome, BaseException):
            fut.set_exception(outcome)
        else:
            fut.set_result(outcome)
        return fut


def _run(proactor, coro_fn):
    loop = asyncio.ProactorEventLoop(proactor=proactor)
    try:
        return loop.run_until_complete(coro_fn(loop))
    finally:
        loop.close()


def test_a_failed_accept_is_retried_not_propagated(monkeypatch):
    logged = []
    monkeypatch.setattr(resilient_loop.logger, 'error', lambda msg, *a, **k: logged.append(msg))
    listener = socket.socket()
    try:
        proactor = ScriptedProactor([OSError(22, 'netname deleted', None, 64), ('conn', 'addr')])

        async def go(loop):
            return await proactor.accept(listener)

        assert _run(proactor, go) == ('conn', 'addr')
        assert len(proactor.issued) == 2
        assert any('accepting again' in m for m in logged)
    finally:
        listener.close()


def test_cancelling_the_accept_cancels_the_pending_attempt():
    listener = socket.socket()
    try:
        proactor = ScriptedProactor(['pending'])

        async def go(loop):
            outer = proactor.accept(listener)
            await asyncio.sleep(0)
            outer.cancel()
            await asyncio.sleep(0)
            return proactor.issued[0].cancelled()

        assert _run(proactor, go) is True
    finally:
        listener.close()


def test_a_closed_listener_propagates_the_error():
    listener = socket.socket()
    listener.close()
    proactor = ScriptedProactor([OSError(9, 'bad fd')])

    async def go(loop):
        with pytest.raises(OSError):
            await proactor.accept(listener)
        return len(proactor.issued)

    assert _run(proactor, go) == 1


def test_real_server_on_the_resilient_loop_serves_a_connection():
    loop = resilient_loop.new_event_loop()
    assert isinstance(loop._proactor, resilient_loop.ResilientIocpProactor)

    async def go():
        async def handle(reader, writer):
            writer.write(b'ok')
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        data = await reader.read(2)
        writer.close()
        server.close()
        await server.wait_closed()
        return data

    try:
        assert loop.run_until_complete(go()) == b'ok'
    finally:
        loop.close()


def test_uvicorn_resolves_the_loop_setting():
    factory = import_from_string(resilient_loop.UVICORN_LOOP)
    loop = factory()
    try:
        assert isinstance(loop._proactor, resilient_loop.ResilientIocpProactor)
    finally:
        loop.close()


def test_the_app_runs_uvicorn_on_the_resilient_loop():
    from pathlib import Path
    src = (Path(resilient_loop.__file__).parent / 'main.py').read_text(encoding='utf-8')
    assert 'loop=UVICORN_LOOP' in src


def _serve_after_one_failed_accept(proactor_cls):
    """Run a real asyncio server whose FIRST accept fails like a dropped client; then connect.

    Returns (served bytes or None, whether the listening socket is still open).
    """
    class FailFirst(proactor_cls):
        failed = False

        def accept(self, listener):
            if not FailFirst.failed and proactor_cls is asyncio.IocpProactor:
                FailFirst.failed = True
                fut = self._loop.create_future()
                fut.set_exception(OSError(22, 'netname deleted', None, 64))
                return fut
            return super().accept(listener)

        def _base_accept(self, listener):
            if not FailFirst.failed:
                FailFirst.failed = True
                fut = self._loop.create_future()
                fut.set_exception(OSError(22, 'netname deleted', None, 64))
                return fut
            return super()._base_accept(listener)

    loop = asyncio.ProactorEventLoop(proactor=FailFirst())
    loop.set_exception_handler(lambda lp, ctx: None)      # stock loop reports "Accept failed" here

    async def go():
        async def handle(reader, writer):
            writer.write(b'ok')
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        sock = server.sockets[0]
        port = sock.getsockname()[1]
        await asyncio.sleep(0.5)                        # let the failed accept (and any retry) run
        data = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), 2)
            data = await asyncio.wait_for(reader.read(2), 2)
            writer.close()
        except (OSError, asyncio.TimeoutError):
            pass
        listening = sock.fileno() != -1
        server.close()
        return data, listening

    try:
        return loop.run_until_complete(go())
    finally:
        loop.close()


def test_stock_proactor_loses_its_listener_after_one_failed_accept():
    """Control: the stdlib behaviour this module exists for."""
    data, listening = _serve_after_one_failed_accept(asyncio.IocpProactor)
    assert data is None and listening is False


def test_resilient_proactor_keeps_serving_after_one_failed_accept(monkeypatch):
    monkeypatch.setattr(resilient_loop.logger, 'error', lambda *a, **k: None)
    data, listening = _serve_after_one_failed_accept(resilient_loop.ResilientIocpProactor)
    assert data == b'ok' and listening is True

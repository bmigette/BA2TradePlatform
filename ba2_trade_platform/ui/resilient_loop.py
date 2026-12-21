"""Event loop for the web server: keeps LISTENING when accepting one connection fails.

asyncio's Windows proactor (``ProactorEventLoop._start_serving``) treats ANY ``OSError`` raised while
accepting a connection as fatal for the LISTENING socket: it reports "Accept failed on a socket" to
the loop's exception handler (stderr only) and closes the listener. The process keeps running --
scheduler, trading jobs, analyses -- but the web UI is gone until a restart, and nothing in the log
files says why. Prod 8081 hit this on 2026-12-21 (a phone dropping a connection mid-handshake is the
usual trigger: WinError 64 / 10054 / 10057 on the ACCEPTED socket, not on the listener).

``ResilientIocpProactor.accept`` treats such a failure as what it is -- one client connection lost --
logs it as an ERROR in the app log, and issues a new accept on the same listener after a short,
growing delay (as the selector loop does for its accept errors). Only a failure on a listener that
is already closed propagates.

uvicorn picks the loop up via ``loop=UVICORN_LOOP`` in ``ui.run`` (``ba2_trade_platform/ui/main.py``).
"""
import asyncio
import sys

from ..logger import logger

#: uvicorn ``loop`` setting: an import string of a zero-argument loop factory.
UVICORN_LOOP = 'ba2_trade_platform.ui.resilient_loop:new_event_loop'

#: First retry delay after a failed accept, doubled per consecutive failure up to the max (seconds).
ACCEPT_RETRY_DELAY = 0.1
ACCEPT_RETRY_DELAY_MAX = 5.0


if sys.platform == 'win32':
    class ResilientIocpProactor(asyncio.IocpProactor):
        """An IOCP proactor whose ``accept`` survives a failure of the connection being accepted."""

        def _base_accept(self, listener):
            return asyncio.IocpProactor.accept(self, listener)

        def accept(self, listener):
            outer = self._loop.create_future()
            state = {'inner': None, 'failures': 0}

            def attempt():
                if outer.done():
                    return
                try:
                    inner = self._base_accept(listener)
                except OSError as exc:            # the listener itself is unusable
                    outer.set_exception(exc)
                    return
                state['inner'] = inner
                inner.add_done_callback(finished)

            def finished(inner):
                if outer.done():
                    return
                if inner.cancelled():
                    outer.cancel()
                    return
                exc = inner.exception()
                if exc is None:
                    outer.set_result(inner.result())
                    return
                if isinstance(exc, OSError) and listener.fileno() != -1:
                    state['failures'] += 1
                    delay = min(ACCEPT_RETRY_DELAY * 2 ** (state['failures'] - 1), ACCEPT_RETRY_DELAY_MAX)
                    logger.error(f"Web server: accepting a connection failed ({exc!r}); the listening "
                                 f"socket stays open, accepting again in {delay:.1f}s "
                                 f"(consecutive failures: {state['failures']})")
                    self._loop.call_later(delay, attempt)
                    return
                outer.set_exception(exc)

            def outer_done(fut):
                inner = state['inner']
                if fut.cancelled() and inner is not None and not inner.done():
                    inner.cancel()

            outer.add_done_callback(outer_done)
            attempt()
            return outer

    def new_event_loop() -> asyncio.AbstractEventLoop:
        """A proactor event loop (uvicorn's Windows default) with the resilient accept."""
        return asyncio.ProactorEventLoop(proactor=ResilientIocpProactor())

else:
    def new_event_loop() -> asyncio.AbstractEventLoop:
        """Elsewhere uvicorn's plain asyncio loop: the selector loop already retries failed accepts."""
        return asyncio.SelectorEventLoop()

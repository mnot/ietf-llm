"""Stopping the server's in-session gathers when the server stops.

An in-session gather holds a corpus lease and a fleet slot (cloud backend) and runs
in a child process. The worker threads are daemons, so a server that simply exits
leaves the lease and slot held until their TTL and can orphan the child. This module
is where a stopping server hands that work to `gather.runner.shutdown`:

- **HTTP.** uvicorn already handles SIGTERM and SIGINT (it stops accepting, closes
  its connections, runs the app's lifespan shutdown, then re-raises the signal), so
  nothing is registered here: `stop_gathers_on_shutdown` adds the release to that
  lifespan shutdown.
- **stdio.** Nothing handles SIGTERM, which ends the process on the spot, so
  `serve_stdio` registers a handler for it and SIGINT and, whether the client closed
  stdin or signalled, stops the gathers before the process goes.

A signal that arrives while the gathers are being stopped ends the process at once,
as does a second one at any point in stdio: an operator who signals twice means it,
and a release stuck on an object store that has stopped answering must not outlast
the runtime's kill timer. POSIX only; Windows delivers no SIGTERM to a Python
process, so nothing is registered there.

Only a server with gather enabled reaches any of this; one without it is untouched.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncGenerator, Callable, Generator

import anyio

from ..log import LogLevel, Verbosity, log

_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _exit_now(signum: int, _frame: Any = None) -> None:
    os.write(2, b"\nSignalled again while stopping gathers; exiting now.\n")
    os._exit(128 + signum)


def _can_register() -> bool:
    return (
        sys.platform != "win32"
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def _second_signal_exits() -> Generator[None]:
    """Within the block, SIGINT and SIGTERM end the process at once with
    `128 + signum`. A no-op where handlers cannot be registered (Windows, or off
    the main thread)."""
    if not _can_register():
        yield
        return
    previous = {sig: signal.signal(sig, _exit_now) for sig in _SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def stop_gathers() -> None:
    """Cancel the in-session gathers and wait for them to release their lease and
    slot (`gather.runner.shutdown`)."""
    from ..gather import runner  # noqa: PLC0415 -- only a gather-enabled server

    runner.shutdown()


def stop_gathers_on_shutdown(app: Any) -> None:
    """Make `app`'s lifespan shutdown stop the gathers, before the session manager
    and the rest of the app wind down so that a tool call waiting on a gather sees
    it end. uvicorn runs the lifespan shutdown after it has closed its connections
    and before it re-raises the signal, so the release completes before the
    process goes."""
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(scope_app: Any) -> AsyncGenerator[Any]:
        async with inner(scope_app) as state:
            yield state
            # Runs on the event loop's thread, which is the main thread, so the
            # second-signal guard can be registered; the wait itself is off it.
            with _second_signal_exits():
                await anyio.to_thread.run_sync(stop_gathers)

    app.router.lifespan_context = lifespan


def serve_stdio(run: Callable[[], None]) -> None:
    """Run the stdio server `run` so that stopping it stops the gathers.

    Registers a SIGTERM and SIGINT handler first. The handler does not do the work
    itself, since it runs on the main thread between two bytecodes and could land
    inside a lock the release needs: it starts a thread to stop the gathers and
    exit with `128 + signum`, and a second signal exits at once. When `run` returns
    (the client closed stdin) or raises, the gathers are stopped before the process
    goes."""
    stopping = threading.Event()
    stoppers: "list[threading.Thread]" = []

    def stop_and_exit(signum: int) -> None:
        stop_gathers()
        sys.stderr.flush()
        os._exit(128 + signum)

    def on_signal(signum: int, _frame: Any) -> None:
        if stopping.is_set():
            _exit_now(signum)
        stopping.set()
        log(
            f"Received {signal.Signals(signum).name}; stopping gathers.",
            Verbosity.STATUS,
            level=LogLevel.WARN,
        )
        stopper = threading.Thread(
            target=stop_and_exit, args=(signum,), name="gather-shutdown", daemon=True
        )
        stoppers.append(stopper)
        stopper.start()

    if _can_register():
        for sig in _SIGNALS:
            signal.signal(sig, on_signal)
    try:
        run()
    finally:
        if stoppers:
            # A signal is already stopping them, and ends the process when done;
            # returning first would let the interpreter exit under it.
            stoppers[0].join()
        else:
            with _second_signal_exits():
                stop_gathers()

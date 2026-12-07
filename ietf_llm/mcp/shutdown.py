"""Stopping the server's in-session gathers when the server stops.

An in-session gather holds a corpus lease and a fleet slot (cloud backend) and runs
in a child process. The worker threads are daemons, so a server that simply exits
leaves the lease and slot held until their TTL and can orphan the child. This module
is where a stopping server hands that work to `gather.runner.shutdown`:

- **HTTP.** uvicorn already handles SIGTERM and SIGINT (it stops accepting, closes
  its connections, runs the app's lifespan shutdown, then re-raises the signal), so
  no handler is registered for the first signal: `stop_gathers_on_shutdown` adds the
  release to that lifespan shutdown. A second Ctrl-C makes uvicorn skip the lifespan
  shutdown, and uvicorn then re-raises every signal it captured, last first, so a
  SIGTERM-then-SIGINT ends the process with SIGTERM: `_run_http`'s server subclass
  releases at the end of uvicorn's own `shutdown`, before any re-raise.
- **stdio.** Nothing handles SIGTERM, which ends the process on the spot, so
  `serve_stdio` registers a handler for it and SIGINT and, whether the client closed
  stdin or signalled, stops the gathers before the process goes.

While the gathers are being stopped, a SIGINT ends the process at once (someone at a
keyboard who presses Ctrl-C twice wants out) and a SIGTERM is ignored: the sender is
not a person, a supervisor may send it twice a few milliseconds apart, and a client
following the MCP stdio sequence closes stdin and then sends it, so acting on it
would abandon the release the first stop asked for. The runtime's SIGKILL after its
grace period is the backstop. This is the rule the `ietf-llm` CLI follows. On stdio a
signal whose disposition was `SIG_IGN` when the server started is left ignored. Under
HTTP uvicorn replaces both dispositions at startup, so an inherited `SIG_IGN` does not
survive there and the signal rule above always applies.

POSIX only; Windows delivers no SIGTERM to a Python process, so nothing is
registered there. Only a server with gather enabled reaches any of this; one without
it is untouched.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Generator

import anyio

from ..log import LogLevel, _say

_SIGNALS = (signal.SIGINT, signal.SIGTERM)

#: What a hard exit does to the gather children, filled in by `_prepare` so that
#: a gather-off server never imports the gather package for this.
_loaded: Dict[str, Callable[[], None]] = {}


def _prepare() -> None:
    from ..gather import pipeline  # noqa: PLC0415 -- only a gather-enabled server

    _loaded["kill_children"] = pipeline.kill_children


def _note(message: bytes) -> None:
    """Best-effort note from a signal handler: it must not take the lock `log`'s
    stream may be holding, and stderr may be closed."""
    try:
        os.write(2, message)
    except OSError:
        pass


def _again(signum: int, _frame: Any = None) -> None:
    """A signal while the gathers are being stopped: SIGINT ends the process now,
    SIGTERM is noted and ignored."""
    if signum == signal.SIGINT:
        _note(b"\nInterrupted again while stopping gathers; exiting now.\n")
        # `os._exit` skips the `atexit` that would end the children.
        kill = _loaded.get("kill_children")
        if kill is not None:
            kill()
        os._exit(128 + signum)
    _note(b"\nSIGTERM again while stopping gathers; ignored.\n")


def _can_register() -> bool:
    return (
        sys.platform != "win32"
        and threading.current_thread() is threading.main_thread()
    )


def _ignored(sig: int) -> bool:
    return signal.getsignal(sig) is signal.SIG_IGN


@contextmanager
def _while_stopping() -> Generator[None]:
    """Within the block, SIGINT and SIGTERM follow `_again`. A no-op where handlers
    cannot be registered (Windows, or off the main thread)."""
    if not _can_register():
        yield
        return
    _prepare()
    previous: Dict[int, Any] = {}
    for sig in _SIGNALS:
        if not _ignored(sig):
            previous[sig] = signal.signal(sig, _again)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            if handler is not None:  # None: installed from C, cannot be put back
                signal.signal(sig, handler)


def stop_gathers() -> None:
    """Cancel the in-session gathers and wait for them to release their lease and
    slot (`gather.runner.shutdown`)."""
    from ..gather import runner  # noqa: PLC0415 -- only a gather-enabled server

    runner.shutdown()


def stop_gathers_guarded() -> None:
    """`stop_gathers` with the signal rule above in force. Main thread only for the
    rule to apply; a no-op rule elsewhere."""
    with _while_stopping():
        stop_gathers()


async def stop_gathers_in_loop() -> None:
    """`stop_gathers_guarded` for the event loop's thread, which is the main thread
    under uvicorn: the rule is registered there and the wait runs off the loop."""
    with _while_stopping():
        await anyio.to_thread.run_sync(stop_gathers)


def stop_gathers_on_shutdown(app: Any) -> None:
    """Make `app`'s lifespan shutdown stop the gathers, before the session manager
    and the rest of the app wind down so that a tool call waiting on a gather sees
    it end. uvicorn runs the lifespan shutdown after it has closed its connections
    (or given up on them, see `serve.DRAIN_TIMEOUT_S`) and before it re-raises the
    signal, so the release completes before the process goes."""
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(scope_app: Any) -> AsyncGenerator[Any]:
        async with inner(scope_app) as state:
            yield state
            await stop_gathers_in_loop()

    app.router.lifespan_context = lifespan


def _drain(receive: socket.socket) -> None:
    try:
        while receive.recv(4096):
            pass
    except (BlockingIOError, InterruptedError):
        pass


async def _woken_by_signals(main: Callable[[], Awaitable[None]]) -> None:
    """Await `main` with the event loop woken by every signal that has a Python
    handler.

    Python runs a handler only when the main thread next executes bytecode. When the
    C handler runs on another thread, or on the main thread just before it blocks in
    the selector, a loop with nothing due sleeps on and the handler waits for the
    next line on stdin. Bytes on a wakeup fd that the loop watches end that sleep.

    `main` must not add an asyncio signal handler (`loop.add_signal_handler`, anyio's
    `open_signal_receiver`): the loop takes the wakeup fd for it and sets it to -1
    when the handler is removed, which silently undoes this wake."""
    if not _can_register():
        await main()
        return
    loop = asyncio.get_running_loop()
    receive, send = socket.socketpair()
    with receive, send:
        receive.setblocking(False)
        send.setblocking(False)
        previous = signal.set_wakeup_fd(send.fileno(), warn_on_full_buffer=False)
        loop.add_reader(receive.fileno(), _drain, receive)
        try:
            await main()
        finally:
            loop.remove_reader(receive.fileno())
            signal.set_wakeup_fd(previous)


def serve_stdio(main: Callable[[], Awaitable[None]]) -> None:
    """Run the stdio server `main` in an event loop so that stopping it stops the
    gathers.

    Registers a SIGTERM and SIGINT handler first. The handler does not do the work
    itself, since it runs on the main thread between two bytecodes and could land
    inside a lock the release needs: it starts a thread to stop the gathers and
    exit with `128 + signum`. The loop is woken for it (`_woken_by_signals`). When
    `main` returns (the client closed stdin) or raises, the gathers are stopped
    before the process goes."""
    stoppers: "list[threading.Thread]" = []

    def stop_and_exit(signum: int) -> None:
        try:
            from ..gather import runner  # noqa: PLC0415 -- gather-enabled only

            runner.log_quietly(
                f"gather: received {signal.Signals(signum).name}", level=LogLevel.WARN
            )
            stop_gathers()
        finally:
            _say(lambda: None)  # flush before `os._exit` skips the interpreter's
            os._exit(128 + signum)

    def on_signal(signum: int, _frame: Any) -> None:
        if stoppers:
            _again(signum)
            return
        stopper = threading.Thread(
            target=stop_and_exit, args=(signum,), name="gather-shutdown", daemon=True
        )
        stoppers.append(stopper)
        stopper.start()

    if _can_register():
        _prepare()
        for sig in _SIGNALS:
            if not _ignored(sig):
                signal.signal(sig, on_signal)
    try:
        anyio.run(_woken_by_signals, main)
    finally:
        if stoppers:
            # A signal is already stopping them, and ends the process when done;
            # returning first would let the interpreter exit under it.
            stoppers[0].join()
        else:
            stop_gathers_guarded()

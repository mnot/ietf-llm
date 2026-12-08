"""Terminal / stderr output for the CLIs and the MCP server.

`log()` writes verbosity-filtered status / progress / error messages to stderr —
human-readable with optional ANSI colour, or one-line structured JSON when
``IETF_LLM_LOG_FORMAT=json`` (for a cloud log collector). `Verbosity` /
`LogLevel` classify what shows. `graceful_keyboard_interrupt` wraps a CLI entry
point so Ctrl-C exits cleanly (status 130) instead of dumping a traceback;
`graceful_termination` does the same and also unwinds on SIGTERM (status 143),
for the entry point that holds leases. Stdlib-only leaf.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Optional

from .config.registry import env_get


class TerminationRequested(KeyboardInterrupt):
    """Raised in the main thread by the handler `graceful_termination` installs
    when the process is sent SIGTERM.

    A `KeyboardInterrupt` subclass on purpose: every `finally`, context manager
    and `except KeyboardInterrupt` that already releases a lease on Ctrl-C does
    the same for SIGTERM, so there is one cleanup path rather than two. Like
    `KeyboardInterrupt` it is not an `Exception`, so no stage's broad
    `except Exception` swallows it."""

    def __init__(self, signum: int = 0) -> None:
        super().__init__(f"terminated by {_signal_name(signum)}")
        self.signum = signum


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


def _install_unwind_handlers() -> "Callable[[], None]":
    """Route SIGINT and SIGTERM to the exception that unwinds the main thread,
    and return a function that puts the previous handlers back.

    The first signal raises (`KeyboardInterrupt` for SIGINT, as Python's own
    handler does; `TerminationRequested` for SIGTERM) and the `finally` blocks
    then do the cleanup. The handler itself releases nothing, so cleanup cannot
    run twice. While it runs:

    - a SIGINT ends the process at once with status 130 and no further
      cleanup: someone at a keyboard who presses Ctrl-C twice wants out.
    - a SIGTERM is ignored, because the sender is not a person. GNU `timeout`
      and some supervisors deliver it twice a few milliseconds apart, and
      acting on the second would abandon the release the first asked for. The
      runtime's own SIGKILL, after its grace period, is the backstop for a
      cleanup stuck on a store that has stopped answering.

    A signal whose inherited disposition is `SIG_IGN` (a background job in a
    non-interactive shell ignores SIGINT) is left ignored, as Python itself
    does at startup.

    POSIX only. Windows delivers no SIGTERM to a Python process (a stop is
    `TerminateProcess`), so there is nothing to register and Ctrl-C keeps
    Python's default. Also a no-op off the main thread, where `signal.signal`
    is not allowed."""
    if (
        sys.platform == "win32"
        or threading.current_thread() is not threading.main_thread()
    ):
        return lambda: None
    unwinding = False

    def handler(signum: int, _frame: Any) -> None:
        nonlocal unwinding
        if unwinding:
            if signum == signal.SIGINT:
                _write_stderr(b"\nInterrupted again during cleanup; exiting now.\n")
                os._exit(128 + signum)
            _write_stderr(b"\nSIGTERM again during cleanup; ignored.\n")
            return
        unwinding = True
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise TerminationRequested(signum)

    previous: Dict[int, Any] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(sig) is signal.SIG_IGN:
            continue
        previous[sig] = signal.signal(sig, handler)

    def restore() -> None:
        for sig, old in previous.items():
            # None: the previous handler was installed from C and cannot be
            # put back from Python, so ours stays in place. Nothing in this
            # package installs one, and the process is about to exit.
            if old is not None:
                signal.signal(sig, old)

    return restore


def _write_stderr(message: bytes) -> None:
    """Best-effort note from a signal handler: stderr may be closed or a broken
    pipe, and the handler must still do its job."""
    try:
        os.write(2, message)
    except OSError:
        pass


def _say(write: "Callable[[], None]") -> None:
    """Print the exit line without letting a dead stderr change the exit status.
    A write that fails leaves the text buffered, and the flush at interpreter
    shutdown then fails too and turns the status into 120; discarding the
    buffer by pointing stderr at the null device avoids that."""
    if sys.stderr is None:
        # Started with fd 2 closed. `print(file=None)` would write to stdout, so
        # say nothing.
        return
    try:
        write()
        sys.stderr.flush()
    except (OSError, ValueError):
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _guarded(entry: "Callable[[], None]", *, sigterm: bool) -> "Callable[[], None]":
    def runner() -> None:
        restore = _install_unwind_handlers() if sigterm else (lambda: None)
        code = 0
        try:
            entry()
        except TerminationRequested as stop:
            signum = stop.signum
            _say(
                lambda: log(
                    f"Terminated ({_signal_name(signum)}).",
                    Verbosity.STATUS,
                    level=LogLevel.WARN,
                )
            )
            code = 128 + signum
        except KeyboardInterrupt:
            # Newline first because Ctrl-C usually lands mid-line.
            _say(lambda: print("\nInterrupted.", file=sys.stderr))
            code = 130
        finally:
            restore()
        if code:
            sys.exit(code)

    runner.__name__ = entry.__name__
    runner.__doc__ = entry.__doc__
    return runner


def graceful_keyboard_interrupt(
    entry: "Callable[[], None]",
) -> "Callable[[], None]":
    """Decorator that wraps a CLI `main()` so Ctrl-C exits cleanly.

    A bare `ietf-llm` etc. would otherwise dump a KeyboardInterrupt
    traceback on Ctrl-C — ugly, and looks like a crash. The wrapped
    entry catches it, prints a one-line "Interrupted." to stderr, and
    exits with status 130 (the conventional "terminated by Ctrl-C" code).
    """
    return _guarded(entry, sigterm=False)


def graceful_termination(
    entry: "Callable[[], None]",
) -> "Callable[[], None]":
    """`graceful_keyboard_interrupt` for an entry point that holds leases.

    Also turns SIGTERM, which is what a container runtime or job scheduler
    sends to stop a job, into `TerminationRequested`, so the run unwinds as it
    does on Ctrl-C and releases its leases instead of leaving them to expire.
    It exits with 143 (128 + 15). See `_install_unwind_handlers` for what a
    second signal does."""
    return _guarded(entry, sigterm=True)


class Verbosity(Enum):
    """Logging verbosity settings."""

    QUIET = 0
    STATUS = 1
    VERBOSE = 2


class LogLevel(Enum):
    """Logging message levels."""

    ERROR = 0
    WARN = 1
    STATUS = 2
    PROGRESS = 3


# ANSI markers for the level prefix only — we never colour whole lines, just
# the bracketed tag. Applied solely when stderr is an interactive terminal and
# we're in text (not JSON) mode; honours the NO_COLOR convention.
_LEVEL_PREFIX = {LogLevel.ERROR: "[ERROR] ", LogLevel.WARN: "[WARN] "}
_LEVEL_COLOR = {LogLevel.ERROR: "\033[31m", LogLevel.WARN: "\033[33m"}
_ANSI_RESET = "\033[0m"


def _use_color() -> bool:
    """True when it's safe to emit ANSI colour on stderr: an interactive
    terminal, not the JSON log format, and NO_COLOR unset (https://no-color.org)."""
    if os.environ.get("NO_COLOR") is not None:
        return False
    if env_get("IETF_LLM_LOG_FORMAT", "").strip().lower() == "json":
        return False
    try:
        return sys.stderr.isatty()
    except (ValueError, AttributeError):
        return False


def log(
    message: str,
    verbosity: Verbosity = Verbosity.STATUS,
    level: LogLevel = LogLevel.PROGRESS,
    fields: Optional[Dict[str, Any]] = None,
) -> None:
    """Print a status / progress / error message to stderr.

    Everything `log()` emits is narration about what the tool is doing,
    not program output; writing to stderr keeps it clear of any stdout
    a caller might be piping (e.g. `ietf-llm-search` results) and, for the
    stdio MCP transport, stdout *is* the protocol, so logs must never go
    there. Convention matches curl, git, wget, etc.

    - level: LogLevel.ERROR / WARN / STATUS / PROGRESS — ERROR always shows;
      WARN and STATUS show unless --quiet; PROGRESS shows only under --verbose.
      On an interactive terminal the ERROR / WARN tag is coloured (red / yellow);
      see `_use_color`.
    - Set IETF_LLM_LOG_FORMAT=json for one-line structured JSON records
      (ts / level / msg) for the container deployment, where a log
      collector ingests them. Container runtimes capture stderr (and
      stdout is reserved for the stdio protocol), so structured logs go to
      stderr too. Messages carry no secrets -- keep it that way.
    - fields: extra structured key/values merged into the JSON record so a
      record stays queryable by field (e.g. a per-request access line
      carrying tool / status / duration_ms). Ignored in text mode, where
      the human-readable `message` already carries the summary; the fixed
      ts / level / msg keys always win over a same-named field. Keep these
      secret-free too.
    """
    if level == LogLevel.ERROR:
        visible = True
    elif verbosity == Verbosity.QUIET:
        visible = False
    elif verbosity == Verbosity.VERBOSE:
        visible = True
    else:  # Verbosity.STATUS
        visible = level in (LogLevel.WARN, LogLevel.STATUS)
    if not visible:
        return

    if env_get("IETF_LLM_LOG_FORMAT", "").strip().lower() == "json":
        record = {
            **(fields or {}),
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "level": level.name.lower(),
            "msg": message,
        }
        print(json.dumps(record), file=sys.stderr)
        return

    prefix = _LEVEL_PREFIX.get(level, "")
    if prefix and _use_color():
        prefix = f"{_LEVEL_COLOR[level]}{prefix.rstrip()}{_ANSI_RESET} "
    print(f"{prefix}{message}", file=sys.stderr)


def log_quietly(
    message: str,
    *,
    level: LogLevel,
    fields: Optional[Dict[str, Any]] = None,
) -> None:
    """`log`, for a stop or release path: a stderr that is closed or whose reader
    has gone must not keep gathers from being released, replace an exception in
    flight, or change the exit status. A failed write points `sys.stderr` at the
    null device for the rest of the process (see `_say`), which is not undone:
    the stream that failed would fail again."""
    _say(lambda: log(message, Verbosity.STATUS, level=level, fields=fields))

"""Temporary debug telemetry for diagnosing MCP client stalls/timeouts.

Writes JSONL events to
    <cache>/_debug/mcp-<pid>-<startISO>.jsonl

One file per server process so concurrent sessions never collide and the
filename identifies the run. The MCP tool `get_session_log` reads the
tail of the current process's file and returns it to the client so a
running session can be inspected from the LLM side.

This module is intentionally outside the documented `ietf_llm/` surface:
the server is normally read-only and never writes to disk; this facility
violates that boundary deliberately so it stays decoupled from the MCP
event loop (a stalled loop can't help us write its own diagnostics).

Opt-in via `IETF_LLM_DEBUG_LOG`. Default is off — set to "1" (or
"true"/"yes"/"on") in the MCP server's launch env to enable for a
session. Most MCP clients (Claude Desktop, Claude Code, Cursor, Zed)
let you set env vars per-server in their config.

Events emitted per request:
    offload_start    — offload_tool entered (tool dispatched off the loop)
    thread_started   — worker thread picked up the call
                       (gap from offload_start = anyio pool queue wait)
    thread_returned  — tool function returned cleanly
    thread_error     — tool function raised
    offload_end      — offload_tool about to return (always emitted via finally)

Plus periodic `heartbeat` events from a daemon thread so an idle
process is distinguishable from a wedged one, and a `session_start`
record at init.
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from ..config.registry import env_get
from ..paths import get_cache_dir

_counter = itertools.count(1)
_calls_seen = 0  # snapshot for heartbeat (itertools.count has no peek)
_calls_lock = threading.Lock()
_start_monotonic = time.monotonic()
_fd: Optional[int] = None
_path: Optional[Path] = None
_enabled = False
_heartbeat_thread: Optional[threading.Thread] = None
#: Getter for the stdio writer-queue snapshot, registered by the transport at
#: startup. Kept as a registered callable rather than importing the transport
#: here, so debug_log stays a leaf module — no import cycle with stdio, which
#: logs its reader markers through us.
_writer_state_getter: Optional[Callable[[], Any]] = None


def set_writer_state_getter(getter: Callable[[], Any]) -> None:
    """Register the transport's queue-state snapshot for the heartbeat to
    include. Called by `stdio` at startup."""
    global _writer_state_getter  # noqa: PLW0603
    _writer_state_getter = getter


_TRUTHY = {"1", "true", "yes", "on"}

#: Most events `read_tail` returns, and so the most it reads.
MAX_TAIL_EVENTS = 1000
_TAIL_BLOCK = 65536


def is_enabled_env() -> bool:
    return env_get("IETF_LLM_DEBUG_LOG", "").strip().lower() in _TRUTHY


def init() -> None:
    """Create the per-process log file and start the heartbeat thread.

    Idempotent; safe to call multiple times. If the cache dir isn't
    writable, logging silently disables itself rather than crashing the
    server."""
    global _fd, _path, _enabled, _heartbeat_thread  # noqa: PLW0603
    if _enabled:
        return
    if not is_enabled_env():
        return
    try:
        base = Path(get_cache_dir()) / "_debug"
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        _path = base / f"mcp-{os.getpid()}-{stamp}.jsonl"
        _fd = os.open(str(_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        _enabled = True
    except OSError:
        _enabled = False
        return
    log_event(
        0,
        "session_start",
        pid=os.getpid(),
        python=sys.version.split()[0],
        path=str(_path),
        argv=sys.argv,
    )
    _heartbeat_thread = threading.Thread(
        target=_heartbeat_loop, name="ietf-llm-debug-heartbeat", daemon=True
    )
    _heartbeat_thread.start()


def next_id() -> int:
    """Monotonic request id; correlates the per-call events."""
    global _calls_seen  # noqa: PLW0603
    with _calls_lock:
        _calls_seen += 1
    return next(_counter)


def log_event(req_id: int, event: str, **fields: Any) -> None:
    """Append one JSONL record. Cheap, lock-free (relies on O_APPEND
    atomicity for small writes on POSIX). Errors are swallowed —
    debug telemetry must never break the server."""
    if not _enabled or _fd is None:
        return
    record = {
        "t": round(time.monotonic() - _start_monotonic, 6),
        "wall": datetime.now(timezone.utc).isoformat(),
        "id": req_id,
        "event": event,
        **fields,
    }
    try:
        line = (json.dumps(record, default=str, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        os.write(_fd, line)
    except (OSError, TypeError, ValueError):
        pass


def _heartbeat_loop() -> None:
    """Emit a heartbeat every 10s from a daemon thread.

    Runs off the asyncio event loop so an event-loop stall doesn't stop
    heartbeats — a gap in `heartbeat` events therefore implicates the
    *process* (paused, swapped out, killed), while heartbeats continuing
    through a long quiet stretch confirm the process is alive and the
    issue is upstream (stdin not delivering, client not sending)."""
    while _enabled:
        time.sleep(10)
        with _calls_lock:
            seen = _calls_seen
        getter = _writer_state_getter
        log_event(
            0,
            "heartbeat",
            calls_seen=seen,
            uptime=round(time.monotonic() - _start_monotonic, 3),
            writer_queue=getter() if getter is not None else None,
        )


def read_tail(
    limit: int = 200, since_seconds: Optional[float] = None
) -> List[dict[str, Any]]:
    """Read recent events from the current process's log file.

    Reads only the last `limit` lines, clamped to `MAX_TAIL_EVENTS` (0 or
    less means the cap), because the file is never rotated. `since_seconds`
    then filters those. Returns [] if logging is off or the file isn't
    there yet."""
    if _path is None or not _path.exists():
        return []
    count = MAX_TAIL_EVENTS if limit <= 0 else min(limit, MAX_TAIL_EVENTS)
    try:
        lines = _tail_lines(_path, count)
    except OSError:
        return []
    events: List[dict[str, Any]] = []
    for raw in lines:
        try:
            events.append(json.loads(raw))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
    if since_seconds is not None:
        cutoff = (time.monotonic() - _start_monotonic) - since_seconds
        events = [e for e in events if e.get("t", 0) >= cutoff]
    return events


def _tail_lines(path: Path, count: int) -> List[bytes]:
    """The last `count` non-empty lines of `path`, reading backwards in blocks."""
    with open(path, "rb") as handle:
        pos = handle.seek(0, os.SEEK_END)
        buf = b""
        while pos > 0 and buf.count(b"\n") <= count:
            step = min(_TAIL_BLOCK, pos)
            pos -= step
            handle.seek(pos)
            buf = handle.read(step) + buf
    lines = buf.split(b"\n")
    if pos > 0:
        lines = lines[1:]  # first line is cut off mid-record
    return [line for line in lines if line.strip()][-count:]


def current_path() -> Optional[str]:
    return str(_path) if _path else None


def is_enabled() -> bool:
    return _enabled

"""Running a blocking `tool_*` body off the event loop: a worker thread under a
deadline and a per-class worker limit, with per-call telemetry and metrics."""

from __future__ import annotations

import functools
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import anyio
from anyio.lowlevel import RunVar

from .. import serve_metrics
from ..config.registry import env_get
from ..embeddings import IndexUnreadable
from ..log import LogLevel, Verbosity, log
from ..redact import redact_userinfo
from ..store.corpus import watch_staging
from . import debug_log
from .banners import timeout_inflight_note
from .env import log_verbosity, tool_timeout_seconds

#: Default worker slots for the scan class (`grep_corpus`). Scans are the one
#: tool that can occupy a worker for tens of seconds, so they get a small pool
#: of their own instead of the 40-token default: a flood of them queues against
#: itself and cannot starve every other tool.
_SCAN_CONCURRENCY_DEFAULT = 4

#: The scan limiter, one per event loop (anyio limiters bind to the loop that
#: first uses them, and the test suite runs many loops in one process).
_scan_limiter_var: "RunVar[anyio.CapacityLimiter]" = RunVar("ietf_llm_scan_limiter")


def _scan_concurrency() -> int:
    """Worker slots for scans, from `IETF_LLM_SCAN_CONCURRENCY` (default 4;
    unparseable or below 1 falls back to the default)."""
    try:
        value = int(env_get("IETF_LLM_SCAN_CONCURRENCY", ""))
    except ValueError:
        return _SCAN_CONCURRENCY_DEFAULT
    return value if value >= 1 else _SCAN_CONCURRENCY_DEFAULT


def _scan_limiter() -> anyio.CapacityLimiter:
    """The scan-class limiter for the running event loop."""
    try:
        return _scan_limiter_var.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(_scan_concurrency())
        _scan_limiter_var.set(limiter)
        return limiter


async def offload_tool(fn: Callable[..., str], *args: Any, **kwargs: Any) -> str:
    """Run a blocking `tool_*` function in a worker thread (default pool)."""
    return await _run_offloaded(None, fn, args, kwargs)


async def offload_scan_tool(fn: Callable[..., str], *args: Any, **kwargs: Any) -> str:
    """`offload_tool` on the scan class's own small pool (`_scan_limiter`)."""
    return await _run_offloaded(_scan_limiter(), fn, args, kwargs)


async def _run_offloaded(
    limiter: Optional[anyio.CapacityLimiter],
    fn: Callable[..., str],
    args: Tuple[Any, ...],
    kwargs: Dict[str, Any],
) -> str:
    """Run a blocking `tool_*` function in a worker thread.

    Blocking work (embedding-model load, a numpy matmul over every
    chunk, a large file read, a heavy tally) must not run on the asyncio
    event loop: it would freeze the whole server for its duration — it
    can't read stdin or answer other requests, which the client
    experiences as a hang/timeout. Registering each tool as `async def`
    that awaits this helper keeps the loop responsive and puts the
    timeout, telemetry and cancellation handling below in one place: the
    blocking body runs off-loop, and even GIL-bound Python work yields
    between handoffs so the protocol stays alive.

    `abandon_on_cancel=True`: if the client cancels (its own tool
    timeout fired, say), stop waiting immediately rather than blocking
    the loop until the thread finishes; the thread completes and frees
    its slot on its own.

    A server-side deadline (`IETF_LLM_TOOL_TIMEOUT` seconds, default 120,
    0 to disable) bounds a stuck call: rather than hang to the client's
    multi-minute ceiling, it returns a clear, retryable error. Generous
    enough not to trip a legitimate first-time embedding-model load or a
    large file read.

    `limiter` is the anyio pool the worker draws from (None: the default
    40-token pool). A scan abandoned at the deadline still holds its token
    until its own bounded work ends — for `grep_corpus`, the regex child's
    kill — so the pool, not the abandoned thread, is what limits it.
    """
    # run_sync loses the return type through functools.partial; the
    # tool_* functions all return str, so cast.
    #
    # Telemetry: every call gets a request id and emits offload_start /
    # thread_started / thread_returned-or-error / offload_end events to
    # the debug log so stall investigations have something to chew on.
    # See ietf_llm/mcp/debug_log.py.
    req_id = debug_log.next_id()
    t0 = time.monotonic()
    staging_now: List[str] = []
    debug_log.log_event(
        req_id,
        "offload_start",
        tool=getattr(fn, "__name__", "tool"),
        args_positional=len(args),
        args_keys=list(kwargs.keys()),
    )

    def _instrumented() -> str:
        debug_log.log_event(
            req_id,
            "thread_started",
            queue_wait=round(time.monotonic() - t0, 6),
        )
        try:
            with watch_staging(staging_now):
                result = fn(*args, **kwargs)
        except IndexUnreadable as exc:
            # Present but unreadable: a clear message, not "no index".
            debug_log.log_event(
                req_id, "thread_error", error=redact_userinfo(str(exc)[:500])
            )
            return exc.tool_message()
        except BaseException as exc:
            debug_log.log_event(
                req_id,
                "thread_error",
                error_type=type(exc).__name__,
                error=redact_userinfo(str(exc)[:500]),
            )
            raise
        debug_log.log_event(
            req_id,
            "thread_returned",
            result_bytes=len(result) if isinstance(result, str) else None,
        )
        return result

    partial = functools.partial(_instrumented)
    timeout = tool_timeout_seconds()
    status = "unknown"
    serve_metrics.adjust_inflight(1)
    try:
        if timeout <= 0:
            result = await anyio.to_thread.run_sync(
                partial, abandon_on_cancel=True, limiter=limiter
            )
            status = "ok"
            return result
        with anyio.move_on_after(timeout):
            result = await anyio.to_thread.run_sync(
                partial, abandon_on_cancel=True, limiter=limiter
            )
            status = "ok"
            return result
        # Fell through `with` without returning → the deadline cancelled.
        status = "timeout"
    except BaseException:
        status = "exception"
        raise
    finally:
        serve_metrics.adjust_inflight(-1)
        elapsed = time.monotonic() - t0
        debug_log.log_event(
            req_id,
            "offload_end",
            status=status,
            elapsed=round(elapsed, 6),
        )
        # RED per tool for the /metrics scrape (issue #40). `status` is
        # "ok" on success; "timeout"/"exception" both count as errors, and
        # a "timeout" is additionally counted on its own series so a
        # deadline hit (slow upstream / cold embedding / cache contention)
        # is distinguishable from a raised exception (a bug).
        serve_metrics.record_tool(
            getattr(fn, "__name__", "tool"),
            elapsed,
            error=status != "ok",
            timeout=status == "timeout",
        )
        # Per-request access record on the structured stream. /metrics shows
        # the aggregate; this is the per-call line a hosted deployment needs to
        # query individual requests by field (tool / status / duration). Gated
        # by the serve verbosity, so stdio/local stays silent by default while
        # the HTTP container emits one queryable line per tool call.
        tool_name = getattr(fn, "__name__", "tool")
        log(
            f"tool {tool_name} {status} {elapsed * 1000:.0f}ms",
            log_verbosity(),
            level=LogLevel.STATUS,
            fields={
                "event": "tool_call",
                "tool": tool_name,
                "status": status,
                "duration_ms": round(elapsed * 1000, 1),
            },
        )
    # Reached only when the deadline cancelled the await above; the worker
    # thread is abandoned (it finishes and frees its slot on its own).
    name = getattr(fn, "__name__", "tool")
    log(
        f"{name} exceeded {timeout:.0f}s deadline; returning a timeout error.",
        Verbosity.STATUS,
        level=LogLevel.ERROR,
    )
    staged = list(staging_now)
    if staged:
        return (
            f"(Tool timed out after {int(timeout)}s: this server is still fetching "
            f"'{staged[-1]}' from the corpus store. The fetch continues in the "
            "background; retry shortly.)"
        )
    inflight = timeout_inflight_note(fn, args)
    if inflight is not None:
        return inflight
    return (
        f"(Tool timed out after {int(timeout)}s. This is usually transient — "
        "retry. If it persists: the embedding model may still be loading "
        "(first `search_corpus` after startup), or a concurrent `ietf-llm` "
        "gather may be holding the cache. Override with IETF_LLM_TOOL_TIMEOUT.)"
    )

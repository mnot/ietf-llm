"""Environment settings the MCP server reads at call time: the tool deadline,
the gather tools' blocking cap, the transport and the log verbosity."""

from __future__ import annotations

import os
from typing import Dict

from ..log import Verbosity


def _tool_timeout_seconds() -> float:
    """Per-call deadline for `_offload`, from `IETF_LLM_TOOL_TIMEOUT`
    (seconds; default 120; non-positive disables)."""
    try:
        return float(os.environ.get("IETF_LLM_TOOL_TIMEOUT", "120"))
    except ValueError:
        return 120.0


#: Default cap (seconds) on how long the gather tools block, used when
#: `IETF_LLM_GATHER_MAX_WAIT` is unset. A tool call left outstanding much beyond
#: ~10s degrades some MCP clients (Claude Desktop; confirmed with the stdio
#: reader instrumentation), so the default is deliberately short.
_GATHER_WAIT_MAX_DEFAULT = 10.0


def _gather_max_wait() -> float:
    """Cap (seconds) on how long `start_gather` / `gather_status` block, from
    `IETF_LLM_GATHER_MAX_WAIT` (default `_GATHER_WAIT_MAX_DEFAULT`).

    One knob for both tools. `0` — or a negative value, clamped to it — disables
    blocking entirely: both tools return immediately, for a client that a
    long-running call upsets. An unparseable value falls back to the default."""
    raw = os.environ.get("IETF_LLM_GATHER_MAX_WAIT")
    if raw is None:
        return _GATHER_WAIT_MAX_DEFAULT
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _GATHER_WAIT_MAX_DEFAULT


def _resolve_transport() -> str:
    """Return the selected MCP transport: 'http' or 'stdio' (default).

    stdio stays the default for local use; the shared-server deployment
    sets IETF_LLM_MCP_TRANSPORT=http (or 'streamable-http').
    """
    transport = os.environ.get("IETF_LLM_MCP_TRANSPORT", "stdio").strip().lower()
    return "http" if transport in ("http", "streamable-http") else "stdio"


#: Accepted IETF_LLM_LOG_LEVEL spellings -> the serve verbosity they select.
#: Numeric aliases match the Verbosity enum values; `progress` is a convenience
#: spelling for the most verbose level (it is the level the chattiest log calls
#: carry).
_LOG_LEVEL_NAMES: "Dict[str, Verbosity]" = {
    "quiet": Verbosity.QUIET,
    "0": Verbosity.QUIET,
    "status": Verbosity.STATUS,
    "1": Verbosity.STATUS,
    "verbose": Verbosity.VERBOSE,
    "progress": Verbosity.VERBOSE,
    "2": Verbosity.VERBOSE,
}


def _log_verbosity() -> Verbosity:
    """Resolve the verbosity the serve path logs at.

    `IETF_LLM_LOG_LEVEL` (quiet / status / verbose) is the explicit override.
    When it is unset the default is transport-aware: the HTTP serve path
    defaults to STATUS so a hosted container emits per-request access records
    and notable events on the structured stream out of the box (the platform
    captures stderr and there is no other operational signal there), while
    stdio — the local CLI / desktop client — defaults to QUIET so an
    interactive session stays silent. An unrecognised value falls back to that
    same transport default rather than guessing. Cheap enough to call per
    request (a couple of env reads)."""
    raw = os.environ.get("IETF_LLM_LOG_LEVEL", "").strip().lower()
    if raw in _LOG_LEVEL_NAMES:
        return _LOG_LEVEL_NAMES[raw]
    return Verbosity.STATUS if _resolve_transport() == "http" else Verbosity.QUIET

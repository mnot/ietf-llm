"""Behaviour hints (MCP tool annotations) for every registered tool.

A tool that carries no annotations is assumed by clients to write, to be
potentially destructive, not to be idempotent, and to reach outside the
server. Clients use the hints to decide how to present and approve a call,
and a connector directory can require them, so each `@server.tool(...)`
passes one of the helpers below and the tool states which kind it is. There
is no default: an unannotated tool fails `tests/test_tool_annotations.py`,
which also holds the expected value for every tool by name.

The hints are advisory and clients must treat them as untrusted. They
describe the read-only boundary in `CLAUDE.md`; they don't enforce it.

Decisions, recorded once here so a reader of a tool doesn't have to wonder:

- **Bookkeeping writes don't make a tool a writer.** Reads stamp
  `last-accessed` (`access_stamp`), cache live lookups in `.live-cache.json`,
  refresh `_seed/index.json`, write `_debug/` telemetry, and may upgrade an
  index schema in place. None of these changes anything a caller asked about
  or could observe through the tools, and each is best-effort, so
  `readOnlyHint` stays true for the tools that do them.
- **Mixed offline/networked tools are open-world.** `list_corpora` (seed
  catalogue refresh), `overview` (`live=True`) and `get_rfc_info` (a stale
  miss revalidates the RFC mirror) reach the network only behind
  `freshness.gather_enabled`, and only sometimes. A hint is static per tool,
  so they carry the superset: `openWorldHint=True`.
- **A configured embedding endpoint isn't "open world".** With a remote
  `openai-embed/` model the query text goes to the one endpoint the operator
  configured. Nothing outside the corpus enters the result, so the search
  tools stay `openWorldHint=False`.
- **`start_gather` and `stop_gather` are not destructive.** A gather rewrites
  cache content derived from public sources and never touches anything the
  user authored; the next gather rebuilds it. Stopping one discards only the
  in-flight, unpublished work (on the cloud backend the corpus keeps its
  published version; on the local backend files already written stay), and
  only the client holding the stop token can do it. A client that treated
  either as destructive would prompt on every gather, against the stated
  "gather freely" posture of a local server. Both are `idempotentHint=True`:
  repeating the call with the same arguments joins or no-ops on the gather
  already running, or finds it already stopped.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations
from typing_extensions import TypedDict


class ToolHints(TypedDict, closed=True):
    """Keyword arguments for `MCPServer.tool`: `title` and `annotations`."""

    title: str
    annotations: ToolAnnotations


def offline_read(title: str) -> ToolHints:
    """Reads the local cache (or the process's own state) and nothing else."""
    return {
        "title": title,
        "annotations": ToolAnnotations(
            title=title,
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    }


def live_read(title: str) -> ToolHints:
    """Reads, but reaches an upstream service in at least some calls.

    Sits behind `freshness.gather_enabled`, so the read-only HTTP replica
    never registers or exercises the live path."""
    return {
        "title": title,
        "annotations": ToolAnnotations(
            title=title,
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    }


def cache_write(
    title: str, *, destructive: bool, idempotent: bool, open_world: bool
) -> ToolHints:
    """Changes the cache or a gather job. The three flags are required so the
    author of a writer decides each one; see the module docstring."""
    return {
        "title": title,
        "annotations": ToolAnnotations(
            title=title,
            read_only_hint=False,
            destructive_hint=destructive,
            idempotent_hint=idempotent,
            open_world_hint=open_world,
        ),
    }

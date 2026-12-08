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
  `last-accessed` (`access_stamp`, which decides what the `--used-within`
  refresh re-gathers; on the cloud backend that is a PUT of
  `corpora/<corpus>/access` to the bucket, and `IETF_LLM_RECORD_ACCESS=off`
  disables it), cache live lookups in `.live-cache.json`, refresh
  `_seed/index.json`, refresh the `_rfc/` mirror on a stale `get_rfc_info`
  miss, write `_debug/` telemetry, and may upgrade an index schema in place.
  Some of these are observable: that mirror refresh exists to turn a miss
  into a hit, and a later `search_rfc_index` can then return an RFC it did
  not before. But each only refreshes mirrored public data or a usage stamp,
  which the next gather would produce anyway, none edits a corpus or anything
  the caller supplied, and each is best-effort. `readOnlyHint` stays true for
  the tools that do them.
- **Open-world follows the gather gate.** `overview` (`live=True`) and
  `get_rfc_info` (a stale miss revalidates the RFC mirror) are always
  registered but reach the network only behind
  `config.service.gather_enabled`, and only sometimes. The gate is fixed for
  the server's lifetime and `_register_tools` runs after it is
  resolved, so `gated_read` picks the hint at registration: open-world where
  gather is enabled (the superset, since a given call may stay offline),
  closed-world on a read-only replica, where those paths can't run. The
  tools registered only when the gate is on (`meeting_schedule`,
  `draft_status`, `review_record`, `posted_drafts`, `diff_draft`,
  `suggest_github_repos`, `start_gather`)
  are statically open-world, because they never exist on a replica.
- **Embedding backends don't make search tools open-world.** With a remote
  `openai-embed/` model the query text goes to the one endpoint the operator
  configured, and nothing outside the corpus enters the result. With the
  `local-embeddings` extra installed, a cold model cache downloads weights
  from Hugging Face on first use, so these tools are not strictly offline.
  Both are model plumbing rather than an open set of external entities, so
  the search tools stay `openWorldHint=False`.
- **The seed store doesn't make `list_corpora` open-world.** Its catalogue
  lookup reaches only our own seed store, not an upstream source.
- **`start_gather` and `stop_gather` are not destructive.** A gather rewrites
  cache content derived from public sources and never touches anything the
  user authored. It is not purely additive: under `new_drafts` it prunes
  drafts that have left the rolling window, and mail older than the search
  window can't be re-fetched, so "the next gather rebuilds it" is not always
  true. But `GatherSpec` has no `clear_cache`, so `start_gather` can't reach
  the one operation that deletes the stored mail, and the IMAP persist never
  replaces a chunk with fewer messages. The draft prune is the main deletion a
  gather does (it also drops ballot files that a successful fetch shows have
  no activity). Stopping a gather discards only in-flight, unpublished work
  (on the cloud backend the corpus keeps its published version; on the local
  backend files already written stay), and only the client holding the stop
  token can do it. A client that treated either as destructive would prompt
  on every gather, against the stated "gather freely" posture of a local
  server. Both are `idempotentHint=True` in the sense of
  "safe to retry": while a gather is running, a repeated `start_gather` joins
  it and a repeated `stop_gather` finds it already stopping. After it
  finishes a repeated `start_gather` is not a no-op; it starts another gather
  once the freshness debounce (6 hours by default) has passed, or at once
  with `force=True`, and ends in the same state.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations
from typing_extensions import TypedDict

from ..config.service import gather_enabled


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
    """Reads from an upstream service. For tools registered only when gather
    is enabled (`gather.register`, `register_live`), so never on a read-only
    replica. A tool that is always registered uses `gated_read`."""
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


def gated_read(title: str) -> ToolHints:
    """A read that is offline unless gather is enabled, when some calls may
    reach an upstream service. Evaluated at registration; the gate is fixed
    for the server's lifetime."""
    return live_read(title) if gather_enabled() else offline_read(title)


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

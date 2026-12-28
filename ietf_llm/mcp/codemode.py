"""Code mode: run model-written Python over the gathered corpora and read tools.

The code runs in a Monty sandbox (`pydantic-monty`: a Rust Python interpreter in
a pool of worker subprocesses). Its only way out is the `ietf` module below —
fast SQL/vector helpers over the local index plus `call(op, args)` over the
server's registered read-only tools — so the read tools' read-only and
gather-gate boundaries hold by construction: no filesystem, network or
environment access from the sandbox, and no write tools are reachable.

One `execute` call can loop, filter and join across files, corpora and tools and
return just the answer, where classic tools need a round trip (and a page of
rendered markdown in the caller's context) per step.

Paired with `search`, which discovers available operations and their input
schemas on demand, hybrid mode (`IETF_LLM_CODE_MODE=1` / `hybrid`) keeps only
the high-frequency direct tools in `tools/list` and moves secondary/multi-step
tools behind `search` + `execute`. `IETF_LLM_CODE_MODE=pure` exposes only
`search`, `execute`, the norms tools and (when gather is on) the gather tools.
"""

from __future__ import annotations

import atexit
import contextvars
import json
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, TypeVar, cast

from pydantic import ValidationError
from pydantic_monty import (
    CollectString,
    ExternalModule,
    Monty,
    MontyError,
    ResourceLimits,
)

from ..config.registry import env_get
from ..embeddings import count_chunks, probe_index, select_chunks
from ..embeddings import search as _search
from ..formats.mail_threads import THREAD_MSG_HEADER_RE
from .annotations import gated_read, offline_read
from .banners import (
    _biggest_grounding_thread,
    grounding_frame,
    index_rebuilding_note,
    participation_nudge,
)
from .guards import list_wgs, requires_corpus
from .offload import offload_scan_tool, offload_tool
from .session import regather_call

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

CodeMode = Literal["hybrid", "pure"]

#: Execution time only (the clock stops while a host call runs), plus a cap on
#: host round trips so a runaway loop over `chunks()` ends.
_LIMITS: ResourceLimits = {
    "max_feed_duration_secs": 20.0,
    "max_suspensions": 2000,
    "max_memory": 512 * 1024 * 1024,
}
_MAX_OUTPUT_CHARS = 60_000
_MAX_LIMIT = 5000
#: Separate tighter cap on `ietf.call()` invocations per `execute` run, because
#: a single tool call can do live Datatracker lookups or whole-corpus scans.
_MAX_TOOL_CALLS = 60
_T = TypeVar("_T")

#: Core single-lookup tools kept directly callable in `hybrid` code mode.
#: Secondary and multi-step tools are dropped from `tools/list` and reached via
#: `search` + `execute` (`ietf.call`), shrinking the initial tool surface while
#: keeping common lookups one call away.
DIRECT_HYBRID: frozenset[str] = frozenset(
    {
        "list_corpora",
        "overview",
        "find_efforts",
        "search_corpus",
        "grep_corpus",
        "read_file_section",
        "read_digest",
        "get_draft",
        "get_rfc_info",
        "get_rfc_section",
        "search_rfc_index",
        "search_rfc_text",
        "get_group_info",
        "meetings",
        "read_ietf_interpretation_norms",
        "read_ietf_participation_norms",
        # Kept direct when registered (gather-gated or optional tools):
        "draft_status",
        "meeting_schedule",
        "meeting_agenda",
        "format_ietf_comments",
        "read_skill",
        "start_gather",
        "gather_status",
    }
)

#: Minimal tools kept directly callable in `pure` code mode (besides `search`
#: and `execute`). Write tools remain direct so `execute` stays read-only.
DIRECT_PURE: frozenset[str] = frozenset(
    {
        "read_ietf_interpretation_norms",
        "read_ietf_participation_norms",
        "start_gather",
        "gather_status",
        "stop_gather",
    }
)


def configured_mode() -> Optional[CodeMode]:
    """The configured code mode from `IETF_LLM_CODE_MODE`, or None when off."""
    raw = env_get("IETF_LLM_CODE_MODE", "").strip().lower()
    if raw in {"", "0", "false", "no", "off"}:
        return None
    if raw in {"1", "true", "yes", "on", "hybrid"}:
        return "hybrid"
    if raw == "pure":
        return "pure"
    return "hybrid"


STUBS = '''\
from typing import Any, TypedDict

class Chunk(TypedDict):
    file: str            # e.g. "threads/2026-10-22-new-i-d-….md", "issues/<owner>-<repo>/12.md"
    idx: int             # message number in the file (chunk_idx elsewhere)
    date: str | None     # ISO 8601 UTC; None for drafts / slides
    title: str           # header line: "[3] 2026-10-27 17:11 — Name (Role) (reply to [2])"
    sender: str | None   # "Name (Role)" parsed from the header, None if not a message
    reply_to: int | None # idx of the parent message in the same file
    url: str | None      # mail archive / GitHub permalink
    state: str | None    # "open" / "closed" for issue chunks
    labels: str | None   # comma-separated GitHub labels
    text: str            # whole message body (see `chars`)

class Hit(TypedDict):
    score: float
    file: str
    chunk_idx: int
    title: str
    snippet: str
    url: str | None

def corpora() -> list[str]:
    """Names of the gathered corpora (WGs, lists, draft sets)."""

def chunks(
    corpus: str, *, file: str | None = None, kind: str | None = None,
    since: str | None = None, until: str | None = None, author: str | None = None,
    contains: str | None = None, chars: int | None = None, limit: int = 200,
) -> list[Chunk]:
    """Messages / issue comments / draft windows, oldest first. Filters run in
    SQL: `file` is an exact path or glob (`threads/*`); `kind` is the top
    directory ("threads", "issues", "drafts", "meetings"; pull requests are
    not indexed, use `call("get_issue", ...)` or `call("read_digest", ...)`).
    `since`/`until` are ISO dates (inclusive); `author` and `contains` are
    case-insensitive substrings of the header / body. `chars` truncates bodies
    (0 drops them: use it when you only count or group). `limit` max 5000;
    a full list may be cut off, so count with count()."""

def count(
    corpus: str, *, file: str | None = None, kind: str | None = None,
    since: str | None = None, until: str | None = None, author: str | None = None,
    contains: str | None = None,
) -> int:
    """How many chunks match: same filters as chunks(), no limit. Use it for
    totals; len(chunks(...)) stops at `limit`."""

def search(
    corpus: str, query: str, k: int = 10, *, since: str | None = None,
    until: str | None = None, author: str | None = None,
) -> list[Hit]:
    """Semantic search, best first."""

def discover(query: str = "") -> list[dict[str, Any]]:
    """List read-only operations callable via `call(name, args)` (and their
    input schemas when `query` is non-empty)."""

def call(name: str, args: dict[str, Any] | None = None) -> str:
    """Invoke any registered read-only server operation by name (e.g.
    `call("tally_positions", {"corpus": "httpbis", "query": "..."})`,
    `call("review_record", {"name": "draft-..."})`,
    `call("get_issue", {"corpus": "httpbis", "number": 42})`).
    Discover names and schemas with `discover(query)` or the `search` tool."""
'''


@dataclass(frozen=True)
class _Op:
    """One read-only server operation captured before code-mode pruning."""

    name: str
    title: str
    description: str
    parameters: Dict[str, Any]
    arg_model: Any
    sync_fn: Callable[..., str]


@dataclass
class _Run:
    """What one `execute` run read: the files per corpus (for the grounding
    frame and participation nudge the classic read tools add), how many
    `chunks()` calls came back full, and how many `call()` hops ran."""

    files: dict[str, set[str]] = field(default_factory=dict)
    capped: int = 0
    tool_calls: int = 0
    ops: Dict[str, _Op] = field(default_factory=dict)


_run: contextvars.ContextVar[_Run] = contextvars.ContextVar("codemode_run")


def _first_sentence(text: str) -> str:
    """Compact one-line summary for unfiltered `search("")` listings."""
    first = " ".join(text.strip().splitlines()).strip()
    match = re.match(r"^(.+?[.!?])(?:\s|$)", first)
    summary = match.group(1) if match else first
    return summary[:160] + ("…" if len(summary) > 160 else "")


def discover_ops(ops: Dict[str, _Op], query: str = "") -> List[Dict[str, Any]]:
    """Find operations matching `query` (or list all concisely when empty).

    Matches `ietf-mcp-worker`'s discovery scoring: all-token matches first,
    falling back to partial token hits ranked by hit count. Full descriptions
    and JSON input schemas are returned only when `query` is non-empty so an
    empty discovery listing stays tiny in context.
    """
    tokens = [tok for tok in re.split(r"[\s_]+", query.strip().lower()) if tok]
    scored = []
    for name in sorted(ops):
        op = ops[name]
        hay = f"{name.replace('_', ' ')} {op.title} {op.description}".lower()
        hits = sum(1 for tok in tokens if tok in hay)
        scored.append((hits, op))
    if not tokens:
        return [
            {
                "name": op.name,
                "title": op.title,
                "summary": _first_sentence(op.description),
            }
            for _, op in scored
        ]
    all_match = [op for hits, op in scored if hits == len(tokens)]
    if all_match or len(tokens) <= 1:
        matched = all_match
    else:
        matched = [
            op
            for hits, op in sorted(
                ((h, o) for h, o in scored if h > 0),
                key=lambda item: (-item[0], item[1].name),
            )
        ]
    return [
        {
            "name": op.name,
            "title": op.title,
            "description": op.description,
            "inputSchema": op.parameters,
        }
        for op in matched
    ]


def _guarded(corpus: str, read: Callable[[], _T]) -> _T:
    """Run `read()` behind the read tools' corpus gate (name check, first-gather
    refusal, version pin, access stamp). A refusal, or an empty result that
    comes from a missing or rebuilding index rather than from the data,
    becomes the sandbox error, so it is never read as an absence."""

    def _read(_wg: str) -> _T:
        result = read()
        if not result:
            note = index_rebuilding_note(corpus)
            if note is not None:
                raise RuntimeError(f"no results yet: {note}")
            if not probe_index(corpus):
                raise RuntimeError(
                    f"corpus {corpus!r} has no readable index, so this empty "
                    f"result is not an absence. Re-gather with {regather_call(corpus)}"
                )
        return result

    result = requires_corpus(_read)(corpus)
    if isinstance(result, str):
        raise ValueError(result)
    run = _run.get(None)
    if run is not None and isinstance(result, list):
        files = run.files.setdefault(corpus, set())
        files.update(row["file"] for row in cast(list[dict[str, Any]], result))
    return result


def _sender(chunk: dict[str, Any]) -> dict[str, Any]:
    match = THREAD_MSG_HEADER_RE.match("### " + chunk["title"])
    chunk["sender"] = match["sender"] if match else None
    chunk["reply_to"] = int(match["reply_to"]) if match and match["reply_to"] else None
    return chunk


def chunks(  # noqa: PLR0913
    corpus: str,
    *,
    file: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
    contains: str | None = None,
    chars: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    limit = min(limit, _MAX_LIMIT)
    rows = _guarded(
        corpus,
        lambda: select_chunks(
            corpus,
            file=file,
            kind=kind,
            since=since,
            until=until,
            author=author,
            contains=contains,
            chars=chars,
            limit=limit,
        ),
    )
    run = _run.get(None)
    if run is not None and limit and len(rows) >= limit:
        run.capped += 1
    return [_sender(row) for row in rows]


def count(  # noqa: PLR0913
    corpus: str,
    *,
    file: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
    contains: str | None = None,
) -> int:
    return _guarded(
        corpus,
        lambda: count_chunks(
            corpus,
            file=file,
            kind=kind,
            since=since,
            until=until,
            author=author,
            contains=contains,
        ),
    )


def search(  # noqa: PLR0913
    corpus: str,
    query: str,
    k: int = 10,
    *,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
) -> list[dict[str, Any]]:
    hits = _guarded(
        corpus,
        lambda: [
            {key: value for key, value in asdict(hit).items() if value is not None}
            for hit in _search(
                corpus, query, k=min(k, 50), since=since, until=until, author=author
            )
        ],
    )
    # Over a present index, an unfiltered top-k always has hits; none means the
    # query was not embedded (model unavailable or the call failed).
    if not hits and k > 0 and not (since or until or author):
        raise RuntimeError(
            "search() could not embed the query, so this is not an absence. "
            "Use chunks(contains=...) for exact text instead."
        )
    return hits


def discover(query: str = "") -> list[dict[str, Any]]:
    run = _run.get(None)
    if run is None:
        return []
    return discover_ops(run.ops, query)


def call(name: str, args: dict[str, Any] | None = None) -> str:
    """Invoke a captured read-only server tool from inside `execute`."""
    run = _run.get(None)
    if run is None or not run.ops:
        raise RuntimeError("No server operations are registered in this execute run.")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Operation name must be a non-empty string.")
    if name == "search":
        q = ""
        if isinstance(args, dict):
            q = str(args.get("query") or "")
        return json.dumps(
            discover_ops(run.ops, q), ensure_ascii=False, separators=(",", ":")
        )
    op = run.ops.get(name)
    if op is None:
        raise ValueError(
            f"Unknown or non-read-only operation {name!r}. "
            "Call discover() to list available operations."
        )
    run.tool_calls += 1
    if run.tool_calls > _MAX_TOOL_CALLS:
        raise RuntimeError(
            f"Host tool-call budget exhausted ({_MAX_TOOL_CALLS} calls per execute run)."
        )
    payload: dict[str, Any] = {} if args is None else args
    if not isinstance(payload, dict):
        raise ValueError("Tool arguments must be a dict (or None).")
    try:
        validated = op.arg_model.model_validate(payload)
    except ValidationError as exc:
        issues = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ValueError(f"Invalid arguments for {name}: {issues}") from None
    kwargs = {
        field_name: getattr(validated, field_name)
        for field_name in type(validated).model_fields
    }
    return op.sync_fn(**kwargs)


_MODULE = ExternalModule(
    {
        "corpora": list_wgs,
        "chunks": chunks,
        "count": count,
        "search": search,
        "discover": discover,
        "call": call,
    },
    stubs=STUBS,
)

_pool: Monty | None = None
_pool_lock = threading.Lock()


def _monty() -> Monty:
    """The process-wide worker pool, started on first use."""
    global _pool  # noqa: PLW0603
    with _pool_lock:
        if _pool is None:
            pool = Monty()
            pool.__enter__()  # noqa: PLC2801 -- lives for the process, not a `with`
            atexit.register(pool.__exit__, None, None, None)
            _pool = pool
        return _pool


def tool_execute(code: str, *, ops: Optional[Dict[str, _Op]] = None) -> str:
    """Run `code` in a fresh sandbox session; return what it printed plus the
    value of its last expression (JSON), or the sandbox's error."""
    printed = CollectString(max_bytes=_MAX_OUTPUT_CHARS)
    run = _Run(ops=ops or {})
    token = _run.set(run)
    try:
        with _monty().checkout(
            external_modules={"ietf": _MODULE}, limits=_LIMITS
        ) as session:
            result = session.feed_run(code, print_callback=printed)
    except MontyError as exc:
        display = getattr(exc, "display", None)
        return f"Error:\n{display() if display else exc}"
    finally:
        _run.reset(token)
    out = printed.output
    if result is not None:
        out += json.dumps(
            result, ensure_ascii=False, separators=(",", ":"), default=str
        )
    if len(out) > _MAX_OUTPUT_CHARS:
        out = out[:_MAX_OUTPUT_CHARS] + "\n… [truncated: return less, or aggregate]"
    out = out or "(no output: end with an expression or print())"
    # Same guards as the read tools: frame on top, nudge as a footer.
    if run.capped:
        out += (
            f"\n\n> chunks() returned its full `limit` in {run.capped} call(s), "
            "so those lists may be cut off and len() of them is not a total. "
            "Use count() for totals, or narrow with since/until/file."
        )
    # One frame, for the biggest qualifying thread across every corpus read.
    biggest = max(
        (
            (best[0], wg, best[2])
            for wg, files in run.files.items()
            if (best := _biggest_grounding_thread(wg, sorted(files)))
        ),
        default=None,
    )
    frame = grounding_frame(biggest[1], [biggest[2]]) if biggest else ""
    nudge = participation_nudge([f for fs in run.files.values() for f in fs])
    return (
        frame + ("\n" if frame else "") + out + (f"\n\n---\n\n{nudge}" if nudge else "")
    )


def _tool_search(ops: Dict[str, _Op], query: str = "") -> str:
    return json.dumps(
        discover_ops(ops, query), ensure_ascii=False, separators=(",", ":")
    )


_SEARCH_DESCRIPTION = (
    "Discover available read-only IETF operations and their input schemas by "
    "keyword. Empty query lists every operation callable inside `execute` via "
    "`ietf.call(name, args)`; non-empty query returns matching descriptions and "
    "JSON input schemas."
)

_EXECUTE_DESCRIPTION = (
    """Run Python in a read-only sandbox over corpora and tools, returning only the answer.

Use for loops, filtering, counting, cross-corpus joins, or invoking specialized
operations discovered via `search`. Import the API with
`from ietf import call, corpora, chunks, count, search, discover`. The value of
the last expression is returned as JSON, after anything printed:

```python
from ietf import corpora, count
posts = {c: count(c, author="Mark Nottingham", since="2026-08-01", kind="threads")
         for c in corpora()}
{c: n for c, n in posts.items() if n}
```

Or invoke any read-only server operation:

```python
from ietf import call
call("tally_positions", {"corpus": "httpbis", "query": "cache groups"})
```

No filesystem, network, secrets or third-party imports. Limits: 20 s CPU,
60 `call()` hops, 60k output chars. Counting is not consensus
(`read_ietf_interpretation_norms`).

API (`ietf` module):

"""
    + STUBS
)


def instructions_for(mode: CodeMode) -> str:
    """Guidance appended to MCP server instructions when code mode is active."""
    if mode == "pure":
        return (
            "\n\n**Code mode (pure):** `search` discovers available read-only "
            "operations and their input schemas; `execute` runs Python in a "
            "read-only sandbox with `from ietf import call, corpora, chunks, "
            "count, search, discover`. Call `search()` first when unsure of an "
            "operation's name or parameters, and use `execute` to combine "
            "lookups, loops, counts and joins in one round trip."
        )
    return (
        "\n\n**Code mode (hybrid):** Core single-lookup tools stay directly "
        "callable. Use `search(query)` to discover secondary/specialized "
        "operations (e.g. `tally_positions`, `find_citations`, `which_corpus`, "
        "`get_issue`, `get_chunk_text`, `get_by_url`, `read_topic`, "
        "`review_record`, `posted_drafts`, `diff_draft`, `person_attendance`, "
        "`list_milestones`, `list_files`) and their input schemas, and "
        "`execute` (Python with `from ietf import call, corpora, chunks, "
        "count, search, discover`) to invoke them or to run multi-step loops, "
        "counts and cross-corpus joins in one round trip."
    )


def _snapshot_read_ops(server: "MCPServer") -> Dict[str, _Op]:
    """Capture every registered read-only tool on `server` before pruning."""
    ops: Dict[str, _Op] = {}
    tools = getattr(getattr(server, "_tool_manager", None), "_tools", {})
    for name, tool in tools.items():
        if name in {"search", "execute"}:
            continue
        ann = getattr(tool, "annotations", None)
        if ann is None or ann.read_only_hint is not True:
            continue
        sync_fn = getattr(tool.fn, "_ietf_sync", None)
        if sync_fn is None:
            continue
        ops[name] = _Op(
            name=name,
            title=tool.title or name,
            description=tool.description or "",
            parameters=tool.parameters,
            arg_model=tool.fn_metadata.arg_model,
            sync_fn=sync_fn,
        )
    return ops


def apply(server: "MCPServer", mode: CodeMode = "hybrid") -> None:
    """Apply code mode to `server`: snapshot read-only ops, prune non-direct
    tools, and register `search` + `execute`."""
    ops = _snapshot_read_ops(server)
    keep = DIRECT_PURE if mode == "pure" else DIRECT_HYBRID
    tools = getattr(getattr(server, "_tool_manager", None), "_tools", {})
    for name in list(tools):
        if name not in keep:
            server.remove_tool(name)

    @server.tool(description=_SEARCH_DESCRIPTION, **offline_read("Search tools"))
    async def search(query: str = "") -> str:
        return await offload_tool(_tool_search, ops, query)

    @server.tool(description=_EXECUTE_DESCRIPTION, **gated_read("Execute code"))
    async def execute(code: str) -> str:
        return await offload_scan_tool(tool_execute, code, ops=ops)

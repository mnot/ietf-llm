"""The wire contract of every registered MCP tool.

Each tool is a `tool_*` function (what most tests call) and an `async def`
closure in its module's `register()` (what a client calls). The closure owns
the parameter names and defaults, the `LooseStr` coercion and the positional
order into `tool_*`, so a test that only calls `tool_*` cannot see a swapped
argument, a renamed parameter or a drifted default.

`CASES` is deliberately a second copy of that mapping, keyed by tool name: a
tool missing from it fails `test_every_registered_tool_has_a_case`, so a new
tool has to say how it is called.

Two checks run off the table:

* `_offload` is stubbed to record what the closure hands to `tool_*`, and that
  is compared with the table: for every tool, with all arguments given and with
  only the required ones (which pins each wrapper default to the `tool_*`
  default).
* The tools that work offline are called through `server.call_tool` and the
  text compared with a direct `tool_*` call.

The unknown-corpus check is driven from the same table and the registry's
schemas, so a tool added with a `corpus` parameter is covered automatically.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
from conftest import write_cache_file
from mcp.server.mcpserver import MCPServer
from test_search_filters import _build_with_stub

from ietf_llm.mcp import (
    chunks,
    citations,
    common,
    corpus,
    debug_log,
    digest,
    drafts,
    gather,
    grep,
    groups,
    meetings,
    norms,
    rfc_text,
    rfcs,
    search,
    topic,
)
from ietf_llm.mcp.server import _register_tools

THREAD = "threads/2026-04-10-mlkem.md"
DRAFT = "draft-ietf-wg-foo"


@dataclass(frozen=True)
class Case:
    """How one tool is called.

    `target` is the function the closure must reach, `wire` the arguments a
    client sends (every parameter, none at its default where one exists), and
    `params` what `target` must receive for them, by its own parameter names.
    `defaults` fills in a parameter the closure supplies itself where `target`
    has no default of its own.
    """

    target: Callable[..., str]
    wire: Dict[str, Any]
    params: Dict[str, Any]
    defaults: Dict[str, Any] = field(default_factory=dict)
    #: False for a tool that reaches the network or writes, which can only be
    #: checked against what it is handed.
    offline: bool = True


CASES: Dict[str, Case] = {
    "list_corpora": Case(corpus.tool_list_corpora, {}, {}),
    "find_efforts": Case(
        corpus.tool_find_efforts,
        {"query": "mlkem", "limit": 3},
        {"query": "mlkem", "limit": 3},
    ),
    "which_corpus": Case(
        corpus.tool_which_corpus,
        {"query": "mlkem", "limit": 3},
        {"query": "mlkem", "limit": 3},
    ),
    "overview": Case(
        corpus.tool_overview,
        {"corpus": "wg", "live": True},
        {"wg": "wg", "live": True},
    ),
    "list_labels": Case(corpus.tool_list_labels, {"corpus": "wg"}, {"wg": "wg"}),
    "list_files": Case(
        corpus.tool_list_files,
        {"corpus": "wg", "pattern": "threads/*"},
        {"wg": "wg", "pattern": "threads/*"},
    ),
    "search_rfc_index": Case(
        rfcs._search_rfc_index,
        {
            "query": 9110,
            "status": "internet-standard",
            "stream": "ietf",
            "level": "std",
            "group": "httpbis",
            "limit": 7,
        },
        {
            "query": "9110",
            "status": "internet-standard",
            "stream": "ietf",
            "level": "std",
            "group": "httpbis",
            "limit": 7,
        },
        defaults={
            "status": None,
            "stream": None,
            "level": None,
            "group": None,
            "limit": 50,
        },
    ),
    "get_rfc_info": Case(
        rfcs._render_rfc_live, {"rfc": 9110}, {"number": "9110"}
    ),
    "get_group_info": Case(
        groups.tool_get_group_info,
        {"acronym": "httpbis", "include_charter": False},
        {"acronym": "httpbis", "include_charter": False},
    ),
    "search_groups": Case(
        groups.tool_search_groups,
        {"query": "http", "area": "art", "state": "active", "kind": "wg", "limit": 4},
        {"query": "http", "area": "art", "state": "active", "kind": "wg", "limit": 4},
    ),
    "list_milestones": Case(
        groups.tool_list_milestones,
        {
            "group": "httpbis",
            "area": "art",
            "status": "all",
            "due_before": "2027-01-01",
            "due_after": "2026-01-01",
            "include_closed_groups": True,
            "limit": 5,
        },
        {
            "group": "httpbis",
            "area": "art",
            "status": "all",
            "due_before": "2027-01-01",
            "due_after": "2026-01-01",
            "include_closed_groups": True,
            "limit": 5,
        },
        defaults={
            "group": None,
            "area": None,
            "status": "open",
            "due_before": None,
            "due_after": None,
            "include_closed_groups": False,
            "limit": 50,
        },
    ),
    "group_timeline": Case(
        groups.tool_group_timeline,
        {"acronym": "httpbis", "year": 2025},
        {"acronym": "httpbis", "year": 2025},
    ),
    "search_rfc_text": Case(
        rfc_text.tool_search_rfc_text,
        {
            "query": "caching",
            "rfc": 9111,
            "limit": 2,
            "sections_per_rfc": 1,
            "snippet_chars": 100,
        },
        {
            "query": "caching",
            "rfc": "9111",
            "limit": 2,
            "sections_per_rfc": 1,
            "snippet_chars": 100,
        },
    ),
    "get_rfc_section": Case(
        rfc_text.tool_get_rfc_section,
        {"rfc": 9111, "section": "Section 3"},
        {"number": "9111", "section": "Section 3"},
    ),
    "read_ietf_interpretation_norms": Case(
        norms.tool_read_interpretation_norms, {}, {}
    ),
    "read_ietf_participation_norms": Case(
        norms.tool_read_participation_norms, {}, {}
    ),
    "find_citations": Case(
        citations.tool_find_citations,
        {"corpus": "wg", "draft_name": DRAFT, "file_pattern": "threads/*"},
        {"wg": "wg", "draft_name": DRAFT, "file_pattern": "threads/*"},
    ),
    "find_message_citations": Case(
        citations.tool_find_message_citations,
        {"corpus": "wg", "file": THREAD, "chunk_idx": 1},
        {"wg": "wg", "file": THREAD, "chunk_idx": 1},
    ),
    "read_digest": Case(
        digest.tool_read_digest,
        {
            "corpus": "wg",
            "kind": "threads",
            "state": "open",
            "label": "x",
            "author": "Alice",
            "role": "author",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "event_kind": "ballot",
            "min_messages": 2,
            "limit": 1,
            "include_bodies": True,
            "subject": "MLKEM",
            "sort": "activity",
            "exclude_mechanical": True,
            "org": "Example",
            "email_domain": "example.com",
            "full": True,
        },
        {
            "wg": "wg",
            "kind": "threads",
            "state": "open",
            "label": "x",
            "author": "Alice",
            "role": "author",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "event_kind": "ballot",
            "min_messages": 2,
            "limit": 1,
            "include_bodies": True,
            "subject": "MLKEM",
            "sort": "activity",
            "exclude_mechanical": True,
            "org": "Example",
            "email_domain": "example.com",
            "full": True,
        },
    ),
    "search_corpus": Case(
        search.tool_search,
        {
            "corpus": "wg",
            "query": "mlkem",
            "limit": 3,
            "file_pattern": "threads/*",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "sort": "date",
            "group_by": "file",
            "author": "Alice",
            "role": "author",
            "snippet_chars": 90,
            "collapse_versions": False,
            "diversify": False,
        },
        {
            "wg": "wg",
            "query": "mlkem",
            "k": 3,
            "file_pattern": "threads/*",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "sort": "date",
            "group_by": "file",
            "author": "Alice",
            "role": "author",
            "snippet_chars": 90,
            "collapse_versions": False,
            "diversify": False,
        },
    ),
    "find_related": Case(
        search.tool_find_related,
        {
            "corpus": "wg",
            "file": THREAD,
            "chunk_idx": 1,
            "limit": 3,
            "file_pattern": "threads/*",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "group_by": "file",
            "snippet_chars": 90,
            "diversify": False,
            "collapse_versions": False,
        },
        {
            "wg": "wg",
            "file": THREAD,
            "chunk_idx": 1,
            "k": 3,
            "file_pattern": "threads/*",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "group_by": "file",
            "snippet_chars": 90,
            "diversify": False,
            "collapse_versions": False,
        },
    ),
    "search_corpora": Case(
        search.tool_search_corpora,
        {
            "corpora": ["wg", "other"],
            "query": "mlkem",
            "limit": 3,
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "author": "Alice",
            "role": "author",
            "snippet_chars": 90,
            "collapse_versions": False,
        },
        {
            "corpora": ["wg", "other"],
            "query": "mlkem",
            "k": 3,
            "since": "2026-04-01",
            "until": "2026-05-01",
            "label": "x",
            "state": "open",
            "author": "Alice",
            "role": "author",
            "snippet_chars": 90,
            "collapse_versions": False,
        },
    ),
    "grep_corpus": Case(
        grep.tool_grep_corpus,
        {
            "corpus": "wg",
            "pattern": "MLKEM",
            "file_pattern": "threads/*",
            "regex": True,
            "case_sensitive": True,
            "limit": 4,
            "context": 3,
            "files_only": True,
            "max_per_file": 2,
        },
        {
            "wg": "wg",
            "pattern": "MLKEM",
            "file_pattern": "threads/*",
            "regex": True,
            "case_sensitive": True,
            "limit": 4,
            "context": 3,
            "files_only": True,
            "max_per_file": 2,
        },
    ),
    "find_replies": Case(
        topic.tool_find_replies,
        {"corpus": "wg", "file": THREAD, "chunk_idx": 1, "max_messages": 3},
        {"wg": "wg", "file": THREAD, "chunk_idx": 1, "max_messages": 3},
    ),
    "tally_positions": Case(
        topic.tool_tally_positions,
        {"corpus": "wg", "file": THREAD},
        {"wg": "wg", "file": THREAD},
    ),
    "read_topic": Case(
        topic.tool_read_topic,
        {
            "corpus": "wg",
            "query": "mlkem",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "file_pattern": "threads/*",
            "limit": 3,
            "include_replies": True,
            "body_chars": 90,
        },
        {
            "wg": "wg",
            "query": "mlkem",
            "since": "2026-04-01",
            "until": "2026-05-01",
            "file_pattern": "threads/*",
            "k": 3,
            "include_replies": True,
            "body_chars": 90,
        },
    ),
    "get_chunk_text": Case(
        chunks.tool_get_chunk,
        {"corpus": "wg", "file": THREAD, "chunk_idx": 0, "end_chunk_idx": 1},
        {"wg": "wg", "file": THREAD, "chunk_idx": 0, "end_chunk_idx": 1},
    ),
    "get_chunks_batch": Case(
        chunks.tool_get_chunks_batch,
        {"corpus": "wg", "requests": [{"file": THREAD, "chunk_idx": 1}]},
        {"wg": "wg", "requests": [{"file": THREAD, "chunk_idx": 1}]},
    ),
    "get_by_url": Case(
        chunks.tool_get_by_url,
        {"corpus": "wg", "url": "https://mailarchive.ietf.org/arch/msg/wg/aaa/"},
        {"wg": "wg", "url": "https://mailarchive.ietf.org/arch/msg/wg/aaa/"},
    ),
    "read_file_section": Case(
        chunks.tool_read_file_section,
        {"corpus": "wg", "file": THREAD, "start_line": 3, "max_lines": 5},
        {"wg": "wg", "file": THREAD, "start_line": 3, "max_lines": 5},
    ),
    "draft_authors": Case(
        drafts.tool_draft_authors, {"name": DRAFT}, {"name": DRAFT}
    ),
    "list_drafts": Case(
        drafts.tool_list_drafts,
        {"corpus": "wg", "state": "active"},
        {"wg": "wg", "state": "active"},
    ),
    "get_draft": Case(
        drafts.tool_get_draft,
        {"name": DRAFT, "section": "1", "start_line": 2, "max_lines": 9},
        {"name": DRAFT, "section": "1", "start_line": 2, "max_lines": 9},
    ),
    "get_issue": Case(
        drafts.tool_get_issue,
        {"corpus": "wg", "number": 1, "repo": "org/repo", "start_line": 2, "max_lines": 9},
        {"wg": "wg", "number": "1", "repo": "org/repo", "start_line": 2, "max_lines": 9},
    ),
    "list_meetings": Case(meetings.tool_list_meetings, {"corpus": "wg"}, {"wg": "wg"}),
    "read_minutes": Case(
        meetings.tool_read_minutes,
        {"corpus": "wg", "meeting": 125},
        {"wg": "wg", "meeting": "125"},
    ),
    "get_session_log": Case(
        gather.tool_get_session_log,
        {"limit": 7, "since_seconds": 60.0},
        {"limit": 7, "since_seconds": 60.0},
        defaults={"limit": 200, "since_seconds": None},
        offline=False,
    ),
    "meeting_schedule": Case(
        meetings.tool_meeting_schedule,
        {"corpus": "wg", "meeting": 125},
        {"corpus": "wg", "meeting": "125"},
        offline=False,
    ),
    "draft_status": Case(
        drafts.tool_draft_status, {"name": DRAFT}, {"name": DRAFT}, offline=False
    ),
    "review_record": Case(
        drafts.tool_review_record, {"name": DRAFT}, {"name": DRAFT}, offline=False
    ),
    "suggest_github_repos": Case(
        gather.tool_suggest_github_repos,
        {"corpus": "wg"},
        {"corpus": "wg"},
        offline=False,
    ),
    "gather_status": Case(
        gather.tool_gather_status,
        {"corpus": "wg", "wait": 1.5},
        {"corpus": "wg", "wait": 1.5},
        offline=False,
    ),
    "start_gather": Case(
        gather.tool_start_gather,
        {
            "corpus": "wg",
            "mailing_list": ["ml"],
            "draft": ["draft-a"],
            "github": ["org/repo"],
            "author": "Alice",
            "new_drafts": True,
            "months": 6,
            "add_mentioned_drafts": True,
            "include_related_drafts": True,
            "github_label": ["l1"],
            "exclude_github_label": ["l2"],
            "force": True,
            "wait": 2.5,
        },
        {
            "corpus": "wg",
            "mailing_list": ["ml"],
            "draft": ["draft-a"],
            "github": ["org/repo"],
            "author": "Alice",
            "new_drafts": True,
            "months": 6,
            "add_mentioned_drafts": True,
            "include_related_drafts": True,
            "github_label": ["l1"],
            "exclude_github_label": ["l2"],
            "force": True,
            "wait": 2.5,
        },
        offline=False,
    ),
    "stop_gather": Case(
        gather.tool_stop_gather,
        {"corpus": "wg", "token": "tok"},
        {"corpus": "wg", "token": "tok"},
        offline=False,
    ),
}

#: Tools that take a corpus but do not answer "Unknown corpus" for one that is
#: absent, and why. The registered tools not named here must.
NX_EXEMPT: Dict[str, str] = {
    "find_related": "a corpus with no index answers 'no related chunks'; only "
    "the corpus name is asserted",
    "start_gather": "creates the corpus",
    "stop_gather": "acts on a gather token, not on cached files",
    "gather_status": "reports on gathers, including ones not yet cached",
    "suggest_github_repos": "reads the Datatracker, not the cache",
    "meeting_schedule": "reads the Datatracker, not the cache",
}

def _server(
    monkeypatch: pytest.MonkeyPatch, *, gather_on: bool, debug: bool = False
) -> MCPServer:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1" if gather_on else "0")
    monkeypatch.setattr(debug_log, "_enabled", debug)
    server = MCPServer("t")
    _register_tools(server)
    return server


def _text(result: Any) -> str:
    assert not getattr(result, "is_error", False), result
    return "".join(c.text for c in result.content)


async def _tools(server: MCPServer) -> Dict[str, Any]:
    return {t.name: t for t in await server.list_tools()}


def _bound(case: Case, params: Dict[str, Any]) -> Dict[str, Any]:
    """`target`'s arguments for `params`, as `bind` would see them, with their
    types so that `1` and `True` are not interchangeable."""
    bound = inspect.signature(case.target).bind(**{**case.defaults, **params})
    bound.apply_defaults()
    return _strict(bound.arguments)


def _strict(arguments: Any) -> Dict[str, Any]:
    return {k: (type(v), v) for k, v in arguments.items()}


def _passes(case: Case) -> Iterator[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """The table's own arguments, then passes that give each boolean parameter
    a distinct bit pattern: two booleans cannot differ in one pass if both
    must be non-default, and a swap between equal values goes unseen."""
    yield case.wire, case.params
    flags = [k for k, v in case.wire.items() if isinstance(v, bool)]
    for bit in range((len(flags) - 1).bit_length()):
        wire, params = dict(case.wire), dict(case.params)
        for i, flag in enumerate(flags):
            wire[flag] = params[flag] = bool(i >> bit & 1)
        yield wire, params


def _required_only(case: Case, required: List[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The wire arguments with only the required ones, and what `target` must
    receive: the values for `target`'s own required parameters, the rest left
    to defaults."""
    wire = {k: case.wire[k] for k in required}
    sig = inspect.signature(case.target)
    params = {
        p: v
        for p, v in case.params.items()
        if sig.parameters[p].default is inspect.Parameter.empty
        and p not in case.defaults
    }
    return wire, params


@pytest.fixture(name="recorded")
def _recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> List[Tuple[Callable[..., str], Dict[str, Any]]]:
    """Stub the offload hop: record what each closure passes to `tool_*`
    instead of running it, so the network and write tools can be exercised.
    `_offload` and `_offload_scan` both end in `common._run_offloaded`."""
    calls: List[Tuple[Callable[..., str], Dict[str, Any]]] = []

    async def spy(
        _limiter: object, fn: Callable[..., str], args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> str:
        bound = inspect.signature(fn).bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append((fn, dict(bound.arguments)))
        return ""

    monkeypatch.setattr(common, "_run_offloaded", spy)
    return calls


@pytest.mark.anyio
async def test_every_registered_tool_has_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    on = await _tools(_server(monkeypatch, gather_on=True, debug=True))
    off = await _tools(_server(monkeypatch, gather_on=False))
    assert set(on) == set(CASES), "add the new tool to CASES (or drop a stale entry)"
    assert set(off) <= set(on)


@pytest.mark.anyio
async def test_each_case_matches_the_registered_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table must send what the schema declares: a parameter renamed or
    added in a closure is a case that no longer exercises it."""
    tools = await _tools(_server(monkeypatch, gather_on=True, debug=True))
    for name, case in CASES.items():
        schema = tools[name].input_schema
        assert set(case.wire) == set(schema.get("properties", {})), name
        assert set(schema.get("required", [])) <= set(case.wire), name


def test_no_two_arguments_in_a_case_are_interchangeable() -> None:
    """A swap between two parameters is only visible if their values differ."""
    wrong: List[str] = []
    for name, case in CASES.items():
        values = [repr(v) for v in case.wire.values() if not isinstance(v, bool)]
        if len(values) != len(set(values)):
            wrong.append(name)
        flags = [k for k, v in case.wire.items() if isinstance(v, bool)]
        for i, a in enumerate(flags):
            for b in flags[i + 1 :]:
                if all(w[a] == w[b] for w, _ in _passes(case)):
                    wrong.append(f"{name}: {a}/{b}")
    assert not wrong


@pytest.mark.anyio
async def test_a_closure_passes_every_argument_to_the_right_parameter(
    monkeypatch: pytest.MonkeyPatch,
    recorded: List[Tuple[Callable[..., str], Dict[str, Any]]],
) -> None:
    server = _server(monkeypatch, gather_on=True, debug=True)
    wrong: List[str] = []
    for name, case in CASES.items():
        for wire, params in _passes(case):
            recorded.clear()
            await server.call_tool(name, dict(wire))
            if [(f, _strict(a)) for f, a in recorded] != [
                (case.target, _bound(case, params))
            ]:
                wrong.append(f"{name}: sent {wire}, got {recorded}")
    assert not wrong


@pytest.mark.anyio
async def test_a_closure_default_matches_the_tool_default(
    monkeypatch: pytest.MonkeyPatch,
    recorded: List[Tuple[Callable[..., str], Dict[str, Any]]],
) -> None:
    server = _server(monkeypatch, gather_on=True, debug=True)
    tools = await _tools(server)
    wrong: List[str] = []
    for name, case in CASES.items():
        wire, params = _required_only(case, tools[name].input_schema.get("required", []))
        recorded.clear()
        await server.call_tool(name, wire)
        if [(f, _strict(a)) for f, a in recorded] != [(case.target, _bound(case, params))]:
            wrong.append(f"{name}: got {recorded}")
    assert not wrong


# --- the same calls, for real ---------------------------------------------


@pytest.fixture(name="seeded")
def _seeded(isolated_home: Path) -> Path:
    write_cache_file(
        isolated_home,
        "wg",
        THREAD,
        "# MLKEM\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Alice\n\n"
        "_Subject:_ MLKEM\n"
        "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/aaa/\n\n"
        "Body about MLKEM.\n\n"
        "### [2] 2026-04-11 09:00 — Bob (reply to [1])\n\n"
        "_Subject:_ Re: MLKEM\n"
        "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/bbb/\n\n"
        "A reply.\n",
    )
    write_cache_file(isolated_home, "wg", "digests/index.md", "# wg digest\nhello\n")
    write_cache_file(
        isolated_home,
        "wg",
        "digests/threads.md",
        "# wg: threads\n\n"
        "| Subject | Msgs | Participants | First | Last | File |\n"
        "|---|---|---|---|---|---|\n"
        f"| MLKEM | 2 | 2 | 2026-04-10 | 2026-04-11 | `{THREAD}` |\n",
    )
    # A thread and an issue cite the draft, so `file_pattern` changes the reply.
    write_cache_file(
        isolated_home,
        "wg",
        "digests/citations.md",
        "# Draft citations\n\n"
        f"## `{DRAFT}` (2 citations)\n\n"
        "- `issues/org-repo/1.md` [chunk 1] — _see the draft_\n"
        f"- `{THREAD}` [chunk 1] — _the draft again_\n\n",
    )
    write_cache_file(
        isolated_home, "wg", "group.md", "# wg\n**Name:** Test Group\n**Status:** active\n"
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md", "# First\n\nbody of issue 1\n\n_Labels:_ x\n"
    )
    write_cache_file(
        isolated_home, "wg", "meetings/ietf125/minutes.md", "# minutes\nAlice spoke\n"
    )
    write_cache_file(
        isolated_home,
        "wg",
        f"drafts/{DRAFT}-00.txt",
        "Internet-Draft\n\n1. Intro\n\n   Hello.\n\n"
        "Authors' Addresses\n\n   Alice\n   Email: a@example.com\n",
    )
    _build_with_stub("wg", isolated_home)
    return isolated_home


@pytest.mark.anyio
async def test_the_wire_call_returns_what_the_direct_call_does(
    monkeypatch: pytest.MonkeyPatch, seeded: Path
) -> None:
    """One seeded corpus for all of them: building its index is the slow part."""
    server = _server(monkeypatch, gather_on=False)
    tools = await _tools(server)
    wrong: List[str] = []
    for name, case in CASES.items():
        if not case.offline:
            continue
        assert name in tools, f"{name} is offline but not registered with gather off"
        required = tools[name].input_schema.get("required", [])
        required_wire, required_params = _required_only(case, required)
        for label, wire, params in (
            ("all args", case.wire, case.params),
            ("required only", required_wire, required_params),
        ):
            over_the_wire = _text(await server.call_tool(name, dict(wire)))
            direct = case.target(**{**case.defaults, **params})
            if over_the_wire != direct or over_the_wire.startswith("Error"):
                wrong.append(f"{name} ({label}): {over_the_wire[:80]!r}")
    assert not wrong


# --- a typo'd corpus ------------------------------------------------------

NX = "typo-corpus-xyz"


def _corpus_param(tool: Any) -> Optional[str]:
    props = tool.input_schema.get("properties", {})
    return next((p for p in ("corpus", "wg") if p in props), None)


@pytest.mark.anyio
async def test_every_corpus_tool_rejects_an_unknown_corpus_without_a_cache_dir(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    server = _server(monkeypatch, gather_on=False)
    cache_dir = isolated_home / ".cache" / "ietf-llm" / NX
    checked = set()
    for name, tool in (await _tools(server)).items():
        param = _corpus_param(tool)
        if param is None:
            continue
        out = _text(await server.call_tool(name, {**CASES[name].wire, param: NX}))
        if name in NX_EXEMPT:
            # Weaker on purpose: the `--embed` hint it gives satisfies this.
            assert NX in out, f"{name}: {out[:120]!r}"
        else:
            assert f"Unknown corpus '{NX}'" in out, f"{name}: {out[:120]!r}"
        assert not cache_dir.exists(), f"{name} created a cache dir for a typo"
        checked.add(name)
    # The tools the hand-kept table this replaced did not reach.
    assert {
        "find_related",
        "get_issue",
        "list_drafts",
        "list_meetings",
        "read_minutes",
        "grep_corpus",
    } <= checked


@pytest.mark.anyio
async def test_the_gather_tools_that_can_run_offline_create_no_cache_dir_for_a_typo(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    """The rest of `NX_EXEMPT` creates the corpus or reads the Datatracker."""
    server = _server(monkeypatch, gather_on=True)
    for name in ("gather_status", "stop_gather"):
        out = _text(await server.call_tool(name, {**CASES[name].wire, "corpus": NX}))
        assert NX in out, f"{name}: {out[:120]!r}"
    assert not (isolated_home / ".cache" / "ietf-llm" / NX).exists()


@pytest.mark.anyio
async def test_a_corpus_tool_only_registered_with_gather_is_exempt_on_purpose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unknown-corpus check runs with gather off, so a gather-only tool
    needs its own entry in `NX_EXEMPT`, with the reason it cannot be held to
    it."""
    on = await _tools(_server(monkeypatch, gather_on=True, debug=True))
    off = await _tools(_server(monkeypatch, gather_on=False))
    for name, tool in on.items():
        if name not in off and _corpus_param(tool) is not None:
            assert name in NX_EXEMPT, name
    assert set(NX_EXEMPT) <= set(on)


@pytest.mark.anyio
async def test_a_draft_tool_answers_an_unknown_draft_without_a_cache_dir(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    """`draft_authors` and `get_draft` take a draft name, not a corpus."""
    server = _server(monkeypatch, gather_on=False)
    checked = []
    for name, tool in (await _tools(server)).items():
        if "name" in tool.input_schema.get("properties", {}) and CASES[name].offline:
            wire = {**CASES[name].wire, "name": "draft-ietf-nope-zzz"}
            out = _text(await server.call_tool(name, wire))
            assert "draft-ietf-nope-zzz" in out and "No cached" in out, f"{name}: {out[:120]!r}"
            checked.append(name)
    assert sorted(checked) == ["draft_authors", "get_draft"]
    assert not any((isolated_home / ".cache" / "ietf-llm").glob("*"))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,wire",
    [("get_draft", {"name": DRAFT}), ("get_rfc_section", {"rfc": 9111})],
)
async def test_a_numeric_section_reaches_the_tool_as_a_string(
    monkeypatch: pytest.MonkeyPatch,
    recorded: List[Tuple[Callable[..., str], Dict[str, Any]]],
    name: str,
    wire: Dict[str, Any],
) -> None:
    """A client may send `3.1` as a number; the closure turns it into text,
    and warns only when a float could have lost a trailing zero."""
    server = _server(monkeypatch, gather_on=False)
    for sent, got, noted in [
        (3, "3", False),
        (3.0, "3", False),
        (3.1, "3.1", True),
        ("3.10", "3.10", False),
    ]:
        recorded.clear()
        out = _text(await server.call_tool(name, {**wire, "section": sent}))
        assert [a["section"] for _, a in recorded] == [got], sent
        assert ("arrived as the number 3.1" in out) is noted, sent
        assert out.startswith("_Note:") is noted, sent

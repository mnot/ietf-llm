"""The wire contract of the registered MCP tools.

A client calls an `async` wrapper; most tests call the `tool_*` function
behind it. `wire.register_tool` builds most wrappers from the `tool_*`
signature (renaming `wg` and `k`, widening `LooseParam`, hiding keyword-only
parameters). A few are still written by hand in their module's `register()`,
and those own their parameter names, defaults and coercion, so a test that only
calls `tool_*` cannot see a swapped argument or a drifted default.

`CASES` holds every hand-written tool (`test_every_hand_written_tool_has_a_case`
finds them among the registered tools) and one generated tool for each thing
`register_tool` changes. Two checks run off it:

* `offload_tool` is stubbed to record what the wrapper hands to `tool_*`, and that
  is compared with the table, with all arguments given and with only the
  required ones (which pins each wrapper default to the `tool_*` default).
* Each tool is called through `server.call_tool` and the text compared with a
  direct `tool_*` call.

The unknown-corpus and unknown-draft checks run over every registered tool,
with arguments from `SAMPLE`, so a tool added with a `corpus` parameter is
covered automatically.
"""

from __future__ import annotations

import functools
import inspect
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import pytest
from conftest import write_cache_file
from mcp.server.mcpserver import MCPServer
from test_search_filters import _build_with_stub

from ietf_llm.gather import runner as gather_runner
from ietf_llm.mcp import chunks, debug_log, drafts, offload, rfc_text, search
from ietf_llm.mcp.annotations import offline_read
from ietf_llm.mcp.server import _register_tools
from ietf_llm.mcp.wire import register_tool

THREAD = "threads/2026-04-10-mlkem.md"
DRAFT = "draft-ietf-wg-foo"


@dataclass(frozen=True)
class Case:
    """How one tool is called.

    `target` is the function the wrapper must reach, `wire` the arguments a
    client sends (every parameter, none at its default where one exists), and
    `params` what `target` must receive for them, by its own parameter names.
    """

    target: Callable[..., str]
    wire: Dict[str, Any]
    params: Dict[str, Any]


CASES: Dict[str, Case] = {
    "get_draft": Case(
        drafts.tool_get_draft,
        {"name": DRAFT, "section": "1", "start_line": 2, "max_lines": 9},
        {"name": DRAFT, "section": "1", "start_line": 2, "max_lines": 9},
    ),
    "get_rfc_section": Case(
        rfc_text.tool_get_rfc_section,
        {"rfc": 9111, "section": "Section 3"},
        {"number": "9111", "section": "Section 3"},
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
    "get_issue": Case(
        drafts.tool_get_issue,
        {"corpus": "wg", "number": 1, "repo": "org/repo", "start_line": 2, "max_lines": 9},
        {"wg": "wg", "number": "1", "repo": "org/repo", "start_line": 2, "max_lines": 9},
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
    "get_chunk_text": Case(
        chunks.tool_get_chunk,
        {
            "corpus": "wg",
            "file": THREAD,
            "chunk_idx": 0,
            "end_chunk_idx": 1,
            "requests": [{"file": THREAD, "chunk_idx": 2}],
            "replies": True,
            "max_messages": 7,
        },
        {
            "wg": "wg",
            "file": THREAD,
            "chunk_idx": 0,
            "end_chunk_idx": 1,
            "requests": [{"file": THREAD, "chunk_idx": 2}],
            "replies": True,
            "max_messages": 7,
        },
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
    "meeting_schedule": "reads the Datatracker, not the cache",
}

#: A valid value for each required parameter of any tool, by name, for the
#: checks that call every registered tool.
SAMPLE: Dict[str, Any] = {
    "acronym": "httpbis",
    "chunk_idx": 0,
    "corpora": ["wg"],
    "corpus": "wg",
    "file": THREAD,
    "name": DRAFT,
    "number": "1",
    "pattern": "MLKEM",
    "query": "mlkem",
    "requests": [{"file": THREAD, "chunk_idx": 0}],
    "target": DRAFT,
    "rfc": "9111",
    "token": "tok",
    "url": "https://mailarchive.ietf.org/arch/msg/wg/aaa/",
}


def _sample(tool: Any) -> Dict[str, Any]:
    return {p: SAMPLE[p] for p in tool.input_schema.get("required", [])}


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
    bound = inspect.signature(case.target).bind(**params)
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
    }
    return wire, params


@pytest.fixture(name="recorded")
def _recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> List[Tuple[Callable[..., str], Dict[str, Any]]]:
    """Stub the offload hop: record what each wrapper passes to `tool_*`
    instead of running it. `offload_tool` and `offload_scan_tool` both end in
    `offload._run_offloaded`."""
    calls: List[Tuple[Callable[..., str], Dict[str, Any]]] = []

    async def spy(
        _limiter: object, fn: Callable[..., str], args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> str:
        bound = inspect.signature(fn).bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append((fn, dict(bound.arguments)))
        return ""

    monkeypatch.setattr(offload, "_run_offloaded", spy)
    return calls


def _hand_written(server: MCPServer) -> Set[str]:
    """Registered tools whose function `register_tool` did not build, however
    they were registered. The tool manager is private; nothing public says
    which function backs a tool."""
    return {
        t.name
        for t in server._tool_manager.list_tools()
        if t.fn.__module__ != register_tool.__module__
    }


@pytest.mark.anyio
async def test_every_hand_written_tool_has_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    on = _server(monkeypatch, gather_on=True, debug=True)
    off = await _tools(_server(monkeypatch, gather_on=False))
    hand_written = _hand_written(on)
    assert hand_written, "no hand-written tools found: is the check still looking?"
    assert hand_written <= set(CASES), "add the hand-written tool to CASES"
    assert set(CASES) <= set(off)


def test_register_tool_refuses_what_it_cannot_generate() -> None:
    def undocumented(wg: str) -> str:
        return wg

    def clash(wg: str, corpus: str) -> str:
        """Two parameters that are both `corpus` on the wire."""
        return wg + corpus

    def star(*names: str) -> str:
        """No wire form for `*args`."""
        return "".join(names)

    for fn in (undocumented, clash, star):
        with pytest.raises(ValueError):
            register_tool(MCPServer("t"), "t", fn, offline_read("T"))


@pytest.mark.anyio
async def test_each_case_matches_the_registered_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table must send what the schema declares: a parameter renamed or
    added is a case that no longer exercises it."""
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
async def test_a_wrapper_passes_every_argument_to_the_right_parameter(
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
async def test_a_wrapper_default_matches_the_tool_default(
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


#: One call per way `get_chunk_text` reads, which no single argument set covers.
_CHUNK_MODES: List[Dict[str, Any]] = [
    {"file": THREAD, "chunk_idx": 0, "end_chunk_idx": 1},
    {"requests": [{"file": THREAD, "chunk_idx": 1}]},
    {"file": THREAD, "chunk_idx": 1, "replies": True, "max_messages": 7},
]


@pytest.mark.anyio
async def test_the_wire_call_returns_what_the_direct_call_does(
    monkeypatch: pytest.MonkeyPatch, seeded: Path
) -> None:
    """One seeded corpus for all of them: building its index is the slow part."""
    server = _server(monkeypatch, gather_on=False)
    tools = await _tools(server)
    wrong: List[str] = []
    for name, case in CASES.items():
        required = tools[name].input_schema.get("required", [])
        required_wire, required_params = _required_only(case, required)
        for label, wire, params in (
            ("all args", case.wire, case.params),
            ("required only", required_wire, required_params),
        ):
            over_the_wire = _text(await server.call_tool(name, dict(wire)))
            direct = case.target(**params)
            if over_the_wire != direct or over_the_wire.startswith("Error"):
                wrong.append(f"{name} ({label}): {over_the_wire[:80]!r}")
    for mode in _CHUNK_MODES:
        over_the_wire = _text(
            await server.call_tool("get_chunk_text", {"corpus": "wg", **mode})
        )
        direct = chunks.tool_get_chunk("wg", **mode)
        if over_the_wire != direct or over_the_wire.startswith(("Error", "Pass ")):
            wrong.append(f"get_chunk_text {mode}: {over_the_wire[:80]!r}")
    assert not wrong


@pytest.mark.anyio
async def test_null_means_omitted_for_a_mode_argument(
    monkeypatch: pytest.MonkeyPatch, seeded: Path
) -> None:
    server = _server(monkeypatch, gather_on=False)
    requests = [{"file": THREAD, "chunk_idx": 1}]
    for name, args, null in (
        ("meetings", {"corpus": "wg"}, "meeting"),
        ("get_chunk_text", {"corpus": "wg", "requests": requests}, "file"),
        ("get_group_info", {"acronym": "wg"}, "timeline"),
    ):
        omitted = _text(await server.call_tool(name, args))
        assert _text(await server.call_tool(name, {**args, null: None})) == omitted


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
        out = _text(await server.call_tool(name, {**_sample(tool), param: NX}))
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
        "meetings",
        "grep_corpus",
    } <= checked


@pytest.mark.anyio
async def test_the_gather_tools_that_can_run_offline_create_no_cache_dir_for_a_typo(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    """The rest of `NX_EXEMPT` creates the corpus or reads the Datatracker."""
    server = _server(monkeypatch, gather_on=True)
    tools = await _tools(server)
    for name in ("gather_status", "stop_gather"):
        out = _text(await server.call_tool(name, {**_sample(tools[name]), "corpus": NX}))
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
        if "name" in tool.input_schema.get("properties", {}):
            wire = {**_sample(tool), "name": "draft-ietf-nope-zzz"}
            out = _text(await server.call_tool(name, wire))
            assert "draft-ietf-nope-zzz" in out and "No cached" in out, f"{name}: {out[:120]!r}"
            checked.append(name)
    assert sorted(checked) == ["draft_authors", "get_draft"]
    assert not any((isolated_home / ".cache" / "ietf-llm").glob("*"))


#: Registered tools that do not go through `requires_corpus`'s guard, and why.
#: Every other registered tool must pass `test_every_tool_is_guarded_or_exempt`.
UNGUARDED: Dict[str, str] = {
    "list_corpora": "lists what is gathered; a listing is not use",
    "find_efforts": "ranks chartered groups from the group mirror",
    "which_corpus": "routes a query to a corpus; a listing is not use",
    "search_corpora": "cross-corpus discovery: a corpus mid-first-gather has no "
    "index to search, and a listing is not use",
    "search_rfc_index": "reads the RFC index, not a gathered corpus",
    "get_rfc_info": "reads the RFC index, not a gathered corpus",
    "search_rfc_text": "reads the RFC text mirror, not a gathered corpus",
    "get_rfc_section": "reads the RFC text mirror, not a gathered corpus",
    "get_group_info": "reads the chartered-group mirror",
    "search_groups": "reads the chartered-group mirror",
    "list_milestones": "reads the chartered-group mirror",
    "read_ietf_interpretation_norms": "a packaged document",
    "read_ietf_participation_norms": "a packaged document",
    "person_attendance": "reads the Datatracker",
    "draft_status": "reads the Datatracker",
    "review_record": "reads the Datatracker",
    "posted_drafts": "reads the Datatracker",
    "diff_draft": "names a draft, not a corpus; reads the IETF archive",
    "meeting_schedule": "reads the Datatracker",
    "start_gather": "creates the corpus",
    "gather_status": "reports on gathers, including ones not yet cached",
    "stop_gather": "acts on a gather token, not on cached files",
    "get_session_log": "reads this process's debug log",
}


@pytest.mark.anyio
async def test_every_tool_is_guarded_or_exempt(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    """Every registered tool not in `UNGUARDED` refuses while the corpus's
    first gather runs, and records the access otherwise -- what
    `requires_corpus` does, so a new tool that skips it fails here."""
    from ietf_llm.mcp import guards

    write_cache_file(isolated_home, "wg", THREAD, "# MLKEM\n")
    write_cache_file(isolated_home, "wg", f"drafts/{DRAFT}-00.txt", "Internet-Draft\n")
    server = _server(monkeypatch, gather_on=True, debug=True)
    tools = await _tools(server)
    assert set(UNGUARDED) <= set(tools), "an exempt tool is no longer registered"
    running = {"state": "running", "stage_index": 3, "stage_total": 19}
    noted: List[str] = []
    monkeypatch.setattr(guards, "note_access", noted.append)
    unguarded = []
    for name, tool in tools.items():
        if name in UNGUARDED:
            continue
        monkeypatch.setattr(
            gather_runner, "local_inflight", lambda wg: running if wg == "wg" else None
        )
        refused = _text(await server.call_tool(name, _sample(tool)))
        monkeypatch.setattr(gather_runner, "local_inflight", lambda wg: None)
        noted.clear()
        await server.call_tool(name, _sample(tool))
        if "First gather of 'wg'" not in refused or set(noted) != {"wg"}:
            unguarded.append(f"{name}: noted {noted}, {refused[:80]!r}")
    assert not unguarded


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,wire",
    [
        ("get_draft", {"name": DRAFT}),
        ("get_rfc_section", {"rfc": 9111}),
        # Generated by `register_tool`, and registered only with gather on.
        ("diff_draft", {"name": DRAFT}),
    ],
)
async def test_a_numeric_section_reaches_the_tool_as_a_string(
    monkeypatch: pytest.MonkeyPatch,
    recorded: List[Tuple[Callable[..., str], Dict[str, Any]]],
    name: str,
    wire: Dict[str, Any],
) -> None:
    """A client may send `3.1` as a number; the wrapper turns it into text,
    and warns only when a float could have lost a trailing zero."""
    server = _server(monkeypatch, gather_on=name == "diff_draft")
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


@pytest.mark.anyio
async def test_a_generated_tool_that_times_out_mid_gather_names_the_gather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout reply reads the corpus from the first positional argument
    `tool_*` was handed, so the wrapper must pass arguments positionally."""
    release = threading.Event()

    @functools.wraps(search.tool_search)
    def stalled(*_args: Any, **_kwargs: Any) -> str:
        release.wait(5)
        return ""

    monkeypatch.setattr(search, "tool_search", stalled)
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "0.2")
    running = {"state": "running", "stage_index": 3, "stage_total": 19, "stage": "mail"}
    monkeypatch.setattr(
        gather_runner, "local_inflight", lambda wg: running if wg == "wg" else None
    )
    server = _server(monkeypatch, gather_on=False)
    try:
        out = _text(await server.call_tool("search_corpus", {"corpus": "wg", "query": "x"}))
    finally:
        release.set()
    assert "a gather for 'wg' is still running (stage 3/19 (mail))" in out, out


@pytest.mark.anyio
async def test_only_grep_corpus_runs_on_the_scan_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scan can hold a worker for tens of seconds, so `grep_corpus` draws
    from its own small pool; every other tool uses the default one."""
    limiters: Dict[str, object] = {}

    async def spy(
        limiter: object, fn: Callable[..., str], _args: Tuple[Any, ...], _kwargs: Dict[str, Any]
    ) -> str:
        limiters[fn.__name__] = limiter
        return ""

    monkeypatch.setattr(offload, "_run_offloaded", spy)
    server = _server(monkeypatch, gather_on=False)
    await server.call_tool("grep_corpus", {"corpus": "wg", "pattern": "x"})
    await server.call_tool("search_corpus", {"corpus": "wg", "query": "x"})
    assert limiters["tool_grep_corpus"] is not None
    assert limiters["tool_search"] is None

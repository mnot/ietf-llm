"""Every registered tool carries a title and all four behaviour hints.

`EXPECTED` is deliberately a second copy of what `mcp/annotations.py` hands
out: a new tool is not in it, so its author has to choose the hints here as
well as at the registration site, rather than inherit whichever helper sat
nearest. The reasoning behind the non-obvious rows is in `mcp/annotations.py`.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from ietf_llm import mcp
from ietf_llm.gather import runner as gather_runner
from ietf_llm.mcp import debug_log
from ietf_llm.mcp.server import _register_tools

# (readOnly, destructive, idempotent, openWorld)
_OFFLINE_READ = (True, False, True, False)
_LIVE_READ = (True, False, True, True)
#: Always registered, network access behind the gather gate: open-world exactly
#: when gather is enabled. Resolved against the mode by `_hints`.
_GATED_READ = "gated"

#: name -> (title, hints). Grouped by the gate that registers the tool.
ALWAYS_ON: dict[str, tuple[str, Any]] = {
    "find_citations": ("Find draft citations", _OFFLINE_READ),
    "find_message_citations": ("Find message citations", _OFFLINE_READ),
    "list_meetings": ("List meetings", _OFFLINE_READ),
    "read_minutes": ("Read meeting minutes", _OFFLINE_READ),
    "read_digest": ("Read digest", _OFFLINE_READ),
    "grep_corpus": ("Grep corpus", _OFFLINE_READ),
    "search_corpus": ("Search corpus", _OFFLINE_READ),
    "find_related": ("Find related", _OFFLINE_READ),
    "search_corpora": ("Search corpora", _OFFLINE_READ),
    "search_rfc_index": ("Search RFC index", _OFFLINE_READ),
    # Reaches the network only behind the gather gate, and only on a stale miss.
    "get_rfc_info": ("RFC metadata", _GATED_READ),
    # Seed catalogue refresh, behind the gather gate.
    "list_corpora": ("List corpora", _GATED_READ),
    "find_efforts": ("Find efforts by topic", _OFFLINE_READ),
    "which_corpus": ("Which corpus", _OFFLINE_READ),
    # `live=True` reads Datatracker.
    "overview": ("Corpus overview", _GATED_READ),
    "list_labels": ("List labels and subject prefixes", _OFFLINE_READ),
    "list_files": ("List corpus files", _OFFLINE_READ),
    "get_group_info": ("Group info", _OFFLINE_READ),
    "search_groups": ("Search groups", _OFFLINE_READ),
    "list_milestones": ("List milestones", _OFFLINE_READ),
    "group_timeline": ("Group timeline", _OFFLINE_READ),
    "find_replies": ("Find replies", _OFFLINE_READ),
    "tally_positions": ("Tally positions", _OFFLINE_READ),
    "read_topic": ("Read topic", _OFFLINE_READ),
    "search_rfc_text": ("Search RFC text", _OFFLINE_READ),
    "get_rfc_section": ("Read RFC section", _OFFLINE_READ),
    "draft_authors": ("Draft authors", _OFFLINE_READ),
    "list_drafts": ("List drafts", _OFFLINE_READ),
    "get_draft": ("Read draft", _OFFLINE_READ),
    "get_issue": ("Read issue or pull request", _OFFLINE_READ),
    "get_chunk_text": ("Read chunk", _OFFLINE_READ),
    "get_chunks_batch": ("Read chunks", _OFFLINE_READ),
    "get_by_url": ("Resolve URL to corpus content", _OFFLINE_READ),
    "read_file_section": ("Read file section", _OFFLINE_READ),
    "read_ietf_interpretation_norms": ("IETF interpretation norms", _OFFLINE_READ),
    "read_ietf_participation_norms": ("IETF participation norms", _OFFLINE_READ),
}

#: Registered only when gather is enabled.
WHEN_GATHER: dict[str, tuple[str, Any]] = {
    "meeting_schedule": ("Meeting schedule", _LIVE_READ),
    "draft_status": ("Draft status", _LIVE_READ),
    "review_record": ("Review record", _LIVE_READ),
    "suggest_github_repos": ("Suggest GitHub repos", _LIVE_READ),
    "gather_status": ("Gather status", _OFFLINE_READ),
    # Writers: not read-only. Neither is destructive (see mcp/annotations.py).
    "start_gather": ("Start gather", (False, False, True, True)),
    "stop_gather": ("Stop gather", (False, False, True, False)),
}

#: Registered only when `IETF_LLM_DEBUG_LOG` is on.
WHEN_DEBUG: dict[str, tuple[str, Any]] = {
    "get_session_log": ("Session telemetry log", _OFFLINE_READ),
}


def _build(
    monkeypatch: pytest.MonkeyPatch, *, gather: bool, debug: bool
) -> MCPServer:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1" if gather else "0")
    monkeypatch.setattr(debug_log, "_enabled", debug)
    server = MCPServer("t")
    _register_tools(server)
    return server


def _hints(spec: Any, gather: bool) -> tuple[bool, bool, bool, bool]:
    return (True, False, True, gather) if spec == _GATED_READ else spec


def _expected(gather: bool, debug: bool) -> dict[str, Any]:
    table = dict(ALWAYS_ON)
    if gather:
        table.update(WHEN_GATHER)
    if debug:
        table.update(WHEN_DEBUG)
    return {n: (t, _hints(spec, gather)) for n, (t, spec) in table.items()}


@pytest.mark.parametrize("gather", [False, True])
@pytest.mark.parametrize("debug", [False, True])
def test_every_registered_tool_has_the_expected_title_and_hints(
    monkeypatch: pytest.MonkeyPatch, gather: bool, debug: bool
) -> None:
    server = _build(monkeypatch, gather=gather, debug=debug)
    registered = {t.name: t for t in asyncio.run(server.list_tools())}
    expected = _expected(gather, debug)

    # A tool missing from the table is a tool whose hints nobody chose.
    assert set(registered) == set(expected)

    for name, (title, hints) in expected.items():
        tool = registered[name]
        assert tool.title == title, name
        ann = tool.annotations
        assert ann is not None, name
        assert ann.title == title, name
        got = (
            ann.read_only_hint,
            ann.destructive_hint,
            ann.idempotent_hint,
            ann.open_world_hint,
        )
        assert None not in got, f"{name} leaves a hint unset: {got}"
        assert got == hints, name


def test_titles_are_unique() -> None:
    titles = [t for t, _ in {**ALWAYS_ON, **WHEN_GATHER, **WHEN_DEBUG}.values()]
    assert len(titles) == len(set(titles))


@pytest.mark.parametrize("debug", [False, True])
def test_a_replica_with_gather_off_reports_nothing_open_world(
    monkeypatch: pytest.MonkeyPatch, debug: bool
) -> None:
    """The point of following the gate: a read-only deployment never advertises
    a network reach it cannot exercise."""
    server = _build(monkeypatch, gather=False, debug=debug)
    for tool in asyncio.run(server.list_tools()):
        assert tool.annotations is not None
        assert tool.annotations.open_world_hint is False, tool.name


def test_gated_tools_follow_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    gated = {n for n, (_, spec) in ALWAYS_ON.items() if spec == _GATED_READ}
    assert gated == {"get_rfc_info", "list_corpora", "overview"}
    for gather in (False, True):
        server = _build(monkeypatch, gather=gather, debug=False)
        by_name = {t.name: t for t in asyncio.run(server.list_tools())}
        for name in gated:
            ann = by_name[name].annotations
            assert ann is not None and ann.open_world_hint is gather, (name, gather)


@pytest.mark.parametrize("gather", [False, True])
def test_tools_list_on_the_wire_carries_the_hints(
    monkeypatch: pytest.MonkeyPatch, gather: bool
) -> None:
    """The SDK accepting the arguments isn't the same as a client seeing them:
    read the JSON a real `tools/list` request returns over HTTP."""
    server = _build(monkeypatch, gather=gather, debug=True)
    # The app's lifespan shutdown stops the gather runner, which is one-way for
    # the process; give it switches of its own so later tests can still gather.
    monkeypatch.setattr(gather_runner, "_shutdown", threading.Event())
    monkeypatch.setattr(gather_runner, "_shutdown_ran", threading.Event())
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    with TestClient(mcp.serve._http_app(server)) as client:
        init = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
        )
        assert init.status_code == 200
        resp = client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
    assert resp.status_code == 200
    data = [ln[5:].strip() for ln in resp.text.splitlines() if ln.startswith("data:")]
    tools = {t["name"]: t for t in json.loads(data[-1])["result"]["tools"]}

    expected = _expected(gather=gather, debug=True)
    assert set(tools) == set(expected)
    for name, (title, (ro, destructive, idempotent, open_world)) in expected.items():
        assert tools[name]["title"] == title, name
        assert tools[name]["annotations"] == {
            "title": title,
            "readOnlyHint": ro,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
            "openWorldHint": open_world,
        }, name

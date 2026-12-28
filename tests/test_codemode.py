"""Code mode: `select_chunks` filters, `search` discovery, `ietf.call` dispatch,
and `execute` end to end through the Monty sandbox against a real (stub-embedded)
index."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Iterable, List

import pytest
from mcp.server.mcpserver import MCPServer

from conftest import write_cache_file
from ietf_llm import embeddings
from ietf_llm.embeddings.search import build_index
from ietf_llm.log import Verbosity
from ietf_llm.mcp import codemode, server as mcp_server
from ietf_llm.paths import get_wg_file_cache_dir


class _StubModel:
    def embed(self, _text: str) -> Iterable[float]:
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


def _seed(home: Path) -> None:
    write_cache_file(
        home, "wg", "threads/2026-04-10-mlkem.md",
        "# MLKEM\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Alice (Chair)\n\n"
        "_Subject:_ MLKEM\n\nMLKEM opening message body.\n\n"
        "### [2] 2026-04-11 09:00 — Bob (reply to [1])\n\n"
        "_Subject:_ Re: MLKEM\n\nReply body from Bob, see PR #12.\n",
    )
    embeddings._MODEL_CACHE["stub"] = _StubModel()
    build_index("wg", get_wg_file_cache_dir("wg"), model_name="stub",
                verbose=Verbosity.QUIET)


def test_select_chunks_filters_in_sql(isolated_home: Path) -> None:
    _seed(isolated_home)
    msgs = codemode.chunks("wg", kind="threads", since="2026-04-10")
    assert [(m["idx"], m["sender"], m["reply_to"]) for m in msgs] == [
        (1, "Alice (Chair)", None), (2, "Bob", 1)]
    assert [m["idx"] for m in codemode.chunks("wg", file="threads/*mlkem*")] == [0, 1, 2]
    assert [m["idx"] for m in codemode.chunks("wg", author="bob")] == [2]
    assert [m["idx"] for m in codemode.chunks("wg", contains="pr #12")] == [2]
    assert codemode.chunks("wg", until="2026-04-10", kind="threads")[-1]["idx"] == 1
    assert {m["text"] for m in codemode.chunks("wg", kind="threads", chars=0)} == {""}
    assert codemode.chunks("wg", kind="drafts") == []
    with pytest.raises(ValueError, match="glob"):
        codemode.chunks("wg", file="threads/%mlkem%")


def test_execute_runs_sandboxed_code(isolated_home: Path) -> None:
    _seed(isolated_home)
    out = codemode.tool_execute(
        "from ietf import corpora, chunks\n"
        "print('corpora', corpora())\n"
        "{m['sender']: m['idx'] for m in chunks('wg', kind='threads', chars=0)"
        " if m['sender']}"
    )
    printed, _, value = out.partition("\n---")[0].partition("\n")
    assert printed == "corpora ['wg']"
    assert json.loads(value) == {"Alice (Chair)": 1, "Bob": 2}


def test_execute_reports_errors_and_stays_sandboxed(isolated_home: Path) -> None:
    _seed(isolated_home)
    assert "unknown corpus" in codemode.tool_execute(
        "from ietf import chunks\nchunks('nope')").lower()
    assert codemode.tool_execute("open('/etc/passwd').read()").startswith("Error:")


def test_chunks_refuses_names_outside_the_cache(isolated_home: Path) -> None:
    _seed(isolated_home)
    for name in ("../wg", "wg/../../x", "/", ""):
        with pytest.raises(ValueError, match="(?i)unknown corpus|not a valid corpus"):
            codemode.chunks(name)


def test_execute_keeps_the_read_tool_guards(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(isolated_home)
    write_cache_file(
        isolated_home, "wg", "digests/threads.md",
        "# Threads\n\n| Subject | Msgs | Participants | First | Last | File |\n"
        "|---|---|---|---|---|---|\n"
        "| MLKEM | 325 | 62 | 2026-04-10 | 2026-05-01 | `threads/2026-04-10-mlkem.md` |\n")
    out = codemode.tool_execute("from ietf import chunks\nlen(chunks('wg', chars=0))")
    assert out.startswith("> **Before characterising any decision")
    assert "About to draft a contribution" in out
    assert "About to draft" not in codemode.tool_execute("1 + 1")

    from ietf_llm.gather import runner as gather_runner
    monkeypatch.setattr(
        gather_runner, "local_inflight",
        lambda wg: {"corpus": wg, "state": "running", "stage_index": 5,
                    "stage_total": 19, "stage": "drafts"})
    assert "first gather" in codemode.tool_execute(
        "from ietf import chunks\nchunks('wg')").lower()


def test_code_mode_loads_only_when_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_CODE_MODE", raising=False)
    assert mcp_server._load_codemode() is None
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "1")
    assert mcp_server._load_codemode() == (codemode, "hybrid")
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "pure")
    assert mcp_server._load_codemode() == (codemode, "pure")
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "off")
    assert mcp_server._load_codemode() is None


def _call_tool_text(server: MCPServer, name: str, args: dict[str, object]) -> str:
    res = asyncio.run(server.call_tool(name, args))
    return "".join(getattr(b, "text", str(b)) for b in res.content)


def test_hybrid_and_pure_modes_prune_tools_and_dispatch_hidden_ops(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(isolated_home)
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "hybrid")
    server = MCPServer("t")
    mcp_server._register_tools(server)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    # Hybrid keeps core direct tools + search + execute, drops secondary ones.
    assert {"search", "execute", "list_corpora", "overview", "search_corpus"} <= set(tools)
    assert "list_files" not in tools
    assert "tally_positions" not in tools
    assert "read_topic" not in tools
    assert "start_gather" in tools
    # Annotations follow the gather gate and stay read-only.
    assert tools["search"].annotations is not None
    assert tools["search"].annotations.read_only_hint is True
    assert tools["search"].annotations.open_world_hint is False
    assert tools["execute"].annotations is not None
    assert tools["execute"].annotations.read_only_hint is True
    assert tools["execute"].annotations.open_world_hint is True

    # `search` discovers pruned read-only ops with schemas, and omits write ops.
    all_ops = json.loads(_call_tool_text(server, "search", {"query": ""}))
    names = {op["name"] for op in all_ops}
    assert "list_files" in names and "tally_positions" in names
    assert "start_gather" not in names and "stop_gather" not in names
    matched = json.loads(_call_tool_text(server, "search", {"query": "list files"}))
    assert any(op["name"] == "list_files" and "inputSchema" in op for op in matched)

    # `execute` can call pruned read tools via `ietf.call()` and refuses write tools.
    res = _call_tool_text(
        server,
        "execute",
        {"code": "from ietf import call\ncall('list_files', {'corpus': 'wg'})"},
    )
    assert "threads/2026-04-10-mlkem.md" in res
    refused = _call_tool_text(
        server,
        "execute",
        {"code": "from ietf import call\ncall('start_gather', {'corpus': 'wg'})"},
    )
    assert "non-read-only" in refused.lower()

    # Pure mode shrinks tools/list to search + execute + norms + gather tools.
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "pure")
    pure_server = MCPServer("t")
    mcp_server._register_tools(pure_server)
    pure_tools = {t.name for t in asyncio.run(pure_server.list_tools())}
    assert pure_tools == {
        "search",
        "execute",
        "read_ietf_interpretation_norms",
        "read_ietf_participation_norms",
        "start_gather",
        "gather_status",
        "stop_gather",
    }


def test_codemode_respects_gather_disabled_offline_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    monkeypatch.setenv("IETF_LLM_CODE_MODE", "hybrid")
    server = MCPServer("t")
    mcp_server._register_tools(server)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert tools["execute"].annotations is not None
    assert tools["execute"].annotations.open_world_hint is False
    listed = json.loads(_call_tool_text(server, "search", {"query": ""}))
    names = {op["name"] for op in listed}
    assert "draft_status" not in names and "review_record" not in names


def test_count_and_capped_lists_are_flagged(isolated_home: Path) -> None:
    _seed(isolated_home)
    assert codemode.count("wg", kind="threads") == len(codemode.chunks("wg", kind="threads"))
    assert codemode.count("wg", author="bob") == 1
    out = codemode.tool_execute("from ietf import chunks\nlen(chunks('wg', limit=1))")
    assert "may be cut off" in out
    assert "may be cut off" not in codemode.tool_execute(
        "from ietf import count\ncount('wg')")


def test_missing_index_is_an_error_not_an_absence(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-04-10-x.md", "# X\n")
    out = codemode.tool_execute("from ietf import count\ncount('wg', author='bob')")
    assert out.startswith("Error:") and "not an absence" in out
    _seed(isolated_home)
    assert codemode.chunks("wg", author="nobody") == []
    monkeypatch.setattr(codemode, "_search", lambda *a, **k: [])
    with pytest.raises(RuntimeError, match="could not embed"):
        codemode.search("wg", "anything")

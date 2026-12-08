"""`get_session_log` returns raw exception text and server paths, so it is a
stdio-only tool: on the shared HTTP server any caller could read it."""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver import MCPServer

from ietf_llm.mcp import debug_log
from ietf_llm.mcp.server import _register_tools


def _tool_names(monkeypatch: pytest.MonkeyPatch, transport: str) -> set[str]:
    monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", transport)
    monkeypatch.setattr(debug_log, "_enabled", True)
    server = MCPServer("t")
    _register_tools(server)
    return {t.name for t in asyncio.run(server.list_tools())}


def test_session_log_is_registered_on_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "get_session_log" in _tool_names(monkeypatch, "stdio")


def test_session_log_is_not_registered_on_http(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "get_session_log" not in _tool_names(monkeypatch, "http")


def test_offload_error_is_redacted_in_the_log(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.mcp import offload

    events: list[dict] = []
    monkeypatch.setattr(
        debug_log,
        "log_event",
        lambda _id, event, **fields: events.append({"event": event, **fields}),
    )

    def boom() -> str:
        raise RuntimeError("Max retries for https://u:p@h/v1/embeddings")

    with pytest.raises(RuntimeError):
        asyncio.run(offload.offload_tool(boom))
    (err,) = [e for e in events if e["event"] == "thread_error"]
    assert err["error"] == "Max retries for https://***@h/v1/embeddings"


def _log_with(tmp_path, monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text("".join(f'{{"t": {i}, "id": {i}}}\n' for i in range(n)))
    monkeypatch.setattr(debug_log, "_path", path)


def test_read_tail_returns_the_last_events(tmp_path, monkeypatch) -> None:
    _log_with(tmp_path, monkeypatch, 50)
    assert [e["id"] for e in debug_log.read_tail(limit=3)] == [47, 48, 49]
    assert len(debug_log.read_tail(limit=500)) == 50


def test_read_tail_reads_across_blocks_without_a_torn_first_line(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(debug_log, "_TAIL_BLOCK", 16)
    _log_with(tmp_path, monkeypatch, 40)
    assert [e["id"] for e in debug_log.read_tail(limit=7)] == list(range(33, 40))


def test_read_tail_limit_zero_is_capped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(debug_log, "MAX_TAIL_EVENTS", 10)
    _log_with(tmp_path, monkeypatch, 50)
    assert len(debug_log.read_tail(limit=0)) == 10
    assert len(debug_log.read_tail(limit=10_000)) == 10

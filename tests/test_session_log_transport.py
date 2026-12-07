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

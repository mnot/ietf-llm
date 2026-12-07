"""The HTTP server releases its in-session gathers however uvicorn stops (#393).

The signal sequences are in `test_mcp_signals.py`; these are the two ways out that
no signal reaches: an exception out of uvicorn's main loop, which skips its
`shutdown`, and a `shutdown` that raises.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
import uvicorn

from ietf_llm.mcp import http_app, shutdown


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []
    monkeypatch.setattr(shutdown, "stop_gathers_guarded", lambda: calls.append("sync"))

    async def in_loop() -> None:
        calls.append("loop")

    monkeypatch.setattr(shutdown, "stop_gathers_in_loop", in_loop)
    return calls


def test_an_exception_out_of_uvicorn_still_releases(
    monkeypatch: pytest.MonkeyPatch, released: List[str]
) -> None:
    def boom(self: Any, sockets: Any = None) -> None:
        raise RuntimeError("main loop failed")

    monkeypatch.setattr(uvicorn.Server, "run", boom)
    with pytest.raises(RuntimeError, match="main loop failed"):
        http_app._serve_and_release(object(), "127.0.0.1", 0)
    assert released == ["sync"]


def test_a_server_that_never_started_releases_and_exits_with_uvicorns_status(
    monkeypatch: pytest.MonkeyPatch, released: List[str]
) -> None:
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)
    with pytest.raises(SystemExit) as stopped:
        http_app._serve_and_release(object(), "127.0.0.1", 0)
    assert stopped.value.code == 3
    assert released == ["sync"]


def test_a_failing_uvicorn_shutdown_still_releases(
    monkeypatch: pytest.MonkeyPatch, released: List[str]
) -> None:
    async def failing(self: Any, sockets: Any = None) -> None:
        raise RuntimeError("drain failed")

    monkeypatch.setattr(uvicorn.Server, "shutdown", failing)
    server = http_app._releasing_server_class()(uvicorn.Config(object()))
    with pytest.raises(RuntimeError, match="drain failed"):
        asyncio.run(server.shutdown())
    assert released == ["loop"]

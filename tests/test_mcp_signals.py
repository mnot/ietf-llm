"""What the MCP server does with its in-session gathers when it is stopped (#393).

A gather holds a corpus lease and a fleet slot and runs in a child process; the
worker threads are daemons, so a server that simply exits leaves the lease and slot
held until their TTL and can orphan the child. These tests run the real server in a
subprocess (`signal_mcp_server.py`: the real runner, lifecycle and child transport,
with a control plane kept in files and a child that blocks), start a gather through
the real `start_gather` tool, stop the server, and read the lease, slot, status
record and child back from the test process.

POSIX only: Windows delivers no SIGTERM to a Python process.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

import pytest

from ietf_llm.store.control import KvControlPlane

from signal_mcp_server import build_control

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="SIGTERM is not delivered to Python on Windows"
)

_SERVER = Path(__file__).with_name("signal_mcp_server.py")
_WAIT = 30.0

_ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


def _call(name: str, arguments: Dict[str, Any], request_id: int = 1) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments, "_meta": _ENVELOPE},
    }


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _until(what: str, done: Callable[[], bool], proc: "subprocess.Popen[Any]") -> None:
    """Poll `done` until it holds; fail if the server dies or `_WAIT` passes."""
    deadline = time.time() + _WAIT
    while not done():
        if proc.poll() is not None or time.time() > deadline:
            raise AssertionError(f"{what}; server exit {proc.poll()}")
        time.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class _Run:
    """One server subprocess, and what a test needs to start a gather on it and
    to see what it left behind."""

    def __init__(
        self,
        home: Path,
        transport: str,
        *,
        gather: bool = True,
        stuck_release: bool = False,
    ) -> None:
        self.home = home
        self.transport = transport
        self.control: KvControlPlane = build_control(str(home))
        self.port = _free_port()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("IETF_LLM_", "SIG_"))
        }
        env.update(
            HOME=str(home),
            SIG_DIR=str(home),
            IETF_LLM_MCP_TRANSPORT=transport,
            IETF_LLM_MCP_PORT=str(self.port),
            IETF_LLM_ENABLE_GATHER="1" if gather else "0",
            IETF_LLM_GATHER_MIN_INTERVAL="0",
            IETF_LLM_NO_EMBED="1",
            IETF_LLM_EMBED_MODEL="openai-embed/test",
            IETF_LLM_EMBED_BASE_URL="http://127.0.0.1:9",
        )
        if stuck_release:
            env["SIG_STUCK_RELEASE"] = "1"
        self._stderr = (home / "stderr.txt").open("w", encoding="utf-8")
        # -I: don't let the script's directory shadow the stdlib.
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(_SERVER)],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._lines: "queue.Queue[str]" = queue.Queue()
        stdout = self.proc.stdout
        threading.Thread(
            target=lambda: [self._lines.put(line) for line in stdout], daemon=True
        ).start()

    # --- talking to it ---------------------------------------------------

    def _reply(self, request_id: int) -> Dict[str, Any]:
        while True:
            line = self._lines.get(timeout=_WAIT)
            message = json.loads(line)
            if message.get("id") == request_id:
                return message

    def up(self) -> None:
        """Block until the server answers a request."""
        if self.transport == "stdio":
            assert self.proc.stdin is not None
            self.proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "server/discover",
                        "params": {"_meta": _ENVELOPE},
                    }
                )
                + "\n"
            )
            self.proc.stdin.flush()
            self._reply(99)
            return

        def listening() -> bool:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2)
            except urllib.error.HTTPError:
                return True  # answered, if not ready: the index is empty here
            except OSError:
                return False
            return True

        _until("the server never listened", listening, self.proc)

    def start_gather(self, corpus: str = "tls") -> None:
        request = _call("start_gather", {"corpus": corpus, "wait": 0})
        if self.transport == "stdio":
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
            reply = self._reply(1)
        else:
            http = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/mcp",
                data=json.dumps(request).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
            body = urllib.request.urlopen(http, timeout=_WAIT).read().decode()
            reply = json.loads(
                next(ln[len("data: ") :] for ln in body.splitlines() if ln.startswith("data: "))
            )
        assert "Started gathering" in reply["result"]["content"][0]["text"], reply

    def gathering(self, corpus: str = "tls") -> int:
        """Wait until the gather's child is in its stage; return the child's pid."""
        _until("the gather never started", lambda: (self.home / f"ready-{corpus}").exists(), self.proc)
        return int((self.home / f"child-{corpus}.pid").read_text())

    def releasing(self) -> None:
        _until("the release never began", lambda: (self.home / "releasing").exists(), self.proc)

    # --- stopping it and seeing what is left -----------------------------

    def wait(self, timeout: float = _WAIT) -> int:
        return self.proc.wait(timeout=timeout)

    @property
    def stderr(self) -> str:
        self._stderr.flush()
        return (self.home / "stderr.txt").read_text(encoding="utf-8")

    def lease_is_free(self, corpus: str = "tls") -> bool:
        """Whether another host could take the lease now. Taking it is the test,
        so it is only called once the answer is final."""
        return self.control.acquire_lease(corpus, "another-host", 60.0)

    def slot_is_free(self) -> bool:
        return self.control.acquire_gather_slot("another-host", "x", 60.0, 1)

    def status(self, corpus: str = "tls") -> Dict[str, Any]:
        raw = self.control.get_gather_status(corpus)
        assert raw is not None
        return dict(json.loads(raw))

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=_WAIT)
        self._stderr.close()


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., _Run]]:
    runs: List[_Run] = []

    def _start(transport: str, **kwargs: Any) -> _Run:
        home = tmp_path / f"run{len(runs)}"
        home.mkdir()
        run = _Run(home, transport, **kwargs)
        runs.append(run)
        return run

    yield _start
    for run in runs:
        run.close()
        # A child the server failed to reap would sleep out its two minutes.
        pidfile = run.home / "child-tls.pid"
        if pidfile.exists() and _alive(int(pidfile.read_text())):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


def _gathering(start: Callable[..., _Run], transport: str, **kwargs: Any) -> "tuple[_Run, int]":
    run = start(transport, **kwargs)
    run.up()
    run.start_gather()
    child = run.gathering()
    # The setup is not vacuous: the server really holds all three.
    assert run.control.lease_holder("tls") is not None
    assert _alive(child)
    return run, child


def _assert_gather_released(run: _Run, child: int) -> None:
    assert run.lease_is_free()
    assert run.slot_is_free()
    # Nothing is left of the child. A server that exited without reaping it leaves
    # it sleeping for two minutes, so this does not need a long wait.
    deadline = time.time() + 5.0
    while _alive(child) and time.time() < deadline:
        time.sleep(0.02)
    assert not _alive(child)


# The exit status shows how the process went. HTTP: uvicorn runs its own shutdown
# (our release is part of its lifespan shutdown) and then re-raises the signal, so
# it dies of SIGTERM as it always did. stdio: nothing else handles the signal, so
# the process exits with 128 + its number once the gathers are released.
_EXIT = {
    ("http", signal.SIGTERM): -signal.SIGTERM,
    ("stdio", signal.SIGTERM): 128 + signal.SIGTERM,
    ("stdio", signal.SIGINT): 128 + signal.SIGINT,
}


@pytest.mark.parametrize(("transport", "sig"), list(_EXIT))
def test_a_stopped_server_releases_its_gathers(
    start: Callable[..., _Run], transport: str, sig: int
) -> None:
    run, child = _gathering(start, transport)
    run.proc.send_signal(sig)
    assert run.wait() == _EXIT[(transport, sig)]
    _assert_gather_released(run, child)
    # `gather_status` tells the truth: the gather did not finish, and why.
    status = run.status()
    assert status["state"] == "interrupted"
    assert "server was stopped" in status["error"]
    assert "Traceback" not in run.stderr


def test_closing_stdin_releases_the_gathers(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "stdio")
    assert run.proc.stdin is not None
    run.proc.stdin.close()
    assert run.wait() == 0
    _assert_gather_released(run, child)
    assert run.status()["state"] == "interrupted"


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_a_server_with_gather_off_stops_as_it_did(
    start: Callable[..., _Run], transport: str
) -> None:
    run = start(transport, gather=False)
    run.up()
    run.proc.send_signal(signal.SIGTERM)
    # Nothing handles SIGTERM here for stdio, and uvicorn's own handling ends in
    # the same death for HTTP: no handler of ours, no exit code of ours.
    assert run.wait() == -signal.SIGTERM
    assert "gather:" not in run.stderr


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_a_second_signal_exits_at_once(
    start: Callable[..., _Run], transport: str
) -> None:
    run, child = _gathering(start, transport, stuck_release=True)
    run.proc.send_signal(signal.SIGTERM)
    run.releasing()  # the store has stopped answering; the release is stuck
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait(timeout=10.0) == 128 + signal.SIGTERM
    # What the stuck release never got to is left to lapse, as it would be had the
    # runtime killed the process.
    assert not run.lease_is_free()
    assert "Signalled again" in run.stderr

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

from ietf_llm.gather import runner
from ietf_llm.store.control import KvControlPlane

from signal_mcp_server import build_control

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="SIGTERM is not delivered to Python on Windows"
)

_SERVER = Path(__file__).with_name("signal_mcp_server.py")
_WAIT = 30.0
#: The server's shutdown budgets (and the slow release below) at a quarter of their
#: production length, ratios kept: a test that needs a budget to run out or to
#: suffice takes the same path in less time. The tests that time the stop against
#: `docker stop` run with `real_budgets`, so the defaults stay covered, as do those
#: whose slow release must still fit the budget, since a busy runner's scheduling
#: delays don't shrink with it.
_TIME_SCALE = 0.25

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


def _ignore_sigint() -> None:
    """A background job in a non-interactive shell starts with SIGINT ignored."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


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
        release_delay: float = 0.0,
        ignore_sigint: bool = False,
        child_ignores_term: bool = False,
        dead_stderr: bool = False,
        closed_stderr: bool = False,
        real_budgets: bool = False,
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
        scale = 1.0 if real_budgets else _TIME_SCALE
        env["SIG_TIME_SCALE"] = str(scale)
        if stuck_release:
            env["SIG_STUCK_RELEASE"] = "1"
        if release_delay:
            env["SIG_RELEASE_DELAY"] = str(release_delay * scale)
        if child_ignores_term:
            env["SIG_CHILD_IGNORES_TERM"] = "1"
        self._stderr = (home / "stderr.txt").open("w", encoding="utf-8")
        target: Any = self._stderr
        if dead_stderr:
            # A pipe whose reader has gone: every write to it fails with EPIPE.
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            target = write_fd
        # -I: don't let the script's directory shadow the stdlib.
        argv = [sys.executable, "-I", str(_SERVER)]
        if closed_stderr:
            # fd 2 closed before the interpreter starts, so `sys.stderr` is None.
            argv = ["/bin/sh", "-c", 'exec "$@" 2>&-', "sh", *argv]
        self.proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=target,
            text=True,
            # A background job in a non-interactive shell starts with SIGINT ignored.
            # Only signal.signal runs between fork and exec, so threads here are safe.
            preexec_fn=_ignore_sigint if ignore_sigint else None,  # noqa: PLW1509
        )
        if dead_stderr:
            os.close(target)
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
            self.ping()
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

    def ping(self) -> None:
        """stdio: a round trip, which shows the server is still answering."""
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

    def stall_a_connection(self) -> socket.socket:
        """HTTP: a request whose body never comes, which holds the connection open
        through a drain.

        Returns once the app is waiting for the body. Before that the connection
        has no request in progress, and uvicorn's shutdown just closes it, so there
        is no drain. uvicorn sends the `100 Continue` when the app first reads the
        body, which marks that point."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=_WAIT)
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Expect: 100-continue\r\nContent-Length: 1000\r\n\r\n"
        )
        interim = b""
        while not interim.endswith(b"\r\n\r\n"):
            chunk = sock.recv(256)
            assert chunk, f"connection closed before 100 Continue: {interim!r}"
            interim += chunk
        assert interim.startswith(b"HTTP/1.1 100 "), interim
        return sock

    def logged(self, text: str) -> None:
        _until(f"{text!r} never logged", lambda: text in self.stderr, self.proc)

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
        ready = self.home / f"ready-{corpus}"
        _until("the gather never started", ready.exists, self.proc)
        return int((self.home / f"child-{corpus}.pid").read_text())

    def releasing(self) -> None:
        marker = self.home / "releasing"
        _until("the release never began", marker.exists, self.proc)

    # --- stopping it and seeing what is left -----------------------------

    def wait(self, timeout: float = _WAIT) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(
                f"the server did not exit in {timeout}s\n{self._post_mortem()}"
            ) from None

    def _post_mortem(self) -> str:
        """What a server that will not stop is doing: each thread's signal masks
        (Linux) and, from `faulthandler`, each thread's stack."""
        masks = []
        for status in sorted(Path(f"/proc/{self.proc.pid}/task").glob("*/status")):
            try:
                lines = status.read_text().splitlines()
            except OSError:
                continue
            keep = ("Name", "SigPnd", "ShdPnd", "SigBlk", "SigIgn", "SigCgt")
            masks.append(" ".join(ln for ln in lines if ln.startswith(keep)))
        self.proc.send_signal(signal.SIGUSR1)
        time.sleep(1.0)
        return "\n".join(masks) + "\n" + self.stderr[-12000:]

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
# it dies of SIGTERM as it always did; after SIGINT it returns, and its status is
# the interpreter's, so it is not asserted. stdio: nothing else handles the signal,
# so the process exits with 128 + its number once the gathers are released.
_EXIT: Dict[Any, Optional[int]] = {
    ("http", signal.SIGTERM): -signal.SIGTERM,
    ("http", signal.SIGINT): None,
    ("stdio", signal.SIGTERM): 128 + signal.SIGTERM,
    ("stdio", signal.SIGINT): 128 + signal.SIGINT,
}


def _assert_interrupted(run: _Run) -> None:
    """`gather_status` tells the truth: the gather did not finish, and why."""
    status = run.status()
    assert status["state"] == "interrupted"
    assert "server was stopped" in status["error"]


@pytest.mark.parametrize(("transport", "sig"), list(_EXIT))
def test_a_stopped_server_releases_its_gathers(
    start: Callable[..., _Run], transport: str, sig: int
) -> None:
    run, child = _gathering(start, transport)
    run.proc.send_signal(sig)
    code = run.wait()
    if _EXIT[(transport, sig)] is not None:
        assert code == _EXIT[(transport, sig)]
    _assert_gather_released(run, child)
    _assert_interrupted(run)
    assert "released 1" in run.stderr, "the end of the release is logged"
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


# A repeated SIGTERM does not abandon the release (a supervisor may send it twice a
# few milliseconds apart, and an MCP client sends it after closing stdin). The
# release is slow here (a second), so the second signal lands inside it. These
# tests need the budget to suffice, so they run at production budgets: scaled down,
# the slack left for the release is short enough for a busy runner to miss, and the
# server then gives the lease up and exits cleanly.


def test_a_repeated_sigterm_is_ignored_on_stdio(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "stdio", release_delay=1.0, real_budgets=True)
    run.proc.send_signal(signal.SIGTERM)
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 128 + signal.SIGTERM
    _assert_gather_released(run, child)
    _assert_interrupted(run)


def test_sigterm_after_sigint_is_ignored_on_stdio(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "stdio", release_delay=1.0, real_budgets=True)
    run.proc.send_signal(signal.SIGINT)
    run.releasing()
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 128 + signal.SIGINT
    _assert_gather_released(run, child)


def test_sigterm_after_closing_stdin_is_ignored(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "stdio", release_delay=1.0, real_budgets=True)
    assert run.proc.stdin is not None
    run.proc.stdin.close()
    run.releasing()
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 0
    _assert_gather_released(run, child)
    _assert_interrupted(run)


def test_a_repeated_sigterm_is_ignored_on_http(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "http", release_delay=1.0, real_budgets=True)
    run.proc.send_signal(signal.SIGTERM)
    run.releasing()  # inside the lifespan shutdown, past uvicorn's own handling
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == -signal.SIGTERM
    _assert_gather_released(run, child)
    _assert_interrupted(run)
    assert "ignored" in run.stderr


@pytest.mark.parametrize(
    ("transport", "first", "second"),
    [
        ("http", signal.SIGTERM, signal.SIGINT),
        ("stdio", signal.SIGTERM, signal.SIGINT),
        ("stdio", signal.SIGINT, signal.SIGINT),
    ],
)
def test_a_second_sigint_exits_at_once(
    start: Callable[..., _Run], transport: str, first: int, second: int
) -> None:
    run, _ = _gathering(start, transport, stuck_release=True)
    run.proc.send_signal(first)
    run.releasing()  # the store has stopped answering; the release is stuck
    run.proc.send_signal(second)
    assert run.wait(timeout=10.0) == 128 + signal.SIGINT
    # What the stuck release never got to is left to lapse, as it would be had the
    # runtime killed the process.
    assert not run.lease_is_free()
    assert "exiting now" in run.stderr


def test_a_stuck_store_does_not_hold_the_server_past_its_budget(
    start: Callable[..., _Run],
) -> None:
    run, _ = _gathering(start, "http", stuck_release=True, real_budgets=True)
    begun = time.monotonic()
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait(timeout=15.0) == -signal.SIGTERM
    # The wait, the outside release and uvicorn's drain are all bounded, so the
    # release gives up and the process goes inside `docker stop`'s 10 seconds.
    assert time.monotonic() - begun < 9.0
    assert "gave up on tls" in run.stderr
    assert not run.lease_is_free()


def test_a_stalled_connection_does_not_keep_the_gathers_from_being_released(
    start: Callable[..., _Run],
) -> None:
    run, child = _gathering(start, "http")
    stalled = run.stall_a_connection()
    try:
        run.proc.send_signal(signal.SIGTERM)
        assert run.wait(timeout=15.0) == -signal.SIGTERM
    finally:
        stalled.close()
    _assert_gather_released(run, child)
    _assert_interrupted(run)


def test_a_second_ctrl_c_during_the_drain_still_releases(
    start: Callable[..., _Run],
) -> None:
    # uvicorn skips its lifespan shutdown after a second SIGINT; the release then
    # runs once it returns.
    run, child = _gathering(start, "http")
    stalled = run.stall_a_connection()
    try:
        run.proc.send_signal(signal.SIGINT)
        run.logged("Waiting for connections to close")
        run.proc.send_signal(signal.SIGINT)
        run.wait(timeout=15.0)
    finally:
        stalled.close()
    _assert_gather_released(run, child)
    _assert_interrupted(run)


def test_an_ignored_sigint_stays_ignored(start: Callable[..., _Run]) -> None:
    run, child = _gathering(start, "stdio", ignore_sigint=True)
    run.proc.send_signal(signal.SIGINT)
    run.ping()  # still answering after the signal
    assert run.proc.poll() is None
    assert run.control.lease_holder("tls") is not None
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 128 + signal.SIGTERM
    _assert_gather_released(run, child)


_OFF_MAIN = """
import signal, threading, time
import anyio
from ietf_llm.mcp import shutdown

def off_main():
    time.sleep(0.3)  # until the loop sleeps in its selector
    signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

async def idle():
    threading.Thread(target=off_main, daemon=True).start()
    await anyio.sleep_forever()

shutdown.serve_stdio(idle)
"""


def test_a_sigterm_caught_off_the_main_thread_stops_an_idle_stdio_server(
    tmp_path: Path,
) -> None:
    # The C handler can run on any thread (or on the main thread just before it
    # blocks), and the Python one then waits for the main thread, here asleep in an
    # event loop with nothing due.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IETF_LLM_", "SIG_"))}
    env["HOME"] = str(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", _OFF_MAIN], env=env, stderr=subprocess.DEVNULL
    )
    try:
        assert proc.wait(timeout=10.0) == 128 + signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _assert_dead(pid: int) -> None:
    deadline = time.time() + 5.0
    while _alive(pid) and time.time() < deadline:
        time.sleep(0.02)
    assert not _alive(pid)


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_a_hard_exit_takes_the_children_with_it(
    start: Callable[..., _Run], transport: str
) -> None:
    # The child ignores SIGTERM, as a stage stuck in a download does, so only the
    # hard exit's kill ends it before the process is gone: `os._exit` skips the
    # `atexit` that would otherwise reap it.
    run, child = _gathering(start, transport, child_ignores_term=True)
    run.proc.send_signal(signal.SIGTERM)
    run.logged("gather: server stopping")
    run.proc.send_signal(signal.SIGINT)
    assert run.wait(timeout=10.0) == 128 + signal.SIGINT
    _assert_dead(child)


def test_sigterm_then_ctrl_c_during_the_drain_still_releases(
    start: Callable[..., _Run],
) -> None:
    # uvicorn re-raises the signals it captured last first, so SIGINT is raised and
    # then SIGTERM kills the process; the release has to be done before either.
    run, child = _gathering(start, "http")
    stalled = run.stall_a_connection()
    try:
        run.proc.send_signal(signal.SIGTERM)
        run.logged("Waiting for connections to close")
        run.proc.send_signal(signal.SIGINT)
        # uvicorn re-raises SIGINT first. From Python 3.11 asyncio.Runner turns it
        # into a cancel and SIGTERM is then re-raised and kills the process; below
        # that uvicorn's own `asyncio_run` has no such handler, so the SIGINT raises
        # KeyboardInterrupt at once and SIGTERM is never re-raised.
        expected = 0 if sys.version_info < (3, 11) else -signal.SIGTERM
        assert run.wait(timeout=15.0) == expected
    finally:
        stalled.close()
    _assert_gather_released(run, child)
    _assert_interrupted(run)


def test_a_release_that_gave_up_is_not_repeated(start: Callable[..., _Run]) -> None:
    run, _ = _gathering(start, "http", stuck_release=True)
    budget = runner.SHUTDOWN_WAIT_S * _TIME_SCALE
    begun = time.monotonic()
    run.proc.send_signal(signal.SIGINT)
    run.wait(timeout=15.0)
    # A repeat costs a whole second budget; the 0.5s is for the exit, which
    # the scale does not shorten, on a loaded runner.
    assert time.monotonic() - begun < 2 * budget + 0.5, "one budget, not two"
    assert run.stderr.count("gave up on tls") == 1
    assert run.stderr.count("gather: server stopping") == 1


@pytest.mark.parametrize("stderr", ["dead", "closed"])
def test_an_unusable_stderr_changes_neither_the_release_nor_the_exit(
    start: Callable[..., _Run], stderr: str
) -> None:
    run, child = _gathering(
        start, "stdio", dead_stderr=stderr == "dead", closed_stderr=stderr == "closed"
    )
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 128 + signal.SIGTERM
    _assert_gather_released(run, child)
    _assert_interrupted(run)
    time.sleep(0.2)  # let the reader see the end of stdout
    assert run._lines.empty(), "nothing but protocol goes to stdout"

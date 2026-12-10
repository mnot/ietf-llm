"""What `ietf-llm` does with SIGTERM and SIGINT while it holds a lease (issue #391).

A container runtime or job scheduler stops a scheduled `ietf-llm --all` with
SIGTERM. Python's default for it ends the process without running a `finally`,
so the corpus lease and fleet slot (or the `rfcs` singleton lease) stay held
until their TTL lapses. These tests run the real entry point in a subprocess
(`signal_cli_child.py`) against a control plane kept in files, send it signals,
and read the lease back from the test process. The tests that signal the pytest
process itself install a guard first, so a broken handler fails the test rather
than ending the run.

POSIX only: Windows has no SIGTERM to deliver to a Python process.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, Tuple

import pytest

from ietf_llm.gather import lifecycle
from ietf_llm.gather.sources import drafts, singleton_sync
from ietf_llm.log import TerminationRequested, Verbosity, graceful_termination
from ietf_llm.store.control import KvControlPlane

from signal_cli_child import build_control, build_store

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="SIGTERM is not delivered to Python on Windows"
)

_CHILD = Path(__file__).with_name("signal_cli_child.py")
_WAIT = 30.0

#: (mode, the lease it holds); `rfcs` is the singleton lease the RFC full-text
#: install takes through `singleton_sync.leased`.
_MODES = [("gather", "tls"), ("rfcs", "rfcs")]


class _Run:
    """One `ietf-llm` subprocess holding a lease, and what the test needs to
    watch it. `release_s` is how long the lease release takes."""

    def __init__(
        self,
        home: Path,
        mode: str,
        release_s: float,
        backend: str,
        dead_stderr: bool = False,
        closed_stderr: bool = False,
    ) -> None:
        self.home = home
        self.backend = backend
        self.control: KvControlPlane = build_control(str(home))
        self._stderr_path = home / "stderr.txt"
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("IETF_LLM_", "SIG_"))
        }
        env.update(
            HOME=str(home),
            SIG_DIR=str(home),
            SIG_MODE=mode,
            IETF_LLM_STORE_BACKEND=backend,
            IETF_LLM_GATHER_MIN_INTERVAL="0",
        )
        if backend != "local":
            # A name only: the child swaps in its own store, so nothing reaches it.
            env["IETF_LLM_STORE_URL"] = "s3://signal-test/prefix"
        if release_s:
            env["SIG_STUCK_RELEASE"] = str(release_s)
        self._stderr = self._stderr_path.open("w", encoding="utf-8")
        target: Any = self._stderr
        if dead_stderr:
            # A pipe whose reader has gone: every write to it fails with EPIPE.
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            target = write_fd
        # -I: don't let the script's directory shadow the stdlib in the child.
        argv = [sys.executable, "-I", str(_CHILD)]
        if closed_stderr:
            # fd 2 closed before the interpreter starts, so `sys.stderr` is None.
            argv = ["/bin/sh", "-c", 'exec "$@" 2>&-', "sh", *argv]
        self.proc = subprocess.Popen(argv, env=env, stderr=target)
        if dead_stderr:
            os.close(target)

    def ready(self) -> None:
        self._wait_for("ready")

    def releasing(self) -> None:
        self._wait_for("releasing")

    def _wait_for(self, name: str) -> None:
        deadline = time.time() + _WAIT
        while not (self.home / name).exists():
            if self.proc.poll() is not None or time.time() > deadline:
                self._fail(f"{name} never appeared; exit {self.proc.poll()}")
            time.sleep(0.02)

    def wait(self, timeout: float = _WAIT) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._fail(f"child still running after {timeout}s")

    def _fail(self, what: str) -> NoReturn:
        """Fail with the child's stderr, after asking a live child to add each
        thread's stack to it (`faulthandler`)."""
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGUSR1)
            time.sleep(1.0)
        raise AssertionError(f"{what}; stderr:\n{self.stderr}") from None

    @property
    def stderr(self) -> str:
        self._stderr.flush()
        return self._stderr_path.read_text(encoding="utf-8")

    def lease_is_free(self, name: str) -> bool:
        """Whether another host could take `name`'s lease now. Taking it is the
        test, so it is only called once the answer is final."""
        return self.control.acquire_lease(name, "another-host", 60.0)

    def slot_is_free(self) -> bool:
        return self.control.acquire_gather_slot("another-host", "x", 60.0, 1)

    def status(self) -> Dict[str, Any]:
        """The gather's status record, from wherever the backend keeps it."""
        if self.backend == "local":
            path = self.home / ".cache" / "ietf-llm" / "tls" / "gather-status.json"
            record: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            return record
        found = build_store(str(self.home)).get_gather_status("tls")
        assert found is not None
        return found

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=_WAIT)
        self._stderr.close()


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., _Run]]:
    runs: List[_Run] = []

    def _start(
        mode: str = "gather",
        *,
        release_s: float = 0,
        backend: str = "cloud",
        dead_stderr: bool = False,
        closed_stderr: bool = False,
    ) -> _Run:
        home = tmp_path / f"run{len(runs)}"
        home.mkdir()
        run = _Run(home, mode, release_s, backend, dead_stderr, closed_stderr)
        runs.append(run)
        return run

    yield _start
    for run in runs:
        run.close()


@pytest.mark.parametrize(("mode", "name"), _MODES)
def test_sigterm_releases_the_lease(
    start: Callable[..., _Run], mode: str, name: str
) -> None:
    run = start(mode)
    run.ready()
    # The child really holds it: the setup is not vacuous.
    assert run.control.lease_holder(name) is not None
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 143
    assert run.lease_is_free(name)
    if mode == "gather":
        assert run.slot_is_free()
        status = run.status()
        assert status["state"] == "failed"
        assert status["error"] == "TerminationRequested: terminated by SIGTERM"
    assert "Terminated (SIGTERM)" in run.stderr
    assert "Traceback" not in run.stderr


@pytest.mark.parametrize(("mode", "name"), _MODES)
def test_sigint_still_releases_the_lease_and_exits_130(
    start: Callable[..., _Run], mode: str, name: str
) -> None:
    run = start(mode)
    run.ready()
    run.proc.send_signal(signal.SIGINT)
    assert run.wait() == 130
    assert run.lease_is_free(name)
    if mode == "gather":
        assert run.slot_is_free()
        assert run.status()["state"] == "failed"
    assert "Interrupted." in run.stderr


def test_sigterm_on_the_local_backend_exits_143_and_records_the_stop(
    start: Callable[..., _Run],
) -> None:
    """The default backend has no leases to release; it gets the same exit
    status and a status record that says why the gather stopped."""
    run = start("gather", backend="local")
    run.ready()
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 143
    status = run.status()
    assert status["state"] == "failed"
    assert status["error"] == "TerminationRequested: terminated by SIGTERM"
    assert "Traceback" not in run.stderr


def test_a_dead_stderr_does_not_change_the_exit_status_or_the_release(
    start: Callable[..., _Run],
) -> None:
    """A log collector that went away must not turn 143 into 120 (a failed flush
    at interpreter shutdown) or skip the release."""
    run = start("gather", dead_stderr=True)
    run.ready()
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 143
    assert run.lease_is_free("tls")
    assert run.slot_is_free()


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)]
)
def test_a_closed_stderr_does_not_change_the_exit_status_either(
    start: Callable[..., _Run], sig: signal.Signals, code: int
) -> None:
    """Started with fd 2 closed (`2>&-`), `sys.stderr` is None."""
    run = start("gather", closed_stderr=True)
    run.ready()
    run.proc.send_signal(sig)
    assert run.wait() == code
    assert run.lease_is_free("tls")
    assert run.slot_is_free()


@pytest.mark.parametrize("gap", [0.005, 0.03])
def test_a_repeated_sigterm_does_not_cut_the_release_short(
    start: Callable[..., _Run], gap: float
) -> None:
    """GNU `timeout` and some supervisors send SIGTERM twice, a few milliseconds
    apart. The second must not abandon the release the first asked for."""
    run = start("gather", release_s=0.15)
    run.ready()
    run.proc.send_signal(signal.SIGTERM)
    time.sleep(gap)
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 143
    assert run.lease_is_free("tls")
    assert run.slot_is_free()


def test_a_sigterm_after_ctrl_c_is_ignored_too(start: Callable[..., _Run]) -> None:
    run = start("gather", release_s=0.15)
    run.ready()
    run.proc.send_signal(signal.SIGINT)
    time.sleep(0.03)
    run.proc.send_signal(signal.SIGTERM)
    assert run.wait() == 130
    assert run.lease_is_free("tls")


@pytest.mark.parametrize("first", [signal.SIGTERM, signal.SIGINT])
def test_ctrl_c_during_cleanup_exits_at_once(
    start: Callable[..., _Run], first: signal.Signals
) -> None:
    """Whoever is at the keyboard and presses Ctrl-C while the cleanup is stuck
    on a store that has stopped answering wants out, and gets it with no further
    cleanup, after either first signal."""
    run = start("gather", release_s=120)
    run.ready()
    run.proc.send_signal(first)
    run.releasing()  # the release is now blocked: cleanup is under way
    began = time.monotonic()
    run.proc.send_signal(signal.SIGINT)
    assert run.wait(timeout=10) == 130
    assert time.monotonic() - began < 10
    assert "Interrupted again" in run.stderr
    # The abandoned release left the lease to its TTL: the cost of the hard exit.
    assert not run.lease_is_free("tls")


# --- the decorator, in this process ------------------------------------------


@pytest.fixture
def guard() -> Iterator[None]:
    """Make a signal that reaches the pytest process unhandled fail the test,
    instead of ending the run (SIGTERM) or being swallowed (SIGINT)."""

    def unhandled(signum: int, _frame: Any) -> None:
        pytest.fail(f"signal {signum} reached the test process: no handler installed")

    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    signal.signal(signal.SIGINT, unhandled)
    signal.signal(signal.SIGTERM, unhandled)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before[0])
        signal.signal(signal.SIGTERM, before[1])


def _signal_self(sig: signal.Signals) -> Callable[[], None]:
    def entry() -> None:
        os.kill(os.getpid(), sig)
        time.sleep(5)  # the handler raises before this returns

    return entry


def _exit_code(entry: Callable[[], None]) -> Optional[int]:
    with pytest.raises(SystemExit) as exc:
        entry()
    code = exc.value.code
    assert code is None or isinstance(code, int)
    return code


def test_sigterm_unwinds_through_finally_and_exits_143(guard: None) -> None:
    cleaned: List[str] = []

    def entry() -> None:
        try:
            _signal_self(signal.SIGTERM)()
        finally:
            cleaned.append("finally")

    assert _exit_code(graceful_termination(entry)) == 143
    assert cleaned == ["finally"]


def test_termination_is_a_keyboard_interrupt_and_not_an_exception(guard: None) -> None:
    """So the `except KeyboardInterrupt` and `finally` paths that serve Ctrl-C
    serve SIGTERM, and no stage's `except Exception` can swallow it."""
    assert issubclass(TerminationRequested, KeyboardInterrupt)
    assert not issubclass(TerminationRequested, Exception)

    def entry() -> None:
        try:
            _signal_self(signal.SIGTERM)()
        except Exception:  # noqa: BLE001
            pytest.fail("a broad except swallowed the termination")

    assert _exit_code(graceful_termination(entry)) == 143


def test_the_previous_handlers_are_restored_afterwards(guard: None) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    seen: List[Tuple[object, object]] = []

    def entry() -> None:
        seen.append((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)))

    graceful_termination(entry)()
    assert seen[0] != before  # installed while the entry ran
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_an_inherited_sigint_ignore_is_left_alone(guard: None) -> None:
    """A background job in a non-interactive shell starts with SIGINT ignored,
    and Python's convention is to leave that be."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    seen: List[object] = []

    def entry() -> None:
        seen.append(signal.getsignal(signal.SIGINT))
        _signal_self(signal.SIGTERM)()

    assert _exit_code(graceful_termination(entry)) == 143  # SIGTERM still handled
    assert seen == [signal.SIG_IGN]
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN


def test_off_the_main_thread_it_installs_nothing_and_still_runs() -> None:
    """`signal.signal` is main-thread only; an entry called from a worker thread
    must run, not die with ValueError."""
    ran: List[str] = []
    errors: List[BaseException] = []

    def target() -> None:
        try:
            graceful_termination(lambda: ran.append("ran"))()
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    assert ran == ["ran"] and not errors


# --- a stop landing inside the release itself -------------------------------


class _FakeStore:
    """Just the lease and slot calls `held_gather` makes. `on` names the call
    that sends this process a SIGTERM as it runs."""

    def __init__(self, on: str) -> None:
        self.on = on
        self.calls: List[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name == self.on:
            os.kill(os.getpid(), signal.SIGTERM)

    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        self._call("acquire_lease")
        return True

    def acquire_gather_slot(self, *args: Any) -> bool:
        self._call("acquire_slot")
        return True

    def release_gather_slot(self, owner: str) -> None:
        self._call("release_slot")

    def release_lease(self, corpus: str, owner: str) -> None:
        self._call("release_lease")


@pytest.mark.parametrize("on", ["acquire_lease", "release_slot", "acquire_slot"])
def test_a_stop_inside_held_gather_still_releases_the_lease(
    guard: None, isolated_home: Path, on: str
) -> None:
    store = _FakeStore(on)

    def entry() -> None:
        with lifecycle.held_gather(store, "tls", "me"):
            pass

    assert _exit_code(graceful_termination(entry)) == 143
    assert store.calls[-1] == "release_lease"


class _SingletonStore(_FakeStore):
    """What `leased` and `_run_published` ask of a store, up to the lease."""

    def __init__(self, on: str, *, grant: bool = True, fail: bool = False) -> None:
        super().__init__(on)
        self.grant = grant
        self.fail = fail

    def holds_singletons(self) -> bool:
        return True

    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        if self.fail:
            self.calls.append("acquire_lease")
            raise OSError("store unreachable")
        super().acquire_lease(corpus, owner, ttl)
        return self.grant

    def singleton_checked(self, name: str) -> None:
        return None


def test_a_stop_as_a_singleton_lease_is_taken_still_releases_it(
    guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _SingletonStore("acquire_lease")
    monkeypatch.setattr(singleton_sync, "get_corpus_store", lambda: store)

    def entry() -> None:
        with singleton_sync.leased("rfcs", Verbosity.QUIET):
            pass

    assert _exit_code(graceful_termination(entry)) == 143
    assert store.calls == ["acquire_lease", "release_lease"]


def test_a_stop_as_a_singleton_refresh_takes_its_lease_still_releases_it(
    guard: None, tmp_path: Path
) -> None:
    """The groups, catalog and RFC-index refreshes at the end of every `--all`
    go through `_run_published`, not `leased`."""
    store = _SingletonStore("acquire_lease")

    def entry() -> None:
        singleton_sync._run_published(
            store, "_groups", lambda: None, str(tmp_path), 60.0, Verbosity.QUIET, True
        )

    assert _exit_code(graceful_termination(entry)) == 143
    assert store.calls == ["acquire_lease", "release_lease"]


@pytest.mark.parametrize("fail", [False, True])
def test_a_lease_that_was_never_taken_is_not_released(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    """Held elsewhere, or the store errored: nothing to release, and no second
    call to a store that is not answering."""
    store = _SingletonStore("", grant=False, fail=fail)
    monkeypatch.setattr(singleton_sync, "get_corpus_store", lambda: store)
    if fail:
        with pytest.raises(OSError):
            with singleton_sync.leased("rfcs", Verbosity.QUIET):
                pytest.fail("must not run the block")
    else:
        with singleton_sync.leased("rfcs", Verbosity.QUIET) as held:
            assert held is None
    assert store.calls == ["acquire_lease"]


# --- queued work does not hold a stop up -------------------------------------


def test_a_stop_drops_queued_downloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Thread-pool shutdown waits for queued work. With the draft stack queued
    behind a few workers that outlasts a container's grace period, so a stop
    cancels what has not started: once the downloads already running are done,
    no further task starts."""
    started: List[str] = []
    running = 0
    lock = threading.Lock()

    def download(url: str, filepath: str, verbose: object) -> Optional[str]:
        nonlocal running
        with lock:
            first = not started
            started.append(url)
            running += 1
        try:
            if first:
                raise KeyboardInterrupt  # what the handler raises, via the future
            time.sleep(0.3)
            return None
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(drafts, "_DOWNLOAD_WORKERS", 4)
    monkeypatch.setattr(drafts, "_download_one", download)
    tasks = [(f"u{i}", str(tmp_path / f"f{i}")) for i in range(40)]
    with pytest.raises(KeyboardInterrupt):
        drafts._download_files_parallel(tasks, Verbosity.QUIET)
    # Wait for the tasks already running (so none outlives the monkeypatch),
    # then check that nothing from the queue started behind them.
    deadline = time.monotonic() + 10
    while running and time.monotonic() < deadline:
        time.sleep(0.02)
    settled = len(started)
    time.sleep(0.5)
    assert running == 0
    assert len(started) == settled < len(tasks)

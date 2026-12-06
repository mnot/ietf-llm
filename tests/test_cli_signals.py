"""What `ietf-llm` does with SIGTERM and SIGINT while it holds a lease (issue #391).

A container runtime or job scheduler stops a scheduled `ietf-llm --all` with
SIGTERM. Python's default for it ends the process without running a `finally`,
so the corpus lease and fleet slot (or the `rfcs` singleton lease) stay held
until their TTL lapses. These tests run the real entry point in a subprocess
(`signal_cli_child.py`) against a control plane kept in files, send it signals,
and read the lease back from the test process.

POSIX only: Windows has no SIGTERM to deliver to a Python process.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

import pytest

from ietf_llm.log import TerminationRequested, graceful_termination
from ietf_llm.store.control import KvControlPlane

from signal_cli_child import build_control

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="SIGTERM is not delivered to Python on Windows"
)

_CHILD = Path(__file__).with_name("signal_cli_child.py")
_WAIT = 30.0

#: (mode, the lease it holds); `rfcs` is the singleton lease the RFC full-text
#: install takes through `singleton_sync.leased`.
_MODES = [("gather", "tls"), ("rfcs", "rfcs")]


def _wait_for(path: Path, proc: "subprocess.Popen[str]") -> None:
    deadline = time.time() + _WAIT
    while not path.exists():
        if proc.poll() is not None or time.time() > deadline:
            raise AssertionError(f"{path.name} never appeared; exit {proc.poll()}")
        time.sleep(0.02)


class _Run:
    """One `ietf-llm` subprocess holding a lease, and what the test needs to
    watch it."""

    def __init__(self, home: Path, mode: str, stuck_release: bool) -> None:
        self.home = home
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
            IETF_LLM_STORE_BACKEND="cloud",
            IETF_LLM_GATHER_MIN_INTERVAL="0",
        )
        if stuck_release:
            env["SIG_STUCK_RELEASE"] = "1"
        self._stderr = self._stderr_path.open("w", encoding="utf-8")
        # -I: don't let the script's directory shadow the stdlib in the child.
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(_CHILD)], env=env, stderr=self._stderr
        )

    def ready(self) -> None:
        _wait_for(self.home / "ready", self.proc)

    def releasing(self) -> None:
        _wait_for(self.home / "releasing", self.proc)

    def wait(self, timeout: float = _WAIT) -> int:
        return self.proc.wait(timeout=timeout)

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

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=_WAIT)
        self._stderr.close()


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., _Run]]:
    runs: List[_Run] = []

    def _start(mode: str = "gather", *, stuck_release: bool = False) -> _Run:
        home = tmp_path / f"run{len(runs)}"
        home.mkdir()
        run = _Run(home, mode, stuck_release)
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
    assert "Interrupted." in run.stderr


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (signal.SIGTERM, signal.SIGTERM),
        (signal.SIGTERM, signal.SIGINT),
        (signal.SIGINT, signal.SIGTERM),
        (signal.SIGINT, signal.SIGINT),
    ],
)
def test_a_second_signal_during_cleanup_exits_at_once(
    start: Callable[..., _Run], first: signal.Signals, second: signal.Signals
) -> None:
    """Cleanup stuck on a store that has stopped answering must not outlast a
    second signal, and the second signal must not start the cleanup again."""
    run = start("gather", stuck_release=True)
    run.ready()
    run.proc.send_signal(first)
    run.releasing()  # the release is now blocked: cleanup is under way
    began = time.monotonic()
    run.proc.send_signal(second)
    assert run.wait(timeout=10) == 128 + second
    assert time.monotonic() - began < 10
    assert "Signalled again" in run.stderr
    # The abandoned release left the lease to its TTL: the cost of the hard exit.
    assert not run.lease_is_free("tls")


# --- the decorator, in this process ------------------------------------------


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


def test_sigterm_unwinds_through_finally_and_exits_143() -> None:
    cleaned: List[str] = []

    def entry() -> None:
        try:
            _signal_self(signal.SIGTERM)()
        finally:
            cleaned.append("finally")

    assert _exit_code(graceful_termination(entry)) == 143
    assert cleaned == ["finally"]


def test_termination_is_a_keyboard_interrupt_and_not_an_exception() -> None:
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


def test_the_previous_handlers_are_restored_afterwards() -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    seen: List[Tuple[object, object]] = []

    def entry() -> None:
        seen.append((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)))

    graceful_termination(entry)()
    assert seen[0] != before  # installed while the entry ran
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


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

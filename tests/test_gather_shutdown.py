"""`gather_runner.shutdown`: what the server does with its in-session gathers when it
is stopped (issue #393). The real signal and lifespan paths are in
`test_mcp_signals.py`; this is the runner's side, over an in-memory control plane so
the lease and slot can be read back.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, List, Tuple

import pytest

from ietf_llm.gather import pipeline as gather_pipeline
from ietf_llm.gather import runner as gather_runner
from ietf_llm.gather import sequencer as main_mod
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.mcp import gather as mcp_gather
from ietf_llm.store import corpus as corpus_store
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore

pytestmark = pytest.mark.usefixtures("gather_in_process")


#: Events the stub gathers wait on, opened at teardown so that a test that fails
#: part-way cannot leave a worker blocked.
_GATES: List[threading.Event] = []


@pytest.fixture(autouse=True)
def _a_server_that_is_running_again(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`shutdown` is one-way for a process; end whatever a test left running while
    its stub `run_gather` is still in place (a gather left queued would otherwise
    start the real pipeline once the stub is undone), then clear it so the next
    test can gather."""
    yield
    for gate in _GATES:
        gate.set()
    _GATES.clear()
    gather_runner._shutdown_ran.clear()
    gather_runner.shutdown(timeout=10.0)
    gather_runner._shutdown.clear()
    gather_runner._shutdown_ran.clear()


@pytest.fixture
def cloud(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Tuple[KvControlPlane, CloudCorpusStore]:
    control = KvControlPlane(InMemoryKvStore())
    store = CloudCorpusStore(
        control, FileBlobStore(str(isolated_home / "bucket")), str(isolated_home / "scratch")
    )
    monkeypatch.setattr(corpus_store, "get_corpus_store", lambda: store)
    monkeypatch.setenv("IETF_LLM_GATHER_MIN_INTERVAL", "0")
    return control, store


def _wait_state(corpus: str, states: Tuple[str, ...], timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = gather_runner.read_status(corpus)
        if status and status.get("state") in states:
            return status
        time.sleep(0.01)
    raise AssertionError(f"{corpus} never reached {states}: {status}")


def _holds_nothing(control: KvControlPlane, corpus: str) -> bool:
    """Whether another host could take the corpus lease and a slot now. Taking
    them is the test, so it is only called once the answer is final."""
    return control.acquire_lease(corpus, "another-host", 60.0) and (
        control.acquire_gather_slot("another-host", corpus, 60.0, 1)
    )


def _run_that_blocks(
    monkeypatch: pytest.MonkeyPatch, *, polite: bool
) -> Tuple[threading.Event, threading.Event]:
    """A gather that signals `started` and then waits for `proceed`. A `polite` one
    reaches a progress checkpoint afterwards, as a real stage does; the other never
    does, like one blocked in a download."""
    started, proceed = threading.Event(), threading.Event()
    _GATES.append(proceed)

    def fake_run(
        argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None
    ) -> GatherOutcome:
        progress("mailing list", 1, 2)
        started.set()
        proceed.wait(timeout=30.0)
        if polite:
            progress("digests", 2, 2)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    return started, proceed


def test_shutdown_ends_a_running_gather_and_releases_what_it_held(
    cloud: Tuple[KvControlPlane, CloudCorpusStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    control, _ = cloud
    started, proceed = _run_that_blocks(monkeypatch, polite=True)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert started.wait(timeout=10.0)
    assert control.lease_holder("tls") is not None  # the setup is not vacuous

    stopper = threading.Thread(target=gather_runner.shutdown)
    stopper.start()
    proceed.set()
    stopper.join(timeout=10.0)
    assert not stopper.is_alive()

    status = gather_runner.read_status("tls")
    assert status is not None
    assert status["state"] == "interrupted"
    assert "server was stopped" in status["error"]
    assert not gather_runner._jobs
    assert _holds_nothing(control, "tls")


def test_shutdown_refuses_a_new_gather(
    cloud: Tuple[KvControlPlane, CloudCorpusStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stubbed so that a regression that admits the gather cannot reach the network.
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.SKIPPED)
    gather_runner.shutdown()
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result == {"started": False, "reason": "shutting down", "corpus": "tls"}
    assert "shutting down" in mcp_gather._format_start_result(result, "tls")


def test_shutdown_with_nothing_running_returns_at_once(
    cloud: Tuple[KvControlPlane, CloudCorpusStore],
) -> None:
    started = time.monotonic()
    gather_runner.shutdown()
    gather_runner.shutdown()
    assert time.monotonic() - started < 1.0


def test_shutdown_interrupts_a_queued_gather_without_starting_it(
    cloud: Tuple[KvControlPlane, CloudCorpusStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control, _ = cloud
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_INFLIGHT", "1")
    ran: List[List[str]] = []
    started, proceed = threading.Event(), threading.Event()
    _GATES.append(proceed)

    def fake_run(
        argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None
    ) -> GatherOutcome:
        ran.append(argv)
        progress("mailing list", 1, 2)
        started.set()
        proceed.wait(timeout=30.0)
        progress("digests", 2, 2)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert started.wait(timeout=10.0)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="quic"))["started"]
    # Waiting for the one slot, which the running gather holds.
    assert _wait_state("quic", ("queued",))["state"] == "queued"

    stopper = threading.Thread(target=gather_runner.shutdown)
    stopper.start()
    proceed.set()
    stopper.join(timeout=10.0)
    assert not stopper.is_alive()

    assert _wait_state("tls", ("interrupted",))
    assert _wait_state("quic", ("interrupted",))
    assert len(ran) == 1, "the queued gather must not start once the server stops"
    assert not gather_runner._jobs
    assert control.lease_holder("quic") is None
    assert _holds_nothing(control, "tls")


def test_shutdown_releases_a_gather_that_does_not_stop_in_time(
    cloud: Tuple[KvControlPlane, CloudCorpusStore],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    control, _ = cloud
    started, proceed = _run_that_blocks(monkeypatch, polite=False)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert started.wait(timeout=10.0)

    # The gather is stuck and never checks. The wait for it leaves a share of the
    # time for the release, so the store is reached inside the deadline rather
    # than after it.
    gather_runner.shutdown(timeout=1.0)

    try:
        out = capfd.readouterr().err
        assert "released 1" in out and "gave up" not in out
        status = gather_runner.read_status("tls")
        assert status is not None and status["state"] == "interrupted"
        assert _holds_nothing(control, "tls")
    finally:
        proceed.set()  # let the worker end; the autouse drain waits for it
        deadline = time.time() + 10.0
        while gather_runner._jobs and time.time() < deadline:
            time.sleep(0.01)


def test_one_corpus_that_cannot_be_released_does_not_hold_the_others(
    cloud: Tuple[KvControlPlane, CloudCorpusStore],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    control, _ = cloud
    started, _proceed = _run_that_blocks(monkeypatch, polite=False)
    for corpus in ("httpbis", "tls"):
        assert gather_runner.start(gather_runner.GatherSpec(corpus=corpus))["started"]
    for corpus in ("httpbis", "tls"):
        _wait_state(corpus, ("running",))  # a queued job would end by itself

    stuck = threading.Event()
    _GATES.append(stuck)
    release_lease = control.release_lease

    def release(corpus: str, owner: str) -> None:
        if corpus == "httpbis":  # first in order, and the store never answers
            stuck.wait(timeout=30.0)
        else:
            time.sleep(0.2)  # slow enough that starting it late would miss the deadline
        release_lease(corpus, owner)

    monkeypatch.setattr(control, "release_lease", release)

    # The releases get the last half of the deadline (`_RELEASE_RESERVE_S` caps it at
    # timeout / 2). 1.5s leaves room for a loaded runner to start the second thread
    # late; the blocked httpbis release, not the margin, is what fails a serial one.
    gather_runner.shutdown(timeout=3.0)

    out = capfd.readouterr().err
    assert "gave up on httpbis" in out and "tls," not in out.split("gave up on")[1]
    # A release that went one corpus after another would have spent the whole
    # deadline on the first.
    assert control.acquire_lease("tls", "another-host", 60.0)


def test_a_release_that_returns_after_the_deadline_writes_no_status(
    cloud: Tuple[KvControlPlane, CloudCorpusStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    control, _ = cloud
    started, _proceed = _run_that_blocks(monkeypatch, polite=False)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert started.wait(timeout=10.0)
    _wait_state("tls", ("running",))

    stuck = threading.Event()
    _GATES.append(stuck)
    release_lease = control.release_lease

    def release(corpus: str, owner: str) -> None:
        stuck.wait(timeout=30.0)
        release_lease(corpus, owner)

    monkeypatch.setattr(control, "release_lease", release)
    gather_runner.shutdown(timeout=1.0)  # gives up on tls
    before = control.get_gather_status("tls")

    # The store answers late. The lease may be another host's by now, so the
    # abandoned thread must not write the record it read before the wait.
    stuck.set()
    for thread in threading.enumerate():
        if thread.name == "gather-release-tls":
            thread.join(timeout=10.0)
    assert control.acquire_lease("tls", "another-host", 60.0)
    assert control.get_gather_status("tls") == before


def test_shutdown_runs_once() -> None:
    gather_runner.shutdown()
    begun = time.monotonic()
    gather_runner._shutdown_ran.set()  # as after a first call that gave up
    gather_runner._jobs["tls"] = object()  # type: ignore[assignment]
    try:
        gather_runner.shutdown(timeout=30.0)
    finally:
        del gather_runner._jobs["tls"]
    assert time.monotonic() - begun < 1.0


def test_a_child_is_not_started_for_a_gather_already_stopped() -> None:
    spec = gather_runner.GatherSpec(corpus="tls")
    noop = lambda *a, **k: None  # noqa: E731
    with pytest.raises(gather_pipeline.GatherCancelled):
        gather_pipeline._run_pipeline_child(spec, noop, noop, lambda: True)


def test_an_interrupted_record_says_why() -> None:
    line = mcp_gather._format_gather_status(
        {
            "corpus": "tls",
            "state": "interrupted",
            "error": gather_runner._SHUTDOWN_ERROR,
        }
    )
    assert "re-run it" in line
    assert "server was stopped" in line
    # What the stop left behind is stated for the backend, not assumed.
    assert mcp_gather._cancelled_effect() in line


def test_shutdown_is_bounded_when_the_store_does_not_answer(
    cloud: Tuple[KvControlPlane, CloudCorpusStore],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    control, _ = cloud
    started, _proceed = _run_that_blocks(monkeypatch, polite=False)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert started.wait(timeout=10.0)

    stuck = threading.Event()
    _GATES.append(stuck)
    monkeypatch.setattr(
        control, "release_lease", lambda *a, **k: stuck.wait(timeout=30.0)
    )

    begun = time.monotonic()
    gather_runner.shutdown(timeout=1.0)  # a stuck worker and a stuck release
    assert time.monotonic() - begun < 2.5
    assert "gave up on tls" in capfd.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and `sleep`")
def test_kill_children_ends_every_child_without_waiting() -> None:
    procs = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
    try:
        gather_pipeline._children.update({"a": procs[0], "b": procs[1]})
        gather_pipeline.kill_children()
        for proc in procs:
            assert proc.wait(timeout=5.0) == -signal.SIGKILL
    finally:
        gather_pipeline._children.clear()
        for proc in procs:
            proc.kill()
            proc.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and `sh`")
def test_reap_children_ends_all_within_one_grace_and_kills_stragglers() -> None:
    polite = subprocess.Popen(["sleep", "60"])
    # Ignores SIGTERM, so only the kill after the grace period ends it.
    stubborn = subprocess.Popen(
        [
            "sh",
            "-c",
            "trap '' TERM; echo ready; while :; do sleep 1; done",
        ],
        stdout=subprocess.PIPE,
    )
    assert stubborn.stdout is not None
    stubborn.stdout.readline()  # the trap is in place
    try:
        gather_pipeline._children.update({"a": polite, "b": stubborn})
        begun = time.monotonic()
        gather_pipeline.reap_children(grace=0.5)
        assert time.monotonic() - begun < 3.0
        assert polite.poll() is not None
        assert stubborn.poll() is not None
    finally:
        gather_pipeline._children.clear()
        for proc in (polite, stubborn):
            proc.kill()
            proc.wait()
        stubborn.stdout.close()

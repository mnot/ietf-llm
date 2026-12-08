"""Runs one gather's pipeline, out of the server process.

`runner` owns the queue, leases, heartbeat, and status record; this
module is the seam where the actual pipeline runs. In production it spawns a
child process (`ietf_llm.gather.child`) and streams the child's stage progress
back into the caller's `progress`/`note` callbacks, so a CPU-heavy stage — the
embedding-index build — can never hold the GIL and stall the server's event
loop (a read that stalled during that stage used to be indistinguishable from a
dead server). The worker thread blocks on the child's pipe, which releases the
GIL, so the server stays responsive throughout. A subprocess stops the child
holding the GIL but not competing for CPU, so the child is also niced
(`child._renice`) and its math-library thread pools capped
(`_limit_child_cpu`) — a local embedding build can't peg every core and starve
the server.

Under `IETF_LLM_GATHER_INPROCESS` (tests that stub `run_gather` by monkeypatch,
which is invisible across a process boundary) it calls `run_gather` directly in
this process instead. That hides anything that has to cross the boundary, so
tests opt in one module at a time, and the cloud cache sync is tested through a
real child.

This module deliberately does not import `runner`: the cancel check comes
in as a callback and cancellation raises `GatherCancelled` (defined here,
re-exported by `runner` for callers), so the dependency runs one way
(`runner` -> `pipeline`) with no cycle.
"""

from __future__ import annotations

import atexit
import io
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from ..config import service as service_config
from ..config.registry import env_get
from ..log import Verbosity
from .lifecycle import GatherOutcome

if TYPE_CHECKING:
    from .runner import GatherSpec

#: How often the parent wakes to poll for a cancel while a gather subprocess
#: runs silently (e.g. deep in the embedding stage, which emits no progress
#: records). Bounds cancellation latency; each poll is one cancel check.
_CHILD_POLL_S = 4.0

#: Grace a terminated gather subprocess gets to exit before it is killed.
_CHILD_TERM_GRACE_S = 5.0

#: How long a child that has closed its output gets to actually exit (a
#: non-daemon thread still running at interpreter shutdown can hold it open)
#: before it is terminated. A child that had already reported its outcome keeps
#: that outcome; any other counts as crashed.
_CHILD_EXIT_GRACE_S = 30.0

#: Silence allowed before the child's first record, whatever the stall deadline:
#: interpreter start-up and imports are not a stalled gather.
_CHILD_STARTUP_GRACE_S = 900.0

#: Exit code the gather subprocess uses for "the corpus name was unusable"
#: (`GatherOutcome.UNUSABLE`), as opposed to a crash — so a bad name still
#: reads as the actionable "not a recognized corpus" message.
CHILD_EXIT_UNUSABLE = 3

#: Exit code for `GatherOutcome.SKIPPED`: the child found nothing to do (the
#: corpus is fresh, or a reuse hint applies) and left the workspace as it was, so
#: the parent must not publish it.
CHILD_EXIT_SKIPPED = 4

#: Exit code for `GatherOutcome.UNAVAILABLE`: Datatracker could not say whether the
#: name is a group, so the child classified nothing and gathered nothing.
CHILD_EXIT_UNAVAILABLE = 5

#: The exit code the child reports for each outcome (0 is `GATHERED`), and the
#: inverse the parent reads back. Both sides use these so the protocol can't
#: drift; any other code is a crash.
OUTCOME_EXIT_CODES = {
    GatherOutcome.GATHERED: 0,
    GatherOutcome.UNUSABLE: CHILD_EXIT_UNUSABLE,
    GatherOutcome.SKIPPED: CHILD_EXIT_SKIPPED,
    GatherOutcome.UNAVAILABLE: CHILD_EXIT_UNAVAILABLE,
}
_EXIT_CODE_OUTCOMES = {code: outcome for outcome, code in OUTCOME_EXIT_CODES.items()}

#: A stage-progress callback (name, index, total, detail), a one-line note
#: callback, and a "has a stop been requested?" predicate — matching the
#: closures `runner._run_one` builds. `run_pipeline` feeds these whether
#: it runs the pipeline in this process or streams a subprocess's records back.
ProgressCallback = Callable[[str, int, int, Optional[str]], None]
NoteCallback = Callable[[str], None]
CancelCheck = Callable[[], bool]

#: Live gather subprocesses, corpus -> Popen, with their own lock (this module
#: owns them). The worker threads are daemons, so without `reap_children`
#: (registered with atexit) the parent's exit would orphan a running child.
_children_lock = threading.Lock()
_children: "Dict[str, subprocess.Popen[bytes]]" = {}


class GatherCancelled(BaseException):
    """Raised when a stop is honoured, to unwind the gather to a terminal
    `cancelled` status. Subclasses `BaseException` so a stage's broad
    `except Exception` cannot swallow the stop signal."""


def _gather_in_process() -> bool:
    """Whether to run the pipeline in this process instead of a subprocess.

    Off in production (a child isolates a CPU-heavy stage from the server); on
    under `IETF_LLM_GATHER_INPROCESS` for tests that stub the pipeline by
    monkeypatch — invisible across a process boundary."""
    return env_get("IETF_LLM_GATHER_INPROCESS", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def run_pipeline(
    spec: "GatherSpec",
    progress: ProgressCallback,
    note: NoteCallback,
    cancel_requested: CancelCheck,
) -> GatherOutcome:
    """Run the gather pipeline for `spec`, feeding `progress`/`note` exactly as
    the in-process path always did. In production this drives a child process
    and streams its progress back; under the in-process test flag it calls
    `run_gather` directly.

    Returns what the gather did (see `GatherOutcome`): only `GATHERED` leaves a
    tree worth publishing. Raises `GatherCancelled` if a stop is honoured, and
    `RuntimeError` if the subprocess dies unexpectedly."""
    if _gather_in_process():
        from . import sequencer as gather_main  # noqa: PLC0415

        return gather_main.run_gather(
            spec.to_argv(), Verbosity.STATUS, progress=progress, note_fn=note
        )
    return _run_pipeline_child(spec, progress, note, cancel_requested)


def _child_command(spec: "GatherSpec") -> List[str]:
    """The argv that runs one gather as a child process — the same corpus +
    source argv `to_argv` builds for the in-process path, under
    `ietf_llm.gather.child`. A seam so a test can substitute a fake child
    without spawning the real pipeline (and its network)."""
    return [sys.executable, "-m", "ietf_llm.gather.child", *spec.to_argv()]


def _limit_child_cpu(env: Dict[str, str]) -> None:
    """Cap the gather child's math-library thread pools so a *local* embedding
    build can't peg every core and starve the parent server (the child running
    off-GIL stops it blocking the event loop, but not competing for CPU). Reserve
    one core for the server; only fill vars the operator hasn't already set.

    Set in the child's *environment* (read at numpy/torch import), not at child
    runtime — too late by then. Harmless for a remote embedding backend, where
    the child is network-bound rather than CPU-bound. Pairs with the child's
    self-renice (`child._renice`)."""
    cap = str(max(1, (os.cpu_count() or 2) - 1))
    for var in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        env.setdefault(var, cap)
    env.setdefault("TOKENIZERS_PARALLELISM", "false")


def _run_pipeline_child(
    spec: "GatherSpec",
    progress: ProgressCallback,
    note: NoteCallback,
    cancel_requested: CancelCheck,
) -> GatherOutcome:
    """Spawn the gather as a child process and stream its progress records back
    into `progress`/`note` until it exits. The worker thread blocks on the
    child's pipe (GIL released), so the server stays responsive throughout. The
    child's exit code carries its `GatherOutcome`."""
    corpus = spec.corpus
    if cancel_requested():
        # A stop that landed while the workspace was being prepared (a server
        # shutting down reaps the children it can see, and this one is not yet).
        raise GatherCancelled(corpus)
    env = dict(os.environ)
    _limit_child_cpu(env)
    # Progress comes back on the child's stdout: `pass_fds` is POSIX-only.
    proc = subprocess.Popen(
        _child_command(spec),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        env=env,
    )
    with _children_lock:
        _children[corpus] = proc
    try:
        child_error, reported = _pump_child(
            corpus, proc, progress, note, cancel_requested
        )
        try:
            rc = proc.wait(timeout=_CHILD_EXIT_GRACE_S)
        except subprocess.TimeoutExpired:
            _terminate_child(proc)
            if reported is None:
                raise RuntimeError(
                    f"gather subprocess for {corpus!r} closed its output but did "
                    f"not exit within {_CHILD_EXIT_GRACE_S:.0f}s"
                ) from None
            # Slow teardown of a gather that had finished: keep its outcome.
            rc = reported
    finally:
        _terminate_child(proc)  # no-op if it already exited; kills on the cancel path
        with _children_lock:
            if _children.get(corpus) is proc:
                del _children[corpus]
    outcome = _EXIT_CODE_OUTCOMES.get(rc)
    if outcome is not None:
        return outcome
    if cancel_requested():
        # The child was ended from outside this thread (`reap_children`), which
        # closes the pipe and ends the pump without it having seen the stop.
        raise GatherCancelled(corpus)
    detail = f": {child_error}" if child_error else ""
    raise RuntimeError(f"gather subprocess for {corpus!r} {_describe_exit(rc)}{detail}")


def _describe_exit(rc: int) -> str:
    """How a child ended, for the status record. A negative code is a signal,
    and a signal leaves no error record (nothing runs after SIGKILL), so name it:
    an OOM kill in the embedding stage is the likeliest cloud failure."""
    if rc >= 0:
        return f"exited with code {rc}"
    try:
        name = signal.Signals(-rc).name
    except ValueError:
        name = f"signal {-rc}"
    hint = "; possibly out of memory" if name == "SIGKILL" else ""
    return f"was killed by {name}{hint}"


def _pump_child(
    corpus: str,
    proc: "subprocess.Popen[bytes]",
    progress: ProgressCallback,
    note: NoteCallback,
    cancel_requested: CancelCheck,
) -> Tuple[Optional[str], Optional[int]]:
    """Feed the child's progress records into `progress`/`note` until it closes
    the pipe, checking for a cancel between records and on an idle tick.
    Returns the child's last `error` record as `Type: message` (if it sent one)
    and the exit code from its `outcome` record (if it got that far); see
    `child.main`. Raises `RuntimeError` (after terminating the child) if no
    record arrives for `IETF_LLM_GATHER_STALL_S` seconds, when that is set: any
    record counts as progress, so a stage that reports detail keeps the clock
    reset, and only a stretch with no output at all can trip it.

    A daemon reader thread does the blocking line reads (GIL released) and hands
    records to this thread over a queue; this thread applies them and owns the
    cancel decision. On a cancel it terminates the child, which EOFs the pipe
    and ends the reader. Portable (no `select`), so it works off POSIX too."""
    records: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
    stdout = proc.stdout
    assert stdout is not None  # spawned with stdout=PIPE

    def _reader() -> None:
        try:
            with io.TextIOWrapper(stdout, encoding="utf-8") as pipe:
                # readline (not `for line in pipe`) so a line is delivered as
                # soon as it arrives, not after a read-ahead buffer fills.
                for line in iter(pipe.readline, ""):
                    record = _parse_record(line)
                    if record is not None:
                        records.put(record)
        except (OSError, ValueError):
            pass
        finally:
            records.put(None)  # sentinel: the pipe closed / the child is gone

    reader = threading.Thread(target=_reader, name=f"gather-pipe-{corpus}", daemon=True)
    reader.start()
    child_error: Optional[str] = None
    reported: Optional[int] = None
    stall_s = service_config.gather_stall_s()
    allowed_s = max(stall_s, _CHILD_STARTUP_GRACE_S)  # until the first record
    last_record = time.monotonic()
    while True:
        try:
            record = records.get(timeout=_CHILD_POLL_S)
        except queue.Empty:
            if cancel_requested():
                _terminate_child(proc)
                raise GatherCancelled(corpus) from None
            if stall_s > 0 and time.monotonic() - last_record >= allowed_s:
                _terminate_child(proc)
                raise RuntimeError(
                    f"gather subprocess for {corpus!r} stalled: no progress for "
                    f"{allowed_s:.0f}s (IETF_LLM_GATHER_STALL_S)"
                ) from None
            continue
        if record is None:
            return child_error, reported  # reader hit EOF; the child is finishing
        if cancel_requested():
            _terminate_child(proc)
            raise GatherCancelled(corpus)
        if record.get("t") == "error":
            child_error = f"{record.get('type')}: {record.get('msg')}"
        elif record.get("t") == "outcome":
            code = record.get("code")
            reported = code if isinstance(code, int) else None
        else:
            _apply_record(record, progress, note)
        # After applying, so a slow status write is not counted as child silence.
        last_record = time.monotonic()
        allowed_s = stall_s


def _parse_record(line: str) -> Optional[Dict[str, Any]]:
    """A progress/note record from one JSON line, or None if unparseable."""
    text = line.strip()
    if not text:
        return None
    try:
        record = json.loads(text)
    except (ValueError, TypeError):
        return None
    return record if isinstance(record, dict) else None


def _apply_record(
    record: Dict[str, Any], progress: ProgressCallback, note: NoteCallback
) -> None:
    kind = record.get("t")
    if kind == "progress":
        progress(
            str(record.get("name")),
            int(record.get("index") or 0),
            int(record.get("total") or 0),
            record.get("detail"),
        )
    elif kind == "note":
        message = record.get("msg")
        if message:
            note(str(message))


def _terminate_child(proc: "subprocess.Popen[bytes]") -> None:
    """Best-effort stop a gather subprocess: nothing to do if it already exited,
    otherwise SIGTERM, then SIGKILL if it doesn't go within the grace window."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=_CHILD_TERM_GRACE_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=_CHILD_TERM_GRACE_S)
        except subprocess.TimeoutExpired:
            pass


def reap_children(grace: float = _CHILD_TERM_GRACE_S) -> None:
    """Terminate any live gather subprocess: on interpreter exit (the worker
    threads are daemons, so nothing else would), and when the server shuts down,
    so a stage that is not reporting progress ends now rather than at the next
    cancel poll.

    All are sent SIGTERM together and share one `grace` period, after which the
    stragglers are killed, so the time taken does not grow with the number of
    children."""
    with _children_lock:
        procs = [p for p in _children.values() if p.poll() is None]
    for proc in procs:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace
    stragglers = []
    for proc in procs:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            stragglers.append(proc)
    for proc in stragglers:
        try:
            proc.kill()
        except OSError:
            pass
    # One shared second for all of them to be gone, so the whole call is bounded
    # by `grace` plus that, however many children there are.
    deadline = time.monotonic() + 1.0
    for proc in stragglers:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass


def kill_children() -> None:
    """SIGKILL every known gather subprocess without waiting, taking no lock: for
    a process that is about to `os._exit` from a signal handler, which skips
    `reap_children`'s `atexit` and cannot block on a lock another thread holds."""
    for proc in list(_children.values()):
        if proc.returncode is not None:
            continue  # already reaped: its pid may belong to something else now
        try:
            os.kill(proc.pid, signal.SIGKILL)
        except OSError:
            pass


atexit.register(reap_children)

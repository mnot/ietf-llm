"""Real-subprocess coverage for the gather runner's out-of-process pipeline.

The tests that stub `run_gather` run the pipeline in-process (the
`gather_in_process` fixture). These tests exercise the actual
subprocess machinery — the child's progress protocol, the parent's streaming
pump, the exit-code mapping, and cancellation — without touching the network:
the child protocol is driven with a stubbed `run_gather`, and the parent pump is
driven against a tiny fake child script.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from ietf_llm.gather import child as gather_child, pipeline as gather_pipeline, runner as gather_runner
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.gather.runner import GatherSpec


def posix_only(reason: str):  # type: ignore[no-untyped-def]
    return pytest.mark.skipif(sys.platform == "win32", reason=reason)


# --- CPU-contention hardening: nice + thread caps --------------------------


def test_limit_child_cpu_reserves_a_core(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gather_pipeline.os, "cpu_count", lambda: 8)
    env: dict = {}
    gather_pipeline._limit_child_cpu(env)
    # One core left for the server; the math libraries are capped to the rest.
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        assert env[var] == "7"
    assert env["TOKENIZERS_PARALLELISM"] == "false"


def test_limit_child_cpu_respects_operator_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gather_pipeline.os, "cpu_count", lambda: 8)
    env = {"OMP_NUM_THREADS": "2"}  # operator pinned it
    gather_pipeline._limit_child_cpu(env)
    assert env["OMP_NUM_THREADS"] == "2"  # not overridden
    assert env["MKL_NUM_THREADS"] == "7"  # the unset ones still filled


@posix_only("os.nice does not exist on Windows; `_renice` skips it there")
def test_child_renices_by_default_and_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list = []
    monkeypatch.setattr(gather_child.os, "nice", calls.append)
    # Default: renice by +10 so the child yields CPU to the server.
    monkeypatch.delenv("IETF_LLM_GATHER_NICE", raising=False)
    gather_child._renice()
    assert calls == [10]
    # 0 disables it.
    calls.clear()
    monkeypatch.setenv("IETF_LLM_GATHER_NICE", "0")
    gather_child._renice()
    assert calls == []


# --- the child side: emit protocol + exit codes ----------------------------


def _run_child_capturing(
    monkeypatch: pytest.MonkeyPatch,
    outcome: GatherOutcome,
    note: str = "auto-tracked o/r",
) -> tuple:
    """Run `gather_child.main()` with a stubbed pipeline and capture the JSON
    records it writes to the progress sink plus its exit code."""
    read_fd, write_fd = os.pipe()

    def fake_run_gather(argv, _verbosity, progress=None, note_fn=None):  # type: ignore[no-untyped-def]
        progress("charter", 1, 3, None)
        progress("mailing list", 2, 3, "5/5 messages")
        if note_fn:
            note_fn(note)
        return outcome

    monkeypatch.setattr(gather_child, "run_gather", fake_run_gather)
    # main() owns the sink (it closes it), so the read end sees EOF without the
    # test closing anything. Stand in for the stdout claim, which would
    # redirect the test runner's own fd 1.
    monkeypatch.setattr(
        gather_child, "_claim_stdout", lambda: os.fdopen(write_fd, "w", encoding="utf-8")
    )

    code = {}

    def _go() -> None:
        try:
            gather_child.main()
        except SystemExit as exc:
            code["rc"] = exc.code

    thread = threading.Thread(target=_go)
    thread.start()
    with os.fdopen(read_fd, "r", encoding="utf-8") as pipe:
        lines = [json.loads(line) for line in pipe if line.strip()]
    thread.join()
    return lines, code.get("rc")


def test_claim_stdout_keeps_stray_output_off_the_progress_channel() -> None:
    """The child's stdout is the progress pipe, so after `_claim_stdout` a
    `print()` or a raw fd-1 write must not reach the parent."""
    import subprocess

    code = (
        "import os, sys\n"
        "from ietf_llm.gather.child import _claim_stdout\n"
        "sink = _claim_stdout()\n"
        "print('stray print')\n"
        "os.write(1, b'stray raw write\\n')\n"
        "sink.write('{\"t\": \"note\", \"msg\": \"ok\"}\\n'); sink.close()\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, check=True
    ).stdout
    assert out.decode().splitlines() == ['{"t": "note", "msg": "ok"}']


def test_claim_stdout_keeps_grandchildren_off_the_progress_channel() -> None:
    """A process the child spawns must neither write into the record stream (a
    JSON line would be taken as a record) nor hold the pipe open past the
    child's exit, which would stall the parent's reader."""
    import subprocess

    grandchild = (
        "import os, time; print('grandchild'); "
        "os.write(1, b'{\"t\": \"note\", \"msg\": \"leak\"}\\n'); "
        "time.sleep(6)"
    )
    code = (
        "import subprocess, sys\n"
        "from ietf_llm.gather.child import _claim_stdout\n"
        "sink = _claim_stdout()\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "sink.write('{\"t\": \"note\", \"msg\": \"ok\"}\\n'); sink.close()\n"
    )
    started = time.monotonic()
    out = subprocess.run(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, check=True, timeout=30
    ).stdout
    assert out.decode().splitlines() == ['{"t": "note", "msg": "ok"}']
    assert time.monotonic() - started < 4  # EOF did not wait for the sleeper


def test_child_emits_progress_notes_and_success_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines, rc = _run_child_capturing(monkeypatch, GatherOutcome.GATHERED)
    kinds = [r["t"] for r in lines]
    assert kinds == ["progress", "progress", "note", "outcome"]
    assert lines[0] == {
        "t": "progress", "name": "charter", "index": 1, "total": 3, "detail": None
    }
    assert lines[1]["detail"] == "5/5 messages"
    assert lines[2] == {"t": "note", "msg": "auto-tracked o/r"}
    assert lines[3] == {"t": "outcome", "code": 0}
    assert rc == 0


def _run_child_that_raises(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> tuple[list, list]:
    """Run `gather_child.main` with a gather that raises `error`; return the
    records it sent down the pipe and the exceptions it re-raised."""
    read_fd, write_fd = os.pipe()

    def exploding_run_gather(argv, _verbosity, progress=None, note_fn=None):  # type: ignore[no-untyped-def]
        raise error

    monkeypatch.setattr(gather_child, "run_gather", exploding_run_gather)
    monkeypatch.setattr(
        gather_child, "_claim_stdout", lambda: os.fdopen(write_fd, "w", encoding="utf-8")
    )
    raised: list = []

    def _go() -> None:
        try:
            gather_child.main()
        except type(error) as err:
            raised.append(err)  # re-raised, so the traceback still reaches stderr

    thread = threading.Thread(target=_go)
    thread.start()
    with os.fdopen(read_fd, "r", encoding="utf-8") as pipe:
        lines = [json.loads(line) for line in pipe if line.strip()]
    thread.join()
    return lines, raised


def test_child_reports_an_unhandled_error_before_dying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines, raised = _run_child_that_raises(
        monkeypatch, ValueError("bad\nthing " + "x" * 1000)
    )
    assert len(raised) == 1
    assert [r["t"] for r in lines] == ["error"]
    assert lines[0]["type"] == "ValueError"
    assert lines[0]["msg"].startswith("bad thing xxx")  # one line
    assert len(lines[0]["msg"]) == gather_child._ERROR_MSG_MAX


def test_child_error_record_hides_credentials_in_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines, _raised = _run_child_that_raises(
        monkeypatch,
        ConnectionError("POST https://svc:s3cret@embed.example/v1/embeddings failed"),
    )
    assert lines[0]["msg"] == "POST https://***@embed.example/v1/embeddings failed"
    assert "s3cret" not in json.dumps(lines)


def test_child_error_redacts_before_cutting_to_the_length_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sweep the credential across the 300-character cut: cut-then-redact would
    # leave "https://svc:s3cr" (no "@", so nothing left to recognise) in some of
    # these.
    cap = gather_child._ERROR_MSG_MAX
    for pad in range(cap - 40, cap):
        lines, _raised = _run_child_that_raises(
            monkeypatch,
            ConnectionError("x" * pad + " https://svc:s3cret-token@embed.example/v1"),
        )
        assert len(lines[0]["msg"]) <= cap
        for fragment in ("svc", "s3c"):
            assert fragment not in lines[0]["msg"], pad


def test_child_note_records_hide_credentials_in_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines, _rc = _run_child_capturing(
        monkeypatch, GatherOutcome.GATHERED, note="seed https://svc:s3cret@seed.example/x"
    )
    assert lines[-2] == {"t": "note", "msg": "seed https://***@seed.example/x"}


def test_child_traceback_on_stderr_hides_credentials(
    capsys: pytest.CaptureFixture[str],
) -> None:
    try:
        try:
            raise OSError("https://svc:s3cret@embed.example/v1 refused")
        except OSError as cause:
            raise RuntimeError("wrapped") from cause
    except RuntimeError as err:
        gather_child._redacting_excepthook(type(err), err, err.__traceback__)
    shown = capsys.readouterr().err
    assert "RuntimeError: wrapped" in shown and "https://***@embed.example/v1" in shown
    assert "s3cret" not in shown


def test_child_unusable_corpus_maps_to_distinct_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lines, rc = _run_child_capturing(monkeypatch, GatherOutcome.UNUSABLE)
    assert rc == gather_pipeline.CHILD_EXIT_UNUSABLE


def test_child_skipped_corpus_maps_to_its_own_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lines, rc = _run_child_capturing(monkeypatch, GatherOutcome.SKIPPED)
    assert rc == gather_pipeline.CHILD_EXIT_SKIPPED


def test_child_unavailable_corpus_maps_to_its_own_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lines, rc = _run_child_capturing(monkeypatch, GatherOutcome.UNAVAILABLE)
    assert rc == gather_pipeline.CHILD_EXIT_UNAVAILABLE


# --- the parent side: stream a fake child, map exit codes ------------------


def _fake_child(tmp_path: Path) -> Path:
    """A stand-in for `ietf_llm.gather.child`: emits two records, then exits with
    `FAKE_EXIT` (optionally sleeping first, for the cancellation test)."""
    script = tmp_path / "fake_child.py"
    script.write_text(
        "import os, sys, json, time\n"
        "w = sys.stdout\n"
        "w.write(json.dumps({'t':'progress','name':'charter',"
        "'index':1,'total':2,'detail':None})+chr(10)); w.flush()\n"
        "w.write(json.dumps({'t':'note','msg':'hi'})+chr(10)); w.flush()\n"
        "if os.environ.get('FAKE_ERROR'):\n"
        "    w.write(json.dumps({'t':'error','type':'ValueError',"
        "'msg':os.environ['FAKE_ERROR']})+chr(10)); w.flush()\n"
        "if os.environ.get('FAKE_KILL'): os.kill(os.getpid(), 9)\n"
        "if os.environ.get('FAKE_SLEEP'): time.sleep(30)\n"
        "w.close()\n"
        "sys.exit(int(os.environ.get('FAKE_EXIT','0')))\n"
    )
    return script


def _collect(spec: GatherSpec, cancel: bool = False) -> tuple:
    prog: list = []
    notes: list = []
    ok = gather_pipeline._run_pipeline_child(
        spec,
        lambda name, index, total, detail=None: prog.append(
            (name, index, total, detail)
        ),
        notes.append,
        lambda: cancel,
    )
    return ok, prog, notes


def test_parent_streams_records_and_maps_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_EXIT", "0")
    outcome, prog, notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.GATHERED
    assert prog == [("charter", 1, 2, None)]
    assert notes == ["hi"]
    assert "wg" not in gather_pipeline._children  # unregistered on the way out


def test_parent_maps_unusable_and_crash_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    # Exit 3 -> unusable corpus, not a crash; exit 4 -> nothing to publish.
    monkeypatch.setenv("FAKE_EXIT", str(gather_pipeline.CHILD_EXIT_UNUSABLE))
    outcome, _prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.UNUSABLE
    monkeypatch.setenv("FAKE_EXIT", str(gather_pipeline.CHILD_EXIT_SKIPPED))
    outcome, _prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.SKIPPED
    monkeypatch.setenv("FAKE_EXIT", str(gather_pipeline.CHILD_EXIT_UNAVAILABLE))
    outcome, _prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.UNAVAILABLE
    # Any other non-zero exit is an unexpected death -> RuntimeError.
    monkeypatch.setenv("FAKE_EXIT", "1")
    with pytest.raises(RuntimeError):
        _collect(GatherSpec(corpus="wg"))


def test_parent_carries_the_childs_error_into_the_crash_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_ERROR", "no route to datatracker")
    with pytest.raises(RuntimeError) as crash:
        _collect(GatherSpec(corpus="wg"))
    assert "exited with code 1: ValueError: no route to datatracker" in str(
        crash.value
    )


@posix_only("a Windows process cannot die from a signal; it exits with a code")
def test_parent_names_the_signal_that_killed_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An OOM kill leaves no error record; the status must still say what it was.
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_KILL", "1")
    with pytest.raises(RuntimeError, match="was killed by SIGKILL; possibly out of"):
        _collect(GatherSpec(corpus="wg"))
    assert gather_pipeline._describe_exit(-11) == "was killed by SIGSEGV"
    assert gather_pipeline._describe_exit(1) == "exited with code 1"


def test_parent_cancellation_terminates_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_SLEEP", "1")  # the child would otherwise run 30s
    # The cancel-check returns True (as `lambda: _cancel_requested(corpus)` would
    # once a stop is requested), so the pump must kill the child and unwind.
    started = time.monotonic()
    with pytest.raises(gather_runner.GatherCancelled):
        _collect(GatherSpec(corpus="wg"), cancel=True)
    # Returns promptly (well under the child's 30s sleep) and leaves no
    # registered child behind.
    assert time.monotonic() - started < 20
    assert "wg" not in gather_pipeline._children


def _stall_child(tmp_path: Path, body: str) -> Path:
    """A fake child that records its pid in `pid.txt`, then runs `body`."""
    script = tmp_path / "stall_child.py"
    pidfile = tmp_path / "pid.txt"
    script.write_text(
        "import json, os, sys, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "def rec(r): sys.stdout.write(json.dumps(r)+chr(10)); sys.stdout.flush()\n"
        + body
    )
    return script


def _gone(tmp_path: Path) -> bool:
    pid = int((tmp_path / "pid.txt").read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@posix_only("probes the child with signal 0")
def test_silent_child_is_terminated_at_the_stall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _stall_child(tmp_path, "time.sleep(60)\n")
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_POLL_S", 0.05)
    monkeypatch.setattr(gather_pipeline, "_CHILD_STARTUP_GRACE_S", 0.0)
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "1")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="stalled"):
        _collect(GatherSpec(corpus="wg"))
    assert time.monotonic() - started < 20
    assert _gone(tmp_path)
    assert "wg" not in gather_pipeline._children


@posix_only("probes the child with signal 0")
def test_child_that_closes_its_pipe_but_does_not_exit_is_terminated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _stall_child(tmp_path, "os.close(1)\ntime.sleep(60)\n")
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_EXIT_GRACE_S", 0.5, raising=False)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="did not exit"):
        _collect(GatherSpec(corpus="wg"))
    assert time.monotonic() - started < 20
    assert _gone(tmp_path)
    assert "wg" not in gather_pipeline._children


@posix_only("probes the child with signal 0")
def test_slow_teardown_after_a_reported_outcome_keeps_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _stall_child(
        tmp_path, "rec({'t':'outcome','code':0})\nos.close(1)\ntime.sleep(60)\n"
    )
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_EXIT_GRACE_S", 0.5, raising=False)
    outcome, _prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.GATHERED
    assert _gone(tmp_path)


def test_start_up_silence_gets_a_grace_beyond_the_stall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _stall_child(
        tmp_path, "time.sleep(1.5)\nrec({'t':'note','msg':'up'})\n"
    )
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_POLL_S", 0.05)
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "1")
    outcome, _prog, notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.GATHERED
    assert notes == ["up"]


def test_records_from_the_child_reset_the_stall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Detail updates within one stage (a download or embedding percentage) are
    # progress: 2.4s of output survives a 1s deadline because no gap exceeds it.
    script = _stall_child(
        tmp_path,
        "for i in range(6):\n"
        "    rec({'t':'progress','name':'embedding index','index':1,'total':1,"
        "'detail':str(i)})\n"
        "    time.sleep(0.4)\n",
    )
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_POLL_S", 0.05)
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "1")
    outcome, prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.GATHERED
    assert len(prog) == 6


def test_a_stall_deadline_of_zero_disables_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _stall_child(tmp_path, "time.sleep(1.5)\n")
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_POLL_S", 0.05)
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "0")
    outcome, _prog, _notes = _collect(GatherSpec(corpus="wg"))
    assert outcome is GatherOutcome.GATHERED


def test_gather_status_error_names_what_the_child_hit(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fleet-visible record, not just the exception the worker raises.
    script = _fake_child(tmp_path)
    monkeypatch.setattr(
        gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_ERROR", "no route to datatracker")

    assert gather_runner.start(GatherSpec(corpus="tls"))["started"]
    deadline = time.time() + 30
    status = gather_runner.read_status("tls")
    while time.time() < deadline and (
        status is None or status.get("state") not in ("done", "failed")
    ):
        time.sleep(0.02)
        status = gather_runner.read_status("tls")
    assert status is not None and status["state"] == "failed"
    assert "ValueError: no route to datatracker" in status["error"]


def test_lost_lease_terminates_a_silent_child_without_publishing(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child deep in a silent stage emits nothing, so only the pump's idle-tick
    cancel check can stop it: a lost lease must reach it through that check."""
    from ietf_llm.store import corpus as corpus_store
    from ietf_llm.store.corpus import LocalCorpusStore

    class _Store(LocalCorpusStore):
        published = False
        renew = True

        def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
            return self.renew

        def publish(self, corpus: str, workspace: str, *, extra_files=None, lease_owner=None) -> str:  # type: ignore[no-untyped-def]
            self.published = True
            return "v1"

    store = _Store()
    monkeypatch.setattr(corpus_store, "get_corpus_store", lambda: store)
    script = _fake_child(tmp_path)
    monkeypatch.setattr(gather_pipeline, "_child_command", lambda spec: [sys.executable, str(script)])
    monkeypatch.setattr(gather_pipeline, "_CHILD_POLL_S", 0.05)
    monkeypatch.setenv("FAKE_SLEEP", "1")  # the child would otherwise run 30s

    assert gather_runner.start(GatherSpec(corpus="tls"))["started"]
    deadline = time.time() + 30
    while time.time() < deadline and "tls" not in gather_pipeline._children:
        time.sleep(0.01)
    store.renew = False
    gather_runner._heartbeat_once(gather_runner._owner())
    status = gather_runner.read_status("tls")
    while time.time() < deadline and (status is None or status.get("state") not in ("done", "failed", "cancelled")):
        time.sleep(0.02)
        status = gather_runner.read_status("tls")
    assert status is not None and status["state"] == "failed" and "lost" in status["error"]
    assert not store.published
    assert "tls" not in gather_pipeline._children

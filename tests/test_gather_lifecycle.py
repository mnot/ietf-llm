"""Tests for the shared gather lifecycle (ietf_llm.gather.lifecycle) and the
`ietf-llm` CLI's use of it: lease and slot held for the run and released on
every exit, publish only after a real gather, status recorded like an MCP
gather, and the exit code reflecting what happened. The cloud-backend end to
end (CLI gather -> published version -> served) lives in test_cloud_gather.py.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm.cli import main as cli_main
from ietf_llm.config import service as service_config
from ietf_llm.gather import lifecycle, runner as gather_runner, sequencer
from ietf_llm.gather.cli import build_parser, gather_options, parse_gather_argv
from ietf_llm.gather.lifecycle import GatherBusy, GatherOutcome
from ietf_llm.log import Verbosity
from ietf_llm.store.corpus import GatherCacheRestoreError, LeaseLost, LocalCorpusStore


class _SpyStore(LocalCorpusStore):
    """A local store that records the lifecycle calls made against it and can
    refuse the lease or stall the slot."""

    def __init__(self, *, lease: bool = True, slot_refusals: int = 0) -> None:
        self.calls: List[str] = []
        self.lease = lease
        self.slot_refusals = slot_refusals
        self.statuses: List[Dict[str, Any]] = []

    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        self.calls.append("acquire_lease")
        return self.lease

    def release_lease(self, corpus: str, owner: str) -> None:
        self.calls.append("release_lease")

    def acquire_gather_slot(self, owner: str, corpus: str, ttl: float, max_inflight: int) -> bool:
        self.calls.append("acquire_slot")
        if self.slot_refusals:
            self.slot_refusals -= 1
            return False
        return True

    def release_gather_slot(self, owner: str) -> None:
        self.calls.append("release_slot")

    def seed_workspace(self, corpus: str, dest_root: str) -> Optional[str]:
        self.calls.append("seed")
        return None

    def clear_gather_caches(self, corpus: str) -> None:
        self.calls.append("clear")

    def hydrate_gather_caches(self, corpus: str) -> List[str]:
        self.calls.append("hydrate")
        return []

    def publish(self, corpus: str, workspace: str, *, extra_files: Any = None, lease_owner: Optional[str] = None) -> str:
        self.calls.append("publish")
        return "v1"

    def persist_gather_caches(self, corpus: str) -> List[str]:
        self.calls.append("persist")
        return []

    def put_gather_status(self, corpus: str, status: Dict[str, Any]) -> None:
        self.statuses.append(dict(status))


def _run(store: _SpyStore, outcome: GatherOutcome, **kw: Any) -> GatherOutcome:
    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        progress("drafts", 1, 2, None)
        note("hello")
        return outcome

    return lifecycle.gather_and_publish(
        store, "tls", pipeline, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET, **kw
    )


# --- gather_and_publish ---------------------------------------------------


def test_gathered_runs_the_whole_lifecycle_in_order(isolated_home: Path) -> None:
    store = _SpyStore()
    assert _run(store, GatherOutcome.GATHERED) is GatherOutcome.GATHERED
    assert store.calls == [
        "acquire_lease", "acquire_slot", "seed", "hydrate",
        "publish", "persist", "release_slot", "release_lease",
    ]
    final = store.statuses[-1]
    assert final["state"] == "done" and final["driver"] == "cli"
    assert final["stage"] == "drafts" and final["notes"] == ["hello"]
    # The same record is on disk, where the local gather_status reads it.
    on_disk = json.loads(Path(lifecycle.status_path("tls")).read_text())
    assert on_disk["state"] == "done" and on_disk["pid"] == os.getpid()


def test_skipped_does_not_publish(isolated_home: Path) -> None:
    # A debounced run left the workspace as it was: publishing it again would
    # upload an identical version for nothing.
    store = _SpyStore()
    assert _run(store, GatherOutcome.SKIPPED) is GatherOutcome.SKIPPED
    assert "publish" not in store.calls and "persist" not in store.calls
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    assert store.statuses[-1]["state"] == "done"


def test_pipeline_error_records_failed_releases_and_reraises(isolated_home: Path) -> None:
    store = _SpyStore()

    def boom(progress: Any, note: Any) -> GatherOutcome:
        raise RuntimeError("upstream down")

    with pytest.raises(RuntimeError, match="upstream down"):
        lifecycle.gather_and_publish(
            store, "tls", boom, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET
        )
    assert "publish" not in store.calls
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    final = store.statuses[-1]
    assert final["state"] == "failed" and "RuntimeError: upstream down" in final["error"]


def test_cache_notes_reach_the_status_record(isolated_home: Path) -> None:
    class _Noisy(_SpyStore):
        def hydrate_gather_caches(self, corpus: str) -> List[str]:
            return ["restore note"]

        def persist_gather_caches(self, corpus: str) -> List[str]:
            return ["persist note"]

    store = _Noisy()
    assert _run(store, GatherOutcome.GATHERED) is GatherOutcome.GATHERED
    assert store.statuses[-1]["notes"] == ["restore note", "hello", "persist note"]


def test_unrestorable_mail_cache_fails_before_the_pipeline_runs(isolated_home: Path) -> None:
    # Publishing without the stored IMAP mail would drop the threads built from
    # it, so this one cache failure is fatal where the others are notes (#260).
    class _Unreachable(_SpyStore):
        def hydrate_gather_caches(self, corpus: str) -> List[str]:
            raise GatherCacheRestoreError("IMAP mail cache for 'tls': 1 chunk")

    ran: List[str] = []

    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        ran.append("pipeline")
        return GatherOutcome.GATHERED

    store = _Unreachable()
    with pytest.raises(GatherCacheRestoreError):
        lifecycle.gather_and_publish(
            store, "tls", pipeline, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET
        )
    assert ran == [] and "publish" not in store.calls
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    final = store.statuses[-1]
    assert final["state"] == "failed" and "GatherCacheRestoreError" in final["error"]


def test_fresh_starts_from_nothing_before_anything_is_restored(isolated_home: Path) -> None:
    # --clear-cache: the store's state goes first (under the lease), this host's
    # with it, and the workspace is not seeded only to be wiped.
    store = _SpyStore()
    mail = Path(isolated_home) / ".cache" / "ietf-llm" / "imap-cache" / "tls" / "tls"
    mail.mkdir(parents=True)
    (mail / "1.eml").write_text("Message-Id: <1@x>\n\nbody\n")
    seen: List[bool] = []

    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        seen.append(mail.exists())
        return GatherOutcome.GATHERED

    assert (
        lifecycle.gather_and_publish(
            store, "tls", pipeline, spec={"corpus": "tls"},
            verbosity=Verbosity.QUIET, fresh=True,
        )
        is GatherOutcome.GATHERED
    )
    assert store.calls == [
        "acquire_lease", "acquire_slot", "clear", "hydrate",
        "publish", "persist", "release_slot", "release_lease",
    ]
    assert seen == [False]


def test_not_fresh_clears_nothing_and_seeds(isolated_home: Path) -> None:
    store = _SpyStore()
    _run(store, GatherOutcome.GATHERED)
    assert "clear" not in store.calls and "seed" in store.calls


def test_a_clear_that_fails_fails_the_gather(isolated_home: Path) -> None:
    class _Stuck(_SpyStore):
        def clear_gather_caches(self, corpus: str) -> None:
            raise OSError("bucket unreachable")

    ran: List[str] = []

    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        ran.append("pipeline")
        return GatherOutcome.GATHERED

    store = _Stuck()
    with pytest.raises(OSError, match="unreachable"):
        lifecycle.gather_and_publish(
            store, "tls", pipeline, spec={"corpus": "tls"},
            verbosity=Verbosity.QUIET, fresh=True,
        )
    assert ran == [] and "publish" not in store.calls
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    assert store.statuses[-1]["state"] == "failed"


def test_publish_error_records_failed_and_reraises(isolated_home: Path) -> None:
    class _Broken(_SpyStore):
        def publish(self, corpus: str, workspace: str, *, extra_files: Any = None, lease_owner: Optional[str] = None) -> str:
            raise OSError("bucket gone")

    store = _Broken()
    with pytest.raises(OSError, match="bucket gone"):
        _run(store, GatherOutcome.GATHERED)
    assert store.statuses[-1]["state"] == "failed"
    assert store.calls[-2:] == ["release_slot", "release_lease"]


def test_lease_held_elsewhere_raises_busy_without_running(isolated_home: Path) -> None:
    store = _SpyStore(lease=False)
    ran = False

    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        nonlocal ran
        ran = True
        return GatherOutcome.GATHERED

    with pytest.raises(GatherBusy):
        lifecycle.gather_and_publish(
            store, "tls", pipeline, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET
        )
    assert not ran
    # Nothing to release: the lease was never ours, and no slot was taken.
    assert store.calls == ["acquire_lease"]
    assert store.statuses == []


def test_waits_for_a_fleet_slot_then_proceeds(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "SLOT_POLL_S", 0.01)
    store = _SpyStore(slot_refusals=2)
    assert _run(store, GatherOutcome.GATHERED) is GatherOutcome.GATHERED
    assert store.calls.count("acquire_slot") == 3
    assert store.calls.index("seed") > store.calls.index("acquire_slot")


# --- held_gather + heartbeat ----------------------------------------------


def test_heartbeat_renews_slot_only_once_held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "LEASE_HEARTBEAT_S", 0.01)
    calls: List[str] = []

    class _Store:
        def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
            calls.append("lease")
            return True

        def renew_gather_slot(self, owner: str, ttl: float) -> bool:
            calls.append("slot")
            return True

    stop = threading.Event()
    held = threading.Event()
    thread = threading.Thread(
        target=lifecycle.heartbeat,
        args=(_Store(), "tls", "me", stop),
        kwargs={"slot": "me:tls", "slot_held": held},
    )
    thread.start()
    deadline = threading.Event()
    deadline.wait(0.05)
    before = list(calls)
    held.set()
    deadline.wait(0.05)
    stop.set()
    thread.join(timeout=1.0)
    assert "lease" in before and "slot" not in before
    assert "slot" in calls


class _ReleaseFails(_SpyStore):
    """A store whose slot and/or lease release raises on the way out."""

    def __init__(self, *, slot: bool = False, lease: bool = False) -> None:
        super().__init__()
        self.slot_raises = slot
        self.lease_raises = lease

    release_error: Exception = OSError("bucket unreachable")

    def release_gather_slot(self, owner: str) -> None:
        super().release_gather_slot(owner)
        if self.slot_raises:
            raise self.release_error

    def release_lease(self, corpus: str, owner: str) -> None:
        super().release_lease(corpus, owner)
        if self.lease_raises:
            raise self.release_error


def test_held_gather_releases_the_lease_when_the_slot_release_raises(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = _ReleaseFails(slot=True)
    with lifecycle.held_gather(store, "tls", "me"):
        pass  # the exit's slot release raises; it must not escape
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    err = capsys.readouterr().err
    assert "[WARN] gather: could not release fleet slot me:tls" in err
    assert "OSError: bucket unreachable" in err
    assert "lease on tls" not in err


def test_held_gather_swallows_a_lease_release_failure(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = _ReleaseFails(lease=True)
    with lifecycle.held_gather(store, "tls", "me"):
        pass
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    err = capsys.readouterr().err
    assert "[WARN] gather: could not release the lease on tls" in err
    assert "OSError: bucket unreachable" in err
    assert "fleet slot" not in err


def test_held_gather_failure_in_the_block_still_releases_both_when_one_raises(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = _ReleaseFails(slot=True, lease=True)
    with pytest.raises(RuntimeError, match="gather failed"):
        with lifecycle.held_gather(store, "tls", "me"):
            raise RuntimeError("gather failed")  # not masked by the release errors
    assert store.calls[-2:] == ["release_slot", "release_lease"]
    err = capsys.readouterr().err
    assert "could not release fleet slot me:tls" in err and "could not release the lease on tls" in err


def test_release_warnings_are_structured_log_records(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_LOG_FORMAT", "json")
    store = _ReleaseFails(slot=True, lease=True)
    store.release_error = OSError("https://user:secret@bucket.example/ unreachable")
    with lifecycle.held_gather(store, "tls", "me"):
        pass
    err = capsys.readouterr().err
    records = [json.loads(line) for line in err.splitlines()]
    assert [(r["level"], r.get("slot"), r.get("corpus"), r.get("owner")) for r in records] == [
        ("warn", "me:tls", None, None), ("warn", None, "tls", "me")]
    assert "held by me" in records[1]["msg"]
    assert "secret" not in err


def test_held_gather_keeps_the_block_error_when_stderr_is_dead(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Dead:
        def write(self, text: str) -> int:
            raise OSError("stderr gone")

        def flush(self) -> None:
            raise OSError("stderr gone")

    monkeypatch.setattr("sys.stderr", _Dead())
    store = _ReleaseFails(slot=True, lease=True)
    with pytest.raises(RuntimeError, match="gather failed"):
        with lifecycle.held_gather(store, "tls", "me"):
            raise RuntimeError("gather failed")
    assert store.calls[-2:] == ["release_slot", "release_lease"]


def test_held_gather_releases_a_slot_whose_acquire_raised(isolated_home: Path) -> None:
    store = _SpyStore()

    def acquire_raises(owner: str, corpus: str, ttl: float, max_inflight: int) -> bool:
        store.calls.append("acquire_slot")
        raise OSError("bucket unreachable")

    store.acquire_gather_slot = acquire_raises  # type: ignore[method-assign]
    with pytest.raises(OSError):
        with lifecycle.held_gather(store, "tls", "me"):
            pass
    # The acquire may have landed before the error, so the slot is released too.
    assert store.calls[-2:] == ["release_slot", "release_lease"]


class _SlotRenewStore:
    """Records every call, lease ones included, so a test can see that a slot
    renewal touches nothing else."""

    def __init__(self, result: Optional[bool] = None) -> None:
        self.calls: List[str] = []
        self.result = result  # None: raise instead of answering

    def renew_gather_slot(self, owner: str, ttl: float) -> bool:
        self.calls.append("renew_slot")
        if self.result is None:
            raise OSError("bucket unreachable")
        return self.result

    def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        self.calls.append("renew_lease")
        return True

    def release_lease(self, corpus: str, owner: str) -> None:
        self.calls.append("release_lease")


def test_renew_slot_ignores_a_slot_the_store_no_longer_holds(capsys: pytest.CaptureFixture[str]) -> None:
    # The slot is a politeness cap: a refused renewal neither raises, logs, nor
    # touches the lease.
    store = _SlotRenewStore(result=False)
    lifecycle.renew_slot(store, "me:tls")
    assert store.calls == ["renew_slot"]
    assert capsys.readouterr().err == ""


def test_renew_slot_logs_and_swallows_a_store_error(capsys: pytest.CaptureFixture[str]) -> None:
    store = _SlotRenewStore(result=None)
    lifecycle.renew_slot(store, "me:tls")
    assert store.calls == ["renew_slot"]
    err = capsys.readouterr().err
    assert "[WARN]" in err and "could not renew fleet slot me:tls" in err


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _RenewingStore:
    def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        return True


def test_lease_watch_is_lost_when_progress_stops_past_the_deadline() -> None:
    clock = _Clock()
    watch = lifecycle.LeaseWatch("tls", clock=clock)
    watch.watch_progress(100.0)
    clock.now += 99
    watch.renew(_RenewingStore(), "me")
    assert not watch.lost.is_set()
    watch.note_progress()
    clock.now += 99
    watch.renew(_RenewingStore(), "me")
    assert not watch.lost.is_set()  # progress restarted the clock
    clock.now += 2
    watch.renew(_RenewingStore(), "me")
    assert watch.lost.is_set() and "no progress" in watch.reason


def test_lease_watch_ignores_progress_until_armed_and_after_disarm() -> None:
    clock = _Clock()
    watch = lifecycle.LeaseWatch("tls", clock=clock)
    clock.now += 10_000  # e.g. a long wait for a fleet slot
    watch.renew(_RenewingStore(), "me")
    assert not watch.lost.is_set()
    watch.watch_progress(100.0)
    watch.watch_progress(None)  # the pipeline is over; publish is not watched
    clock.now += 10_000
    watch.renew(_RenewingStore(), "me")
    assert not watch.lost.is_set()


def test_stalled_in_process_gather_loses_its_lease_and_does_not_publish(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "LEASE_HEARTBEAT_S", 0.05)
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "0.2")
    store = _SpyStore()

    def pipeline(progress: Any, note: Any) -> GatherOutcome:
        progress("drafts", 1, 2, None)
        threading.Event().wait(0.8)  # silent past the deadline
        progress("drafts", 1, 2, "late")  # the next checkpoint stops it
        return GatherOutcome.GATHERED

    with pytest.raises(LeaseLost):
        lifecycle.gather_and_publish(
            store, "tls", pipeline, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET
        )
    assert "publish" not in store.calls
    assert "release_lease" in store.calls


# --- read_status liveness for a foreign (CLI) record ----------------------


def _write_foreign_running(corpus: str, pid: int, age_s: float = 0.0) -> None:
    status = lifecycle.new_status(corpus, {"corpus": corpus}, "running", driver="cli")
    status["pid"] = pid
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    status["updated"] = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    path = Path(lifecycle.status_path(corpus))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(status))


def test_read_status_keeps_a_live_cli_gather_running(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_foreign_running("tls", 4242)
    monkeypatch.setattr(gather_runner, "_pid_alive", lambda pid: pid == 4242)
    assert gather_runner.read_status("tls")["state"] == "running"


def test_read_status_relabels_a_dead_cli_gather_interrupted(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_foreign_running("tls", 4242)
    monkeypatch.setattr(gather_runner, "_pid_alive", lambda pid: False)
    assert gather_runner.read_status("tls")["state"] == "interrupted"


def test_read_status_a_live_pid_cannot_vouch_for_a_stale_record(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After a reboot or long uptime the writer's pid can belong to an unrelated
    # process; a record untouched for longer than the lease TTL is not trusted.
    _write_foreign_running("tls", 4242, age_s=lifecycle.LEASE_TTL + 60)
    monkeypatch.setattr(gather_runner, "_pid_alive", lambda pid: True)
    assert gather_runner.read_status("tls")["state"] == "interrupted"


def test_read_status_own_pid_still_keys_off_the_registry(isolated_home: Path) -> None:
    # A record from this process that is no longer in the job registry is a
    # dead job, however alive the process is.
    _write_foreign_running("tls", os.getpid())
    assert gather_runner.read_status("tls")["state"] == "interrupted"


# --- preflight: settled before any lifecycle work --------------------------


def _hours_ago(hours: float) -> Any:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return lambda corpus: when


def test_preflight_unusable_name_creates_nothing(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.paths import get_cache_dir

    monkeypatch.setattr(sequencer, "_resolve_corpus_shape", lambda *a, **k: None)
    args = parse_gather_argv(["zzqqxxtypo"])
    pre = sequencer.preflight(args, Verbosity.QUIET)
    assert pre.outcome is GatherOutcome.UNUSABLE
    assert not os.path.exists(os.path.join(get_cache_dir(), "zzqqxxtypo"))


def test_preflight_debounces_on_the_given_gather_time(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cloud caller has no local sentinel yet (nothing is seeded), so the
    # time comes from the store: fresh -> skipped, stale -> proceed, none ->
    # proceed (a first gather is never debounced).
    monkeypatch.setattr(sequencer, "_resolve_corpus_shape", lambda a, *r, **k: (False, True, a))
    def outcome(gathered_at: Any) -> Any:
        args = parse_gather_argv(["tls"])
        return sequencer.preflight(args, Verbosity.QUIET, gathered_at=gathered_at).outcome

    assert outcome(_hours_ago(0.1)) is GatherOutcome.SKIPPED
    assert outcome(_hours_ago(48)) is None
    assert outcome(lambda corpus: None) is None


def test_preflight_force_bypasses_the_debounce(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sequencer, "_resolve_corpus_shape", lambda a, *r, **k: (False, True, a))
    args = parse_gather_argv(["tls", "--force"])
    pre = sequencer.preflight(args, Verbosity.QUIET, gathered_at=_hours_ago(0.1))
    assert pre.outcome is None


# --- the CLI: exit codes and the wrapped call ------------------------------


def _quiet_housekeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_main, "ensure_rfc_index", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "ensure_rfc_corpus", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "ensure_catalog_index", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "ensure_groups_index", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "ensure_attendance_index", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "sync_if_pristine", lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "reap_pointerless", lambda *a, **k: [])


def _patch_store(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    monkeypatch.setattr(cli_main, "get_corpus_store", lambda: store)


def _fake_preflight(
    monkeypatch: pytest.MonkeyPatch, outcomes: Optional[Dict[str, GatherOutcome]] = None
) -> List[Any]:
    """Stub `preflight`: proceed unless `outcomes` names a verdict for the
    corpus. Returns the `gathered_at` sources it was handed."""
    sources: List[Any] = []

    def fake(args: argparse.Namespace, _v: Any, *, gathered_at: Any = None) -> Any:
        sources.append(gathered_at)
        return sequencer.Preflight((outcomes or {}).get(args.wg), {}, False, True, args)

    monkeypatch.setattr(cli_main, "preflight", fake)
    return sources


def _fake_gather_one(outcome: GatherOutcome) -> Any:
    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        return outcome

    return fake


def test_cli_single_gather_publishes_and_exits_zero(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    store = _SpyStore()
    _patch_store(monkeypatch, store)
    sources = _fake_preflight(monkeypatch)
    monkeypatch.setattr(cli_main, "_gather_one", _fake_gather_one(GatherOutcome.GATHERED))
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls", "--github", "x/y"])
    cli_main.main()
    # The debounce reads the store's gather time, not a local sentinel.
    assert [src.__func__ for src in sources] == [type(store).gathered_at]
    assert "publish" in store.calls
    spec = store.statuses[-1]["spec"]
    assert spec["corpus"] == "tls" and spec["github"] == ["x/y"]


def test_cli_unusable_name_exits_nonzero_and_touches_nothing(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A typo must not take a lease or fleet slot, nor leave a status record
    # that gather_status would then list as a failed gather.
    _quiet_housekeeping(monkeypatch)
    store = _SpyStore()
    _patch_store(monkeypatch, store)
    _fake_preflight(monkeypatch, {"nosuchwg": GatherOutcome.UNUSABLE})
    monkeypatch.setattr(
        cli_main,
        "_gather_one",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "nosuchwg"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert store.calls == [] and store.statuses == []
    assert not os.path.exists(lifecycle.status_path("nosuchwg"))


def test_cli_debounced_corpus_exits_zero_and_leaves_status_alone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A corpus that is not due costs no lease, slot, seed or publish, and does
    # not overwrite the previous real gather's status record.
    _quiet_housekeeping(monkeypatch)
    store = _SpyStore()
    _patch_store(monkeypatch, store)
    _fake_preflight(monkeypatch, {"tls": GatherOutcome.SKIPPED})
    monkeypatch.setattr(
        cli_main,
        "_gather_one",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    cli_main.main()
    assert store.calls == [] and store.statuses == []


def test_cli_busy_corpus_exits_nonzero_without_gathering(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    _patch_store(monkeypatch, _SpyStore(lease=False))
    _fake_preflight(monkeypatch)
    monkeypatch.setattr(
        cli_main,
        "_gather_one",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1


@pytest.mark.parametrize("argv", [["--all"], ["refresh"]])
def test_cli_all_skips_busy_and_continues(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, argv: List[str]
) -> None:
    # A sweep: a corpus another gatherer holds is left to it (not a failure),
    # the rest are gathered, and the run exits zero.
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["aa", "bb"])

    class _BusyAA(_SpyStore):
        def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
            return corpus != "aa"

    store = _BusyAA()
    _patch_store(monkeypatch, store)
    _fake_preflight(monkeypatch)
    seen: List[str] = []

    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        seen.append(args.wg)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", fake)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", *argv])
    cli_main.main()
    assert seen == ["bb"]
    assert store.calls.count("publish") == 1


class _CloudSpyStore(_SpyStore):
    """A spy store that, like the cloud backend, serves singletons from the store."""

    def holds_singletons(self) -> bool:
        return True


_HOUSEKEEPING = [
    "ensure_rfc_index", "ensure_rfc_corpus", "ensure_catalog_index",
    "ensure_groups_index", "ensure_attendance_index", "sync_if_pristine",
    "reap_pointerless",
]


def _record_housekeeping(
    monkeypatch: pytest.MonkeyPatch, raising: Optional[str] = None
) -> List[Any]:
    """Stub each housekeeping step; return `(name, args, kwargs)` for each call.
    The step named `raising` raises after being recorded."""
    calls: List[Any] = []

    def make(name: str) -> Any:
        def step(*a: Any, **k: Any) -> None:
            calls.append((name, a, k))
            if name == raising:
                raise RuntimeError(f"503 from the bucket in {name}")

        return step

    for name in _HOUSEKEEPING:
        monkeypatch.setattr(cli_main, name, make(name))
    return calls


def _no_gather(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_main,
        "_gather_one",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )


def _idle_run(
    monkeypatch: pytest.MonkeyPatch, store: Any, argv: List[str], corpora: List[str]
) -> int:
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: corpora)
    monkeypatch.setattr(cli_main.cli_list, "filter_recently_used", lambda names, days: [])
    _patch_store(monkeypatch, store)
    _no_gather(monkeypatch)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", *argv])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    return int(exc.value.code)  # type: ignore[arg-type]


_IDLE_PATHS = [
    pytest.param(["--all"], [], 1, id="empty-store"),
    pytest.param(["--all", "--used-within", "30"], ["aa"], 0, id="used-within-nothing"),
]


@pytest.mark.parametrize(("argv", "corpora", "code"), _IDLE_PATHS)
def test_cli_all_idle_on_cloud_runs_housekeeping_unforced(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    argv: List[str], corpora: List[str], code: int,
) -> None:
    # Nothing to gather: the exit code is unchanged, and on the backend where
    # the CLI is what publishes the singletons the housekeeping still runs, as
    # an ordinary (throttled) tail, not a forced `--init`.
    calls = _record_housekeeping(monkeypatch)
    assert _idle_run(monkeypatch, _CloudSpyStore(), argv + ["--embed-model", "m1"], corpora) == code
    assert [c[0] for c in calls] == _HOUSEKEEPING
    by_name = {name: (a, k) for name, a, k in calls}
    assert by_name["ensure_rfc_corpus"][1] == {"seeding": None}  # no `interval=0.0`
    groups_kw = by_name["ensure_groups_index"][1]
    assert groups_kw == {"force": False, "embed_model": "m1", "embed": True, "seeding": None}


@pytest.mark.parametrize(("argv", "corpora", "code"), _IDLE_PATHS)
def test_cli_all_idle_on_local_skips_housekeeping(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    argv: List[str], corpora: List[str], code: int,
) -> None:
    calls = _record_housekeeping(monkeypatch)
    assert _idle_run(monkeypatch, _SpyStore(), argv, corpora) == code
    assert calls == []


@pytest.mark.parametrize(("argv", "corpora", "code"), _IDLE_PATHS)
def test_cli_all_idle_failing_step_keeps_exit_code_and_later_steps(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: List[str], corpora: List[str], code: int,
) -> None:
    # `ensure_rfc_corpus` reads the bucket outside its own try, so it can raise;
    # that must neither change the exit code nor starve the steps after it.
    calls = _record_housekeeping(monkeypatch, raising="ensure_rfc_corpus")
    assert _idle_run(monkeypatch, _CloudSpyStore(), argv, corpora) == code
    assert [c[0] for c in calls] == _HOUSEKEEPING
    assert "503 from the bucket in ensure_rfc_corpus" in capsys.readouterr().err


def test_cli_all_idle_housekeeping_does_not_swallow_interrupts(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(*_a: Any, **_k: Any) -> None:
        raise KeyboardInterrupt

    _record_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main, "ensure_catalog_index", interrupt)
    _patch_store(monkeypatch, _CloudSpyStore())
    with pytest.raises(KeyboardInterrupt):
        cli_main._idle_housekeeping(gather_options(build_parser().parse_args(["--all"])), Verbosity.QUIET)


@pytest.mark.parametrize(("argv", "reaps"), [(["--all"], True), (["tls"], False)])
def test_only_a_sweep_reaps_and_a_failed_reap_keeps_its_exit_code(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: List[str], reaps: bool,
) -> None:
    calls = _record_housekeeping(monkeypatch, raising="reap_pointerless")
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["tls"])
    _patch_store(monkeypatch, _SpyStore())
    _fake_preflight(monkeypatch)
    monkeypatch.setattr(cli_main, "_gather_one", _fake_gather_one(GatherOutcome.GATHERED))
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", *argv])
    cli_main.main()
    assert ("reap_pointerless" in [c[0] for c in calls]) is reaps
    assert ("503 from the bucket in reap_pointerless" in capsys.readouterr().err) is reaps


def test_cli_all_idle_gate_does_not_swallow_interrupts(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt() -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_main, "get_corpus_store", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli_main._idle_housekeeping(gather_options(build_parser().parse_args(["--all"])), Verbosity.QUIET)


@pytest.mark.parametrize(("argv", "corpora", "code"), _IDLE_PATHS)
def test_cli_all_idle_honours_no_seed(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    argv: List[str], corpora: List[str], code: int,
) -> None:
    # --no-seed reaches the housekeeping that installs from the seed store,
    # and applies to this run only.
    monkeypatch.delenv("IETF_LLM_SEED_ENABLED", raising=False)
    calls = _record_housekeeping(monkeypatch)
    assert _idle_run(monkeypatch, _CloudSpyStore(), argv + ["--no-seed"], corpora) == code
    by_name = {name: k for name, _a, k in calls}
    assert by_name["ensure_rfc_corpus"]["seeding"] is False
    assert by_name["ensure_groups_index"]["seeding"] is False
    assert service_config.seeding_enabled()


def test_cli_all_unusable_exits_nonzero_after_the_sweep(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["aa", "bb"])
    _patch_store(monkeypatch, _SpyStore())
    _fake_preflight(monkeypatch, {"aa": GatherOutcome.UNUSABLE})
    seen: List[str] = []

    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        seen.append(args.wg)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", fake)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert seen == ["bb"]  # the sweep finished before exiting


def test_cli_all_continues_past_a_raising_corpus_and_exits_nonzero(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A publish / backend fault in one corpus must not leave the rest of the
    # sweep stale; the exit status still reports it.
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["aa", "bb", "cc"])
    _patch_store(monkeypatch, _SpyStore())
    _fake_preflight(monkeypatch)
    seen: List[str] = []

    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        seen.append(args.wg)
        if args.wg == "bb":
            raise RuntimeError("503 from the bucket")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", fake)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert seen == ["aa", "bb", "cc"]


def test_cli_single_corpus_still_raises(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    _patch_store(monkeypatch, _SpyStore())
    _fake_preflight(monkeypatch)

    def boom(*_a: Any, **_k: Any) -> GatherOutcome:
        raise RuntimeError("503 from the bucket")

    monkeypatch.setattr(cli_main, "_gather_one", boom)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    with pytest.raises(RuntimeError):
        cli_main.main()


def test_cli_gather_several_carries_on_past_a_failure(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `gather aa bb cc` is the shell loop it replaces: a fault in one corpus is
    # logged, the rest still run with the shared flags, and the exit is non-zero.
    _quiet_housekeeping(monkeypatch)
    store = _SpyStore()
    _patch_store(monkeypatch, store)
    _fake_preflight(monkeypatch)
    seen: List[Any] = []

    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        seen.append((args.wg, args.force))
        if args.wg == "aa":
            raise RuntimeError("503 from the bucket")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", fake)
    argv = ["ietf-llm", "gather", "aa", "bb", "cc", "--force"]
    monkeypatch.setattr(cli_main.sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert seen == [("aa", True), ("bb", True), ("cc", True)]
    assert store.calls.count("publish") == 2
    # Closes like a sweep, naming what failed.
    err = capsys.readouterr().err
    assert "Gather finished: 2 gathered" in err and "1 failed (aa)" in err


def test_cli_gather_several_exits_zero_when_all_gather(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    _patch_store(monkeypatch, _SpyStore())
    _fake_preflight(monkeypatch)
    seen: List[str] = []

    def fake(args: argparse.Namespace, _v: Any, **kw: Any) -> GatherOutcome:
        seen.append(args.wg)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", fake)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "gather", "aa", "bb"])
    cli_main.main()
    assert seen == ["aa", "bb"]


def test_cli_all_refuses_clear_cache(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["aa"])
    _patch_store(monkeypatch, _SpyStore())
    monkeypatch.setattr(
        cli_main,
        "_gather",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all", "--clear-cache"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 2

"""The gather lease on the CorpusStore port: a real cross-host lease on the
cloud backend, a file lock on the local backend."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ietf_llm import atomicio
from ietf_llm.gather.lifecycle import GatherBusy, clear_local_state, held_gather
from ietf_llm.paths import get_cache_dir
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.corpus import LocalCorpusStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane, LeaseConflict
from ietf_llm.store.kv import ABSENT, ANY, InMemoryKvStore


posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="flock is unavailable on Windows"
)


def _cloud(tmp_path: Path) -> CloudCorpusStore:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    return CloudCorpusStore(control, blobs, str(tmp_path / "scratch"))


def test_local_lease_excludes_other_owner(isolated_home: Path) -> None:
    store = LocalCorpusStore()
    assert store.acquire_lease("tls", "node-a", 100.0) is True
    # The same owner may re-acquire, as on the cloud backend; another may not.
    assert store.acquire_lease("tls", "node-a", 100.0) is True
    assert store.acquire_lease("tls", "node-b", 100.0) is False
    assert store.renew_lease("tls", "node-a", 100.0) is True
    # A corpus is locked on its own.
    assert store.acquire_lease("quic", "node-b", 100.0) is True
    # Only the holder can release.
    store.release_lease("tls", "node-b")
    assert store.acquire_lease("tls", "node-c", 100.0) is False
    store.release_lease("tls", "node-a")
    assert store.acquire_lease("tls", "node-b", 100.0) is True
    store.release_lease("tls", "node-b")
    store.release_lease("quic", "node-b")
    store.release_lease("quic", "node-b")  # releasing twice is harmless


_HOLDER = """
import sys
from ietf_llm.store.corpus import LocalCorpusStore
ok = LocalCorpusStore().acquire_lease(sys.argv[1], "other-process", 3600.0)
print("held" if ok else "refused", flush=True)
sys.stdin.read()
"""


def _spawn_holder(
    corpus: str, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> "subprocess.Popen[str]":
    monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(cache))
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, corpus],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=dict(os.environ),
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "held"
    return proc


@posix_only
def test_local_lease_excludes_another_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = _spawn_holder("tls", tmp_path / "cache", monkeypatch)
    try:
        store = LocalCorpusStore()
        assert store.acquire_lease("tls", "me", 100.0) is False
        assert store.acquire_lease("quic", "me", 100.0) is True  # another corpus
        store.release_lease("quic", "me")
        with pytest.raises(GatherBusy):
            with held_gather(store, "tls", "me"):
                pytest.fail("entered a gather another process holds")
    finally:
        assert holder.stdin is not None
        holder.stdin.close()  # exit cleanly: the lock is released
        holder.wait(timeout=10)
    assert LocalCorpusStore().acquire_lease("tls", "me", 100.0) is True
    LocalCorpusStore().release_lease("tls", "me")


@posix_only
def test_local_lease_from_a_killed_process_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = _spawn_holder("tls", tmp_path / "cache", monkeypatch)
    assert LocalCorpusStore().acquire_lease("tls", "me", 100.0) is False
    holder.kill()  # no cleanup runs; the kernel drops the lock
    holder.wait(timeout=10)
    assert LocalCorpusStore().acquire_lease("tls", "me", 100.0) is True
    LocalCorpusStore().release_lease("tls", "me")


def test_local_lease_survives_clear_cache(isolated_home: Path) -> None:
    store = LocalCorpusStore()
    assert store.acquire_lease("tls", "node-a", 100.0) is True
    workspace = os.path.join(get_cache_dir(), "tls")
    os.makedirs(workspace)
    clear_local_state("tls", workspace)  # --clear-cache removes the workspace
    assert store.acquire_lease("tls", "node-b", 100.0) is False
    store.release_lease("tls", "node-a")


def test_cloud_lease_excludes_other_holder(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    # ttl is long relative to the test's wall-clock, so node-a's lease stays
    # live throughout — node-b is excluded until node-a releases.
    assert store.acquire_lease("tls", "node-a", 1000.0) is True
    assert store.acquire_lease("tls", "node-b", 1000.0) is False
    assert store.renew_lease("tls", "node-a", 1000.0) is True
    store.release_lease("tls", "node-a")
    assert store.acquire_lease("tls", "node-b", 1000.0) is True


def test_local_gather_slot_is_noop_always_granted() -> None:
    store = LocalCorpusStore()
    # No fleet to bound on a single box: every slot request is granted.
    assert store.acquire_gather_slot("A", "tls", 100.0, 1) is True
    assert store.acquire_gather_slot("B", "quic", 100.0, 1) is True
    assert store.renew_gather_slot("B", 100.0) is True
    store.release_gather_slot("B")


def test_cloud_gather_slot_enforces_fleet_cap(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    # Cap 1: one slot fleet-wide. The second owner is refused until release.
    assert store.acquire_gather_slot("A", "tls", 1000.0, 1) is True
    assert store.acquire_gather_slot("B", "quic", 1000.0, 1) is False
    store.release_gather_slot("A")
    assert store.acquire_gather_slot("B", "quic", 1000.0, 1) is True


# --- publish is fenced by the lease and the pointer (issue #288) -----------

import json
import threading
from typing import Callable, List, Optional, Tuple

import pytest

from ietf_llm.store.corpus import LeaseLost


class _HookedBlobs(FileBlobStore):
    """A blob store that runs `hook(key)` once, just before the first put of a
    key ending in `trigger` — the moment a publisher is mid-publish."""

    def __init__(self, base: str, trigger: str = "") -> None:
        super().__init__(base)
        self.trigger = trigger
        self.hook: Callable[[str], None] = lambda key: None
        self._fired = False
        self._lock = threading.Lock()

    def put(self, key: str, data: bytes) -> None:
        with self._lock:
            fire = key.endswith(self.trigger) and not self._fired
            self._fired = self._fired or fire
        if fire:
            self.hook(key)
        super().put(key, data)


def _pair(tmp_path: Path, trigger: str = "") -> Tuple[CloudCorpusStore, KvControlPlane, _HookedBlobs]:
    control = KvControlPlane(InMemoryKvStore())
    blobs = _HookedBlobs(str(tmp_path / "bucket"), trigger)
    return CloudCorpusStore(control, blobs, str(tmp_path / "scratch")), control, blobs


def _ws(tmp_path: Path, name: str, body: str) -> str:
    ws = tmp_path / name
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "a.md").write_text(body)
    return str(ws)


def _served(store: CloudCorpusStore) -> str:
    root = store.local_cache_dir("tls")
    assert root is not None
    return (Path(root) / "a.md").read_text()


def test_zombie_publish_is_refused_and_pointer_stays_on_the_new_holder(tmp_path: Path) -> None:
    """The repro from #288: A's lease lapses, B takes it and publishes, and A's
    later publish must not put A's older content over B's."""
    store, control, _ = _pair(tmp_path)
    assert control.acquire_lease("tls", "A", ttl=10.0, now=0.0)
    assert control.acquire_lease("tls", "B", ttl=10.0, now=100.0)  # A lapsed
    store.publish("tls", _ws(tmp_path, "wb", "from B"), version="vB", lease_owner="B")
    assert control.renew_lease("tls", "A", ttl=10.0, now=101.0) is False
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "wa", "from A"), version="vA", lease_owner="A")
    assert store.resolve_current("tls") == "vB"
    assert _served(store) == "from B"


def test_publish_refused_when_the_lease_was_never_held(tmp_path: Path) -> None:
    store, _, blobs = _pair(tmp_path)
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "w", "x"), version="v1", lease_owner="A")
    assert store.resolve_current("tls") is None
    # Refused before the upload, not after minutes of it.
    assert not blobs.list_prefix("corpora/tls/versions/v1/")


def test_lease_taken_over_during_the_upload_refuses_the_flip(tmp_path: Path) -> None:
    """A passes the start-of-publish check, then stalls while uploading; its
    lease lapses, B takes it and publishes a complete version. A resumes: the
    confirm-and-flip must refuse, and B's version stays current."""
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    control.set_current("tls", "v0")

    def b_takes_over_and_publishes(key: str) -> None:
        # Modelled as expiry: rewrite A's lease as lapsed, then B acquires.
        control.release_lease("tls", "A")
        assert control.acquire_lease("tls", "B", ttl=3600.0)
        other = CloudCorpusStore(control, FileBlobStore(str(tmp_path / "bucket")), str(tmp_path / "s2"))
        other.publish("tls", _ws(tmp_path, "wb", "from B"), version="vB", lease_owner="B")

    blobs.hook = b_takes_over_and_publishes
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "wa", "from A"), version="vA", lease_owner="A")
    assert store.resolve_current("tls") == "vB"
    assert _served(store) == "from B"


def test_lease_taken_over_but_not_yet_published_refuses_the_flip(tmp_path: Path) -> None:
    """B has taken the lease but not published yet when A reaches the flip. The
    pointer has not moved, so only the lease re-proof can refuse A -- and it must,
    or A lands its older content in the middle of B's gather."""
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    control.set_current("tls", "v0")

    def b_takes_over(key: str) -> None:
        control.release_lease("tls", "A")  # A lapses ...
        assert control.acquire_lease("tls", "B", ttl=3600.0)  # ... B takes it

    blobs.hook = b_takes_over
    with pytest.raises(LeaseLost, match="taken over during the upload"):
        store.publish("tls", _ws(tmp_path, "wa", "from A"), version="vA", lease_owner="A")
    assert store.resolve_current("tls") == "v0"


def test_pointer_moved_during_the_upload_refuses_the_flip(tmp_path: Path) -> None:
    """Even holding the lease, a publisher whose pointer token went stale (here
    an unleased writer flipped it) does not overwrite what it never saw."""
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    control.set_current("tls", "v0")
    blobs.hook = lambda key: control.set_current("tls", "vX")
    with pytest.raises(LeaseLost, match="changed during publish"):
        store.publish("tls", _ws(tmp_path, "wa", "from A"), version="vA", lease_owner="A")
    assert store.resolve_current("tls") == "vX"


def test_first_publishers_racing_on_an_empty_pointer_have_one_winner(tmp_path: Path) -> None:
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    blobs.hook = lambda key: control.set_current("tls", "vX")  # the other first publisher
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "wa", "A"), version="vA")
    assert store.resolve_current("tls") == "vX"


def test_lapsed_but_unclaimed_lease_still_publishes(tmp_path: Path) -> None:
    """Expiry alone does not block the holder: with no taker the record still
    names it, and the pointer compare-and-swap is what orders it against anyone
    who takes the lease later."""
    store, control, _ = _pair(tmp_path)
    control.acquire_lease("tls", "A", ttl=1.0, now=0.0)  # long expired by now
    assert store.publish("tls", _ws(tmp_path, "w", "ok"), version="v1", lease_owner="A") == "v1"
    assert _served(store) == "ok"


def test_holder_publishes_normally_with_a_live_lease_and_heartbeat(tmp_path: Path) -> None:
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    # The heartbeat renews mid-publish; the confirm must not mistake it for a loss.
    blobs.hook = lambda key: control.renew_lease("tls", "A", ttl=3600.0, now=10.0)
    assert store.publish("tls", _ws(tmp_path, "w", "ok"), version="v1", lease_owner="A") == "v1"
    assert store.resolve_current("tls") == "v1"


def test_zombie_and_holder_publishing_concurrently_never_let_the_zombie_win(tmp_path: Path) -> None:
    """A stress version of the repro: whatever the interleaving of the two
    publishes, the zombie is refused and the holder's version is current."""
    for round_no in range(25):
        store, control, _ = _pair(tmp_path / f"r{round_no}")
        control.acquire_lease("tls", "A", ttl=10.0, now=0.0)
        control.acquire_lease("tls", "B", ttl=10.0, now=100.0)
        wa = _ws(tmp_path / f"r{round_no}", "wa", "A")
        wb = _ws(tmp_path / f"r{round_no}", "wb", "B")
        barrier = threading.Barrier(2)
        errors: List[BaseException] = []

        def publish(ws: str, version: str, owner: str) -> None:
            barrier.wait()
            try:
                store.publish("tls", ws, version=version, lease_owner=owner)
            except LeaseLost as err:
                errors.append(err)

        threads = [
            threading.Thread(target=publish, args=(wa, "vA", "A")),
            threading.Thread(target=publish, args=(wb, "vB", "B")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(errors) == 1, round_no
        assert store.resolve_current("tls") == "vB"


# --- a refused publish removes its own staged version ----------------------


def _versions(store: CloudCorpusStore) -> List[str]:
    return store._list_versions("tls")


def _published_by_a(tmp_path: Path) -> Tuple[CloudCorpusStore, KvControlPlane, _HookedBlobs]:
    """A holds the lease and has published v1 and v2, so v2 is current and v1 is
    the "previous" version a stale replica may still be reading."""
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    store.publish("tls", _ws(tmp_path, "w1", "one"), version="v1", lease_owner="A")
    blobs._fired = False  # re-arm the hook for the publish under test
    store.publish("tls", _ws(tmp_path, "w2", "two"), version="v2", lease_owner="A")
    blobs._fired = False
    return store, control, blobs


def test_refused_publish_leaves_no_orphan_to_displace_the_previous_version(tmp_path: Path) -> None:
    """A lapses mid-publish and B takes over; A's refused publish carries the
    newest id. Left behind, it would rank as "previous" and B's next publish
    would reap the real previous version (v2) instead of it."""
    store, control, blobs = _published_by_a(tmp_path)

    def b_takes_over(key: str) -> None:
        control.release_lease("tls", "A")
        assert control.acquire_lease("tls", "B", ttl=3600.0)

    blobs.hook = b_takes_over
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "w3", "from A"), version="v3", lease_owner="A")
    assert _versions(store) == ["v1", "v2"]  # A's staged v3 is gone
    store.publish("tls", _ws(tmp_path, "w4", "from B"), version="v4", lease_owner="B")
    # current + previous survive the reap; with the orphan kept, v3 would have
    # ranked as previous and v2 been reaped.
    assert _versions(store) == ["v2", "v4"]
    assert _served(store) == "from B"


def test_publish_refused_by_the_pointer_also_removes_its_staged_version(tmp_path: Path) -> None:
    store, control, blobs = _published_by_a(tmp_path)
    blobs.hook = lambda key: control.set_current("tls", "vX")
    with pytest.raises(LeaseLost, match="changed during publish"):
        store.publish("tls", _ws(tmp_path, "w3", "from A"), version="v3", lease_owner="A")
    assert "v3" not in _versions(store)


def test_a_failing_cleanup_does_not_mask_the_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, control, blobs = _pair(tmp_path, trigger="manifest.json")
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    control.set_current("tls", "v0")
    blobs.hook = lambda key: control.set_current("tls", "vX")

    def boom(prefix: str) -> None:
        raise OSError("bucket unreachable")

    monkeypatch.setattr(blobs, "delete_prefix", boom)
    with pytest.raises(LeaseLost):
        store.publish("tls", _ws(tmp_path, "w", "x"), version="vA", lease_owner="A")
    assert store.resolve_current("tls") == "vX"


def test_a_successful_publish_keeps_its_version(tmp_path: Path) -> None:
    store, _, _ = _published_by_a(tmp_path)
    assert _versions(store) == ["v1", "v2"]
    assert _served(store) == "two"


def test_flock_failure_other_than_contention_is_not_held(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ENOLCK (NFS without lockd, some FUSE mounts) means the lock cannot work
    # here, not that another gatherer holds it.
    if atomicio._fcntl is None:
        pytest.skip("no fcntl")

    def _enolck(*_a: object) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(atomicio._fcntl, "flock", _enolck)
    with pytest.raises(OSError) as raised:
        with atomicio.file_lock(str(isolated_home / "x.lock"), blocking=False):
            pass
    assert not isinstance(raised.value, atomicio.LockHeld)


def test_local_lease_falls_back_to_unexcluded_when_flock_fails(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if atomicio._fcntl is None:
        pytest.skip("no fcntl")

    def _enolck(*_a: object) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(atomicio._fcntl, "flock", _enolck)
    store = LocalCorpusStore()
    assert store.acquire_lease("tls", "node-a", 100.0) is True
    assert store.acquire_lease("tls", "node-b", 100.0) is True  # as before the lock
    assert "gather lock unavailable" in capsys.readouterr().err
    store.release_lease("tls", "node-a")


def test_local_lease_grants_when_lock_file_cannot_be_created(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.makedirs

    def _no_makedirs(path: str, *a: Any, **k: Any) -> None:
        if ".gather-locks" in str(path):
            raise PermissionError(errno.EACCES, "denied")
        real(path, *a, **k)

    monkeypatch.setattr(atomicio.os, "makedirs", _no_makedirs)
    store = LocalCorpusStore()
    assert store.acquire_lease("tls", "node-a", 100.0) is True
    store.release_lease("tls", "node-a")


# --- a conditional write that lands but reads as lost (issue #424) ---------


class _LostReplyKv(InMemoryKvStore):
    """Applies the next conditional put to a key ending in `suffix`, then
    answers None, as a client retry does after an applied-but-unacknowledged
    first attempt: the retry carries the stale precondition and is refused."""

    def __init__(self, suffix: str) -> None:
        super().__init__()
        self.suffix = suffix
        self.armed = False

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        if self.armed and key.endswith(self.suffix) and expect is not ANY:
            self.armed = False
            assert super().put(key, value, expect=expect) is not None
            return None
        return super().put(key, value, expect=expect)


def test_acquire_lease_that_landed_but_reads_as_lost_is_held() -> None:
    kv = _LostReplyKv("/lease")
    control = KvControlPlane(kv)
    kv.armed = True
    assert control.acquire_lease("tls", "A", ttl=3600.0, now=0.0) is True
    assert not kv.armed
    assert control.acquire_lease("tls", "B", ttl=3600.0, now=60.0) is False


def test_reacquiring_an_own_lease_that_landed_but_reads_as_lost_is_held() -> None:
    kv = _LostReplyKv("/lease")
    control = KvControlPlane(kv)
    assert control.acquire_lease("tls", "A", ttl=10.0, now=0.0)
    kv.armed = True
    assert control.acquire_lease("tls", "A", ttl=10.0, now=5.0) is True
    assert not kv.armed


def test_acquire_lease_that_landed_and_was_then_released_is_not_held() -> None:
    class _LandsThenReleased(InMemoryKvStore):
        def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
            if key.endswith("/lease") and expect is ABSENT:
                super().put(key, value, expect=expect)
                released = {**json.loads(value), "expires_at": 0.0}
                super().put(key, json.dumps(released).encode())
                return None
            return super().put(key, value, expect=expect)

    control = KvControlPlane(_LandsThenReleased())
    assert control.acquire_lease("tls", "A", ttl=3600.0, now=0.0) is False


def test_acquire_lease_beaten_by_another_owner_is_still_lost() -> None:
    """A real lost race: B's write lands between A's read and A's write."""

    class _Raced(InMemoryKvStore):
        def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
            if key.endswith("/lease") and expect is ABSENT and self.get(key) is None:
                b = json.dumps({"owner": "B", "acquired_at": 0.0, "expires_at": 100.0, "ttl": 100.0})
                super().put(key, b.encode(), expect=ABSENT)
            return super().put(key, value, expect=expect)

    control = KvControlPlane(_Raced())
    assert control.acquire_lease("tls", "A", ttl=100.0, now=0.0) is False
    assert control.acquire_lease("tls", "B", ttl=100.0, now=1.0) is True


def test_a_botocore_retry_after_an_applied_put_still_acquires_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end over moto: botocore re-sends the identical conditional PUT
    (here forced, as after a lost reply), moto answers 412 to the stale
    precondition, and the lease must still read as held."""
    import boto3
    from moto import mock_aws

    from ietf_llm.store.kv_s3 import S3KvStore
    from ietf_llm.store.s3 import S3Bucket

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        bucket = S3Bucket("s3://test-bucket/p")
        seen: List[int] = []

        def resend_first_attempt(attempts: int = 0, **kw: object) -> Optional[int]:
            seen.append(attempts)
            return 0 if attempts == 1 else None

        bucket.client.meta.events.register("needs-retry.s3.PutObject", resend_first_attempt)
        control = KvControlPlane(S3KvStore(bucket))
        assert control.acquire_lease("tls", "A", ttl=3600.0) is True
        assert seen == [1, 2]
        assert control.lease_holder("tls") == "A"


# --- slot renewal and the publish error paths on the cloud store ------------


def test_cloud_renew_gather_slot_extends_a_held_slot_only(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    assert store.acquire_gather_slot("A", "tls", 1000.0, 1) is True
    assert store.renew_gather_slot("A", 1000.0) is True
    assert store.renew_gather_slot("ZZZ", 1000.0) is False
    store.release_gather_slot("A")
    assert store.renew_gather_slot("A", 1000.0) is False


class _LeaseLosing(InMemoryKvStore):
    """Every conditional write to a lease record loses once `losing` is set."""

    losing = False

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        if self.losing and key.endswith("/lease"):
            return None
        return super().put(key, value, expect=expect)


def test_publish_whose_lease_confirmation_conflicts_removes_its_staged_version(tmp_path: Path) -> None:
    kv = _LeaseLosing()
    control = KvControlPlane(kv)
    blobs = _HookedBlobs(str(tmp_path / "bucket"), "manifest.json")
    store = CloudCorpusStore(control, blobs, str(tmp_path / "scratch"))
    control.acquire_lease("tls", "A", ttl=3600.0, now=0.0)
    control.set_current("tls", "v0")

    def lose_every_lease_write(key: str) -> None:
        kv.losing = True

    blobs.hook = lose_every_lease_write
    with pytest.raises(LeaseConflict):
        store.publish("tls", _ws(tmp_path, "w", "x"), version="vA", lease_owner="A")
    assert _versions(store) == []
    assert store.resolve_current("tls") == "v0"


def test_a_failing_reap_does_not_fail_the_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, control, blobs = _published_by_a(tmp_path)

    def boom(prefix: str) -> None:
        raise OSError("bucket unreachable")

    monkeypatch.setattr(blobs, "delete_prefix", boom)
    assert store.publish("tls", _ws(tmp_path, "w3", "three"), version="v3", lease_owner="A") == "v3"
    assert store.resolve_current("tls") == "v3"
    assert _served(store) == "three"
    # Nothing was reaped; the next publish retries it.
    assert _versions(store) == ["v1", "v2", "v3"]

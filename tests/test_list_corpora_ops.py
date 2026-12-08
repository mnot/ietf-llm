"""`list_corpora` on the cloud backend must not cost one GET per corpus (#381).

A counting `KvStore` stands in for the bucket, so a regression to LIST-plus-GET-
per-corpus fails on the operation counts, not only on the returned names."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, List, Optional

import pytest

from ietf_llm.store import control as control_mod
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore, Record

NAMES = [f"wg{i:02d}" for i in range(75)]


class CountingKv(InMemoryKvStore):
    def __init__(self) -> None:
        super().__init__()
        self.gets = 0
        self.lists = 0

    def get(self, key: str) -> Optional[Record]:
        self.gets += 1
        return super().get(key)

    def list_children(self, prefix: str) -> List[str]:
        self.lists += 1
        return super().list_children(prefix)

    def reset(self) -> None:
        self.gets = self.lists = 0


def _seed(kv: InMemoryKvStore, names: List[str]) -> KvControlPlane:
    control = KvControlPlane(kv)
    for name in names:
        control.set_current(name, "v1")
    return control


def _cold(kv: CountingKv) -> KvControlPlane:
    """A control plane over `kv` that has not yet seen any pointer, as a fresh
    process would."""
    control = KvControlPlane(kv)
    kv.reset()
    return control


def test_cold_call_reads_each_pointer_once_then_only_lists() -> None:
    kv = CountingKv()
    _seed(kv, NAMES)
    control = _cold(kv)
    assert control.list_corpora() == NAMES
    assert (kv.lists, kv.gets) == (1, len(NAMES))
    kv.reset()
    for _ in range(3):
        assert control.list_corpora() == NAMES
    # Warm: one LIST per call and no GET, however many corpora there are.
    assert (kv.lists, kv.gets) == (3, 0)


def test_publish_in_process_needs_no_pointer_read() -> None:
    kv = CountingKv()
    control = KvControlPlane(kv)
    control.set_current("tls", "v1")
    kv.reset()
    assert control.list_corpora() == ["tls"]
    assert (kv.lists, kv.gets) == (1, 0)


def test_pointerless_corpus_is_not_listed_and_is_reread() -> None:
    kv = CountingKv()
    _seed(kv, ["httpbis", "tls"])
    # Lease, status and orphaned version blobs, but no pointer.
    kv.put("corpora/quic/lease", b"{}")
    kv.put("corpora/quic/status", b"{}")
    kv.put("corpora/quic/versions/v0/files/a.md", b"x")
    control = _cold(kv)
    assert control.list_corpora() == ["httpbis", "tls"]
    kv.reset()
    assert control.list_corpora() == ["httpbis", "tls"]
    # Only the pointerless corpus is read again.
    assert (kv.lists, kv.gets) == (1, 1)
    # Its first publish, from another process, is picked up on the next call.
    kv.put("corpora/quic/pointer", b"v1")
    assert control.list_corpora() == ["httpbis", "quic", "tls"]


def test_vanished_corpus_drops_out() -> None:
    kv = CountingKv()
    control = _seed(kv, ["httpbis", "tls"])
    assert control.list_corpora() == ["httpbis", "tls"]
    for key in ("pointer", "lease", "status"):
        kv.delete(f"corpora/tls/{key}")
    assert control.list_corpora() == ["httpbis"]
    kv.put("corpora/tls/pointer", b"v2")
    assert control.list_corpora() == ["httpbis", "tls"]


def test_pointer_removed_out_of_band_stops_listing_after_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(control_mod.time, "monotonic", lambda: now[0])
    kv = CountingKv()
    control = KvControlPlane(kv, recheck=60.0)
    control.set_current("tls", "v1")
    kv.put("corpora/tls/lease", b"{}")
    kv.delete("corpora/tls/pointer")
    # Trusted within the recheck window...
    now[0] += 59.0
    assert control.list_corpora() == ["tls"]
    # ...and read again once it lapses.
    now[0] += 2.0
    assert control.list_corpora() == []


def test_published_versions_come_from_the_memo_without_more_reads() -> None:
    kv = CountingKv()
    _seed(kv, ["httpbis", "tls"])
    control = _cold(kv)
    assert control.published_versions() == {"httpbis": "v1", "tls": "v1"}
    kv.reset()
    assert control.published_versions() == {"httpbis": "v1", "tls": "v1"}
    assert (kv.lists, kv.gets) == (1, 0)


def test_memoised_version_follows_a_publish_and_a_pointer_read() -> None:
    kv = CountingKv()
    control = _seed(kv, ["tls"])
    control.set_current("tls", "v2")
    assert control.published_versions() == {"tls": "v2"}
    # Another process flips the pointer; reading it here refreshes the memo.
    kv.put("corpora/tls/pointer", b"v3")
    assert control.published_versions() == {"tls": "v2"}
    assert control.resolve_current("tls") == "v3"
    assert control.published_versions() == {"tls": "v3"}


def test_empty_bucket() -> None:
    kv = CountingKv()
    assert KvControlPlane(kv).list_corpora() == []
    assert (kv.lists, kv.gets) == (1, 0)


# --- CloudCorpusStore.list_corpora: the TTL cache ---------------------------


def _store(tmp_path: Path, ttl: float) -> "tuple[CloudCorpusStore, CountingKv]":
    kv = CountingKv()
    _seed(kv, NAMES)
    store = CloudCorpusStore(
        # A control plane that has confirmed nothing, as in a fresh process.
        KvControlPlane(kv),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
        resolve_ttl=ttl,
        cache_key=f"ops-{tmp_path.name}",
    )
    kv.reset()
    return store, kv


def _workspace(tmp_path: Path) -> str:
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "a.md").write_text("a")
    (ws / "last-gathered").write_text("2026-06-04T00:00:00Z")
    return str(ws)


def test_calls_within_ttl_cost_no_operations(tmp_path: Path) -> None:
    store, kv = _store(tmp_path, ttl=60.0)
    assert store.list_corpora() == NAMES
    first = (kv.lists, kv.gets)
    assert first[0] == 1
    for _ in range(5):
        assert store.list_corpora() == NAMES
    assert (kv.lists, kv.gets) == first


def test_cached_listing_is_not_aliased(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, ttl=60.0)
    store.list_corpora().append("junk")
    assert store.list_corpora() == NAMES


def test_ttl_expiry_relists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.store import cloud

    now = [500.0]
    monkeypatch.setattr(cloud.time, "monotonic", lambda: now[0])
    store, kv = _store(tmp_path, ttl=10.0)
    store.list_corpora()
    now[0] += 9.0
    store.list_corpora()
    assert kv.lists == 1
    now[0] += 2.0
    store.list_corpora()
    # Past the TTL: another LIST, but the pointers are already confirmed.
    assert (kv.lists, kv.gets) == (2, len(NAMES))


def test_ttl_zero_does_not_cache(tmp_path: Path) -> None:
    store, kv = _store(tmp_path, ttl=0.0)
    store.list_corpora()
    store.list_corpora()
    assert kv.lists == 2


def test_publish_invalidates_the_listing(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, ttl=3600.0)
    assert "tls" not in store.list_corpora()
    store.publish("tls", _workspace(tmp_path), version="v1")
    assert "tls" in store.list_corpora()


def test_failure_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, kv = _store(tmp_path, ttl=3600.0)
    real = kv.list_children

    def boom(prefix: str) -> List[str]:
        raise OSError("bucket unreachable")

    monkeypatch.setattr(kv, "list_children", boom)
    with pytest.raises(OSError):
        store.list_corpora()
    monkeypatch.setattr(kv, "list_children", real)
    assert store.list_corpora() == NAMES


# --- a publish overlapping a listing ----------------------------------------


class GatedKv(CountingKv):
    """Parks the first call by the listing thread at a chosen point, so the test
    can publish while that `list_corpora` is in flight."""

    def __init__(self, *, get_key: str = "", after_list: bool = False) -> None:
        super().__init__()
        self.get_key = get_key
        self.after_list = after_list
        self.reached = threading.Event()
        self.release = threading.Event()
        self.lister: Optional[threading.Thread] = None
        self._parked = False

    def _park(self) -> None:
        if threading.current_thread() is self.lister and not self._parked:
            self._parked = True
            self.reached.set()
            assert self.release.wait(10)

    def get(self, key: str) -> Optional[Record]:
        found = super().get(key)
        if key == self.get_key:
            self._park()
        return found

    def list_children(self, prefix: str) -> List[str]:
        names = super().list_children(prefix)
        if self.after_list:
            self._park()
        return names


def _overlap(kv: GatedKv, listing: Callable[[], object], publish: Callable[[], None]) -> None:
    """Run `listing` on a thread parked at the gate, run `publish` meanwhile,
    then let the listing finish."""
    thread = threading.Thread(target=listing)
    kv.lister = thread
    thread.start()
    assert kv.reached.wait(10)
    publish()
    kv.release.set()
    thread.join(10)
    assert not thread.is_alive()


def test_publish_during_pointer_read_is_not_forgotten(tmp_path: Path) -> None:
    # `quic` is mid-gather: it has a lease and no pointer. The listing reads its
    # pointer (absent) and parks; the publish then lands.
    kv = GatedKv(get_key="corpora/quic/pointer")
    kv.put("corpora/quic/lease", b"{}")
    store = CloudCorpusStore(
        KvControlPlane(kv),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
        resolve_ttl=3600.0,
        cache_key=f"race-b-{tmp_path.name}",
    )
    _overlap(
        kv,
        store.list_corpora,
        lambda: store.publish("quic", _workspace(tmp_path), version="v1"),
    )
    assert store.list_corpora() == ["quic"]


def test_publish_after_listing_finished_is_not_hidden(tmp_path: Path) -> None:
    # The LIST completes before the pointer flips and its caller is slow to
    # store the answer.
    kv = GatedKv(after_list=True)
    store = CloudCorpusStore(
        KvControlPlane(kv),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
        resolve_ttl=3600.0,
        cache_key=f"race-a-{tmp_path.name}",
    )
    _overlap(
        kv,
        store.list_corpora,
        lambda: store.publish("quic", _workspace(tmp_path), version="v1"),
    )
    assert store.list_corpora() == ["quic"]


def test_pointer_confirmed_during_a_listing_survives_it() -> None:
    kv = GatedKv(get_key="corpora/quic/pointer")
    kv.put("corpora/quic/lease", b"{}")
    control = KvControlPlane(kv)
    _overlap(kv, control.list_corpora, lambda: control.set_current("quic", "v1"))
    kv.reset()
    assert control.list_corpora() == ["quic"]
    # Still remembered, so no pointer read.
    assert (kv.lists, kv.gets) == (1, 0)


def test_corpus_with_every_key_deleted_is_forgotten() -> None:
    kv = CountingKv()
    control = _seed(kv, ["httpbis", "tls"])
    assert control.list_corpora() == ["httpbis", "tls"]
    for key in ("pointer", "lease", "status"):
        kv.delete(f"corpora/tls/{key}")
    assert control.list_corpora() == ["httpbis"]
    # A new first gather writes only a lease. The old pointer must not linger.
    kv.put("corpora/tls/lease", b"{}")
    assert control.list_corpora() == ["httpbis"]

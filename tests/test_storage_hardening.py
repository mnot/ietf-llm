"""Tests for the concurrency / correctness hardening from the PR #68 review
(findings G-1..G-10)."""

from __future__ import annotations

import json
import shutil
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store
from ietf_llm.store.cloud import CloudCorpusStore, _clear_resolve_cache
from ietf_llm.gather.runner import _owner
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
)


@pytest.fixture(autouse=True)
def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)


# G-9: an unrecognised backend raises rather than silently using Local.
def test_unrecognised_backend_raises(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "Cloud")  # wrong case
    with pytest.raises(ValueError):
        get_corpus_store()


def test_default_backend_is_still_local(isolated_home: Path) -> None:
    assert isinstance(get_corpus_store(), LocalCorpusStore)


# G-10: the lease owner id carries a per-process nonce (host:pid:nonce).
def test_owner_has_per_process_nonce() -> None:
    parts = _owner().split(":")
    assert len(parts) == 3 and all(parts)


def _cloud(tmp_path: Path) -> CloudCorpusStore:
    return CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
    )


def _publish_tls(store: CloudCorpusStore, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("hi")
    (ws / "last-gathered").write_text("x")
    store.publish("tls", str(ws), version="v1")


# G-5/G-6: a complete materialise serves the whole tree (atomic temp+rename).
def test_materialise_serves_complete_tree(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    _publish_tls(store, tmp_path)
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "hi"
    # No leftover temp dirs in scratch.
    assert not list((tmp_path / "scratch" / "tls").glob("*.tmp.*"))


# G-7: a lost blob fails loudly (manifest-verified) instead of silently omitting.
def test_materialise_fails_on_missing_blob(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    _publish_tls(store, tmp_path)
    # Simulate a lost/durability-gap blob: delete one object from the bucket.
    blob = (
        tmp_path
        / "bucket"
        / "corpora"
        / "tls"
        / "versions"
        / "v1"
        / "files"
        / "digests"
        / "index.md"
    )
    blob.unlink()
    with pytest.raises(FileNotFoundError):
        store.local_cache_dir("tls")


def _publish_with_index(store: CloudCorpusStore, tmp_path: Path) -> None:
    ws = tmp_path / "wsidx"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    (ws / "embeddings.db").write_bytes(b"DB")
    store.publish("tls", str(ws), version="v1")


# G-2: the search index resolves through the store.
def test_local_index_dir_is_index_root(isolated_home: Path) -> None:
    from ietf_llm.paths import get_index_dir

    assert LocalCorpusStore().local_index_dir("tls") == os.path.join(
        get_index_dir(), "tls"
    )


def test_cloud_index_dir_materialises_db(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    _publish_with_index(store, tmp_path)
    idx = store.local_index_dir("tls")
    assert idx is not None
    assert (Path(idx) / "embeddings.db").read_bytes() == b"DB"


def test_db_path_ro_routes_through_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.store import corpus as cs_mod
    from ietf_llm.embeddings import storage as storage_mod

    store = _cloud(tmp_path)
    _publish_with_index(store, tmp_path)
    monkeypatch.setattr(cs_mod, "get_corpus_store", lambda: store)
    path = storage_mod._db_path_ro("tls")
    assert path.endswith("embeddings.db")
    assert os.path.isfile(path)  # the version's index was materialised
    with open(path, "rb") as handle:
        assert handle.read() == b"DB"


# G-1: a request-scoped pin keeps all reads on one version across a mid-request
# publish (files and index both stay pinned).
def test_version_pin_holds_across_publish(tmp_path: Path) -> None:
    from ietf_llm.store.corpus import pin_corpus_version

    store = _cloud(tmp_path)
    _publish_with_index(store, tmp_path)  # v1: files/x.md == "f"
    v1 = store.resolve_current("tls")
    assert v1 is not None
    with pin_corpus_version("tls", v1):
        ws2 = tmp_path / "ws2"
        (ws2 / "files").mkdir(parents=True)
        (ws2 / "files" / "x.md").write_text("v2content")
        (ws2 / "embeddings.db").write_bytes(b"DB2")
        store.publish("tls", str(ws2), version="v2")
        assert store.resolve_current("tls") == "v2"  # the pointer moved...
        # ...but pinned reads still serve v1, for both files and the index.
        cache = store.local_cache_dir("tls")
        assert cache is not None and (Path(cache) / "x.md").read_text() == "f"
        idx = store.local_index_dir("tls")
        assert idx is not None and idx.endswith(v1)
    # Outside the pin, reads follow the current version (v2).
    idx2 = store.local_index_dir("tls")
    assert idx2 is not None and idx2.endswith("v2")


# G-4: the lease heartbeat renews until stopped, and bails if the lease is lost.
class _RenewSpy:
    def __init__(self, result: bool) -> None:
        self.result = result
        self.calls: List[Tuple[str, str]] = []

    def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        self.calls.append((corpus, owner))
        return self.result


def test_heartbeat_renews_until_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.gather import lifecycle

    monkeypatch.setattr(lifecycle, "LEASE_HEARTBEAT_S", 0.01)
    spy: Any = _RenewSpy(result=True)
    stop = threading.Event()
    t = threading.Thread(target=lifecycle.heartbeat, args=(spy, "tls", "me", stop))
    t.start()
    time.sleep(0.06)
    stop.set()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert len(spy.calls) >= 1 and spy.calls[0] == ("tls", "me")


def test_heartbeat_stops_when_lease_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.gather import lifecycle

    monkeypatch.setattr(lifecycle, "LEASE_HEARTBEAT_S", 0.01)
    spy: Any = _RenewSpy(result=False)  # lease was stolen after an expiry
    stop = threading.Event()
    t = threading.Thread(target=lifecycle.heartbeat, args=(spy, "tls", "me", stop))
    t.start()
    t.join(timeout=1.0)
    assert not t.is_alive()  # exited on its own once renew returned False


# G-8: gather status is fleet-visible via the control plane on the cloud backend.
def test_cloud_gather_status_roundtrip(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    store.put_gather_status("tls", {"state": "running", "stage": "drafts"})
    got = store.get_gather_status("tls")
    assert got is not None
    # No live lease -> a `running` record is relabelled `interrupted` (crashed).
    assert got["state"] == "interrupted"
    assert got["stage"] == "drafts"


def test_cloud_gather_status_running_with_live_lease(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    store.acquire_lease("tls", "node-a", 1000.0)
    store.put_gather_status("tls", {"state": "running"})
    got = store.get_gather_status("tls")
    assert got is not None and got["state"] == "running"  # the lease is live


def test_local_gather_status_is_noop(isolated_home: Path) -> None:
    store = LocalCorpusStore()
    store.put_gather_status("tls", {"state": "running"})  # no-op
    assert store.get_gather_status("tls") is None  # local backend uses the file


# --- resolve-version cache (short-TTL coalescing of current-version lookups) ---


def _counting_cloud(
    tmp_path: Path, name: str = "cloud", ttl: float = 60.0
) -> Tuple[CloudCorpusStore, Dict[str, int]]:
    """A cloud store whose control-plane `resolve_current` is wrapped with a call
    counter, with caching keyed by `name` (so stores don't share entries)."""
    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    control = KvControlPlane(InMemoryKvStore())
    counter: Dict[str, int] = {"n": 0}
    real = control.resolve_current

    def counting(corpus: str) -> Any:
        counter["n"] += 1
        return real(corpus)

    control.resolve_current = counting  # type: ignore[method-assign]
    store = CloudCorpusStore(
        control,
        FileBlobStore(str(base / "bucket")),
        str(base / "scratch"),
        resolve_ttl=ttl,
        cache_key=name,
    )
    return store, counter


def _publish_version(store: CloudCorpusStore, tmp_path: Path, name: str) -> None:
    ws = tmp_path / f"ws-{name}"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    store.publish("tls", str(ws), version="v1")


def test_resolve_cache_coalesces_reads(tmp_path: Path) -> None:
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path)
    _publish_version(store, tmp_path, "cloud")
    _clear_resolve_cache()  # cold cache: ignore the publish write-through
    counter["n"] = 0
    for _ in range(5):
        assert store.resolve_current("tls") == "v1"
    assert counter["n"] == 1  # five reads, one control-plane call


def test_resolve_cache_write_through_on_publish(tmp_path: Path) -> None:
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path)
    _publish_version(store, tmp_path, "cloud")
    counter["n"] = 0
    # The publisher serves what it just published with no extra round trip.
    assert store.resolve_current("tls") == "v1"
    assert counter["n"] == 0


def test_resolve_cache_disabled_when_ttl_zero(tmp_path: Path) -> None:
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path, ttl=0.0)
    _publish_version(store, tmp_path, "cloud")
    counter["n"] = 0
    for _ in range(3):
        store.resolve_current("tls")
    assert counter["n"] == 3  # no caching: every read hits the control plane


def test_resolve_cache_negative_caching(tmp_path: Path) -> None:
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path)
    assert store.resolve_current("ghost") is None
    assert store.resolve_current("ghost") is None
    assert counter["n"] == 1  # the absent result is cached too


def test_resolve_cache_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.store import cloud as csc

    clock = {"t": 1000.0}
    monkeypatch.setattr(csc.time, "monotonic", lambda: clock["t"])
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path, ttl=10.0)
    _publish_version(store, tmp_path, "cloud")
    _clear_resolve_cache()
    counter["n"] = 0
    store.resolve_current("tls")  # caches until t=1010
    clock["t"] = 1005.0
    store.resolve_current("tls")  # still fresh
    assert counter["n"] == 1
    clock["t"] = 1011.0
    store.resolve_current("tls")  # expired -> re-resolves
    assert counter["n"] == 2


def test_resolve_cache_scoped_per_control_plane(tmp_path: Path) -> None:
    _clear_resolve_cache()
    store_a, count_a = _counting_cloud(tmp_path, name="A")
    store_b, count_b = _counting_cloud(tmp_path, name="B")
    _publish_version(store_a, tmp_path, "A")  # only A has a version
    _clear_resolve_cache()
    count_a["n"] = count_b["n"] = 0
    assert store_a.resolve_current("tls") == "v1"
    assert store_b.resolve_current("tls") is None  # B's pointer is empty...
    # ...and B's miss didn't read A's cached entry (separate cache_key).
    assert count_a["n"] == 1 and count_b["n"] == 1


# --- materialised_cache_dir / materialised_corpus_dir never make a live call ---


def test_materialised_dirs_find_warm_cache_without_a_live_call(tmp_path: Path) -> None:
    """Once something has resolved the current version (warming the
    resolve-TTL cache -- the production default, ttl=10s, per
    `service_config.resolve_ttl`), `materialised_cache_dir` /
    `materialised_corpus_dir` must find it from that cache alone, never a
    fresh control-plane call — their whole point is a per-corpus sweep
    (`/health`, `/metrics`, `list_corpora`) that makes zero upstream calls
    (R18), not just avoids a blob download (issue #223 follow-up)."""
    _clear_resolve_cache()
    store, counter = _counting_cloud(tmp_path)
    _publish_version(store, tmp_path, "cloud")
    # A real read resolves + materialises, warming the cache.
    assert store.local_cache_dir("tls") is not None
    counter["n"] = 0

    root = store.materialised_corpus_dir("tls")
    assert root is not None
    files = store.materialised_cache_dir("tls")
    assert files is not None
    assert counter["n"] == 0  # zero live control-plane calls


def test_materialised_dirs_degrade_to_none_without_cache_or_pin(
    tmp_path: Path,
) -> None:
    """With resolve-caching disabled (`IETF_LLM_RESOLVE_TTL=0`, a supported
    opt-out) and nothing pinned, `materialised_corpus_dir` has no way to
    learn the current version without a live call -- and, per its
    non-fetching contract, must not make one. It degrades to None (like an
    absent sentinel always has) rather than resolving live; this is the
    documented trade-off of that opt-out, not a bug."""
    store, _ = _counting_cloud(tmp_path, ttl=0.0)
    _publish_version(store, tmp_path, "cloud")
    assert store.local_cache_dir("tls") is not None  # genuinely staged...
    assert store.materialised_corpus_dir("tls") is None  # ...but unknowable


# --- G-2 residual: a split-out index dir is still captured into the version ---


def test_publish_includes_extra_files(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    idx = tmp_path / "fastindex" / "tls" / "embeddings.db"
    idx.parent.mkdir(parents=True)
    idx.write_bytes(b"SPLITDB")
    store.publish(
        "tls", str(ws), version="v1", extra_files={"embeddings.db": str(idx)}
    )
    got = store.local_index_dir("tls")  # materialise the version
    assert got is not None
    assert (Path(got) / "embeddings.db").read_bytes() == b"SPLITDB"
    assert (Path(got) / "files" / "x.md").read_text() == "f"


def test_publish_tolerates_extra_file_vanishing_mid_upload(tmp_path: Path) -> None:
    """An `extra_files` entry (the split-index files) can disappear benignly
    between `index_extra_files` listing it and `publish` reading it — e.g.
    SQLite checkpointing away `embeddings.db`'s WAL/SHM sidecars. That must
    not fail the whole gather, and the vanished file must not be named in the
    manifest either (a materialising reader later would otherwise find the
    manifest promising a blob that was never uploaded)."""
    store = _cloud(tmp_path)
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    idx_dir = tmp_path / "fastindex" / "tls"
    idx_dir.mkdir(parents=True)
    db = idx_dir / "embeddings.db"
    db.write_bytes(b"DB")
    wal = idx_dir / "embeddings.db-wal"
    wal.write_bytes(b"WAL")
    # The wal sidecar vanishes (checkpointed away) before publish reads it —
    # embeddings.db itself is present throughout.
    extra_files = {"embeddings.db": str(db), "embeddings.db-wal": str(wal)}
    wal.unlink()

    store.publish("tls", str(ws), version="v1", extra_files=extra_files)

    got = store.local_index_dir("tls")
    assert got is not None
    assert (Path(got) / "embeddings.db").read_bytes() == b"DB"
    assert not (Path(got) / "embeddings.db-wal").exists()
    manifest = json.loads(
        (tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v1" / "manifest.json")
        .read_text()
    )
    assert "embeddings.db-wal" not in manifest["files"]
    assert "embeddings.db" in manifest["files"]


def test_publish_tolerates_wal_shm_vanishing_from_the_default_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same benign SQLite WAL/SHM checkpoint race tolerated above for the
    split-index layout (extra_files) is identical in the default (unsplit)
    layout, where these sidecars are picked up by the ordinary workspace
    walk instead -- the vanish-tolerance is gated on the basename alone, not
    on which path found the file, so this must be tolerated too rather than
    failing the whole publish on nothing actually wrong.

    Simply unlinking the file before calling publish() wouldn't reproduce
    the race: os.walk would just never list it, which is already handled
    trivially. The real race is listed-then-vanished-before-read, so the
    disappearance is simulated at the read (open()) step instead, exactly
    like a checkpoint landing between the walk and the upload would."""
    store = _cloud(tmp_path)
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    db = ws / "embeddings.db"
    db.write_bytes(b"DB")
    wal = ws / "embeddings.db-wal"
    wal.write_bytes(b"WAL")

    real_open = shutil.copyfile

    def _flaky_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == str(wal):
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("ietf_llm.store.blobs.shutil.copyfile", _flaky_open)
    store.publish("tls", str(ws), version="v1")

    manifest = json.loads(
        (tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v1" / "manifest.json")
        .read_text()
    )
    assert "embeddings.db-wal" not in manifest["files"]
    assert "embeddings.db" in manifest["files"]


def test_publish_still_raises_when_real_content_vanishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vanish-tolerance is scoped to the specific WAL/SHM basenames in
    _VANISH_TOLERANT_EXTRA_FILES only -- any other file (real gathered
    content, embeddings.db or topics.json themselves) disappearing
    mid-publish means genuine corruption, so that still raises rather than
    silently dropping content from a published version."""
    store = _cloud(tmp_path)
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "x.md").write_text("f")
    doomed = ws / "files" / "y.md"
    doomed.write_text("f2")

    real_open = shutil.copyfile

    def _flaky_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == str(doomed):
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("ietf_llm.store.blobs.shutil.copyfile", _flaky_open)
    with pytest.raises(FileNotFoundError):
        store.publish("tls", str(ws), version="v1")


def test_publish_still_raises_for_a_namesake_with_no_sibling_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The WAL/SHM vanish-tolerance is scoped to a genuine SQLite sidecar of
    a real embeddings.db in this same version (a sibling check), not any
    file anywhere that happens to share one of those two basenames -- a real
    gathered file that coincidentally shares the name must still raise."""
    store = _cloud(tmp_path)
    ws = tmp_path / "ws"
    # A file named exactly like the tolerated sidecar, but with no
    # embeddings.db next to it -- not a real SQLite artifact.
    (ws / "files" / "attachments").mkdir(parents=True)
    doomed = ws / "files" / "attachments" / "embeddings.db-wal"
    doomed.write_text("not actually sqlite")

    real_open = shutil.copyfile

    def _flaky_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == str(doomed):
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("ietf_llm.store.blobs.shutil.copyfile", _flaky_open)
    with pytest.raises(FileNotFoundError):
        store.publish("tls", str(ws), version="v1")


def test_index_extra_files_empty_when_inside_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather import lifecycle

    ws = tmp_path / "cache" / "tls"
    ws.mkdir(parents=True)
    (ws / "embeddings.db").write_bytes(b"DB")
    # Default layout: index dir == cache, so the version walk already gets it.
    monkeypatch.setattr(lifecycle, "get_index_dir", lambda: str(tmp_path / "cache"))
    assert lifecycle.index_extra_files("tls", str(ws)) == {}


def test_index_extra_files_captures_split_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather import lifecycle

    ws = tmp_path / "cache" / "tls"
    ws.mkdir(parents=True)
    split = tmp_path / "fastindex"
    (split / "tls").mkdir(parents=True)
    (split / "tls" / "embeddings.db").write_bytes(b"DB")
    (split / "tls" / "embeddings.db-wal").write_bytes(b"W")  # sidecar too
    monkeypatch.setattr(lifecycle, "get_index_dir", lambda: str(split))
    extras = lifecycle.index_extra_files("tls", str(ws))
    assert set(extras) == {"embeddings.db", "embeddings.db-wal"}
    assert extras["embeddings.db"] == str(split / "tls" / "embeddings.db")


def test_index_extra_files_excludes_non_index_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A split index dir is meant to hold only `INDEX_FILE_NAMES` — but if a
    root artifact (`documents.json`, a sentinel) ever ended up there too, it
    must not be uploaded to the version root as if it were corpus content
    (the write-side half of the issue #224 round trip: a future re-widening
    of this filter is what the read side's regression test can't catch)."""
    from ietf_llm.gather import lifecycle

    ws = tmp_path / "cache" / "tls"
    ws.mkdir(parents=True)
    split = tmp_path / "fastindex"
    (split / "tls").mkdir(parents=True)
    (split / "tls" / "embeddings.db").write_bytes(b"DB")
    (split / "tls" / "documents.json").write_text("{}")  # not an index file
    monkeypatch.setattr(lifecycle, "get_index_dir", lambda: str(split))
    extras = lifecycle.index_extra_files("tls", str(ws))
    assert set(extras) == {"embeddings.db"}


# --- scratch reaper: bound per-replica materialised versions ---


def test_reaper_removes_superseded_version(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    for ver, content in (("v1", "a"), ("v2", "b")):
        ws = tmp_path / f"ws-{ver}"
        (ws / "files").mkdir(parents=True)
        (ws / "files" / "x.md").write_text(content)
        store.publish("tls", str(ws), version=ver)
        store.local_cache_dir("tls")  # materialise the (new) current version
    scratch = tmp_path / "scratch" / "tls"
    versions = sorted(
        p.name for p in scratch.iterdir() if p.is_dir() and ".tmp." not in p.name
    )
    assert versions == ["v2"]  # v1 reaped once v2 materialised


def test_reaper_keeps_in_use_versions(tmp_path: Path) -> None:
    from ietf_llm.store.corpus import pin_corpus_version

    store = _cloud(tmp_path)
    for ver in ("v1", "v2"):
        (tmp_path / "scratch" / "tls" / ver / "files").mkdir(parents=True)
    # v1 pinned by an in-flight request -> the reaper must keep it.
    with pin_corpus_version("tls", "v1"):
        store._reap_scratch("tls", "v2")
        assert (tmp_path / "scratch" / "tls" / "v1").is_dir()
    # Unpinned -> the next reap removes it, keeping the current version.
    store._reap_scratch("tls", "v2")
    assert not (tmp_path / "scratch" / "tls" / "v1").exists()
    assert (tmp_path / "scratch" / "tls" / "v2").is_dir()


def test_reaper_skips_tmp_staging_dirs(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    (tmp_path / "scratch" / "tls" / "v1" / "files").mkdir(parents=True)
    (tmp_path / "scratch" / "tls" / "v2.tmp.deadbeef").mkdir(parents=True)
    store._reap_scratch("tls", "v1")  # current is v1
    # An in-progress / crashed staging dir is never touched by the reaper.
    assert (tmp_path / "scratch" / "tls" / "v2.tmp.deadbeef").is_dir()


def test_any_indexed_wg_skips_leaked_scratch_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaked `seed_workspace`/`_install_tree` scratch dir under the index
    root (`atomicio.scratch_sibling_name`, dot-prefixed) can itself contain a
    staged `embeddings.db` -- the readiness probe's index picker must not
    treat it as a real corpus (issue #224 follow-up)."""
    from ietf_llm.embeddings.storage import any_indexed_wg

    index_root = tmp_path / "index"
    (index_root / ".tls.seed.deadbeef").mkdir(parents=True)
    (index_root / ".tls.seed.deadbeef" / "embeddings.db").write_bytes(b"LEAKED")
    monkeypatch.setattr(
        "ietf_llm.embeddings.storage.get_index_dir", lambda: str(index_root)
    )
    assert any_indexed_wg() is None  # the leaked scratch dir must not count

    (index_root / "tls").mkdir(parents=True)
    (index_root / "tls" / "embeddings.db").write_bytes(b"REAL")
    assert any_indexed_wg() == "tls"

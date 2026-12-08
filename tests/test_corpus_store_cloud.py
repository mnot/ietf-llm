"""Tests for the cloud CorpusStore backend (publish protocol + read path)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import boto3
import pytest
from moto import mock_aws

from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.blobs_s3 import S3BlobStore
from ietf_llm.store.corpus import VersionVanished, pin_corpus_version
from ietf_llm.store.cloud import CloudCorpusStore, _clear_resolve_cache
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore
from ietf_llm.store.kv_s3 import S3KvStore
from ietf_llm.store.s3 import S3Bucket


def _store(tmp_path: Path) -> Tuple[CloudCorpusStore, KvControlPlane]:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    store = CloudCorpusStore(control, blobs, str(tmp_path / "scratch"))
    return store, control


def _workspace(tmp_path: Path, name: str, index_body: str) -> str:
    ws = tmp_path / name
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text(index_body)
    (ws / "last-gathered").write_text("2026-06-04T00:00:00Z")
    return str(ws)


def test_publish_then_read_roundtrip(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    ws = _workspace(tmp_path, "ws", "hello")
    assert store.publish("tls", ws, version="v1") == "v1"
    assert store.resolve_current("tls") == "v1"
    assert store.list_corpora() == ["tls"]
    assert store.corpus_exists("tls") is True
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "hello"


def test_manifest_is_a_blob_but_stripped_from_the_served_tree(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "ws", "hi"), version="v1")
    cache = store.local_cache_dir("tls")
    assert cache is not None
    version_root = Path(cache).parent  # scratch/tls/v1
    # The manifest is persisted as a blob in the version prefix...
    blob = tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v1"
    assert (blob / "manifest.json").exists()
    # ...but stripped from the materialised tree, so a re-gather workspace seeded
    # from it never re-uploads it as content.
    assert not (version_root / "manifest.json").exists()
    assert not (Path(cache) / "manifest.json").exists()


def test_local_cache_dir_absent_corpus(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    assert store.resolve_current("ghost") is None
    assert store.corpus_exists("ghost") is False
    assert store.local_cache_dir("ghost") is None
    assert store.local_corpus_dir("ghost") is None


def test_local_corpus_dir_is_the_staged_version_root(tmp_path: Path) -> None:
    """Root-level machinery (`documents.json`, the sentinels) lives beside
    `files/` in the corpus root, so it is published as part of a version — but
    materialised into per-version scratch, never back into `<cache>/<corpus>/`.
    `local_corpus_dir` is how a reader reaches it."""
    store, _ = _store(tmp_path)
    ws = Path(_workspace(tmp_path, "ws", "hi"))
    (ws / "documents.json").write_text('{"draft-ietf-tls-x": {"state": "active"}}')
    store.publish("tls", str(ws), version="v1")

    root = store.local_corpus_dir("tls")
    assert root is not None
    assert (Path(root) / "documents.json").exists()
    assert (Path(root) / "last-gathered").exists()
    # ...and it is the parent of the files dir, not a sibling of it. Pinning the
    # relationship rather than the literal scratch layout, which is the store's
    # business.
    cache = store.local_cache_dir("tls")
    assert cache is not None and str(Path(cache).parent) == root
    # The index travels in the version root too, so the two accessors agree.
    assert store.local_index_dir("tls") == root


def test_second_publish_moves_pointer(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "ws1", "first"), version="v1")
    store.publish("tls", _workspace(tmp_path, "ws2", "second"), version="v2")
    assert store.resolve_current("tls") == "v2"
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "second"


def test_abandoned_publish_leaves_prior_version(tmp_path: Path) -> None:
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "ws1", "first"), version="v1")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("pointer flip failed")

    # Simulate a crash after blobs are staged but before the pointer flips.
    control.set_current = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        store.publish("tls", _workspace(tmp_path, "ws2", "second"), version="v2")

    # The prior version is still current; the staged v2 blobs are never seen.
    assert store.resolve_current("tls") == "v1"
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "first"


# --- GC: reap superseded version blobs on publish (keep current + previous) ---


def test_publish_reaps_old_versions_keeping_current_and_previous(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3")
    # Default retain=2 → keep v3 (current) + v2 (previous); v1 is reaped.
    assert store._list_versions("tls") == ["v2", "v3"]
    # The current version is still fully readable after the reap.
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "3"


def test_retain_versions_knob_keeps_more(tmp_path: Path) -> None:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    store = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch"), retain_versions=3
    )
    for n in range(1, 5):
        store.publish("tls", _workspace(tmp_path, f"w{n}", str(n)), version=f"v{n}")
    # retain=3 → keep v4, v3, v2; only v1 reaped.
    assert store._list_versions("tls") == ["v2", "v3", "v4"]


def test_retain_versions_floor_is_one(tmp_path: Path) -> None:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    # A sub-1 value is floored to 1 (the current version is never reaped).
    store = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch"), retain_versions=0
    )
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    assert store._list_versions("tls") == ["v2"]


def test_reap_ranks_current_off_pointer_not_id_age(tmp_path: Path) -> None:
    # An old-id version that is *still current* must survive even though a
    # higher-id prefix exists — the keep-set ranks current off the pointer, not
    # the version id's embedded timestamp (issue #87 trap 1).
    store, control = _store(tmp_path)
    store._retain_versions = 1
    store._blobs.put("corpora/tls/versions/2020-current/manifest.json", b"{}")
    store._blobs.put("corpora/tls/versions/2026-orphan/manifest.json", b"{}")
    control.set_current("tls", "2020-current")
    store._reap_versions("tls", "2020-current")
    assert store._list_versions("tls") == ["2020-current"]


def test_publish_reaps_failed_publish_orphan(tmp_path: Path) -> None:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    store = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch"), retain_versions=1
    )
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    # A prefix staged by a publish whose pointer flip never landed: it carries a
    # version id but is referenced by nothing.
    store._blobs.put("corpora/tls/versions/orphan/manifest.json", b"{}")
    store._blobs.put("corpora/tls/versions/orphan/files/x.md", b"x")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    # retain=1 keeps only the current version; v1 and the orphan are both gone.
    assert store._list_versions("tls") == ["v2"]


def test_reap_keeps_previous_complete_version_past_a_manifestless_orphan(
    tmp_path: Path,
) -> None:
    # A publish that died mid-upload leaves a prefix with no manifest and an id
    # newer than the previous version. It must not take the "previous" slot.
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    store._blobs.put("corpora/tls/versions/v3/files/digests/index.md", b"partial")
    store.publish("tls", _workspace(tmp_path, "w4", "4"), version="v4")
    assert store._list_versions("tls") == ["v2", "v4"]


def test_publish_after_a_rollback_keeps_the_version_rolled_back_to(
    tmp_path: Path,
) -> None:
    # After a rollback from v2 to v1 the next publish supersedes v1, so v1 is
    # the previous version a stale replica still reads; v2, the newer id, goes.
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    assert control.set_current("tls", "v1")
    store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3")
    assert store._list_versions("tls") == ["v1", "v3"]


def test_reap_leaves_a_newer_manifestless_prefix_alone(tmp_path: Path) -> None:
    # A manifest-less prefix above the current id may be a peer's upload in
    # progress; only older ones are dead orphans.
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    store._blobs.put("corpora/tls/versions/v7/files/digests/index.md", b"partial")
    store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3")
    assert store._list_versions("tls") == ["v2", "v3", "v7"]


def test_reap_with_retain_three_skips_a_manifestless_orphan(tmp_path: Path) -> None:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    store = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch"), retain_versions=3
    )
    for n in (1, 2, 3):
        store.publish("tls", _workspace(tmp_path, f"w{n}", str(n)), version=f"v{n}")
    store._blobs.put("corpora/tls/versions/v4/files/digests/index.md", b"partial")
    store.publish("tls", _workspace(tmp_path, "w5", "5"), version="v5")
    assert store._list_versions("tls") == ["v2", "v3", "v5"]


def test_failed_pointer_write_does_not_leave_an_orphan_that_displaces_previous(
    tmp_path: Path,
) -> None:
    # The manifest is written before the flip, so a publish whose pointer write
    # raises leaves a manifest-bearing prefix newer than the previous version.
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")

    real = control.set_current

    def _fail(*_args: object, **_kwargs: object) -> bool:
        raise OSError("connection reset")

    control.set_current = _fail  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3")
    control.set_current = real  # type: ignore[method-assign]
    store.publish("tls", _workspace(tmp_path, "w4", "4"), version="v4")
    assert store._list_versions("tls") == ["v2", "v4"]


def test_lease_confirm_error_discards_the_staged_version_and_keeps_current(
    tmp_path: Path,
) -> None:
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")

    def _fail(*_args: object, **_kwargs: object) -> bool:
        raise OSError("connection reset")

    assert store.acquire_lease("tls", "A", 60.0)
    control.confirm_lease = _fail  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.publish(
            "tls", _workspace(tmp_path, "w2", "2"), version="v2", lease_owner="A"
        )
    # The pointer was never written, so v1 stays live and v2 leaves no orphan.
    assert control.resolve_current("tls") == "v1"
    assert store._list_versions("tls") == ["v1"]


def test_discarding_a_staged_version_removes_the_manifest_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    assert store.acquire_lease("tls", "A", 60.0)

    def _refuse(_prefix: str) -> None:
        raise OSError("AccessDenied")

    def _fail(*_args: object, **_kwargs: object) -> bool:
        raise OSError("connection reset")

    store._blobs.delete_prefix = _refuse  # type: ignore[method-assign]
    control.confirm_lease = _fail  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.publish(
            "tls", _workspace(tmp_path, "w2", "2"), version="v2", lease_owner="A"
        )
    # The files could not be deleted, but without a manifest v2 is an orphan.
    assert "v2" in store._list_versions("tls")
    assert "v2" not in store._scan_versions("tls")[1]
    assert "could not remove the refused publish" in capsys.readouterr().err


def test_pointer_write_that_landed_before_the_error_keeps_its_version(
    tmp_path: Path,
) -> None:
    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    real = control.set_current

    def _lands_then_raises(*args: Any, **kwargs: Any) -> bool:
        real(*args, **kwargs)
        raise OSError("timed out reading the response")

    control.set_current = _lands_then_raises  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    assert control.resolve_current("tls") == "v2"
    assert "v2" in store._list_versions("tls")


def test_reap_deletes_the_manifest_before_the_files(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")
    real = store._blobs.delete
    calls: List[str] = []

    def _record(key: str) -> None:
        calls.append(key)
        real(key)

    def _die(_prefix: str) -> None:
        raise OSError("died part-way")

    store._blobs.delete = _record  # type: ignore[method-assign]
    store._blobs.delete_prefix = _die  # type: ignore[method-assign]
    store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3")
    assert calls == ["corpora/tls/versions/v1/manifest.json"]
    # The half-reaped v1 is a manifest-less orphan, so it can never rank as
    # "previous".
    assert "v1" not in store._scan_versions("tls")[1]


def test_reap_failure_never_fails_an_already_succeeded_publish(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")

    def _boom(_prefix: str) -> None:
        raise RuntimeError("delete failed")

    store._blobs.delete_prefix = _boom  # type: ignore[method-assign]
    # The pointer still flips and publish returns normally despite the reap error.
    assert store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2") == "v2"
    assert store.resolve_current("tls") == "v2"


def test_reap_failure_is_logged_at_warn(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "2"), version="v2")

    def _boom(_prefix: str) -> None:
        raise RuntimeError("503 SlowDown")

    store._blobs.delete_prefix = _boom  # type: ignore[method-assign]
    assert store.publish("tls", _workspace(tmp_path, "w3", "3"), version="v3") == "v3"
    err = capsys.readouterr().err
    assert "could not reap old versions of tls" in err
    assert "first: v1: RuntimeError: 503 SlowDown" in err


def test_one_undeletable_version_does_not_stop_the_rest_being_reaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = _store(tmp_path)
    real = store._blobs.delete_prefix

    def _v1_refused(prefix: str) -> None:
        if "/versions/v1/" in prefix:
            raise OSError("AccessDenied")
        real(prefix)

    store._blobs.delete_prefix = _v1_refused  # type: ignore[method-assign]
    for n in range(1, 6):
        store.publish("tls", _workspace(tmp_path, f"w{n}", str(n)), version=f"v{n}")
    assert store._list_versions("tls") == ["v1", "v4", "v5"]
    assert "1 version(s) not reaped; first: v1: OSError: AccessDenied" in (
        capsys.readouterr().err
    )


def test_routing_merge_failure_is_logged_at_warn(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    store = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch"), kv=InMemoryKvStore()
    )

    def _boom(_corpus: str) -> None:
        raise RuntimeError("conflict storm")

    store._merge_routing_entry = _boom  # type: ignore[method-assign]
    assert store.publish("tls", _workspace(tmp_path, "w1", "1"), version="v1") == "v1"
    err = capsys.readouterr().err
    assert "could not merge the routing entry for tls: RuntimeError: conflict storm" in err


# --- vanished-version recovery on the read path (couples with version GC) -----


def _two_replicas(
    tmp_path: Path,
    *,
    reader_ttl: float = 0.0,
) -> Tuple[CloudCorpusStore, CloudCorpusStore, KvControlPlane]:
    """A reader and a writer replica over one shared control plane + blob store,
    each with its own scratch and resolve-cache scope — so a publish by the
    writer reaps blobs the reader may still believe are current."""
    _clear_resolve_cache()
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    reader = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch-r"), resolve_ttl=reader_ttl, cache_key="r"
    )
    writer = CloudCorpusStore(
        control, blobs, str(tmp_path / "scratch-w"), retain_versions=1, cache_key="w"
    )
    return reader, writer, control


def test_unpinned_read_recovers_from_reaped_version(tmp_path: Path) -> None:
    # The reader caches v1 as current (TTL 100s), then the writer publishes v2
    # and reaps v1's blobs. An unpinned read on the reader hits the dead v1,
    # re-resolves the pointer cache-bypassing, and retries on v2 transparently.
    reader, writer, _ = _two_replicas(tmp_path, reader_ttl=100.0)
    reader.publish("tls", _workspace(tmp_path, "w1", "first"), version="v1")
    writer.publish("tls", _workspace(tmp_path, "w2", "second"), version="v2")
    cache = reader.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "second"


def test_pinned_read_raises_version_vanished(tmp_path: Path) -> None:
    # A request pinned to v1 cannot silently swap versions; the reaped v1 surfaces
    # as a typed VersionVanished naming the now-current v2.
    reader, writer, _ = _two_replicas(tmp_path)
    reader.publish("tls", _workspace(tmp_path, "w1", "first"), version="v1")
    writer.publish("tls", _workspace(tmp_path, "w2", "second"), version="v2")
    with pin_corpus_version("tls", "v1"):
        with pytest.raises(VersionVanished) as exc:
            reader.local_cache_dir("tls")
    assert exc.value.old_version == "v1"
    assert exc.value.new_version == "v2"
    # It stays a FileNotFoundError, so unaware callers still catch it.
    assert isinstance(exc.value, FileNotFoundError)


def test_genuine_loss_of_live_version_reraises_plain(tmp_path: Path) -> None:
    # The live version's own blobs are gone but the pointer still names it: this
    # is real data loss, not supersession, so it re-raises a plain
    # FileNotFoundError rather than a VersionVanished.
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "w1", "first"), version="v1")
    store._blobs.delete_prefix("corpora/tls/versions/v1/")
    with pytest.raises(FileNotFoundError) as exc:
        store.local_cache_dir("tls")
    assert not isinstance(exc.value, VersionVanished)


# --- has_file: existence from the manifest, without staging the version ------


def _rfc_workspace(tmp_path: Path, name: str, *rfcs: str) -> str:
    ws = tmp_path / name
    (ws / "files" / "drafts").mkdir(parents=True)
    for rfc in rfcs:
        (ws / "files" / "drafts" / rfc).write_text("prose")
    (ws / "embeddings.db").write_text("db")
    return str(ws)


class _CountingBlobs(FileBlobStore):
    def __init__(self, base_dir: str) -> None:
        super().__init__(base_dir)
        self.gets = 0

    def get(self, key: str) -> bytes:
        self.gets += 1
        return super().get(key)


def _counting_store(tmp_path: Path) -> Tuple[CloudCorpusStore, _CountingBlobs]:
    blobs = _CountingBlobs(str(tmp_path / "bucket"))
    control = KvControlPlane(InMemoryKvStore())
    return CloudCorpusStore(control, blobs, str(tmp_path / "scratch")), blobs


def test_has_file_answers_without_staging_the_version(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "ws", "rfc1.txt"), version="v1")
    assert store.has_file("tls", "drafts/rfc1.txt") is True
    assert store.has_file("tls", "drafts/rfc2.txt") is False
    # Neither the files nor the index were fetched to say so.
    assert not (tmp_path / "scratch").exists()


def test_has_file_absent_corpus(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    assert store.has_file("ghost", "drafts/rfc1.txt") is False
    assert not (tmp_path / "scratch").exists()


def test_has_file_only_looks_inside_files(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "ws", "rfc1.txt"), version="v1")
    # embeddings.db is in the version, but not under files/.
    for rel in ("embeddings.db", "../embeddings.db", "", ".", "/drafts/rfc1.txt"):
        assert store.has_file("tls", rel) is False
    assert store.has_file("tls", "files/drafts/rfc1.txt") is False


def test_has_file_reads_each_manifest_once(tmp_path: Path) -> None:
    store, blobs = _counting_store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "ws", "rfc1.txt"), version="v1")
    for _ in range(3):
        store.has_file("tls", "drafts/rfc1.txt")
        store.has_file("tls", "drafts/rfc2.txt")
    assert blobs.gets == 1


def test_has_file_follows_a_new_version(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "w1", "rfc1.txt"), version="v1")
    assert store.has_file("tls", "drafts/rfc2.txt") is False
    store.publish("tls", _rfc_workspace(tmp_path, "w2", "rfc2.txt"), version="v2")
    assert store.has_file("tls", "drafts/rfc2.txt") is True
    assert store.has_file("tls", "drafts/rfc1.txt") is False


def test_has_file_prefers_a_staged_copy(tmp_path: Path) -> None:
    store, blobs = _counting_store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "ws", "rfc1.txt"), version="v1")
    assert store.local_cache_dir("tls") is not None  # stage it
    before = blobs.gets
    assert store.has_file("tls", "drafts/rfc1.txt") is True
    assert store.has_file("tls", "drafts/rfc2.txt") is False
    assert blobs.gets == before


def test_has_file_missing_manifest_is_a_loud_failure(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _rfc_workspace(tmp_path, "ws", "rfc1.txt"), version="v1")
    store._blobs.delete_prefix("corpora/tls/versions/v1/")
    with pytest.raises(FileNotFoundError):
        store.has_file("tls", "drafts/rfc1.txt")


def test_has_file_recovers_from_reaped_version(tmp_path: Path) -> None:
    reader, writer, _ = _two_replicas(tmp_path, reader_ttl=100.0)
    reader.publish("tls", _rfc_workspace(tmp_path, "w1", "rfc1.txt"), version="v1")
    writer.publish("tls", _rfc_workspace(tmp_path, "w2", "rfc2.txt"), version="v2")
    assert reader.has_file("tls", "drafts/rfc2.txt") is True


def test_pinned_has_file_raises_version_vanished(tmp_path: Path) -> None:
    reader, writer, _ = _two_replicas(tmp_path)
    reader.publish("tls", _rfc_workspace(tmp_path, "w1", "rfc1.txt"), version="v1")
    writer.publish("tls", _rfc_workspace(tmp_path, "w2", "rfc2.txt"), version="v2")
    with pin_corpus_version("tls", "v1"):
        with pytest.raises(VersionVanished):
            reader.has_file("tls", "drafts/rfc1.txt")


# --- seed_workspace: pre-populate a gather workspace from the current version


def _versioned_workspace(tmp_path: Path, name: str, draft: str, db: str) -> str:
    """A workspace shaped like a real published version: a `files/` tree plus a
    top-level `embeddings.db` (the index)."""
    ws = tmp_path / name
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "d.txt").write_text(draft)
    (ws / "embeddings.db").write_text(db)
    return str(ws)


def test_seed_workspace_default_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "draft", "IDX"), "v1")

    # Index dir == workspace parent: the default layout, where embeddings.db
    # belongs inside the swapped workspace.
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "draft"
    assert (dest / "embeddings.db").read_text() == "IDX"


def test_seed_workspace_split_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "draft", "IDX"), "v1")

    # Split index (IETF_LLM_INDEX_DIR off the cache): the DB must land where
    # build_index reads it, not in the workspace.
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "draft"
    assert not (dest / "embeddings.db").exists()
    assert (tmp_path / "index" / "tls" / "embeddings.db").read_text() == "IDX"


def test_seed_workspace_split_index_keeps_root_machinery_in_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version's root carries more than `files/` and the index: the gather
    workspace *is* the corpus root, so `documents.json`, `materials.json` and
    the freshness sentinels ride along too (docs/architecture.md, "The storage
    layer"). Under a split index dir, at the staged version root those are
    indistinguishable from `embeddings.db` unless the relocation filters to
    the named index-file set (issue #224) — without the filter they get
    relocated right along with it, losing `last-gathered` for the whole
    gather (mis-firing the first-gather read guard) and `materials.json`
    (forcing a full re-download of every meeting material)."""
    store, _ = _store(tmp_path)
    ws = tmp_path / "src"
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "d.txt").write_text("draft")
    (ws / "embeddings.db").write_text("IDX")
    (ws / "topics.json").write_text("{}")
    (ws / "documents.json").write_text('{"draft-x": {"expires": "", "state": null}}')
    (ws / "materials.json").write_text('{"agenda.pdf": "rev1"}')
    (ws / "last-gathered").write_text("2026-06-04T00:00:00Z")
    store.publish("tls", str(ws), "v1")

    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"

    # The index files landed in the split index dir...
    idx_dir = tmp_path / "index" / "tls"
    assert (idx_dir / "embeddings.db").read_text() == "IDX"
    assert (idx_dir / "topics.json").read_text() == "{}"
    # ...but the corpus-root machinery stayed in the gather workspace, where
    # the embedding build and the next gather's writers expect to find it.
    assert (dest / "documents.json").read_text() == '{"draft-x": {"expires": "", "state": null}}'
    assert (dest / "materials.json").read_text() == '{"agenda.pdf": "rev1"}'
    assert (dest / "last-gathered").read_text() == "2026-06-04T00:00:00Z"
    assert not (idx_dir / "documents.json").exists()
    assert not (idx_dir / "last-gathered").exists()


def test_seed_workspace_split_index_no_op_when_version_carries_no_index_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version with no index files (e.g. an externally-sourced member)
    needs no index-dir swap at all -- staging and swapping index_dir for an
    unchanged copy of itself would be pure waste, and a new rename the old
    (pre-split) code never had to make, so a failure there could now roll
    back a seed that used to have nothing to roll back.

    Content-equality alone doesn't distinguish "never touched" from "staged
    and swapped back to an equivalent copy", so this spies on
    `stage_split_dir` directly and asserts it is never called -- the actual
    behavior this test exists to lock in."""
    from ietf_llm.store import cloud as cloud_mod

    calls = []
    real_stage_split_dir = cloud_mod.stage_split_dir
    monkeypatch.setattr(
        cloud_mod, "stage_split_dir",
        lambda *a, **k: calls.append(1) or real_stage_split_dir(*a, **k),
    )

    store, _ = _store(tmp_path)
    ws = tmp_path / "src"
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "d.txt").write_text("draft")
    store.publish("tls", str(ws), "v1")  # no embeddings.db in this version

    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    idx_dir = tmp_path / "index" / "tls"
    idx_dir.mkdir(parents=True)
    (idx_dir / "topics.json").write_text("{}")

    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"

    assert not calls, "stage_split_dir must not run when there's nothing to relocate"
    assert (idx_dir / "topics.json").read_text() == "{}"
    # No scratch/backup sibling was ever created for index_dir.
    assert sorted(p.name for p in idx_dir.parent.iterdir()) == ["tls"]


def test_seed_workspace_split_index_preserves_existing_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preservation loop must carry over a subdirectory under index_dir,
    not just files -- the surrounding comment already claims 'whatever
    index_dir already holds ... can't silently lose them', which only held
    for files before this fix."""
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "draft", "IDX"), "v1")

    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    idx_dir = tmp_path / "index" / "tls"
    (idx_dir / "subdir").mkdir(parents=True)
    (idx_dir / "subdir" / "nested.txt").write_text("nested")

    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"

    assert (idx_dir / "embeddings.db").read_text() == "IDX"
    assert (idx_dir / "subdir" / "nested.txt").read_text() == "nested"


def test_seed_workspace_no_published_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "ghost"
    assert store.seed_workspace("ghost", str(dest)) is None
    assert not dest.exists()


def test_seed_workspace_replaces_stale_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "v1draft", "IDX"), "v1")
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "tls"
    # A stale workspace from an older gather: a file absent in v1.
    (dest / "files" / "drafts").mkdir(parents=True)
    (dest / "files" / "drafts" / "old.txt").write_text("stale")
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "v1draft"
    assert not (dest / "files" / "drafts" / "old.txt").exists()


# --- the gather status record is per-host, not corpus content (issue #344)

_RUNNING = '{"corpus": "tls", "state": "running", "pid": 1}'


def test_publish_leaves_out_the_gather_status_record(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    ws = Path(_workspace(tmp_path, "ws", "hi"))
    (ws / "gather-status.json").write_text(_RUNNING)
    store.publish("tls", str(ws), version="v1")
    version = tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v1"
    assert "gather-status.json" not in (version / "manifest.json").read_text()
    assert not (version / "gather-status.json").exists()


def _publish_with_status(tmp_path: Path) -> CloudCorpusStore:
    """A store whose current version carries a `running` status record, as one
    published before the record was excluded does."""
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "draft", "IDX"), "v1")
    version = tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v1"
    (version / "gather-status.json").write_text(_RUNNING)
    manifest = json.loads((version / "manifest.json").read_text())
    manifest["files"].append("gather-status.json")
    (version / "manifest.json").write_text(json.dumps(manifest))
    return store


def test_seed_workspace_drops_a_published_status_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _publish_with_status(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "tls"
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "draft"
    assert not (dest / "gather-status.json").exists()


def test_seed_workspace_keeps_the_gathers_own_status_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _publish_with_status(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "tls"
    dest.mkdir(parents=True)
    own = '{"corpus": "tls", "state": "queued", "pid": 2}'
    (dest / "gather-status.json").write_text(own)
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (dest / "gather-status.json").read_text() == own


def test_seed_workspace_rolls_back_index_when_workspace_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index swaps in first, then the workspace (matching the exposure
    profile this method had before the index/root split existed: a reader
    could see a stale workspace paired with an already-updated index, never
    the reverse). If the *later* swap fails after the first one already
    landed, the first must be undone too — pairing v2's index with v1's
    content (or the reverse) is worse than the seed failing outright, since
    the gather that follows would build its incremental embed-skip decision
    from an index that doesn't describe the content it is judging (issue
    #224 follow-up)."""
    from ietf_llm import atomicio

    store, _ = _store(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    dest = tmp_path / "cache" / "tls"

    store.publish(
        "tls", _versioned_workspace(tmp_path, "w1", "v1draft", "IDX1"), "v1"
    )
    assert store.seed_workspace("tls", str(dest)) == "v1"  # establish real prior content
    prior_draft = (dest / "files" / "drafts" / "d.txt").read_text()
    prior_db = (tmp_path / "index" / "tls" / "embeddings.db").read_text()

    store.publish(
        "tls", _versioned_workspace(tmp_path, "w2", "v2draft", "IDX2"), "v2"
    )
    real_swap_dir = atomicio.swap_dir
    workspace_dir = str(dest)

    def _flaky_swap_dir(dest_path: str, new_tree: str) -> "Optional[str]":
        if dest_path == workspace_dir:
            raise OSError("simulated workspace swap failure")
        return real_swap_dir(dest_path, new_tree)

    # swap_dirs (called by seed_workspace) resolves `swap_dir` as a plain
    # global in atomicio's own namespace, so patching it there is what
    # actually affects the call, regardless of how store.cloud imported it.
    monkeypatch.setattr(atomicio, "swap_dir", _flaky_swap_dir)
    with pytest.raises(OSError):
        store.seed_workspace("tls", str(dest))

    # Rolled back to v1 on both sides — never v2's index paired with v1's
    # content (or the reverse).
    assert (dest / "files" / "drafts" / "d.txt").read_text() == prior_draft
    assert (tmp_path / "index" / "tls" / "embeddings.db").read_text() == prior_db


def test_seed_workspace_relocation_failure_leaves_dest_and_index_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure while relocating index files out of the freshly fetched
    version — before either directory swap happens — must leave the live
    workspace and index dir completely alone, not partially updated (issue
    #224 follow-up)."""
    store, _ = _store(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    dest = tmp_path / "cache" / "tls"

    store.publish(
        "tls", _versioned_workspace(tmp_path, "w1", "v1draft", "IDX1"), "v1"
    )
    assert store.seed_workspace("tls", str(dest)) == "v1"  # establish real prior content
    prior_draft = (dest / "files" / "drafts" / "d.txt").read_text()
    prior_db = (tmp_path / "index" / "tls" / "embeddings.db").read_text()

    store.publish(
        "tls", _versioned_workspace(tmp_path, "w2", "v2draft", "IDX2"), "v2"
    )
    real_move = shutil.move

    def _flaky_move(src: str, dst: str) -> str:
        if os.path.basename(src) == "embeddings.db":
            raise OSError("simulated relocation failure")
        return real_move(src, dst)

    monkeypatch.setattr("ietf_llm.store.cloud.shutil.move", _flaky_move)
    with pytest.raises(OSError):
        store.seed_workspace("tls", str(dest))

    assert (dest / "files" / "drafts" / "d.txt").read_text() == prior_draft
    assert (tmp_path / "index" / "tls" / "embeddings.db").read_text() == prior_db


# --- seed_workspace skips a version the workspace already holds (issue #543)


def _count_fetches(store: CloudCorpusStore, monkeypatch: pytest.MonkeyPatch) -> List[str]:
    fetched: List[str] = []
    real = store._blobs.materialise_prefix

    def counting(prefix: str, dest_dir: str) -> None:
        fetched.append(prefix)
        real(prefix, dest_dir)

    monkeypatch.setattr(store._blobs, "materialise_prefix", counting)
    return fetched


def _gather_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    return Path(_versioned_workspace(tmp_path / "cache", "tls", "draft", "IDX"))


def test_seed_skips_the_version_this_workspace_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    dest = _gather_workspace(tmp_path, monkeypatch)
    store.publish("tls", str(dest), "v1")
    fetched = _count_fetches(store, monkeypatch)
    assert store.seed_workspace("tls", str(dest)) is None
    assert fetched == []
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "draft"
    assert (dest / "embeddings.db").read_text() == "IDX"


def test_seed_skips_a_version_it_already_seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    store.publish("tls", _versioned_workspace(tmp_path, "src", "draft", "IDX"), "v1")
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "cache"))
    dest = tmp_path / "cache" / "tls"
    fetched = _count_fetches(store, monkeypatch)
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert store.seed_workspace("tls", str(dest)) is None
    assert len(fetched) == 1


def test_seed_fetches_once_the_pointer_has_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    dest = _gather_workspace(tmp_path, monkeypatch)
    store.publish("tls", str(dest), "v1")
    store.publish("tls", _versioned_workspace(tmp_path, "other", "newer", "IDX2"), "v2")
    assert store.seed_workspace("tls", str(dest)) == "v2"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "newer"


def test_seed_reads_the_pointer_past_the_resolve_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This host still has v1 cached as current when another host's v2 lands; a
    # gather must not build on v1 because of it.
    here, there, _ = _two_replicas(tmp_path, reader_ttl=100.0)
    dest = _gather_workspace(tmp_path, monkeypatch)
    here.publish("tls", str(dest), "v1")
    there.publish("tls", _versioned_workspace(tmp_path, "other", "newer", "IDX2"), "v2")
    assert here.resolve_current("tls") == "v1"
    assert here.seed_workspace("tls", str(dest)) == "v2"
    assert (dest / "files" / "drafts" / "d.txt").read_text() == "newer"
    _clear_resolve_cache()


@pytest.mark.parametrize("change", ["edit", "remove", "add"])
def test_seed_fetches_a_workspace_changed_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # What a gather that failed after changing the workspace leaves behind.
    store, _ = _store(tmp_path)
    dest = _gather_workspace(tmp_path, monkeypatch)
    store.publish("tls", str(dest), "v1")
    draft = dest / "files" / "drafts" / "d.txt"
    extra = dest / "files" / "drafts" / "extra.txt"
    if change == "edit":
        draft.write_text("DRAFT")  # same size: only the mtime tells
        stat = draft.stat()
        os.utime(draft, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    elif change == "remove":
        draft.unlink()
    else:
        extra.write_text("x")
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert draft.read_text() == "draft"
    assert not extra.exists()


def test_seed_fetches_when_the_split_index_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    dest = tmp_path / "cache" / "tls"
    (dest / "files").mkdir(parents=True)
    (dest / "files" / "a.md").write_text("a")
    index = tmp_path / "index" / "tls"
    index.mkdir(parents=True)
    (index / "embeddings.db").write_text("IDX")
    extra = {"embeddings.db": str(index / "embeddings.db")}
    store.publish("tls", str(dest), "v1", extra_files=extra)
    assert store.seed_workspace("tls", str(dest)) is None

    (index / "embeddings.db").write_text("IDX-rebuilt")
    assert store.seed_workspace("tls", str(dest)) == "v1"
    assert (index / "embeddings.db").read_text() == "IDX"


def test_the_workspace_record_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    dest = _gather_workspace(tmp_path, monkeypatch)
    store.publish("tls", str(dest), "v1")
    store.publish("tls", str(dest), "v2")
    version = tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v2"
    files = json.loads((version / "manifest.json").read_text())["files"]
    assert files == ["embeddings.db", "files/drafts/d.txt"]


# --- read-path access marker + gather time (cloud backend) ----------------


def test_cloud_record_access_round_trips_via_control_plane(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    store, control = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "ws", "hello"))
    assert store.last_accessed("tls") is None
    store.record_access("tls")
    # It landed under the corpus's control-plane access key.
    assert control.get_access("tls") is not None
    when = store.last_accessed("tls")
    assert when is not None
    assert abs((datetime.now(timezone.utc) - when).total_seconds()) < 60


def test_cloud_gathered_at_parses_version_timestamp(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    ws = _workspace(tmp_path, "ws", "hello")
    # A real (_new_version) token, so gathered_at exercises the actual format.
    version = store.publish("tls", ws)
    when = store.gathered_at("tls")
    assert when is not None
    assert when.strftime("%Y%m%dT%H%M%SZ") == version.split("-", 1)[0]


def test_cloud_gathered_at_none_for_absent_corpus(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    assert store.gathered_at("ghost") is None


# --- a pointer flip that landed but reads as lost (issue #424) -------------


@pytest.fixture
def s3_pointer_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Tuple[CloudCorpusStore, KvControlPlane, List[int]]]:
    """A cloud store over moto whose pointer PutObject is re-sent once by
    botocore after moto has applied it, as after a lost reply: the identical
    conditional request meets its own already-updated object and gets a 412.
    The list records each attempt number seen for the pointer key."""
    for var, value in (
        ("AWS_ACCESS_KEY_ID", "testing"),
        ("AWS_SECRET_ACCESS_KEY", "testing"),
        ("AWS_DEFAULT_REGION", "us-east-1"),
    ):
        monkeypatch.setenv(var, value)
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        bucket = S3Bucket("s3://test-bucket/p")
        seen: List[int] = []

        def resend_first_pointer_attempt(
            request_dict: Dict[str, Any], attempts: int = 0, **kw: object
        ) -> Optional[int]:
            if not str(request_dict["url"]).endswith("/pointer"):
                return None
            seen.append(attempts)
            return 0 if attempts == 1 else None

        bucket.client.meta.events.register(
            "needs-retry.s3.PutObject", resend_first_pointer_attempt
        )
        control = KvControlPlane(S3KvStore(bucket))
        store = CloudCorpusStore(control, S3BlobStore(bucket), str(tmp_path / "scratch"))
        yield store, control, seen


def test_first_flip_retried_after_it_landed_is_a_successful_publish(
    tmp_path: Path, s3_pointer_retry: Tuple[CloudCorpusStore, KvControlPlane, List[int]]
) -> None:
    """The create-only flip (`If-None-Match: *`)."""
    store, control, seen = s3_pointer_retry
    version = store.publish("tls", _workspace(tmp_path, "w1", "one"))
    assert seen == [1, 2]
    assert control.resolve_current("tls") == version
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "one"


def test_cas_flip_retried_after_it_landed_is_a_successful_publish(
    tmp_path: Path, s3_pointer_retry: Tuple[CloudCorpusStore, KvControlPlane, List[int]]
) -> None:
    """The compare-and-swap flip (`If-Match: <etag>`), under a held lease."""
    store, control, seen = s3_pointer_retry
    assert control.acquire_lease("tls", "A", ttl=3600.0)
    store.publish("tls", _workspace(tmp_path, "w1", "one"), version="v1", lease_owner="A")
    seen.clear()
    assert store.publish("tls", _workspace(tmp_path, "w2", "two"), version="v2", lease_owner="A") == "v2"
    assert seen == [1, 2]
    assert control.resolve_current("tls") == "v2"
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "two"


# --- scratch reaper vs a version another process is reading (#426) -----------

_HOLDER = """
import sys
from ietf_llm.store import corpus
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore

bucket, scratch = sys.argv[1:3]
store = CloudCorpusStore(
    KvControlPlane(InMemoryKvStore()), FileBlobStore(bucket), scratch,
    cache_key="holder",
)
corpus.get_corpus_store = lambda: store
# A pinned read of v1, stalled mid-call until the parent says go.
with corpus.pin_corpus_version("tls", "v1"):
    root = store.local_corpus_dir("tls")
    print("ready", flush=True)
    sys.stdin.readline()
    with open(root + "/files/digests/index.md") as handle:
        print("read", handle.read(), flush=True)
"""


def _spawn_holder(tmp_path: Path) -> "subprocess.Popen[str]":
    return subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(tmp_path / "bucket"), str(tmp_path / "scratch")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


def _posix_only() -> pytest.MarkDecorator:
    return pytest.mark.skipif(sys.platform == "win32", reason="needs flock")


def _two_versions(tmp_path: Path) -> CloudCorpusStore:
    _clear_resolve_cache()
    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
        cache_key="reaper-xproc",
    )
    store.publish("tls", _workspace(tmp_path, "w1", "first"), version="v1")
    store.publish("tls", _workspace(tmp_path, "w2", "second"), version="v2")
    _clear_resolve_cache()
    return store


@_posix_only()
def test_reaper_keeps_a_version_another_process_has_pinned(tmp_path: Path) -> None:
    store = _two_versions(tmp_path)
    v1, lock = tmp_path / "scratch" / "tls" / "v1", tmp_path / "scratch" / "tls" / ".v1.use"
    holder = _spawn_holder(tmp_path)
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline() == "ready\n"

        # Materialising v2 reaps every other scratch version it can.
        assert store.local_cache_dir("tls") is not None
        assert v1.is_dir()

        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.stdout.readline() == "read first\n"
    finally:
        # No assert here: it would replace the failure that got us here.
        if holder.stdin is not None:
            holder.stdin.close()
        try:
            holder.wait(timeout=60)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait()
    assert holder.returncode == 0

    # Once the holder has exited nothing pins v1: the next reap takes it and its lock.
    store._reap_scratch("tls", "v2")
    assert not v1.exists()
    assert not lock.exists()
    assert (tmp_path / "scratch" / "tls" / "v2").is_dir()


@_posix_only()
def test_reaper_is_not_blocked_by_a_pinning_process_that_died(tmp_path: Path) -> None:
    store = _two_versions(tmp_path)
    holder = _spawn_holder(tmp_path)
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "ready\n"
        store.local_cache_dir("tls")
        assert (tmp_path / "scratch" / "tls" / "v1").is_dir()
    finally:
        holder.kill()
        holder.wait(timeout=60)

    store._reap_scratch("tls", "v2")
    assert not (tmp_path / "scratch" / "tls" / "v1").exists()


@_posix_only()
def test_hold_version_blocks_the_reaper_without_the_in_process_registry(
    tmp_path: Path,
) -> None:
    # Only the flock is in play here: `hold_version` does not touch the
    # per-process pin registry that `pin_corpus_version` also feeds.
    store = _two_versions(tmp_path)
    store.local_cache_dir("tls")
    store._staged_root("tls", "v1")
    v1 = tmp_path / "scratch" / "tls" / "v1"
    with store.hold_version("tls", "v1"):
        store._reap_scratch("tls", "v2")
        assert v1.is_dir()
    store._reap_scratch("tls", "v2")
    assert not v1.exists()


@_posix_only()
def test_reaper_removes_an_unheld_lock_file_with_no_staged_version(
    tmp_path: Path,
) -> None:
    store = _two_versions(tmp_path)
    store.local_cache_dir("tls")  # stages v2
    with store.hold_version("tls", "v1"):  # pinned, never staged
        lock = tmp_path / "scratch" / "tls" / ".v1.use"
        store._reap_scratch("tls", "v2")
        assert lock.exists()
    store._reap_scratch("tls", "v2")
    assert not lock.exists()


@pytest.fixture
def flock_refused(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """flock raises ENOLCK (NFS without a lock manager); the log lines the cloud
    store emits are collected. The warn-once flag is reset for the test."""
    import errno

    from ietf_llm import atomicio
    from ietf_llm.store import cloud

    def refuse(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    lines: List[str] = []
    monkeypatch.setattr(atomicio._fcntl, "flock", refuse)
    monkeypatch.setattr(cloud, "_FLOCK_WARNED", False)
    monkeypatch.setattr(cloud, "log", lambda message, *a, **k: lines.append(message))
    return lines


@_posix_only()
def test_refused_flock_warns_once_leaves_no_lock_file_and_still_reaps(
    tmp_path: Path, flock_refused: List[str]
) -> None:
    store = _two_versions(tmp_path)
    store._staged_root("tls", "v1")
    for _ in range(3):
        with store.hold_version("tls", "v1"):
            pass
    assert len(flock_refused) == 1
    assert "cross-process version pinning unavailable" in flock_refused[0]

    store.local_cache_dir("tls")  # stages v2 and reaps with the previous rules
    scratch = tmp_path / "scratch" / "tls"
    assert not (scratch / "v1").exists()
    assert sorted(p.name for p in scratch.iterdir()) == ["v2"]
    assert len(flock_refused) == 1


@_posix_only()
def test_refused_flock_still_honours_in_process_pins(
    tmp_path: Path, flock_refused: List[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _two_versions(tmp_path)
    store._staged_root("tls", "v1")
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: store)
    with pin_corpus_version("tls", "v1"):
        store._reap_scratch("tls", "v2")
        assert (tmp_path / "scratch" / "tls" / "v1").is_dir()


@_posix_only()
def test_shared_lock_gives_up_on_a_file_that_keeps_being_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import atomicio

    tries: List[int] = []

    def replaced(fd: int, path: str) -> bool:
        tries.append(fd)
        return False

    monkeypatch.setattr(atomicio, "_same_file", replaced)
    with pytest.raises(atomicio.FlockUnavailable):
        with atomicio.shared_lock(str(tmp_path / ".v1.use")):
            raise AssertionError("body must not run")
    assert len(tries) == 10


# --- scratch reaper vs `.tmp.` staging dirs (issue #430) ---------------------


def _a_day_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the reaper see every staging dir as old: a directory's ctime cannot
    be backdated, so move the clock the age test reads instead."""
    import time
    import types

    from ietf_llm import atomicio

    real = time.time
    monkeypatch.setattr(
        atomicio, "time", types.SimpleNamespace(time=lambda: real() + 86400.0)
    )


def _scratch_with_published_version(tmp_path: Path) -> Tuple[CloudCorpusStore, Path]:
    store, _ = _store(tmp_path)
    store.publish("tls", _workspace(tmp_path, "ws", "one"), version="v1")
    store.local_cache_dir("tls")
    return store, tmp_path / "scratch" / "tls"


def test_reap_removes_an_abandoned_tmp_staging_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scratch = _scratch_with_published_version(tmp_path)
    leaked = scratch / "v0.tmp.deadbeef"
    (leaked / "files").mkdir(parents=True)
    (leaked / "files" / "big.db").write_bytes(b"x" * 100)
    odd = scratch / "v0.tmp.notours"  # not a name `_materialise_version` makes
    odd.mkdir()
    _a_day_later(monkeypatch)
    store._reap_scratch("tls", "v1")
    assert not leaked.exists()
    assert odd.exists() and (scratch / "v1").is_dir()


def test_reap_keeps_a_young_tmp_staging_dir(tmp_path: Path) -> None:
    store, scratch = _scratch_with_published_version(tmp_path)
    fresh = scratch / "v0.tmp.deadbeef"
    fresh.mkdir()
    store._reap_scratch("tls", "v1")
    assert fresh.is_dir()


_FETCHING_CHILD = """
import os, sys, time
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore

bucket, scratch, ready, go = sys.argv[1:5]
deadline = time.time() + 60  # bounded, so a killed pytest cannot strand this child

class SlowBlobs(FileBlobStore):
    def materialise_prefix(self, prefix, dest_dir):
        super().materialise_prefix(prefix, dest_dir)
        open(ready, "w").write("1")  # mid-download: the staging dir is in use
        while not os.path.exists(go) and time.time() < deadline:
            time.sleep(0.02)

store = CloudCorpusStore(KvControlPlane(InMemoryKvStore()), SlowBlobs(bucket), scratch)
store._materialise_version("tls", "v1", os.path.join(scratch, "tls", "v1"))
"""


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_reap_never_removes_a_tmp_dir_a_live_process_is_fetching_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal
    import subprocess
    import sys
    import time

    store, scratch = _scratch_with_published_version(tmp_path)
    shutil.rmtree(scratch / "v1")
    ready, go = tmp_path / "ready", tmp_path / "go"
    child = subprocess.Popen(
        [sys.executable, "-c", _FETCHING_CHILD, str(tmp_path / "bucket"),
         str(tmp_path / "scratch"), str(ready), str(go)]
    )
    try:
        deadline = time.time() + 30
        while not ready.exists():
            assert child.poll() is None and time.time() < deadline
            time.sleep(0.02)
        (staging,) = scratch.glob("v1.tmp.*")
        _a_day_later(monkeypatch)
        store._reap_scratch("tls", "v9")
        assert staging.is_dir(), "reaped a staging dir a live process holds"
        child.send_signal(signal.SIGKILL)  # dies without unwinding
        child.wait(timeout=30)
        store._reap_scratch("tls", "v9")
        assert not staging.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_a_read_timed_out_on_staging_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A cold read stages the whole version; when that outlasts the deadline the
    # message must name the fetch, not the embedding model or a gather (#546).
    import threading

    import anyio

    from ietf_llm.mcp.offload import offload_tool

    release = threading.Event()
    fetches: List[str] = []

    class SlowBlobs(FileBlobStore):
        def materialise_prefix(self, prefix: str, dest_dir: str) -> None:
            fetches.append(prefix)
            release.wait(10)
            super().materialise_prefix(prefix, dest_dir)

    control = KvControlPlane(InMemoryKvStore())
    store = CloudCorpusStore(control, SlowBlobs(str(tmp_path / "bucket")), str(tmp_path / "scratch"))
    store.publish("tls", _workspace(tmp_path, "ws", "hello"), version="v1")
    shutil.rmtree(tmp_path / "scratch" / "tls" / "v1", ignore_errors=True)
    fetches.clear()
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "0.2")

    def read() -> str:
        return store.local_cache_dir("tls") or ""

    async def one(out: List[str]) -> None:
        out.append(await offload_tool(read))

    async def both() -> List[str]:
        # One call stages; the other waits on that stage rather than fetching.
        out: List[str] = []
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, out)
            tg.start_soon(one, out)
        return out

    try:
        messages = anyio.run(both)
    finally:
        release.set()
    assert len(messages) == 2
    for message in messages:
        assert "still fetching 'tls' from the corpus store" in message
        assert "retry shortly" in message
        assert "embedding model" not in message
    # The abandoned fetch finishes, and the retry reads it without fetching again.
    cache = store.local_cache_dir("tls")
    assert cache is not None and (Path(cache) / "digests" / "index.md").read_text() == "hello"
    assert len(fetches) == 1

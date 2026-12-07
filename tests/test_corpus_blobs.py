"""Tests for the file:// blob store beyond the shared contract in
`test_store_contracts.py`."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ietf_llm.store.blobs import FileBlobStore, parallel_each


def test_put_leaves_no_tmp_file(tmp_path: Path) -> None:
    base = tmp_path / "bucket"
    store = FileBlobStore(str(base))
    store.put("tls/v1/a.md", b"x")
    src = tmp_path / "src.bin"
    src.write_bytes(b"y")
    store.put_file("tls/v1/b.bin", str(src))
    assert [p.name for p in base.rglob("*.tmp")] == []


def test_delete_removes_only_that_key(tmp_path: Path) -> None:
    store = FileBlobStore(str(tmp_path / "bucket"))
    store.put("tls/v1/manifest.json", b"m")
    store.put("tls/v1/manifest.json.bak", b"b")
    store.put("tls/v1/a.md", b"a")
    store.delete("tls/v1/manifest.json")
    store.delete("tls/v1/manifest.json")  # already gone: a no-op
    assert store.list_prefix("tls/v1/") == ["tls/v1/a.md", "tls/v1/manifest.json.bak"]


def test_parallel_each_applies_to_every_item(monkeypatch: pytest.MonkeyPatch) -> None:
    # Force the concurrent path (>1 worker, >1 item) and confirm every item is
    # processed exactly once.
    monkeypatch.setenv("IETF_LLM_S3_CONCURRENCY", "4")
    seen: set[int] = set()
    lock = threading.Lock()

    def _record(item: int) -> None:
        with lock:
            seen.add(item)

    parallel_each(_record, list(range(20)))
    assert seen == set(range(20))


def test_parallel_each_reraises_first_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The publish/materialise safety property: any worker failure propagates,
    # so a partial upload never lets the pointer flip.
    monkeypatch.setenv("IETF_LLM_S3_CONCURRENCY", "4")

    def _boom(item: int) -> None:
        if item == 7:
            raise RuntimeError("blob lost")

    with pytest.raises(RuntimeError, match="blob lost"):
        parallel_each(_boom, list(range(20)))


def test_parallel_each_serial_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_S3_CONCURRENCY", "1")
    order: list[int] = []
    parallel_each(order.append, [3, 1, 2])
    assert order == [3, 1, 2]  # serial preserves submission order


@pytest.mark.parametrize(
    "key", ["x/../../escaped.txt", "x//abs/escaped.txt", "/abs/escaped.txt", "x/./y"]
)
def test_hostile_keys_never_reach_the_disk(tmp_path: Path, key: str) -> None:
    # The same keys the S3 materialiser refuses are refused on write here, so a
    # file store can never hold one for `materialise_prefix` to copy out.
    store = FileBlobStore(str(tmp_path / "bucket"))
    with pytest.raises(ValueError):
        store.put(key, b"x")
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []

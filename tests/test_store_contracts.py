"""One contract for each store plane, run over the test double and over S3 (moto).

`KvStore` (`InMemoryKvStore`, `S3KvStore`) and `BlobStore` (`FileBlobStore`,
`S3BlobStore`) are the two interfaces the cloud backend sits on, and most cloud tests
run on the doubles. A behaviour the doubles do not share with S3 lets a bug pass
every double-backed test, so what both must do lives here, and each place they
legitimately differ is pinned on both sides.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Callable, Iterator, List

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from ietf_llm.store.blobs import BlobStore, FileBlobStore
from ietf_llm.store.blobs_s3 import S3BlobStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import ABSENT, InMemoryKvStore, KvStore
from ietf_llm.store.kv_s3 import S3KvStore
from ietf_llm.store.s3 import S3Bucket


@pytest.fixture
def moto_bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        yield


@pytest.fixture(params=["memory", "s3"])
def backend_kv(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def kv(backend_kv: str, request: pytest.FixtureRequest) -> KvStore:
    if backend_kv == "memory":
        return InMemoryKvStore()
    request.getfixturevalue("moto_bucket")
    return S3KvStore(S3Bucket("s3://test-bucket/ctl"))


@pytest.fixture(params=["file", "s3"])
def backend_blobs(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def blobs(
    backend_blobs: str, request: pytest.FixtureRequest, tmp_path: Path
) -> BlobStore:
    if backend_blobs == "file":
        return FileBlobStore(str(tmp_path / "bucket"))
    request.getfixturevalue("moto_bucket")
    return S3BlobStore("s3://test-bucket/base")


def _etag(value: bytes) -> str:
    return f'"{hashlib.md5(value, usedforsecurity=False).hexdigest()}"'


# --- KvStore -----------------------------------------------------------------


def test_kv_put_get_absent(kv: KvStore) -> None:
    assert kv.get("a/b") is None
    token = kv.put("a/b", b"hello")
    assert token is not None
    assert kv.get("a/b") == (b"hello", token)


def test_kv_token_is_the_quoted_md5_of_the_value(kv: KvStore) -> None:
    # What S3 returns as an ETag; the double has to hand out the same kind of
    # token or a test cannot tell a content-derived token from a counter.
    assert kv.put("k", b"hello") == _etag(b"hello")


def test_kv_create_only(kv: KvStore) -> None:
    assert kv.put("k", b"1", expect=ABSENT) is not None
    assert kv.put("k", b"2", expect=ABSENT) is None
    record = kv.get("k")
    assert record is not None and record[0] == b"1"


def test_kv_cas_success_and_loss(kv: KvStore) -> None:
    t1 = kv.put("k", b"1")
    assert t1 is not None
    assert kv.put("k", b"2", expect='"stale"') is None
    t2 = kv.put("k", b"2", expect=t1)
    assert t2 is not None and t2 != t1
    assert kv.put("k", b"3", expect=t1) is None
    assert kv.get("k") == (b"2", t2)


def test_kv_cas_on_a_deleted_key_differs(kv: KvStore, backend_kv: str) -> None:
    # S3 answers If-Match on a missing key with 404 NoSuchKey, which S3KvStore
    # passes through; the in-memory double reports a lost CAS instead.
    token = kv.put("k", b"1")
    kv.delete("k")
    if backend_kv == "memory":
        assert kv.put("k", b"2", expect=token) is None
    else:
        with pytest.raises(ClientError) as err:
            kv.put("k", b"2", expect=token)
        assert err.value.response["Error"]["Code"] == "NoSuchKey"
    assert kv.get("k") is None


def test_kv_aba_reuses_the_token(kv: KvStore) -> None:
    # The token follows the content, so a value that goes A, B, A is back at its
    # first token and a CAS holding that token from two writes ago still wins.
    ta = kv.put("k", b"A")
    assert ta is not None
    tb = kv.put("k", b"B")
    assert tb is not None and tb != ta
    assert kv.put("k", b"A") == ta
    assert kv.put("k", b"C", expect=ta) is not None
    assert kv.get("k") is not None and kv.get("k")[0] == b"C"  # type: ignore[index]


def test_kv_identical_rewrite_keeps_the_token(kv: KvStore) -> None:
    t1 = kv.put("k", b"same")
    assert kv.put("k", b"same") == t1
    assert kv.put("k", b"next", expect=t1) is not None


def test_kv_delete_is_idempotent_and_clears_create_only(kv: KvStore) -> None:
    kv.put("k", b"1")
    kv.delete("k")
    assert kv.get("k") is None
    kv.delete("k")
    assert kv.put("k", b"2", expect=ABSENT) is not None


def test_kv_list_children_one_level(kv: KvStore) -> None:
    kv.put("corpora/tls/pointer", b"v1")
    kv.put("corpora/tls/versions/v1/a", b"x")
    kv.put("corpora/httpbis/pointer", b"v9")
    kv.put("corpora/stray", b"y")
    kv.put("fleet/slots", b"{}")
    assert kv.list_children("corpora/") == ["httpbis", "stray", "tls"]
    assert kv.list_children("corpora/tls/") == ["pointer", "versions"]
    assert kv.list_children("nope/") == []


def test_kv_list_children_past_one_page(kv: KvStore) -> None:
    # S3 returns at most 1000 keys a page.
    for i in range(1001):
        kv.put(f"many/k{i:04d}", b"x")
    assert kv.list_children("many/") == [f"k{i:04d}" for i in range(1001)]


def test_kv_passes_the_conditional_write_self_test(kv: KvStore) -> None:
    assert KvControlPlane(kv).conditional_write_problems() == []
    assert kv.list_children("doctor/") == []


def _race(workers: int, attempt: Callable[[int], object]) -> List[object]:
    start = threading.Barrier(workers)
    results: List[object] = [None] * workers

    def _run(index: int) -> None:
        start.wait()
        results[index] = attempt(index)

    threads = [threading.Thread(target=_run, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_kv_create_only_race_has_one_winner(kv: KvStore) -> None:
    results = _race(8, lambda i: kv.put("k", f"w{i}".encode(), expect=ABSENT))
    assert sum(r is not None for r in results) == 1


def test_kv_cas_race_has_one_winner(kv: KvStore) -> None:
    token = kv.put("k", b"base")
    results = _race(8, lambda i: kv.put("k", f"w{i}".encode(), expect=token))
    assert sum(r is not None for r in results) == 1


# --- BlobStore ---------------------------------------------------------------


def test_blob_put_get_exists(blobs: BlobStore) -> None:
    assert blobs.exists("tls/v1/a.md") is False
    blobs.put("tls/v1/a.md", b"hello")
    assert blobs.exists("tls/v1/a.md") is True
    assert blobs.get("tls/v1/a.md") == b"hello"
    blobs.put("tls/v1/a.md", b"again")
    assert blobs.get("tls/v1/a.md") == b"again"


def test_blob_get_absent_raises_file_not_found(blobs: BlobStore) -> None:
    with pytest.raises(FileNotFoundError):
        blobs.get("tls/v1/ghost.md")


def test_blob_put_file_and_get_file(blobs: BlobStore, tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    blobs.put_file("a/b.bin", str(src))
    assert blobs.get("a/b.bin") == b"payload"
    dest = tmp_path / "dest.bin"
    blobs.get_file("a/b.bin", str(dest))
    assert dest.read_bytes() == b"payload"


def test_blob_missing_files_raise_file_not_found(
    blobs: BlobStore, tmp_path: Path
) -> None:
    with pytest.raises(FileNotFoundError):
        blobs.put_file("k.md", str(tmp_path / "nope"))
    with pytest.raises(FileNotFoundError):
        blobs.get_file("absent.md", str(tmp_path / "out"))


@pytest.mark.parametrize("bad", ["/abs", "a/../b", "", "a/./b", "a//b"])
def test_blob_unsafe_keys_rejected(blobs: BlobStore, bad: str) -> None:
    with pytest.raises(ValueError):
        blobs.put(bad, b"x")
    with pytest.raises(ValueError):
        blobs.get(bad)
    with pytest.raises(ValueError):
        blobs.exists(bad)


def test_blob_delete_removes_one_object(blobs: BlobStore) -> None:
    blobs.put("tls/v1/manifest.json", b"1")
    blobs.put("tls/v1/manifest.json.bak", b"2")
    blobs.put("tls/v1/other.md", b"4")
    blobs.delete("tls/v1/manifest.json")
    assert blobs.exists("tls/v1/manifest.json") is False
    assert blobs.list_prefix("tls/v1/") == ["tls/v1/manifest.json.bak", "tls/v1/other.md"]


def test_blob_delete_absent_is_a_noop(blobs: BlobStore) -> None:
    blobs.put("tls/v1/a.md", b"1")
    blobs.delete("tls/v1/ghost.md")
    blobs.delete("tls/v1/ghost.md")
    assert blobs.list_prefix("") == ["tls/v1/a.md"]


@pytest.mark.parametrize("bad", ["/abs", "a/../b", "", "a/./b", "a//b"])
def test_blob_delete_rejects_unsafe_keys(blobs: BlobStore, bad: str) -> None:
    with pytest.raises(ValueError):
        blobs.delete(bad)


def _seed(blobs: BlobStore) -> None:
    # `tls/v10` and `tls/v1x` share the string prefix `tls/v1` but are not under
    # the directory `tls/v1/`.
    blobs.put("tls/v1/a.md", b"1")
    blobs.put("tls/v1/sub/b.md", b"2")
    blobs.put("tls/v10/c.md", b"3")
    blobs.put("tls/v1x", b"4")
    blobs.put("tls/v2/d.md", b"5")


def test_blob_list_prefix_is_directory_shaped(blobs: BlobStore) -> None:
    _seed(blobs)
    assert blobs.list_prefix("tls/v1/") == ["tls/v1/a.md", "tls/v1/sub/b.md"]
    assert blobs.list_prefix("tls/v10/") == ["tls/v10/c.md"]
    assert blobs.list_prefix("nope/") == []


def test_blob_list_prefix_empty_lists_everything(blobs: BlobStore) -> None:
    assert blobs.list_prefix("") == []
    _seed(blobs)
    assert blobs.list_prefix("") == [
        "tls/v1/a.md",
        "tls/v1/sub/b.md",
        "tls/v10/c.md",
        "tls/v1x",
        "tls/v2/d.md",
    ]


def test_blob_list_prefix_past_one_page(blobs: BlobStore) -> None:
    for i in range(1001):
        blobs.put(f"tls/v1/f{i:04d}.md", b"x")
    assert blobs.list_prefix("tls/v1/") == [f"tls/v1/f{i:04d}.md" for i in range(1001)]


def test_blob_list_children_one_level(blobs: BlobStore) -> None:
    blobs.put("corpora/tls/versions/v1/files/a.md", b"x")
    blobs.put("corpora/tls/versions/v1/manifest.json", b"{}")
    blobs.put("corpora/tls/versions/v2/files/b/c.md", b"x")
    blobs.put("corpora/tls/versions/stray", b"y")
    blobs.put("corpora/tlsx/versions/v9/a.md", b"x")
    assert blobs.list_children("corpora/tls/versions/") == ["stray", "v1", "v2"]
    assert blobs.list_children("corpora/tls/versions/v1/") == ["files", "manifest.json"]
    assert blobs.list_children("nope/") == []
    blobs.delete_prefix("corpora/tls/versions/v2/")
    assert blobs.list_children("corpora/tls/versions/") == ["stray", "v1"]
    with pytest.raises(ValueError):
        blobs.list_children("corpora/tls")
    with pytest.raises(ValueError):
        blobs.list_children("")


def test_blob_list_children_past_one_page(blobs: BlobStore) -> None:
    for i in range(1001):
        blobs.put(f"tls/v{i:04d}/m.json", b"x")
    assert blobs.list_children("tls/") == [f"v{i:04d}" for i in range(1001)]


@pytest.mark.parametrize("prefix", ["tls/v1", "tls", "/", "../", "/abs/", "a//b/"])
def test_blob_prefix_must_be_a_safe_directory(blobs: BlobStore, prefix: str) -> None:
    # Without the trailing slash S3 matches a raw string prefix (`tls/v1` also
    # reaches `tls/v10/`) and the file store a directory, so the call is refused
    # rather than left to mean different things.
    _seed(blobs)
    with pytest.raises(ValueError):
        blobs.list_prefix(prefix)
    with pytest.raises(ValueError):
        blobs.delete_prefix(prefix)
    with pytest.raises(ValueError):
        blobs.materialise_prefix(prefix, "unused")
    assert len(blobs.list_prefix("")) == 5


def test_blob_delete_and_materialise_refuse_the_whole_store(blobs: BlobStore) -> None:
    _seed(blobs)
    with pytest.raises(ValueError):
        blobs.delete_prefix("")
    with pytest.raises(ValueError):
        blobs.materialise_prefix("", "unused")
    assert len(blobs.list_prefix("")) == 5


def test_blob_delete_prefix_spares_lookalikes(blobs: BlobStore) -> None:
    _seed(blobs)
    blobs.delete_prefix("tls/v1/")
    assert blobs.list_prefix("") == ["tls/v10/c.md", "tls/v1x", "tls/v2/d.md"]
    assert blobs.exists("tls/v1/a.md") is False


def test_blob_delete_prefix_absent_is_a_noop(blobs: BlobStore) -> None:
    _seed(blobs)
    blobs.delete_prefix("tls/ghost/")
    assert len(blobs.list_prefix("")) == 5


def test_blob_delete_prefix_past_one_batch(blobs: BlobStore) -> None:
    # DeleteObjects takes at most 1000 keys a request.
    for i in range(1001):
        blobs.put(f"tls/v1/f{i:04d}.md", b"x")
    blobs.put("tls/v2/keep.md", b"y")
    blobs.delete_prefix("tls/v1/")
    assert blobs.list_prefix("") == ["tls/v2/keep.md"]


def test_blob_materialise_prefix_strips_the_prefix(
    blobs: BlobStore, tmp_path: Path
) -> None:
    blobs.put("tls/v1/files/digests/index.md", b"idx")
    blobs.put("tls/v1/files/group.md", b"grp")
    blobs.put("tls/v1/files-other/x.md", b"no")
    blobs.put("tls/v1/embeddings.db", b"no")
    dest = tmp_path / "scratch"
    blobs.materialise_prefix("tls/v1/files/", str(dest))
    found = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    assert found == ["digests/index.md", "group.md"]
    assert (dest / "digests" / "index.md").read_bytes() == b"idx"


def test_blob_materialise_absent_prefix_creates_nothing(
    blobs: BlobStore, tmp_path: Path
) -> None:
    dest = tmp_path / "scratch"
    blobs.materialise_prefix("tls/ghost/", str(dest))
    assert not dest.exists()


def test_blob_object_and_directory_with_one_name(
    blobs: BlobStore, backend_blobs: str
) -> None:
    # S3 keys are flat, so `a/b` and `a/b/c` coexist. A file tree cannot hold a
    # file and a directory under one name; the file store refuses, in either
    # order. Nothing in `ietf_llm/` writes both.
    if backend_blobs == "s3":
        blobs.put("a/b", b"object")
        blobs.put("a/b/c", b"child")
        assert blobs.get("a/b") == b"object"
        assert blobs.list_prefix("a/") == ["a/b", "a/b/c"]
        return
    blobs.put("a/b", b"object")
    with pytest.raises(OSError):
        blobs.put("a/b/c", b"child")
    blobs.put("x/y/c", b"child")
    with pytest.raises(OSError):
        blobs.put("x/y", b"object")
    assert blobs.get("a/b") == b"object"
    assert blobs.get("x/y/c") == b"child"

"""Tests for the S3-compatible blob store, run against moto's in-process S3."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator

import boto3
import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from moto import mock_aws

from ietf_llm.store.blobs import BlobDeleteError
from ietf_llm.store.blobs_s3 import S3AuthError, S3BlobStore


@pytest.fixture
def s3_bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        yield


def test_put_get_exists(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    assert store.exists("tls/v1/a.md") is False
    store.put("tls/v1/a.md", b"hello")
    assert store.exists("tls/v1/a.md") is True
    assert store.get("tls/v1/a.md") == b"hello"


def test_list_prefix(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/a.md", b"1")
    store.put("tls/v1/sub/b.md", b"2")
    store.put("tls/v2/c.md", b"3")
    assert store.list_prefix("tls/v1") == ["tls/v1/a.md", "tls/v1/sub/b.md"]
    assert store.list_prefix("nope") == []


def test_materialise_prefix(s3_bucket: None, tmp_path: Path) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/files/digests/index.md", b"idx")
    store.put("tls/v1/files/group.md", b"grp")
    dest = tmp_path / "scratch"
    store.materialise_prefix("tls/v1/files/", str(dest))
    assert (dest / "digests" / "index.md").read_bytes() == b"idx"
    assert (dest / "group.md").read_bytes() == b"grp"


def test_delete_removes_only_that_key(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/manifest.json", b"m")
    store.put("tls/v1/manifest.json.bak", b"b")
    store.delete("tls/v1/manifest.json")
    store.delete("tls/v1/manifest.json")  # already gone: a no-op
    assert store.list_prefix("tls/v1") == ["tls/v1/manifest.json.bak"]


def test_delete_prefix(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/a.md", b"1")
    store.put("tls/v1/sub/b.md", b"2")
    store.put("tls/v2/c.md", b"3")
    store.delete_prefix("tls/v1/")
    assert store.list_prefix("tls/v1") == []
    assert store.exists("tls/v1/a.md") is False
    assert store.exists("tls/v2/c.md") is True


def test_delete_raises_blob_delete_error_when_refused(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/a.md", b"1")

    def _denied(**_kwargs: Any) -> Dict[str, Any]:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DeleteObject"
        )

    store._s3.delete_object = _denied  # type: ignore[method-assign]
    with pytest.raises(BlobDeleteError, match=r"tls/v1/a\.md"):
        store.delete("tls/v1/a.md")


def test_delete_prefix_raises_on_per_key_errors(s3_bucket: None) -> None:
    # DeleteObjects answers 200 with an `Errors` list when individual deletes are
    # refused (a policy without s3:DeleteObject, an object lock); that must not
    # read as success.
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/a.md", b"1")
    store.put("tls/v1/b.md", b"2")

    def _denied(**kwargs: Any) -> Dict[str, Any]:
        return {
            "Errors": [
                {"Key": o["Key"], "Code": "AccessDenied", "Message": "denied"}
                for o in kwargs["Delete"]["Objects"]
            ]
        }

    store._s3.delete_objects = _denied  # type: ignore[method-assign]
    with pytest.raises(BlobDeleteError, match=r"2 .*base/tls/v1/a\.md.*AccessDenied"):
        store.delete_prefix("tls/v1/")


def test_delete_prefix_batches_over_1000_keys(s3_bucket: None) -> None:
    # More than one DeleteObjects page (cap is 1000/call); all must go.
    store = S3BlobStore("s3://test-bucket/base")
    for i in range(1050):
        store.put(f"tls/v1/f{i:04d}.md", b"x")
    store.delete_prefix("tls/v1/")
    assert store.list_prefix("tls/v1") == []


def test_delete_prefix_absent_is_noop(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store.delete_prefix("tls/ghost/")


def test_no_prefix_locator(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket")
    store.put("k.md", b"v")
    assert store.get("k.md") == b"v"
    assert store.list_prefix("") == ["k.md"]


def test_get_absent_raises_file_not_found(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    with pytest.raises(FileNotFoundError):
        store.get("tls/v1/ghost.md")


def test_get_other_errors_still_propagate(s3_bucket: None) -> None:
    class _Throttled:
        def get_object(self, **_kw: object) -> None:
            raise ClientError(
                {"Error": {"Code": "SlowDown", "Message": "slow"}}, "GetObject"
            )

    store = S3BlobStore("s3://test-bucket/base")
    store._s3 = _Throttled()  # type: ignore[assignment]
    with pytest.raises(ClientError):
        store.get("k.md")


def test_unsafe_key_rejected(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    with pytest.raises(ValueError):
        store.put("a/../b", b"x")


def test_invalid_locator() -> None:
    with pytest.raises(ValueError):
        S3BlobStore("not-s3://x")


class _DenyClient:
    """A stub S3 client that rejects credentials, to exercise the auth guard."""

    def put_object(self, **_kw: object) -> None:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject"
        )

    def get_object(self, **_kw: object) -> None:
        raise NoCredentialsError()


def test_access_denied_raises_actionable_auth_error(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store._s3 = _DenyClient()  # type: ignore[assignment]
    with pytest.raises(S3AuthError) as exc:
        store.put("k.md", b"x")
    assert "AccessDenied" in str(exc.value)
    assert "AWS_ACCESS_KEY_ID" in str(exc.value)


def test_missing_credentials_raises_actionable_auth_error(s3_bucket: None) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    store._s3 = _DenyClient()  # type: ignore[assignment]
    with pytest.raises(S3AuthError) as exc:
        store.get("k.md")
    assert "AWS_ACCESS_KEY_ID" in str(exc.value)


def test_put_file_and_get_file_stream_a_large_object(s3_bucket: None, tmp_path: Path) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    src = tmp_path / "big.db"
    src.write_bytes(b"x" * (9 * 1024 * 1024))  # past the multipart threshold
    store.put_file("tls/v1/embeddings.db", str(src))
    dest = tmp_path / "out.db"
    store.get_file("tls/v1/embeddings.db", str(dest))
    assert dest.read_bytes() == src.read_bytes()
    assert store.get("tls/v1/embeddings.db") == src.read_bytes()


def test_put_file_of_a_missing_file_and_get_file_of_a_missing_key(
    s3_bucket: None, tmp_path: Path
) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    with pytest.raises(FileNotFoundError):
        store.put_file("k.md", str(tmp_path / "nope"))
    with pytest.raises(FileNotFoundError):
        store.get_file("absent.md", str(tmp_path / "out"))


@pytest.mark.parametrize("kind", ["dotdot", "absolute", "dot", "empty-segment", "empty"])
def test_materialise_prefix_rejects_keys_that_escape_dest(
    s3_bucket: None, tmp_path: Path, kind: str
) -> None:
    rel = {
        "dotdot": "../../outside/x.txt",
        "absolute": f"/{tmp_path.as_posix().lstrip('/')}/outside/x.txt",
        "dot": "a/./x.txt",
        "empty-segment": "a//x.txt",
        "empty": "",
    }[kind]
    store = S3BlobStore("s3://test-bucket/base")
    store.put("tls/v1/files/ok.md", b"ok")
    # `put` builds its own keys; a hostile writer reaches the bucket directly.
    store._s3.put_object(Bucket="test-bucket", Key="base/tls/v1/files/" + rel, Body=b"x")
    dest = tmp_path / "scratch" / "dest"
    with pytest.raises(ValueError):
        store.materialise_prefix("tls/v1/files/", str(dest))
    # Refused before anything is fetched or any directory is made, in or out of dest.
    assert list(tmp_path.rglob("*")) == []


def _incomplete_uploads() -> list[str]:
    resp = boto3.client("s3").list_multipart_uploads(Bucket="test-bucket")
    return [u["Key"] for u in resp.get("Uploads", [])]


def _fail_third_part(store: S3BlobStore, *, refuse_aborts: int) -> None:
    """Fail the third part, then refuse the first `refuse_aborts` abort calls
    (s3transfer's own abort comes first)."""
    client = store._s3
    real_upload_part = client.upload_part
    real_abort = client.abort_multipart_upload
    calls = {"parts": 0, "aborts": 0}

    def flaky_part(**kwargs: object) -> object:
        calls["parts"] += 1
        if calls["parts"] == 3:
            raise ClientError({"Error": {"Code": "InternalError"}}, "UploadPart")
        return real_upload_part(**kwargs)

    def abort(**kwargs: object) -> object:
        calls["aborts"] += 1
        if calls["aborts"] <= refuse_aborts:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "AbortMultipartUpload")
        return real_abort(**kwargs)

    client.upload_part = flaky_part  # type: ignore[method-assign]
    client.abort_multipart_upload = abort  # type: ignore[method-assign]


@pytest.fixture
def warnings_logged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(
        "ietf_llm.store.blobs_s3.log", lambda msg, *_a, **_kw: seen.append(msg)
    )
    return seen


def _big_file(tmp_path: Path, mib: int = 30) -> Path:
    src = tmp_path / "big.db"
    src.write_bytes(b"x" * (mib * 1024 * 1024))
    return src


def test_failed_put_file_aborts_what_s3transfer_could_not(
    s3_bucket: None, tmp_path: Path, warnings_logged: list[str]
) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    boto3.client("s3").create_multipart_upload(
        Bucket="test-bucket", Key="base/tls/v1/other.db"
    )
    # s3transfer's abort fails once (a transient error); the store's retry works.
    _fail_third_part(store, refuse_aborts=1)
    with pytest.raises(Exception, match="InternalError"):
        store.put_file("tls/v1/embeddings.db", str(_big_file(tmp_path)))
    # Its own upload is gone; an in-flight upload to another key is untouched.
    assert _incomplete_uploads() == ["base/tls/v1/other.db"]
    assert warnings_logged == []


def test_failed_put_file_with_every_abort_refused_leaves_the_parts_and_logs_once(
    s3_bucket: None, tmp_path: Path, warnings_logged: list[str]
) -> None:
    # The role lacks s3:AbortMultipartUpload: the store cannot help, the original
    # error still surfaces, and the leftover is for a lifecycle rule to clear.
    store = S3BlobStore("s3://test-bucket/base")
    _fail_third_part(store, refuse_aborts=99)
    with pytest.raises(Exception, match="InternalError"):
        store.put_file("tls/v1/embeddings.db", str(_big_file(tmp_path)))
    assert _incomplete_uploads() == ["base/tls/v1/embeddings.db"]
    assert len(warnings_logged) == 1
    assert "AbortIncompleteMultipartUpload" in warnings_logged[0]


def test_failed_put_file_skips_cleanup_for_small_files_and_auth_errors(
    s3_bucket: None, tmp_path: Path, warnings_logged: list[str]
) -> None:
    store = S3BlobStore("s3://test-bucket/base")
    paginated: list[str] = []

    def no_cleanup(name: str) -> object:
        paginated.append(name)
        raise AssertionError("no cleanup expected")

    def fail_upload(*_a: object, **_kw: object) -> None:
        raise ClientError({"Error": {"Code": "InternalError"}}, "PutObject")

    store._s3.get_paginator = no_cleanup  # type: ignore[method-assign]
    store._s3.upload_file = fail_upload  # type: ignore[method-assign]
    small = tmp_path / "small.db"
    small.write_bytes(b"x" * 1024)
    with pytest.raises(ClientError):
        store.put_file("tls/v1/small.db", str(small))  # a single PutObject

    def deny_upload(*_a: object, **_kw: object) -> None:
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

    store._s3.upload_file = deny_upload  # type: ignore[method-assign]
    with pytest.raises(S3AuthError):
        store.put_file("tls/v1/embeddings.db", str(_big_file(tmp_path)))
    assert paginated == [] and warnings_logged == []

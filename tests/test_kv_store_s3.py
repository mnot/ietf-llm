"""Tests for the S3-backed KvStore against moto, plus precondition handling.

The compare-and-swap *rejection* path is exercised with a stub that raises
PreconditionFailed rather than against moto, which does not reliably enforce the
conditional-write headers — confirming real CAS on R2 is an integration item
(issue #83). What is tested here is the translation: a 412 becomes a `None`
return, a 404 becomes a `None` get, and the ETag is carried as the token.
"""

from __future__ import annotations

from typing import Iterator

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from ietf_llm.store.kv import ABSENT
from ietf_llm.store.kv_s3 import S3KvStore
from ietf_llm.store.s3 import S3Bucket


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[S3Bucket]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        yield S3Bucket("s3://test-bucket/ctl")


def test_put_get_roundtrip_carries_etag(bucket: S3Bucket) -> None:
    kv = S3KvStore(bucket)
    assert kv.get("corpora/tls/pointer") is None  # 404 → None
    token = kv.put("corpora/tls/pointer", b"v1")
    assert token is not None
    record = kv.get("corpora/tls/pointer")
    assert record is not None
    assert record[0] == b"v1"
    assert record[1] == token  # the ETag is the opaque version token


def test_conditional_put_success_paths(bucket: S3Bucket) -> None:
    kv = S3KvStore(bucket)
    created = kv.put("k", b"1", expect=ABSENT)
    assert created is not None
    updated = kv.put("k", b"2", expect=created)
    assert updated is not None
    assert kv.get("k")[0] == b"2"  # type: ignore[index]


def test_delete_idempotent(bucket: S3Bucket) -> None:
    kv = S3KvStore(bucket)
    kv.put("k", b"1")
    kv.delete("k")
    assert kv.get("k") is None
    kv.delete("k")  # no-op


def test_list_children_via_delimiter(bucket: S3Bucket) -> None:
    kv = S3KvStore(bucket)
    kv.put("corpora/tls/pointer", b"v1")
    kv.put("corpora/tls/versions/v1/a", b"x")
    kv.put("corpora/httpbis/pointer", b"v9")
    kv.put("fleet/slots", b"{}")
    assert kv.list_children("corpora/") == ["httpbis", "tls"]
    assert kv.list_children("corpora/tls/") == ["pointer", "versions"]


class _PreconditionClient:
    """A stub S3 client whose put rejects the precondition."""

    def __init__(self, code: str = "PreconditionFailed") -> None:
        self.code = code

    def put_object(self, **_kw: object) -> None:
        raise ClientError({"Error": {"Code": self.code, "Message": "no"}}, "PutObject")


@pytest.mark.parametrize(
    "code", ["PreconditionFailed", "412", "ConditionalRequestConflict", "409"]
)
def test_failed_precondition_returns_none(bucket: S3Bucket, code: str) -> None:
    # S3 answers an overlapping conditional write with a 409, which botocore
    # does not retry: it must read as a lost CAS so the retry loops handle it.
    kv = S3KvStore(bucket)
    bucket.client = _PreconditionClient(code)  # type: ignore[assignment]
    assert kv.put("k", b"1", expect=ABSENT) is None
    assert kv.put("k", b"1", expect='"deadbeef"') is None


def test_unconditional_put_does_not_swallow_a_conflict(bucket: S3Bucket) -> None:
    # Status, access and config writes are unconditional: a 409 there is a real
    # failure, not a lost compare-and-swap, and must not be dropped silently.
    kv = S3KvStore(bucket)
    bucket.client = _PreconditionClient("ConditionalRequestConflict")  # type: ignore[assignment]
    with pytest.raises(ClientError):
        kv.put("corpora/tls/status", b"{}")


def test_confirm_lease_changes_the_etag(bucket: S3Bucket) -> None:
    """S3 derives the ETag from the body. A byte-identical rewrite would leave
    the token unchanged, and a taker who read the record before the rewrite would
    still win its If-Match: the re-proof would be no stronger than a read."""
    from ietf_llm.store.control import KvControlPlane

    kv = S3KvStore(bucket)
    cp = KvControlPlane(kv)
    assert cp.acquire_lease("tls", "a", ttl=100.0, now=1000.0)
    before = kv.get("corpora/tls/lease")
    assert before is not None
    assert cp.confirm_lease("tls", "a") is True
    after = kv.get("corpora/tls/lease")
    assert after is not None
    assert after[1] != before[1]
    # A renewal changes it too, so the heartbeat and a publish really do race.
    assert cp.renew_lease("tls", "a", ttl=100.0, now=2000.0) is True
    renewed = kv.get("corpora/tls/lease")
    assert renewed is not None and renewed[1] != after[1]


def test_other_client_errors_still_raise(bucket: S3Bucket) -> None:
    kv = S3KvStore(bucket)
    bucket.client = _PreconditionClient("InternalError")  # type: ignore[assignment]
    with pytest.raises(ClientError):
        kv.put("k", b"1", expect=ABSENT)


class _CapturingClient:
    """A stub S3 client that records the kwargs of each put_object."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def put_object(self, **kw: object) -> dict[str, str]:
        self.calls.append(kw)
        return {"ETag": '"etag"'}


def test_put_maps_precondition_to_the_right_header(bucket: S3Bucket) -> None:
    # moto does not enforce the conditional headers, so assert directly that the
    # precondition is translated to the correct S3 header — a swapped or dropped
    # header would otherwise pass the whole suite.
    kv = S3KvStore(bucket)
    cap = _CapturingClient()
    bucket.client = cap  # type: ignore[assignment]
    kv.put("k", b"v", expect=ABSENT)
    kv.put("k", b"v", expect='"abc"')
    kv.put("k", b"v")  # ANY: unconditional
    assert cap.calls[0].get("IfNoneMatch") == "*" and "IfMatch" not in cap.calls[0]
    assert cap.calls[1].get("IfMatch") == '"abc"' and "IfNoneMatch" not in cap.calls[1]
    assert "IfNoneMatch" not in cap.calls[2] and "IfMatch" not in cap.calls[2]


def test_list_corpora_over_s3_ignores_lookalike_keys(bucket: S3Bucket) -> None:
    """Only `corpora/<name>/pointer` makes a corpus, however the other keys in
    the bucket are shaped. Checked against the old one-GET-per-child rule."""
    from ietf_llm.store.control import KvControlPlane

    kv = S3KvStore(bucket)
    published = [
        "corpora/httpbis/pointer",
        "corpora/tl/pointer",
        "corpora/pointer/pointer",  # a corpus named `pointer`
        "corpora/_hidden/pointer",
    ]
    decoys = [
        "corpora/tls/lease",  # lease, status and orphans only
        "corpora/tls/status",
        "corpora/tls/versions/v1/files/a.md",
        "corpora/quic/versions/v1/pointer",  # a pointer file inside a version
        "corpora/tlsx/lease",  # a longer name sharing a prefix with `tl`
        "corpora/pointer-x/lease",
        "corpora/stray",  # an object directly at the corpora/ level
        "fleet/slots",
    ]
    for key in published + decoys:
        kv.put(key, b"v1")
    expected = sorted(
        name
        for name in kv.list_children("corpora/")
        if kv.get(f"corpora/{name}/pointer") is not None
    )
    assert expected == ["_hidden", "httpbis", "pointer", "tl"]
    control = KvControlPlane(kv)
    assert control.list_corpora() == expected
    # And warm, from the memo, with the same answer.
    assert control.list_corpora() == expected

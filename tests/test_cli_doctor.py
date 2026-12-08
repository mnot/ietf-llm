"""Tests for `ietf-llm doctor` (`ietf_llm.cli.doctor`): against a moto bucket,
a bucket that ignores preconditions, a policy without delete rights, and the
local backend."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import boto3
import pytest
from botocore.exceptions import ClientError

from ietf_llm.cli import doctor
from ietf_llm.cli.commands import parse_command
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.corpus import get_corpus_store
from ietf_llm.store.kv import ANY, InMemoryKvStore


@pytest.fixture(autouse=True)
def _remote_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote model, so the embedding check does not depend on torch being
    installed here."""
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/bge")
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://embed.invalid/v1")
    monkeypatch.delenv("IETF_LLM_NO_EMBED", raising=False)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> "tuple[int, Dict[str, Any]]":
    cmd = parse_command(["doctor", "--json", *argv])
    assert cmd.admin is not None
    status = doctor.run(cmd.admin)
    return status, json.loads(capsys.readouterr().out)


def _statuses(report: Dict[str, Any]) -> Dict[str, str]:
    return {c["name"]: c["status"] for c in report["checks"]}


def _bucket_keys() -> List[str]:
    listed = boto3.client("s3").list_objects_v2(Bucket="test-bucket")
    return [o["Key"] for o in listed.get("Contents", [])]


def test_every_check_passes_against_moto(
    cloud_replica: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, report = _run(capsys)
    assert status == 0 and report["ok"]
    assert _statuses(report) == {
        "configuration": "pass",
        "credentials": "pass",
        "conditional writes": "pass",
        "delete permissions": "pass",
        "scratch dir": "pass",
        "embedding": "pass",
    }
    # Every probe cleaned up after itself.
    assert _bucket_keys() == []
    uploads = boto3.client("s3").list_multipart_uploads(Bucket="test-bucket")
    assert uploads.get("Uploads", []) == []


def test_the_text_report_names_the_fix(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/bge")
    monkeypatch.delenv("IETF_LLM_EMBED_BASE_URL", raising=False)
    assert doctor.run(argparse.Namespace(embed=False, json=False)) == 1
    out = capsys.readouterr().out
    assert "FAIL  embedding" in out and "fix: set IETF_LLM_EMBED_BASE_URL" in out
    assert "1 of 6 checks failed." in out


class _IgnoresPreconditions(InMemoryKvStore):
    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        return super().put(key, value)


def test_a_bucket_that_ignores_preconditions_fails(
    tmp_path: Path,
    inject_cloud_store: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    inject_cloud_store(
        CloudCorpusStore(
            KvControlPlane(_IgnoresPreconditions()),
            FileBlobStore(str(tmp_path / "blobs")),
            str(tmp_path / "scratch"),
        )
    )
    status, report = _run(capsys)
    assert status == 1 and not report["ok"]
    check = next(c for c in report["checks"] if c["name"] == "conditional writes")
    assert check["status"] == "fail"
    assert "8 of 8 concurrent create-only" in check["detail"]
    assert "If-None-Match and If-Match" in check["fix"]
    assert _statuses(report)["delete permissions"] == "pass"


def _access_denied(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, operation)


def _refuse(operation: str) -> Callable[..., Any]:
    def call(**_kw: Any) -> Any:
        raise _access_denied(operation)

    return call


def test_a_policy_without_delete_fails(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # moto does not enforce IAM: answer as AWS does for a role without
    # s3:DeleteObject and s3:AbortMultipartUpload. DeleteObjects refuses per key.
    client = get_corpus_store()._blobs._s3  # type: ignore[attr-defined]

    def delete_objects(**kw: Any) -> Dict[str, Any]:
        keys = [o["Key"] for o in kw["Delete"]["Objects"]]
        return {"Errors": [{"Key": k, "Code": "AccessDenied", "Message": "denied"} for k in keys]}

    monkeypatch.setattr(client, "delete_objects", delete_objects)
    monkeypatch.setattr(client, "delete_object", _refuse("DeleteObject"))
    monkeypatch.setattr(client, "abort_multipart_upload", _refuse("AbortMultipartUpload"))
    status, report = _run(capsys)
    assert status == 1
    statuses = _statuses(report)
    # The conditional-write probe cannot remove its key either, which is not a
    # conditional-write fault.
    assert statuses["conditional writes"] == "pass"
    check = next(c for c in report["checks"] if c["name"] == "delete permissions")
    assert check["status"] == "fail"
    assert "AccessDenied" in check["detail"] and "aborting the multipart upload" in check["detail"]
    assert "s3:DeleteObject" in check["fix"]


def test_bad_credentials_fail_and_skip_the_bucket_writes(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def paginator(_name: str) -> Any:
        raise _access_denied("ListObjectsV2")

    for client in _clients():
        monkeypatch.setattr(client, "get_paginator", paginator)
    status, report = _run(capsys)
    assert status == 1
    statuses = _statuses(report)
    assert statuses["credentials"] == "fail"
    assert statuses["conditional writes"] == statuses["delete permissions"] == "skip"
    assert "S3AuthError" in report["checks"][1]["detail"]


def test_local_backend_skips_the_bucket_checks(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("IETF_LLM_STORE_URL", raising=False)
    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    status, report = _run(capsys)
    assert status == 0
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["configuration"]["detail"] == "local backend"
    for name in ("credentials", "conditional writes", "delete permissions"):
        assert checks[name] == {
            "name": name, "status": "skip", "detail": "the local backend has no bucket", "fix": ""
        }
    assert checks["cache dir"]["status"] == "pass"


def test_a_bad_configuration_fails_and_skips_what_needs_it(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.delenv("IETF_LLM_STORE_URL", raising=False)
    status, report = _run(capsys)
    assert status == 1
    statuses = _statuses(report)
    assert statuses["configuration"] == "fail"
    assert statuses["scratch dir"] == statuses["credentials"] == "skip"


def test_an_unwritable_scratch_dir_fails(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = cloud_replica.parent / "file"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("")
    monkeypatch.setattr(doctor.service, "scratch_dir", lambda: str(blocker / "scratch"))
    check = doctor._check_scratch(doctor.store_capabilities())
    assert check.status == "fail" and "IETF_LLM_SCRATCH_DIR" in check.fix


def test_embedding_is_called_only_with_embed(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: List[str] = []

    class _Model:
        def embed(self, text: str) -> List[float]:
            calls.append(text)
            return [0.1, 0.2, 0.3]

    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/bge")
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://embed.invalid/v1")
    monkeypatch.setattr(doctor, "_get_embed_model", lambda _m, _v: _Model())
    assert doctor._check_embedding(call=False).status == "pass"
    assert calls == []
    check = doctor._check_embedding(call=True)
    assert (check.status, check.detail) == ("pass", "openai-embed/bge returned a 3-dimension vector")
    assert len(calls) == 1

    monkeypatch.setattr(doctor, "_get_embed_model", lambda _m, _v: None)
    assert doctor._check_embedding(call=True).status == "fail"
    monkeypatch.setenv("IETF_LLM_NO_EMBED", "1")
    assert doctor._check_embedding(call=True).status == "skip"


def test_doctor_reads_the_config_without_writing_it(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.config import fs

    _run(capsys)
    assert not Path(fs._global_config_path()).exists()


def test_doctor_runs_through_ietf_llm_without_the_startup_refusal(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.cli import main as cli_main

    # A config the other commands refuse to start with is reported, not refused.
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.delenv("IETF_LLM_STORE_URL", raising=False)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "doctor"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert "FAIL  configuration" in capsys.readouterr().out


def _client() -> Any:
    return get_corpus_store()._blobs._s3  # type: ignore[attr-defined]


def _clients() -> List[Any]:
    """The bucket's bulk and control-plane clients."""
    bucket = get_corpus_store()._blobs._b  # type: ignore[attr-defined]
    return [bucket.client, bucket.control_client]


def _patch_put(monkeypatch: pytest.MonkeyPatch, refusal: Callable[[Dict[str, Any]], Optional[Exception]]) -> None:
    """Make both clients' `put_object` raise what `refusal` returns for a call,
    or pass the call through when it returns None."""
    for client in _clients():
        def put_object(put: Callable[..., Any] = client.put_object, **kw: Any) -> Any:
            error = refusal(kw)
            if error is not None:
                raise error
            return put(**kw)

        monkeypatch.setattr(client, "put_object", put_object)


def test_a_replica_role_is_told_to_use_the_gather_credentials(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A replica may write only `corpora/*/access`, and has no delete or multipart rights.
    _patch_put(monkeypatch, lambda kw: None if kw["Key"].endswith("/access") else _access_denied("PutObject"))
    for client in _clients():
        monkeypatch.setattr(client, "delete_object", _refuse("DeleteObject"))
    assert doctor.run(argparse.Namespace(embed=False, json=True)) == 1
    captured = capsys.readouterr()
    checks = {c["name"]: c for c in json.loads(captured.out)["checks"]}
    assert checks["conditional writes"]["status"] == "fail"
    assert "s3:PutObject" in checks["conditional writes"]["fix"]
    assert checks["delete permissions"]["status"] == "skip"
    # Nothing was written, so there is no probe to report as left behind.
    assert "could not delete the probe object" not in captured.err


def test_a_bucket_that_rejects_the_headers_does_not_support_conditional_writes(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refusal(kw: Dict[str, Any]) -> Optional[Exception]:
        if "IfNoneMatch" in kw or "IfMatch" in kw:
            return ClientError({"Error": {"Code": "NotImplemented", "Message": "no"}}, "PutObject")
        return None

    _patch_put(monkeypatch, refusal)
    status, report = _run(capsys)
    assert status == 1
    check = next(c for c in report["checks"] if c["name"] == "conditional writes")
    assert check["status"] == "fail"
    assert "does not support them" in check["detail"] and "NotImplemented" in check["detail"]
    assert "could not complete" not in check["detail"]
    assert "If-None-Match and If-Match" in check["fix"] and "s3:PutObject" not in check["fix"]
    assert _statuses(report)["delete permissions"] == "pass"


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("connection reset"),
        ClientError(
            {"Error": {"Code": "ServiceUnavailable", "Message": "busy"},
             "ResponseMetadata": {"HTTPStatusCode": 503}},
            "PutObject",
        ),
    ],
)
def test_a_probe_that_cannot_complete_is_not_called_unsupported(
    cloud_replica: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    _patch_put(monkeypatch, lambda kw: error if "IfNoneMatch" in kw or "IfMatch" in kw else None)
    status, report = _run(capsys)
    assert status == 1
    check = next(c for c in report["checks"] if c["name"] == "conditional writes")
    assert check["status"] == "fail"
    assert check["detail"].startswith("the probe could not complete")
    assert "does not support" not in check["detail"]
    assert "run doctor again" in check["fix"] and "If-None-Match" not in check["fix"]


def test_an_inconclusive_race_says_so(
    tmp_path: Path, inject_cloud_store: Callable[[Any], None], capsys: pytest.CaptureFixture[str]
) -> None:
    class _RefusesConditionalWrites(InMemoryKvStore):
        def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
            return super().put(key, value) if expect is ANY else None

    inject_cloud_store(
        CloudCorpusStore(
            KvControlPlane(_RefusesConditionalWrites()),
            FileBlobStore(str(tmp_path / "blobs")),
            str(tmp_path / "scratch"),
        )
    )
    status, report = _run(capsys)
    assert status == 1
    check = next(c for c in report["checks"] if c["name"] == "conditional writes")
    assert check["detail"].startswith("inconclusive:")
    assert check["fix"].startswith("run doctor again")


def test_an_interrupted_multipart_probe_still_aborts_the_upload(cloud_replica: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()

    def list_multipart_uploads(**_kw: Any) -> Any:
        raise ConnectionError("connection reset")

    with monkeypatch.context() as patch:
        patch.setattr(client, "list_multipart_uploads", list_multipart_uploads)
        with pytest.raises(ConnectionError):
            get_corpus_store().delete_problems()
    uploads = boto3.client("s3").list_multipart_uploads(Bucket="test-bucket")
    assert uploads.get("Uploads", []) == []
    assert _bucket_keys() == []


def test_an_on_device_model_without_torch_fails(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_EMBED_MODEL")
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)
    check = doctor._check_embedding(call=False)
    assert check.status == "fail" and "torch is not installed" in check.detail
    assert "local-embeddings" in check.fix
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    assert doctor._check_embedding(call=False).status == "pass"

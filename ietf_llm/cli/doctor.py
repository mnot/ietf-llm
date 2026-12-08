"""`ietf-llm doctor`: check a deployment with the configuration the server
reads, before the first gather and after any change to the bucket or its
policy. Each check passes, fails with the fix, or is skipped with the reason.

The bucket checks write and delete a few objects under `doctor/<uuid>/`,
outside the corpora and fleet keys. They need the gather job's credentials; a
replica's read-only role fails them by design.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass
from typing import Any, List, Optional, Tuple

from .. import config
from ..config import check as config_check
from ..config import service
from ..config.registry import env_get
from ..embeddings import DEFAULT_EMBED_MODEL, _get_embed_model, is_remote_embed_model
from ..log import Verbosity
from ..paths import get_cache_dir
from ..store.capabilities import StoreCapabilities
from ..store.corpus import CorpusStore, get_corpus_store, store_capabilities

PASS = "pass"
FAIL = "fail"
SKIP = "skip"

_PROVISION = "see 'What to provision' in docs/cloud.md"
_PUT_FIX = (
    "run doctor with the gather job's credentials, which need s3:PutObject (a "
    "replica's read-only role cannot write); " + _PROVISION
)
_GIB = 1024**3
#: Models loaded through sentence-transformers, which needs torch.
_ON_DEVICE_PREFIX = "sentence-transformers/"


@dataclass(frozen=True)
class Check:
    """One line of the report. `fix` is set only when the check failed."""

    name: str
    status: str
    detail: str
    fix: str = ""


def run(args: argparse.Namespace) -> int:
    """Run every check, print the report, and return the exit status: 1 if
    any check failed, else 0."""
    checks = run_checks(embed=bool(args.embed))
    failed = any(c.status == FAIL for c in checks)
    if args.json:
        print(
            json.dumps(
                {"ok": not failed, "checks": [asdict(c) for c in checks]}, indent=2
            )
        )
    else:
        _print_report(checks)
    return 1 if failed else 0


def run_checks(*, embed: bool = False) -> List[Check]:
    """Every check, in order. A check that cannot run because an earlier one
    failed is skipped, naming that check."""
    checks = [_check_config()]
    caps: Optional[StoreCapabilities] = None
    if checks[0].status == PASS:
        caps = store_capabilities()
    checks.extend(_check_bucket(caps))
    checks.append(_check_scratch(caps))
    checks.append(_check_embedding(call=embed))
    return checks


def _print_report(checks: List[Check]) -> None:
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status.upper():4}  {c.name:{width}}  {c.detail}")
        if c.fix:
            print(f"{'':4}  {'':{width}}  fix: {c.fix}")
    failed = sum(c.status == FAIL for c in checks)
    print(f"\n{failed} of {len(checks)} checks failed." if failed else "\nAll passed.")


def _check_config() -> Check:
    name = "configuration"
    problems = config_check.check()
    if problems.errors:
        return Check(
            name,
            FAIL,
            " ".join(problems.errors),
            "correct the setting named above, then run doctor again",
        )
    if store_capabilities().publishes_remotely:
        where = f"cloud backend, {service.store_url()}"
    else:
        where = "local backend"
    return Check(name, PASS, " ".join([where, *problems.warnings]))


def _check_bucket(caps: Optional[StoreCapabilities]) -> List[Check]:
    """Checks 2 to 4, which need a bucket."""
    names = ("credentials", "conditional writes", "delete permissions")
    if caps is None:
        return [Check(n, SKIP, "the configuration check failed") for n in names]
    if not caps.publishes_remotely:
        return [Check(n, SKIP, "the local backend has no bucket") for n in names]
    try:
        store = get_corpus_store()
        listed = store.probe_reads()
    except Exception as err:  # noqa: BLE001
        return [
            Check(
                names[0],
                FAIL,
                _describe(err),
                "check the AWS credentials, IETF_LLM_STORE_URL and, for a "
                "non-AWS service, IETF_LLM_STORE_ENDPOINT_URL; " + _PROVISION,
            ),
            *(Check(n, SKIP, "the credentials check failed") for n in names[1:]),
        ]
    writes, write_refused = _check_conditional_writes(store)
    if write_refused:
        deletes = Check(names[2], SKIP, "the bucket refused the probe's write")
    else:
        deletes = _check_deletes(store)
    return [
        Check(names[0], PASS, f"listed {listed} corpora and read a pointer"),
        writes,
        deletes,
    ]


def _check_conditional_writes(store: CorpusStore) -> Tuple[Check, bool]:
    """The check, and whether the bucket refused the write for want of
    permission, as a replica's read-only role does."""
    name = "conditional writes"
    fix = (
        "use a bucket that enforces If-None-Match and If-Match on PutObject; "
        "the cloud store supports no other kind"
    )
    try:
        problems = store.conditional_write_problems()
    except Exception as err:  # noqa: BLE001
        if _auth_refused(err):
            return Check(name, FAIL, _describe(err), _PUT_FIX), True
        if _rejects_request(err):
            detail = (
                "the bucket rejected a conditional write, so it does not support "
                f"them ({_describe(err)})"
            )
            return Check(name, FAIL, detail, fix), False
        return (
            Check(
                name,
                FAIL,
                f"the probe could not complete ({_describe(err)})",
                "check the network path to the bucket and "
                "IETF_LLM_STORE_ENDPOINT_URL, then run doctor again; a timeout, "
                "throttling or a 5xx says nothing about conditional writes",
            ),
            False,
        )
    if problems and all(p.startswith("inconclusive") for p in problems):
        return (
            Check(
                name,
                FAIL,
                "; ".join(problems),
                "run doctor again; a bucket may refuse every write in a race, "
                "so this is not proof that it ignores conditional writes",
            ),
            False,
        )
    if problems:
        return Check(name, FAIL, "; ".join(problems), fix), False
    return (
        Check(name, PASS, "If-None-Match and If-Match are enforced atomically"),
        False,
    )


def _check_deletes(store: CorpusStore) -> Check:
    name = "delete permissions"
    fix = (
        "grant s3:DeleteObject, s3:AbortMultipartUpload and "
        "s3:ListBucketMultipartUploads; " + _PROVISION
    )
    try:
        problems = store.delete_problems()
    except Exception as err:  # noqa: BLE001
        return Check(
            name, FAIL, _describe(err), _PUT_FIX if _auth_refused(err) else fix
        )
    if problems:
        return Check(name, FAIL, "; ".join(problems), fix)
    return Check(name, PASS, "deleted an object and aborted a multipart upload")


def _check_scratch(caps: Optional[StoreCapabilities]) -> Check:
    """The cloud backend stages versions in the scratch dir; the local backend
    writes corpora to the cache dir."""
    if caps is None:
        return Check("scratch dir", SKIP, "the configuration check failed")
    if caps.stages_versions:
        name, variable, locate = (
            "scratch dir",
            "IETF_LLM_SCRATCH_DIR",
            service.scratch_dir,
        )
    else:
        name, variable, locate = "cache dir", "IETF_LLM_CACHE_DIR", get_cache_dir
    fix = f"set {variable} to a writable directory"
    try:
        path = locate()
        os.makedirs(path, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".doctor-"):
            pass
        free = shutil.disk_usage(path).free
    except OSError as err:
        return Check(name, FAIL, f"not writable ({err})", fix)
    return Check(name, PASS, f"{path} is writable, {free / _GIB:.1f} GiB free")


def _embed_setting() -> Tuple[str, bool]:
    """The embedding model and whether gather embeds, resolved as a gather
    would (environment, then the global config, then the default) without
    writing the config back."""
    saved = config.load_global()
    model = (
        env_get("IETF_LLM_EMBED_MODEL", "").strip()
        or str(saved.get("embed_model") or "")
        or DEFAULT_EMBED_MODEL
    )
    raw = env_get("IETF_LLM_NO_EMBED", "").strip()
    off = (
        raw.lower() in ("1", "true", "yes", "on")
        if raw
        else bool(saved.get("no_embed", False))
    )
    return model, not off


def _check_embedding(*, call: bool) -> Check:
    name = "embedding"
    model, on = _embed_setting()
    if not on:
        return Check(name, SKIP, "embedding is turned off")
    remote = is_remote_embed_model(model)
    if remote and not env_get("IETF_LLM_EMBED_BASE_URL", "").strip():
        return Check(
            name,
            FAIL,
            f"{model} is remote but IETF_LLM_EMBED_BASE_URL is not set",
            "set IETF_LLM_EMBED_BASE_URL to the endpoint (e.g. https://host/v1); "
            "see docs/embeddings.md",
        )
    if (
        not remote
        and model.startswith(_ON_DEVICE_PREFIX)
        and importlib.util.find_spec("torch") is None
    ):
        return Check(
            name,
            FAIL,
            f"{model} runs on this machine, but torch is not installed",
            "install the 'local-embeddings' extra, set IETF_LLM_EMBED_MODEL to "
            "an 'openai-embed/<model>' id with IETF_LLM_EMBED_BASE_URL, or set "
            "IETF_LLM_NO_EMBED=1; see docs/embeddings.md",
        )
    if not call:
        return Check(name, PASS, f"{model} is configured; --embed tries it")
    fix = (
        "check IETF_LLM_EMBED_BASE_URL and IETF_LLM_EMBED_TOKEN"
        if remote
        else "install the 'local-embeddings' extra, or use a remote model"
    )
    try:
        size = _embed_one(model)
    except Exception as err:  # noqa: BLE001
        return Check(name, FAIL, _describe(err), fix)
    return Check(name, PASS, f"{model} returned a {size}-dimension vector")


def _embed_one(model: str) -> int:
    """Embed one string with `model`; the vector's length."""
    loaded: Any = _get_embed_model(model, Verbosity.QUIET)
    if loaded is None:
        raise RuntimeError(f"{model} could not be loaded")
    vector = list(loaded.embed("ietf-llm doctor"))
    if not vector:
        raise RuntimeError(f"{model} returned an empty vector")
    return len(vector)


#: Error codes for a request the service will not carry out as sent, which for
#: a conditional put means it does not take the If-None-Match / If-Match
#: header. A lost compare-and-swap (412, 409) is not an error here:
#: `S3KvStore.put` returns None for it.
_REJECTED_CODES = frozenset(
    {"NotImplemented", "InvalidArgument", "InvalidRequest", "501"}
)


def _rejects_request(err: BaseException) -> bool:
    """Whether `err` is the service rejecting the request itself (HTTP 501 or
    a rejected-argument code), rather than failing to answer it. Read off the
    botocore `ClientError` shape, so botocore need not be imported."""
    response = getattr(err, "response", None)
    if not isinstance(response, dict):
        return False
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 501 or code in _REJECTED_CODES


def _auth_refused(err: BaseException) -> bool:
    """Whether the store refused a request for want of credentials or
    permission. Imported here: the s3 extra is optional."""
    try:
        from ..store.s3 import S3AuthError  # noqa: PLC0415
    except ImportError:
        return False
    return isinstance(err, S3AuthError)


def _describe(err: BaseException) -> str:
    return f"{type(err).__name__}: {err}"

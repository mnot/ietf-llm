"""The startup config check shared by every entry point.

`ietf-llm`, `ietf-llm-search`, the stdio server and the HTTP server all call
`check()` before doing any work, and `enforce()` to report the result, so each
refuses the same bad config with the same line. The HTTP server adds its own
serve-only checks (bind, Host/Origin, embedding endpoint) to the same
`ConfigProblems`.
"""

from __future__ import annotations

import importlib
import sys
from typing import List, NamedTuple, Optional, Tuple

from ..log import LogLevel, log
from . import service

_BACKENDS = ("local", "cloud")


class ConfigProblems(NamedTuple):
    """Errors refuse startup; warnings are logged and startup continues."""

    errors: List[str]
    warnings: List[str]


def check() -> ConfigProblems:
    """Check the service config. Reads files only: no network access, so it
    costs nothing at startup even where a request would hang."""
    problems = ConfigProblems([], [])
    _check_store(problems)
    return problems


def enforce(problems: ConfigProblems) -> None:
    """Log each warning, then each error, and exit 1 if there was an error. Exit
    1 rather than 2 to stay clear of argparse's usage-error code."""
    for warning in problems.warnings:
        log(warning, level=LogLevel.WARN)
    for error in problems.errors:
        log(f"Refusing to start: {error}", level=LogLevel.ERROR)
    if problems.errors:
        sys.exit(1)


def _name(key: Tuple[str, str], source: Optional[str]) -> str:
    """How to refer to a setting, given where its value came from."""
    return f"{key[1]} in config.json" if source == "config" else key[0]


def _unset(key: Tuple[str, str], source: Optional[str]) -> str:
    """What to do to remove a setting, given where its value came from."""
    return (
        f"run `ietf-llm config unset {key[1]}`"
        if source == "config"
        else f"unset {key[0]}"
    )


def _check_store(problems: ConfigProblems) -> None:
    backend, backend_from = service.resolve_with_source(service.STORE_BACKEND)
    url, url_from = service.resolve_with_source(service.STORE_URL)
    backend_name = _name(service.STORE_BACKEND, backend_from)
    url_name = _name(service.STORE_URL, url_from)
    if backend is not None and backend not in _BACKENDS:
        problems.errors.append(
            f"{backend_name} is {backend!r}, which is not recognised (expected "
            "'local' or 'cloud')."
        )
        return
    if backend == "local" and url:
        # The environment beats config.json, so a local override in the
        # environment is how to step off a bucket that config.json names.
        if backend_from == "env" and url_from == "config":
            problems.warnings.append(
                f"IETF_LLM_STORE_BACKEND=local overrides store_url ({url}) in "
                "config.json; the bucket is not used."
            )
            return
        problems.errors.append(
            f"{backend_name} is 'local' but {url_name} is set. To use the local "
            f"store, {_unset(service.STORE_URL, url_from)}; to use the bucket, "
            f"{_unset(service.STORE_BACKEND, backend_from)}."
        )
        return
    if backend == "cloud" and not url:
        problems.errors.append(
            f"{backend_name} is 'cloud' but no store URL is set. Set "
            "IETF_LLM_STORE_URL (or store_url in config.json) to "
            "s3://bucket/prefix."
        )
        return
    if url is None or service.store_backend() != "cloud":
        return
    _check_cloud(problems, url, url_name)


def _check_cloud(problems: ConfigProblems, url: str, url_name: str) -> None:
    if not url.startswith("s3://") or not url[len("s3://") :].partition("/")[0]:
        problems.errors.append(
            f"{url_name} must be s3://bucket[/prefix] (got {url!r}); the cloud "
            "store supports S3-compatible services only."
        )
        return
    try:
        importlib.import_module("ietf_llm.store.s3")
    except ImportError:
        problems.errors.append(
            "an s3:// store needs the 's3' extra (pip install ietf-llm[s3])."
        )
        return
    # A boto3 session reads the AWS config files, so it catches a missing
    # AWS_PROFILE. A client would also resolve credentials, which without
    # static keys probes the instance metadata service over the network.
    import boto3  # noqa: PLC0415
    from botocore.exceptions import BotoCoreError  # noqa: PLC0415

    try:
        boto3.session.Session()
    except BotoCoreError as err:
        problems.errors.append(f"cannot set up the S3 client: {err}")
        return
    scratch = service.scratch_dir_problem()
    if scratch:
        problems.errors.append(scratch)

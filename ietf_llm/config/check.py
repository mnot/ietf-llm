"""The startup config check shared by every entry point.

`ietf-llm`, the stdio server and the HTTP server all call `check()` before
doing any work, and `enforce()` to report the result, so each refuses the same
bad config with the same line. The HTTP server adds its own serve-only checks
(bind, Host/Origin, embedding endpoint) to the same `ConfigProblems`.
"""

from __future__ import annotations

import sys
from typing import List, NamedTuple

from ..log import LogLevel, log
from . import service

_BACKENDS = ("local", "cloud")


class ConfigProblems(NamedTuple):
    """Errors refuse startup; warnings are logged and startup continues."""

    errors: List[str]
    warnings: List[str]


def check() -> ConfigProblems:
    """Check the service config, without network access."""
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


def _check_store(problems: ConfigProblems) -> None:
    backend, backend_from = service.resolve_with_source(service.STORE_BACKEND)
    url, url_from = service.resolve_with_source(service.STORE_URL)
    if backend is not None and backend not in _BACKENDS:
        problems.errors.append(
            f"IETF_LLM_STORE_BACKEND={backend!r} is not recognised (expected "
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
            "IETF_LLM_STORE_BACKEND=local conflicts with IETF_LLM_STORE_URL. "
            "Unset IETF_LLM_STORE_URL to use the local store, or "
            "IETF_LLM_STORE_BACKEND to use the bucket."
        )
        return
    if backend == "cloud" and not url:
        problems.errors.append(
            "IETF_LLM_STORE_BACKEND=cloud needs IETF_LLM_STORE_URL "
            "(s3://bucket/prefix)."
        )
        return
    if service.store_backend() != "cloud":
        return
    # Building the store checks the URL scheme, the `s3` extra and the AWS
    # profile; it makes a client but no request.
    from ..store.corpus import get_corpus_store  # noqa: PLC0415

    try:
        get_corpus_store()
    except ValueError as err:
        problems.errors.append(str(err))
        return
    scratch = service.scratch_dir_problem()
    if scratch:
        problems.errors.append(scratch)

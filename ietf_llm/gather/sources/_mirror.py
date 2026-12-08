"""Shared plumbing for the cross-corpus singleton mirrors.

Both `gather.rfcs` (the `_rfc/` mirror of rfc.fyi) and `gather.catalog`
(the `_catalog/` mirror of the Datatracker group list) are the same kind
of thing: a TTL-guarded, ETag-revalidated, atomically-written best-effort
file mirror. These primitives are that shared machinery — kept in one
place so the two mirrors can't drift apart (and so pylint doesn't see two
copies of it).

Every function here is best-effort: a failed write or stat is logged at
PROGRESS and degrades gracefully, never raised. Writes go through
`atomicio.atomic_open` (a per-writer temp + `os.replace`); the body is always
written before its `.etag` sidecar, so an etag never points at a body we
failed to write.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from ...atomicio import atomic_open, atomic_open_binary
from ...log import LogLevel, Verbosity, log


def is_fresh(path: str, ttl_seconds: float) -> bool:
    """True if `path` exists and is younger than `ttl_seconds`."""
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    return age < ttl_seconds


def read_etag(etag_path: str) -> Optional[str]:
    """The stored ETag for conditional revalidation, or None."""
    try:
        with open(etag_path, "r", encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError:
        return None
    return value or None


def touch(path: str) -> None:
    """Restart a file's TTL after a clean 304 revalidation, so a fresh
    check costs one conditional request per TTL window, not one per run."""
    try:
        os.utime(path, None)
    except OSError:
        pass


def write_body(path: str, content: bytes, verbosity: Verbosity, what: str) -> bool:
    """Atomically write `content` to `path`. `what` names the mirror for
    the failure log (e.g. "RFC index", "Catalog"). Returns success."""
    try:
        with atomic_open_binary(path) as handle:
            handle.write(content)
        return True
    except OSError as err:
        log(f"{what}: write {path} failed: {err}", verbosity, LogLevel.PROGRESS)
        return False


def write_sidecar(etag_path: str, etag: Optional[str]) -> None:
    """Persist `etag` beside an already-written body. With no ETag, drop
    any stale sidecar so we never send a mismatched If-None-Match next."""
    if not etag:
        unlink(etag_path)
        return
    try:
        with atomic_open(etag_path) as handle:
            handle.write(etag)
    except OSError:
        pass


def unlink(path: str) -> None:
    """Best-effort remove; missing file is fine."""
    try:
        os.remove(path)
    except OSError:
        pass


def install_seed(
    name: str, label: str, verbosity: Verbosity, seeding: Optional[bool]
) -> bool:
    """Install the seed store's snapshot of singleton `name` into the cache, for
    a mirror's cold start. Best-effort; returns whether one was installed.
    `label` names the mirror in the log; `seeding` is this run's `--seed` /
    `--no-seed`, if given."""
    from ...config import service as service_config  # noqa: PLC0415

    if not service_config.seeding_enabled(seeding):
        return False
    # Lazy: the seed consumer is gather-path only, and this keeps it off any
    # path that merely reads.
    from ...seed import fetch as seed_fetch  # noqa: PLC0415
    from ...seed import format as seed_fmt  # noqa: PLC0415
    from ...seed import generation as seed_generation  # noqa: PLC0415

    seed_url = seed_generation.store_url()
    if not seed_url:
        return False
    index = seed_fetch.load_index(seed_url)
    entry = index.entry(name) if index else None
    if entry is None:
        return False
    try:
        seed_fetch.install(seed_url, entry)
    except (seed_fetch.SeedFetchError, seed_fmt.SeedFormatError) as err:
        log(f"{label}: seed failed ({err})", verbosity, LogLevel.PROGRESS)
        return False
    log(
        f"{label}: seeded from {seed_url} ({entry.gathered})",
        verbosity,
        LogLevel.STATUS,
    )
    return True

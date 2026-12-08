"""Shared on-disk plumbing for the gather layer's identity-map caches
(`_github-users.json`, `_datatracker-github.json`, `_datatracker-people.json`).

Each cache module owns its file name and its merge function, and holds one
`IdentityCache` built from them. That owns the path, the atomic write and the
locked reload-merge-save that keeps the runner's concurrent same-process
gathers from clobbering each other's local additions before they reach the
store (issue #82 review). This module also provides the building blocks the
datatracker caches share — `union_newer_by_stamp` (the stamp-wins union their
`merge_cache` functions are built on), `now_iso` and `is_expired`.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, Optional

from ...atomicio import atomic_open
from ...paths import get_cache_dir

#: A `remote, local -> merged` union supplied by each cache module.
MergeFn = Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]


def load(path: str) -> Dict[str, Any]:
    """Parse a cache file, returning `{}` on any read / parse error or a
    non-dict top level. Keeps `None`-valued entries (the unstamped misses of
    older caches, and the github cache's "not in the index" notes), so they
    survive a reload."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _stamp(entry: Any) -> str:
    return str(entry.get("fetched_at", "")) if isinstance(entry, dict) else ""


def union_newer_by_stamp(
    remote: Dict[str, Any],
    local: Dict[str, Any],
    *,
    into: Optional[Dict[str, Any]] = None,
    skip: FrozenSet[str] = frozenset(),
) -> Dict[str, Any]:
    """Union two identity maps, keeping the entry with the newer `fetched_at`
    on a key both hold — so a stamped entry beats a bare `None`.
    Concurrent fleet gathers each add disjoint keys, so the union is what makes
    the round-trip lossless. `into` seeds the result for a caller that handles
    some keys specially first; `skip` names the keys to leave to that caller."""
    merged: Dict[str, Any] = dict(into) if into else {}
    for key, entry in list(remote.items()) + list(local.items()):
        if key in skip:
            continue
        if key not in merged or _stamp(entry) >= _stamp(merged[key]):
            merged[key] = entry
    return merged


_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: How long a recorded answer is trusted before it is looked up again. People
#: add emails and `github_username` resources over time, so a miss cannot be
#: kept forever; a month keeps the request volume to Datatracker small. Also
#: the back-off after a failed refresh of a resolved entry.
TTL_SECONDS = 30 * 24 * 3600

#: The `github_username` index is shorter-lived: it is a handful of pages
#: (mostly 304s), and its age bounds how long a newly claimed login stays
#: unlinked.
INDEX_TTL_SECONDS = 7 * 24 * 3600


def now_iso() -> str:
    """UTC timestamp in the `fetched_at` format the identity caches store."""
    return datetime.now(timezone.utc).strftime(_STAMP_FORMAT)


def is_expired(stamp: Any, ttl: float = TTL_SECONDS) -> bool:
    """True when `stamp` (a `now_iso` string) is older than `ttl` seconds.
    A missing or unparseable stamp counts as expired, so an entry written
    before stamps existed is refreshed once rather than trusted forever."""
    if not isinstance(stamp, str):
        return True
    try:
        then = datetime.strptime(stamp, _STAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - then).total_seconds() >= ttl


def save(path: str, cache: Dict[str, Any]) -> None:
    """Persist `cache` to `path` atomically (`atomic_open`: a per-writer temp,
    so a crash mid-write can't corrupt the file and two gather processes
    sharing this cross-corpus file never clobber each other's temp).
    Best-effort: a write failure just means the next
    gather repeats the work."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with atomic_open(path) as fh:
            json.dump(cache, fh, indent=2, sort_keys=True)
    except OSError:
        pass


class IdentityCache:
    """One identity map, kept in the top-level cache dir rather than under a
    corpus: the same person appears across many corpora and the answer is the
    same. `merge` is the cache's lossless `remote, local -> merged` union; with
    `dicts_only`, entries that aren't dicts are dropped on load."""

    def __init__(
        self, filename: str, merge: MergeFn, *, dicts_only: bool = False
    ) -> None:
        self._filename = filename
        self.merge = merge
        self._dicts_only = dicts_only
        self._lock = threading.Lock()

    def path(self) -> str:
        return os.path.join(get_cache_dir(), self._filename)

    def load(self) -> Dict[str, Any]:
        data = load(self.path())
        if self._dicts_only:
            return {
                key: entry for key, entry in data.items() if isinstance(entry, dict)
            }
        return data

    def save(self, cache: Dict[str, Any]) -> None:
        save(self.path(), cache)

    def merge_save(self, cache: Dict[str, Any]) -> None:
        """Reload the on-disk cache and merge `cache` into it under the lock,
        then write atomically. Lossless against a concurrent same-process
        gather: a plain load-modify-save would drop additions made since `cache`
        was snapshotted."""
        with self._lock:
            save(self.path(), self.merge(self.load(), cache))

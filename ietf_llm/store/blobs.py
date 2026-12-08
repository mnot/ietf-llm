"""The blob plane for the cloud CorpusStore backend: a dumb, whole-object,
immutable store of the versioned corpus bytes (`files/` + `embeddings.db`).

`BlobStore` is the interface. `FileBlobStore` is the bundled `file://` backend
(a base directory — works for development or over a shared volume); an
object-store backend (S3-compatible) can plug in behind the same interface. Keys
are POSIX-style relative paths (e.g. `tls/<version>/digests/index.md`). The store
uses only whole-object operations and no engine-special features, because all
atomicity lives in the control-plane pointer, never here. See `docs/architecture.md`.
"""

from __future__ import annotations

import os
import shutil
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, List, Optional, TypeVar

from typing_extensions import override

from ..config.registry import env_get
from .capabilities import PROBE_PREFIX

_T = TypeVar("_T")


def blob_concurrency() -> int:
    """Worker count for the parallel publish / materialise paths — and the
    boto3 connection-pool size, kept in step so workers never block waiting
    for a connection. A version is hundreds-to-thousands of small objects, so
    a per-object round-trip serialised is minutes against a remote bucket;
    fanning out hides that latency. Override with `IETF_LLM_S3_CONCURRENCY`."""
    try:
        return max(1, int(env_get("IETF_LLM_S3_CONCURRENCY", "16")))
    except ValueError:
        return 16


def parallel_each(fn: Callable[[_T], None], items: List[_T]) -> None:
    """Apply `fn` to every item concurrently, re-raising the first worker
    exception. Publish and materialise both rely on that: a failed upload must
    not let the pointer flip over a partial version, and a lost blob must fail
    loudly rather than drop a file from the materialised tree. Serial for a
    single item or when concurrency is disabled."""
    workers = blob_concurrency()
    if len(items) <= 1 or workers <= 1:
        for item in items:
            fn(item)
        return
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        # Consume the lazy map so the first worker exception surfaces here.
        for _ in pool.map(fn, items):
            pass


def _safe_key(key: str) -> str:
    """Validate a blob key — a non-empty POSIX-relative path — and return it.

    Raises ValueError on anything that could escape a base directory: an
    absolute path, or a path with an empty, `.`, or `..` segment.
    """
    if not key or key.startswith("/"):
        raise ValueError(f"blob key must be a non-empty relative path: {key!r}")
    if any(part in ("", ".", "..") for part in key.split("/")):
        raise ValueError(f"unsafe blob key: {key!r}")
    return key


def check_prefix(prefix: str, *, allow_empty: bool = False) -> str:
    """Validate a blob prefix (a safe relative directory path ending in `/`)
    and return it. `""` (the whole store) passes only with `allow_empty`.

    A prefix without the trailing slash is refused, not guessed at: S3 would
    match it as a raw string prefix (`tls/v1` also reaches `tls/v10/`) where the
    file store reads it as a directory, so the same call would list or delete
    different keys."""
    if not prefix:
        if allow_empty:
            return prefix
        raise ValueError("blob prefix must not be empty")
    if not prefix.endswith("/"):
        raise ValueError(f"blob prefix must end with '/': {prefix!r}")
    _safe_key(prefix[:-1])
    return prefix


class BlobDeleteError(RuntimeError):
    """A delete the store accepted but did not carry out for some keys (a role
    without delete rights, an object lock)."""


class BlobStore(ABC):
    """Whole-object, immutable blob store keyed by POSIX-relative path."""

    @abstractmethod
    def put(self, key: str, data: bytes) -> None:
        """Store `data` at `key` (atomically, from a reader's point of view)."""

    @abstractmethod
    def get(self, key: str) -> bytes:
        """The bytes stored at `key`; raises FileNotFoundError if absent."""

    def put_file(self, key: str, path: str) -> None:
        """Store the file at `path` under `key`. Backends that can stream override
        this; the default holds the whole file in memory. Raises
        FileNotFoundError if `path` is gone."""
        with open(path, "rb") as handle:
            self.put(key, handle.read())

    def get_file(self, key: str, dest: str) -> None:
        """Write the object at `key` to `dest` (parent directory must exist).
        Backends that can stream override this; the default holds the whole
        object in memory. Raises FileNotFoundError if absent."""
        data = self.get(key)
        with open(dest, "wb") as handle:
            handle.write(data)

    @abstractmethod
    def exists(self, key: str) -> bool:
        """True if an object is stored at `key`."""

    @abstractmethod
    def list_prefix(self, prefix: str) -> List[str]:
        """Keys of every object under `prefix`, sorted. `prefix` ends with `/`
        (`""` lists the whole store); anything else raises ValueError."""

    @abstractmethod
    def list_children(self, prefix: str) -> List[str]:
        """The names one level below `prefix`, sorted: each object directly under
        it and each next path segment that has objects beneath it, like a
        directory listing. One delimiter LIST, however many objects lie deeper.
        `prefix` ends with `/`; anything else raises ValueError."""

    @abstractmethod
    def materialise_prefix(self, prefix: str, dest_dir: str) -> None:
        """Copy every object under `prefix` into `dest_dir`, stripping `prefix`
        from each key to form the destination-relative path. `prefix` ends with
        `/`; anything else raises ValueError."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Delete the one object at `key`. A no-op when it is absent. Raises
        `BlobDeleteError` if the store refuses (see `delete_prefix`)."""

    @abstractmethod
    def delete_prefix(self, prefix: str) -> None:
        """Delete every object under `prefix`. Used to reap a superseded version's
        whole content tree (and any failed-publish orphan prefix). A no-op when
        nothing is stored under `prefix`. Raises `BlobDeleteError` if some keys
        could not be deleted (S3 reports refused deletes per key); the local file
        store is best-effort and does not. `prefix` ends with `/`; anything else
        (including `""`) raises ValueError."""

    def delete_problems(self, prefix: str) -> List[str]:
        """Write one object under `prefix`, a throwaway prefix under
        `PROBE_PREFIX`, and delete it the way the version reaper does; return
        what the store refused, empty when nothing was. A failed write
        propagates. Any other prefix raises ValueError: this deletes everything
        under it."""
        check_prefix(prefix)
        if not prefix.startswith(PROBE_PREFIX) or prefix == PROBE_PREFIX:
            raise ValueError(f"not a probe prefix under {PROBE_PREFIX}: {prefix!r}")
        key = f"{prefix}probe"
        refused: Optional[Exception] = None
        try:
            self.put(key, b"ietf-llm doctor")
        finally:
            # Also after an interrupted or failed put, which may have landed.
            try:
                self.delete_prefix(prefix)
            except Exception as err:  # noqa: BLE001
                refused = err
        if refused is not None:
            return [
                f"deleting {key} was refused ({type(refused).__name__}: "
                f"{refused}); the probe object {key} is left in the bucket"
            ]
        if self.exists(key):
            return [
                f"{key} was still there after its delete was accepted, and is "
                "left in the bucket"
            ]
        return []


class FileBlobStore(BlobStore):
    """Bundled `file://` backend rooted at `base_dir`."""

    def __init__(self, base_dir: str) -> None:
        self._base = base_dir

    def _path(self, key: str) -> str:
        return os.path.join(self._base, _safe_key(key))

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)

    def get(self, key: str) -> bytes:
        with open(self._path(key), "rb") as handle:
            return handle.read()

    @override
    def put_file(self, key: str, path: str) -> None:
        dest = self._path(key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".tmp"
        shutil.copyfile(path, tmp)
        os.replace(tmp, dest)

    @override
    def get_file(self, key: str, dest: str) -> None:
        shutil.copyfile(self._path(key), dest)

    def exists(self, key: str) -> bool:
        return os.path.isfile(self._path(key))

    def list_prefix(self, prefix: str) -> List[str]:
        root = os.path.join(self._base, check_prefix(prefix, allow_empty=True))
        if not os.path.isdir(root):
            return []
        keys: List[str] = []
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                rel = os.path.relpath(os.path.join(dirpath, name), self._base)
                keys.append(rel.replace(os.sep, "/"))
        return sorted(keys)

    def list_children(self, prefix: str) -> List[str]:
        root = os.path.join(self._base, check_prefix(prefix))
        if not os.path.isdir(root):
            return []
        # An emptied directory left behind by `delete_prefix` has no objects,
        # so S3 would not list it either.
        return sorted(
            name
            for name in os.listdir(root)
            if os.path.isfile(os.path.join(root, name))
            or any(files for _d, _s, files in os.walk(os.path.join(root, name)))
        )

    def materialise_prefix(self, prefix: str, dest_dir: str) -> None:
        src_root = os.path.join(self._base, check_prefix(prefix))
        if not os.path.isdir(src_root):
            return
        for dirpath, _dirs, files in os.walk(src_root):
            for name in files:
                src = os.path.join(dirpath, name)
                dest = os.path.join(dest_dir, os.path.relpath(src, src_root))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copyfile(src, dest)

    def delete(self, key: str) -> None:
        try:
            os.remove(self._path(key))
        except FileNotFoundError:
            pass

    def delete_prefix(self, prefix: str) -> None:
        root = os.path.join(self._base, check_prefix(prefix))
        if os.path.isdir(root):
            shutil.rmtree(root, ignore_errors=True)

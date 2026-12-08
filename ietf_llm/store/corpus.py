"""The CorpusStore: where a corpus's files and index live, and how a gather is
published. Its methods are grouped by capability in `store.capabilities`;
`process_stores` builds it.

This is deliberately *coarse-grained*. The store does not mediate individual
file reads or writes — those still go through `paths.py` against a local
directory. It answers two questions instead:

  - **read side** — "give me the local directory for the current version of
    corpus X" (`resolve_current` + `local_cache_dir`). Callers then read it with
    the `paths.py` helpers exactly as before.
  - **write side** — "publish this local workspace as a new version"
    (`publish`).

The local filesystem is the default backend and the only one the laptop CLI
uses: the live cache *is* the single version, so `resolve_current` returns a
constant sentinel and `local_cache_dir` returns the real
`~/.cache/ietf-llm/<corpus>/files`. The cloud backend (`store.cloud`: a
compare-and-swap control plane and an immutable blob plane in one
S3-compatible bucket) resolves a version pointer and materialises the
immutable blobs into local scratch, returning that path instead — same
interface, different backend. See `docs/architecture.md`.
"""

from __future__ import annotations

import contextvars
import importlib
import ntpath
import os
import posixpath
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import (
    Any,
    ClassVar,
    Dict,
    Generator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    cast,
)

from typing_extensions import override

from .. import freshness
from ..atomicio import LockHeld, file_lock, lock_is_held
from ..config import service as service_config
from ..config.store import ConfigStore, LocalConfigStore
from ..last_run import read_local as read_local_last_run
from ..last_run import write_local as write_local_last_run
from ..log import LogLevel, log
from ..paths import cached_wg_names, checked_corpus, get_cache_dir, get_index_dir
from . import singleton
from .capabilities import (
    CLOUD,
    LOCAL,
    AccessLog,
    Administration,
    GatherCacheSync,
    GatherCoordination,
    Inspection,
    Publishing,
    Singletons,
    StoreCapabilities,
    VersionInfo,
    VersionReads,
)

#: Version token the local backend returns for any present corpus. The local
#: cache is single-version (the live tree on disk), so the value is opaque — it
#: only has to be non-None to mean "this corpus is present".
LOCAL_VERSION = "local"


class GatherCacheRestoreError(RuntimeError):
    """Stored gather state couldn't be restored in a way that would change what
    the gather publishes (an unreadable chunk of the IMAP mail cache: the thread
    writer deletes any thread file it doesn't regenerate, so publishing anyway
    would lose the threads whose mail didn't come back). The gather fails; a
    retry can succeed. Every other restore failure stays a note."""


class LeaseLost(RuntimeError):
    """A publish was refused because the publisher no longer holds the corpus's
    gather lease, or the current-version pointer moved while it was publishing:
    another gather took over (or published), and flipping the pointer now would
    put this one's older content over theirs. Nothing was flipped; the
    already-uploaded blobs are orphans the next publish's reap collects."""

    def __init__(self, corpus: str, detail: str) -> None:
        super().__init__(f"gather lease for '{corpus}' lost: {detail}")
        self.corpus = corpus


class VersionVanished(FileNotFoundError):
    """The pinned version of a corpus was reaped out from under an in-flight
    read: a concurrent re-gather published a newer version and the version GC
    deleted the one this request pinned, and a *different* version is now
    current (so this is supersession, not genuine corruption of the live data).

    Subclasses FileNotFoundError so an unaware `except FileNotFoundError` caller
    still treats it as a missing read; the MCP tool wrapper catches it
    specifically to re-run the whole call once on a fresh pin (the pin only
    lasts one tool call, so a retry simply re-resolves and re-pins). Only the
    cloud backend raises it — the local backend is single-version."""

    def __init__(self, corpus: str, old_version: str, new_version: str) -> None:
        super().__init__(
            f"version {old_version} of {corpus!r} vanished mid-request; "
            f"{new_version} is now current — re-run the request"
        )
        self.corpus = corpus
        self.old_version = old_version
        self.new_version = new_version


def clean_relpath(relpath: str) -> Optional[str]:
    """`relpath` as a normalised `/`-separated path inside a corpus's `files/`
    tree, or None when it is empty, absolute or climbs out of it. Both backends
    answer `has_file` from this, so a name that could not be read is never
    reported present."""
    rel = posixpath.normpath(relpath.replace(os.sep, "/"))
    if rel in ("", ".") or rel.startswith("/") or rel == ".." or rel.startswith("../"):
        return None
    # A drive-qualified path ("C:/x") is not absolute to posixpath, but
    # `os.path.join` would let it replace `files/` on a host that has drives.
    if os.path.splitdrive(rel)[0] or ntpath.splitdrive(rel)[0]:
        return None
    return rel


#: Local gather leases this process holds: lock path -> (owner, the open
#: `file_lock`). Module-level because `flock` handles from separate opens of
#: one file exclude each other even within a process; keyed by path so a
#: test's fresh cache dir starts clean.
_LOCAL_LEASES: Dict[str, Tuple[str, ExitStack]] = {}
_LOCAL_LEASES_LOCK = threading.Lock()


def _local_gather_lock_path(corpus: str) -> str:
    """`<cache>/.gather-locks/<corpus>.lock`. Outside the corpus dir because
    `--clear-cache` removes that tree, and a lock file unlinked while held lets
    the next gather lock a fresh inode and overlap it. Dot-prefixed, so
    `cached_wg_names` and the status sweep skip it."""
    return os.path.join(
        get_cache_dir(), ".gather-locks", f"{checked_corpus(corpus)}.lock"
    )


def _local_files_dir(corpus: str) -> str:
    """The `<cache>/<corpus>/files` path under the local cache root. Pure path
    construction — does not touch the filesystem (so it never creates a dir)."""
    return os.path.join(get_cache_dir(), checked_corpus(corpus), "files")


#: Request-scoped pinned versions: corpus -> version. Set once at the MCP tool
#: boundary so every read in a request (files *and* index) resolves the same
#: version, and a publish landing mid-request cannot mix two versions into one
#: answer. Only the cloud backend consults it; the local backend is
#: single-version. A ContextVar so it is isolated per request/worker thread.
_pinned_versions: contextvars.ContextVar[Mapping[str, str]] = contextvars.ContextVar(
    "ietf_llm_pinned_versions", default=MappingProxyType({})
)


#: Process-global refcount of versions pinned by an in-flight request, across
#: all worker threads: (corpus, version) -> count. The scratch reaper consults
#: it so it never deletes a version dir a request is still reading. (A ContextVar
#: is per-context and not enumerable across threads, hence this explicit registry
#: alongside it.)
_pin_counts: Dict[Tuple[str, str], int] = {}
_pin_lock = threading.Lock()


@contextmanager
def pin_corpus_version(corpus: str, version: str) -> Generator[None, None, None]:
    """Pin `corpus` to `version` for the duration of the block (request-scoped),
    and register it in the cross-thread in-use set the scratch reaper reads. The
    store also gets to `hold_version`, so a pin is visible to other processes."""
    with get_corpus_store().hold_version(corpus, version):
        token = _pinned_versions.set({**_pinned_versions.get(), corpus: version})
        key = (corpus, version)
        with _pin_lock:
            _pin_counts[key] = _pin_counts.get(key, 0) + 1
        try:
            yield
        finally:
            _pinned_versions.reset(token)
            with _pin_lock:
                remaining = _pin_counts.get(key, 0) - 1
                if remaining > 0:
                    _pin_counts[key] = remaining
                else:
                    _pin_counts.pop(key, None)


def pinned_version(corpus: str) -> Optional[str]:
    """The version `corpus` is pinned to in this request, or None."""
    return _pinned_versions.get().get(corpus)


def pinned_versions_in_use(corpus: str) -> Set[str]:
    """Versions of `corpus` pinned by any in-flight request, across threads — the
    set the scratch reaper must keep so an in-progress read is never reaped."""
    with _pin_lock:
        return {ver for (cor, ver), n in _pin_counts.items() if cor == corpus and n > 0}


#: The list a request's `watch_staging` collects into, or None outside one.
_staging_watch: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "ietf_llm_staging_watch", default=None
)


@contextmanager
def watch_staging(seen: List[str]) -> Generator[None, None, None]:
    """For the block, keep in `seen` each corpus this context is staging (or
    waiting on another thread's stage of), so a caller that stops waiting on
    the context -- the serve path's deadline -- can say what held it up."""
    token = _staging_watch.set(seen)
    try:
        yield
    finally:
        _staging_watch.reset(token)


@contextmanager
def staging(corpus: str) -> Generator[None, None, None]:
    """Mark `corpus` as staging in the enclosing `watch_staging`, if any."""
    seen = _staging_watch.get()
    if seen is None:
        yield
        return
    seen.append(corpus)
    try:
        yield
    finally:
        seen.remove(corpus)


class CorpusStore(
    Singletons,  # extends VersionReads, so it comes first
    VersionReads,
    Publishing,
    GatherCoordination,
    AccessLog,
    GatherCacheSync,
    Inspection,
    Administration,
):
    """Every capability group (`store.capabilities`) at once: what
    `get_corpus_store` returns. A caller that uses one group can annotate with
    it instead.

    Backends: `LocalCorpusStore` (filesystem, single-version) and
    `CloudCorpusStore` (an S3-compatible bucket; `docs/architecture.md`)."""

    #: What this backend does; see `store_capabilities` for the configured one.
    capabilities: ClassVar[StoreCapabilities]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # A backend that forgot to say what it does would otherwise fail only
        # when a caller first asks, far from the cause.
        if not isinstance(getattr(cls, "capabilities", None), StoreCapabilities):
            raise TypeError(
                f"{cls.__name__} must set `capabilities` to a StoreCapabilities"
            )

    def holds_singletons(self) -> bool:
        """True when readers get the fleet singletons (`_rfc`, `_catalog`,
        `_groups`, `rfcs`) from published versions, so a writer must publish its
        refresh for anyone to see it. False for the local backend, where the
        writer's cache directory is what readers read."""
        return self.capabilities.serves_singletons


class LocalCorpusStore(CorpusStore):
    """Filesystem backend: the live cache under `get_cache_dir()` is the corpus,
    single-version. The laptop-CLI default; behaviour matches the direct
    `utils` / `paths.py` access it stands in front of."""

    capabilities = LOCAL

    def list_corpora(self) -> List[str]:
        return cached_wg_names()

    def resolve_current(self, corpus: str) -> Optional[str]:
        return LOCAL_VERSION if os.path.isdir(_local_files_dir(corpus)) else None

    def local_cache_dir(self, corpus: str) -> Optional[str]:
        files = _local_files_dir(corpus)
        return files if os.path.isdir(files) else None

    def has_file(self, corpus: str, relpath: str) -> bool:
        rel = clean_relpath(relpath)
        files = self.local_cache_dir(corpus)
        if rel is None or files is None:
            return False
        # A symlink out of files/ is a file `read_file_section` refuses (its
        # realpath check), so it must not read as present here.
        path = os.path.realpath(os.path.join(files, rel))
        return path.startswith(os.path.realpath(files) + os.sep) and os.path.isfile(
            path
        )

    def list_files(self, corpus: str, subdir: str) -> List[str]:
        rel = clean_relpath(subdir)
        files = self.local_cache_dir(corpus)
        if rel is None or files is None:
            return []
        root = os.path.realpath(files)
        directory = os.path.realpath(os.path.join(files, rel))
        if not directory.startswith(root + os.sep) or not os.path.isdir(directory):
            return []
        # As in `has_file`, a symlink out of files/ is not a file a reader may open.
        return sorted(
            name
            for name in os.listdir(directory)
            if os.path.realpath(os.path.join(directory, name)).startswith(root + os.sep)
            and os.path.isfile(os.path.join(directory, name))
        )

    def local_corpus_dir(self, corpus: str) -> Optional[str]:
        # `<cache>/<corpus>` — pure path composition, no existence check and no
        # mkdir, exactly where the root-level artifacts have always been read
        # from. Deliberately *not* gated on `files/` the way `local_cache_dir`
        # is: a root artifact is read straight off disk, so an absent corpus
        # simply reads as an absent file (which is what the callers expect) and
        # a gather can read what it has already written before `files/` exists.
        return os.path.join(get_cache_dir(), checked_corpus(corpus))

    @override
    def materialised_corpus_dir(self, corpus: str) -> Optional[str]:
        # The base class default (`return self.local_corpus_dir(corpus)`)
        # would inherit `local_corpus_dir`'s deliberate no-existence-check —
        # correct for that method's own callers, but wrong here: this
        # method's contract ("None otherwise") is the whole reason it's a
        # separate accessor from `local_corpus_dir` in the first place, and
        # `materialised_cache_dir` (its sibling, right above) already gets
        # this right by delegating to `local_cache_dir`, which does check.
        # An explicit override, gated on the directory actually existing.
        root = self.local_corpus_dir(corpus)
        return root if root is not None and os.path.isdir(root) else None

    def local_index_dir(self, corpus: str) -> Optional[str]:
        # The live index dir — `<index_root>/<corpus>` — exactly where
        # `_db_path` has always resolved it, so local read behaviour is
        # unchanged. Returned even if no DB exists yet (search handles that).
        return os.path.join(get_index_dir(), checked_corpus(corpus))

    def publish(
        self,
        corpus: str,
        workspace: str,
        *,
        extra_files: Optional[Dict[str, str]] = None,
        lease_owner: Optional[str] = None,
    ) -> str:
        # No-op finalise: the local cache is the single live version, the gather
        # writes straight into it, and the index is read from its own dir — so
        # there is nothing to upload or flip (`extra_files` is irrelevant here).
        return LOCAL_VERSION

    @override
    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        # A non-blocking flock for as long as the lease is held; `ttl` is moot
        # because the kernel drops the lock when the holder dies. The same owner
        # may re-acquire, as on the cloud backend.
        path = _local_gather_lock_path(corpus)
        with _LOCAL_LEASES_LOCK:
            held = _LOCAL_LEASES.get(path)
            if held is not None:
                return held[0] == owner
            stack = ExitStack()
            try:
                stack.enter_context(file_lock(path, blocking=False))
            except LockHeld:
                return False
            except OSError as err:
                # Not on a filesystem that can lock: gather unexcluded, as
                # before, rather than refuse every gather as "already running".
                log(
                    "gather lock unavailable on this filesystem; not excluding "
                    f"concurrent gathers ({err})",
                    level=LogLevel.WARN,
                )
                return True
            _LOCAL_LEASES[path] = (owner, stack)
            return True

    @override
    def release_lease(self, corpus: str, owner: str) -> None:
        path = _local_gather_lock_path(corpus)
        with _LOCAL_LEASES_LOCK:
            held = _LOCAL_LEASES.get(path)
            if held is None or held[0] != owner:
                return
            del _LOCAL_LEASES[path]
            held[1].close()

    @override
    def record_access(self, corpus: str) -> None:
        freshness.record_access(corpus)

    @override
    def last_accessed(self, corpus: str) -> Optional[datetime]:
        # local_last_accessed, not last_accessed -- same reasoning as
        # gathered_at below: this instance IS the local backend, so it must
        # read straight off local disk rather than bounce through
        # get_corpus_store(), which could answer a different store's state.
        return freshness.local_last_accessed(corpus)

    @override
    def gathered_at(self, corpus: str) -> Optional[datetime]:
        # local_last_gathered, not last_gathered: this method is already the
        # local backend, so it must read straight off local disk through
        # `self` rather than bounce through the ambient-config-selecting
        # `get_corpus_store()` that `last_gathered` (the seam-routed reader)
        # resolves internally — that could silently answer a *different*
        # store's state if `IETF_LLM_STORE_BACKEND` disagreed with `self`.
        return freshness.local_last_gathered(corpus)

    @override
    def record_last_run(self, run: Dict[str, Any]) -> Optional[str]:
        return write_local_last_run(run)

    @override
    def last_run(self) -> Optional[Dict[str, Any]]:
        return read_local_last_run()

    @override
    def stored_corpora(self) -> List[str]:
        return self.list_corpora()

    @override
    def list_versions(
        self, corpus: str, *, manifests: bool = True
    ) -> List[VersionInfo]:
        if self.resolve_current(corpus) is None:
            return []
        return [
            VersionInfo(
                LOCAL_VERSION,
                complete=True,
                current=True,
                published=freshness.local_last_gathered(corpus),
            )
        ]

    @override
    def gather_lock_held(self, corpus: str) -> Optional[bool]:
        return lock_is_held(_local_gather_lock_path(corpus))

    @override
    def singleton_confirmed(self, name: str) -> Optional[datetime]:
        # The writers' own TTL checks go by the marker's mtime, so this does too.
        root = (
            self.local_index_dir(name)
            if name == singleton.RFC_TEXT
            else self.local_corpus_dir(name)
        )
        if root is None:
            return None
        try:
            mtime = os.path.getmtime(
                os.path.join(root, *singleton.marker(name).split("/"))
            )
        except OSError:
            return None
        return datetime.fromtimestamp(mtime, timezone.utc)


@dataclass(frozen=True)
class ProcessStores:
    """The stores a process reaches corpora and per-WG config through. On the
    cloud backend both sit on one control plane over one `S3Bucket`, so the
    process holds one pair of boto3 clients."""

    corpus: CorpusStore
    config: ConfigStore


#: The process's stores and the `service_config.store_config_key()` they were
#: built under.
_STORES: Optional[Tuple[Tuple[Any, ...], ProcessStores]] = None
_STORES_LOCK = threading.Lock()


def _current_stores(key: Tuple[Any, ...]) -> Optional[ProcessStores]:
    built = _STORES
    return built[1] if built is not None and built[0] == key else None


def _selected_backend() -> str:
    """The configured backend's name. An unrecognised value **raises** rather
    than silently falling back to local -- so a typo (e.g. `Cloud`) on a
    cron/CLI gather fails loudly instead of writing to a local cache and never
    publishing to the fleet. The only reader of `store_backend` outside
    `config`."""
    backend = service_config.store_backend()
    if backend not in (LOCAL.name, CLOUD.name):
        raise ValueError(
            f"unrecognised IETF_LLM_STORE_BACKEND={backend!r} "
            "(expected 'local' or 'cloud')"
        )
    return backend


def store_capabilities() -> StoreCapabilities:
    """What the process's backend does: the current stores' capabilities, or,
    before they are built for the current config, the configured backend's,
    without building it (no S3 client, no config check beyond the backend
    name)."""
    stores = _current_stores(service_config.store_config_key())
    if stores is not None:
        return stores.corpus.capabilities
    return CLOUD if _selected_backend() == CLOUD.name else LOCAL


def _build_stores() -> ProcessStores:
    if _selected_backend() == LOCAL.name:
        return ProcessStores(LocalCorpusStore(), LocalConfigStore())
    # Loaded dynamically rather than with a static `from .cloud import ...`:
    # that module imports CorpusStore from here, so a static back-import would
    # be a cycle. The cloud machinery stays out of the default local path
    # entirely.
    cloud = importlib.import_module(f"{__package__}.cloud")
    return cast(ProcessStores, cloud.build_cloud_stores())


def process_stores() -> ProcessStores:
    """The process's composition root: the stores selected by service config,
    built on first use and rebuilt, together, when the store config changes
    (`service_config.store_config_key`), so a running server follows an edited
    `config.json` or environment.

    `store_backend` (an explicit `IETF_LLM_STORE_BACKEND`, else `cloud` when a
    store URL is set, else `local`) chooses the backend: `local` (the laptop /
    single-box default) or `cloud` (one S3-compatible bucket holding both the
    control plane and the blob plane; see `store.cloud`). Built lazily rather
    than by each entry point at startup, so the commands that report or repair
    a bad store config (`doctor`, `config set`) still run. An
    under-configured build raises and leaves the previous stores in place."""
    global _STORES  # noqa: PLW0603
    key = service_config.store_config_key()
    stores = _current_stores(key)
    if stores is None:
        with _STORES_LOCK:
            stores = _current_stores(key)
            if stores is None:
                stores = _build_stores()
                _STORES = (key, stores)
    return stores


def install_stores(stores: Optional[ProcessStores]) -> None:
    """Make `stores` the process's stores under the current store config; None
    drops them, so the next use builds afresh. For tests."""
    global _STORES  # noqa: PLW0603
    key = service_config.store_config_key()
    with _STORES_LOCK:
        _STORES = None if stores is None else (key, stores)


def get_corpus_store() -> CorpusStore:
    """The process's `CorpusStore` (see `process_stores`)."""
    return process_stores().corpus

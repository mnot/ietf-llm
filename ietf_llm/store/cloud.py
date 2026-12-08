"""The cloud CorpusStore backend: a control plane + a blob plane, both in one
object store.

`CloudCorpusStore` is the CorpusStore implementation a cloud deployment uses.
It holds no storage logic of its own — it composes a `KvControlPlane` (the
compare-and-swap pointer / lease / slot / status keys) and a `BlobStore`
(immutable whole-object version content), and stages materialised versions onto
a local scratch directory. In production both are one S3-compatible bucket
(`S3KvStore` + `S3BlobStore` over a shared `S3Bucket`); in tests they are an
in-memory KvStore and a `file://` blob dir. The bucket layout (see
`docs/architecture.md`):

    corpora/<name>/pointer | lease | status    control keys (compare-and-swap)
    corpora/<name>/versions/<version>/...       immutable version content
    corpora/<name>/versions/<version>/manifest.json  the version's manifest
    fleet/slots                                 the cross-corpora gather semaphore
    fleet/singletons/<name>/...                 the same keys for a fleet singleton

Publish ordering is the load-bearing invariant: content blobs (and the
manifest) go to a *fresh* version prefix first (invisible — nothing references
it), then the pointer is flipped. An interruption before that flip leaves the
prior version current and the staged blobs orphaned, never a torn read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import AbstractContextManager, ExitStack, contextmanager
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    TypeVar,
)

from typing_extensions import override

from .. import freshness
from ..atomicio import (
    FLOCK_AVAILABLE,
    STALE_STAGING_SECONDS,
    TMP_SUFFIX,
    atomic_open,
    carry_over_file,
    exclusive_if_free,
    hold_dir,
    remove_if_abandoned,
    scratch_sibling_name,
    shared_lock,
    stage_split_dir,
    swap_dirs,
)
from ..log import LogLevel, Verbosity, log
from ..paths import (
    GATHER_STATUS_NAME,
    HELD_VERSION_NAME,
    INDEX_FILE_NAMES,
    checked_corpus,
    get_index_dir,
)
from .blobs import BlobStore, parallel_each
from .capabilities import (
    CLOUD,
    PROBE_PREFIX,
    LeaseInfo,
    SingletonCheck,
    SlotInfo,
    VersionInfo,
)
from .control import KvControlPlane, key_prefix
from .corpus import (
    CorpusStore,
    LeaseLost,
    ProcessStores,
    VersionVanished,
    clean_relpath,
    pinned_version,
    pinned_versions_in_use,
    staging,
)
from .kv import ABSENT, KvStore
from .singleton import is_singleton, publishable

_T = TypeVar("_T")

#: The staging dir `_materialise_version` names `<version>.tmp.<hex>`.
_STAGING_TMP_RE = re.compile(r".+\.tmp\.[0-9a-f]{8}")

#: Per-version manifest, stored as a blob inside the version prefix and stripped
#: from the materialised tree so it never re-enters a re-gather workspace.
_MANIFEST = "manifest.json"

#: `extra_files` entries that may legitimately vanish between being listed
#: (`gather.lifecycle.index_extra_files`) and being read (`publish`'s upload
#: below): SQLite's own WAL/SHM checkpoint, entirely outside our control.
#: Deliberately narrow — `embeddings.db` and `topics.json` vanishing is never
#: benign and must still fail the publish loudly, same as a workspace file
#: vanishing, per `_materialise_version`'s "a lost blob fails loudly" guarantee.
_VANISH_TOLERANT_EXTRA_FILES = frozenset({"embeddings.db-wal", "embeddings.db-shm"})

#: Compare-and-swap attempts for the owning gather's status write.
_STATUS_RETRIES = 8

#: Process-global current-version cache: (cache_key, corpus) -> (version,
#: monotonic expiry). Keyed by the control-plane identity (its locator) so two
#: stores over different control planes in one process never share entries.
#: Caches None too (negative caching), so a burst of lookups for an absent
#: corpus also collapses to one control-plane call. Off unless a positive TTL is
#: configured. See `service_config.resolve_ttl`.
_RESOLVE_CACHE: Dict[Tuple[str, str], Tuple[Optional[str], float]] = {}
_RESOLVE_LOCK = threading.Lock()


_FLOCK_WARNED = False
_FLOCK_WARNED_LOCK = threading.Lock()


def _warn_flock_unavailable(err: Optional[OSError]) -> None:
    """Say once per process that cross-process version pinning is off. It falls
    back to in-process pins, which is all the reaper honoured before holds."""
    global _FLOCK_WARNED  # noqa: PLW0603
    with _FLOCK_WARNED_LOCK:
        if _FLOCK_WARNED:
            return
        _FLOCK_WARNED = True
    detail = f": {type(err).__name__}: {err}" if err is not None else ""
    log(
        "store: cross-process version pinning unavailable on this filesystem "
        f"(flock refused){detail}; only this process's pins protect a version "
        "from the scratch reaper",
        Verbosity.STATUS,
        level=LogLevel.WARN,
    )


def _clear_resolve_cache() -> None:
    """Drop every cached current-version entry (test seam / hard reset)."""
    with _RESOLVE_LOCK:
        _RESOLVE_CACHE.clear()


def _checked_info(raw: Optional[str]) -> Dict[str, Any]:
    """The fields of a singleton's `checked` record, empty when absent or unreadable."""
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


_STAGE_LOCKS: Dict[str, threading.Lock] = {}
_STAGE_LOCKS_GUARD = threading.Lock()


def _stage_lock(dest_root: str) -> threading.Lock:
    """The lock that serialises materialising the version at `dest_root`. One per
    destination, kept for the life of the process (a few bytes each)."""
    with _STAGE_LOCKS_GUARD:
        return _STAGE_LOCKS.setdefault(dest_root, threading.Lock())


_VERSION_STAMP = "%Y%m%dT%H%M%SZ"


def _new_version() -> str:
    """A unique, lexically-sortable version token: a UTC timestamp plus a short
    random suffix so two publishes in the same second do not collide."""
    stamp = datetime.now(timezone.utc).strftime(_VERSION_STAMP)
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _version_time(version: str) -> Optional[datetime]:
    """The UTC publish time embedded in a version token (`_new_version`'s
    `<stamp>-<suffix>`), or None if it doesn't parse. Used by `gathered_at` so
    a cron has a gather-time fallback without a manifest fetch."""
    try:
        when = datetime.strptime(version.split("-", 1)[0], _VERSION_STAMP)
    except ValueError:
        return None
    return when.replace(tzinfo=timezone.utc)


def _content_prefix(corpus: str, version: str) -> str:
    """The blob prefix holding one version's immutable content (and manifest)."""
    return f"{key_prefix(corpus)}/versions/{version}/"


def _versions_prefix(corpus: str) -> str:
    """The blob prefix under which every one of `corpus`'s version trees lives."""
    return f"{key_prefix(corpus)}/versions/"


def _held_paths(corpus: str, workspace: str) -> Dict[str, str]:
    """Version-relative path -> local path for what a publish of `workspace`
    uploads: its tree, plus the index files a split `IETF_LLM_INDEX_DIR` keeps
    apart (the round trip `seed_workspace` relocates). Workspace files win a
    clash, as in `publish`."""
    paths: Dict[str, str] = {}
    index_dir = os.path.join(get_index_dir(), corpus)
    if os.path.realpath(index_dir) != os.path.realpath(workspace):
        for name in INDEX_FILE_NAMES:
            path = os.path.join(index_dir, name)
            if os.path.isfile(path):
                paths[name] = path
    for dirpath, _dirs, names in os.walk(workspace):
        for name in names:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, workspace).replace(os.sep, "/")
            if not name.endswith(TMP_SUFFIX) and rel not in (
                GATHER_STATUS_NAME,
                HELD_VERSION_NAME,
            ):
                paths[rel] = path
    return paths


def _held_digest(paths: Dict[str, str]) -> str:
    """A digest of each file's path, size and mtime: any write, removal or
    addition changes it. Raises OSError if a file has gone.

    A same-size rewrite within one mtime tick of the stat (coarse clocks tick
    every few ms) would still match; nothing writes a workspace in that window."""
    held = []
    for rel, path in sorted(paths.items()):
        stat = os.stat(path)
        held.append((rel, stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps(held).encode("utf-8")).hexdigest()


def _record_held(workspace: str, version: str, digest: str) -> None:
    # Best effort: without the record, the next gather downloads the version.
    try:
        with atomic_open(os.path.join(workspace, HELD_VERSION_NAME)) as handle:
            json.dump({"version": version, "digest": digest}, handle)
    except OSError:
        pass


def _forget_held(workspace: str) -> None:
    try:
        os.remove(os.path.join(workspace, HELD_VERSION_NAME))
    except OSError:
        pass


def _holds(corpus: str, workspace: str, version: str) -> bool:
    """Whether `workspace` is still exactly `version` as last seeded or
    published here."""
    try:
        with open(
            os.path.join(workspace, HELD_VERSION_NAME), encoding="utf-8"
        ) as handle:
            record = json.load(handle)
        return (
            isinstance(record, dict)
            and record.get("version") == version
            and record.get("digest") == _held_digest(_held_paths(corpus, workspace))
        )
    except (OSError, ValueError):
        return False


def build_cloud_stores() -> ProcessStores:
    """Construct the cloud backend from service config, or raise ValueError if it
    is selected but under-configured. The corpus store's control and blob planes
    and the per-WG config store share one S3-compatible bucket, and so one pair
    of boto3 clients. The serve path surfaces config problems earlier via boot-time
    validation; this guards the CLI / gather path too."""
    from ..config import service as service_config  # noqa: PLC0415
    from ..config.store import CloudConfigStore  # noqa: PLC0415

    store_url = service_config.store_url()
    if not store_url:
        raise ValueError(
            "cloud corpus store selected but not configured: missing "
            "IETF_LLM_STORE_URL"
        )
    if not store_url.startswith("s3://"):
        raise ValueError(
            "the cloud store is object-store only: IETF_LLM_STORE_URL must be an "
            f"s3:// locator (got {store_url!r})"
        )
    try:
        from .blobs_s3 import (  # noqa: PLC0415
            S3BlobStore,
        )
        from .kv_s3 import (  # noqa: PLC0415
            S3KvStore,
        )
        from botocore.exceptions import BotoCoreError  # noqa: PLC0415

        from .s3 import S3Bucket  # noqa: PLC0415
    except ImportError as err:
        raise ValueError(
            "an s3:// store needs the 's3' extra (pip install ietf-llm[s3])"
        ) from err
    try:
        bucket = S3Bucket(store_url)
    except BotoCoreError as err:
        # e.g. AWS_PROFILE names a profile that does not exist.
        raise ValueError(f"cannot set up the S3 client: {err}") from err
    # Two KvStores over the bucket: the control plane's (pointer / lease / slot /
    # status / per-WG config) on the short-timeout client, and the auxiliary
    # keys' (the gather accelerator caches, the fleet routing table), which can
    # be megabytes, on the bulk one. The blob plane shares the same bucket via
    # its own handle.
    kv = S3KvStore(bucket)
    control = KvControlPlane(S3KvStore(bucket, control=True))
    resolve_ttl = service_config.resolve_ttl()
    corpus = CloudCorpusStore(
        control,
        S3BlobStore(bucket),
        service_config.scratch_dir(),
        resolve_ttl=resolve_ttl,
        retain_versions=service_config.retain_versions(),
        cache_key=store_url,
        kv=kv,
    )
    config = CloudConfigStore(control, resolve_ttl=resolve_ttl, cache_key=store_url)
    return ProcessStores(corpus, config)


def _carries_stop(stored: str, status: Dict[str, Any]) -> bool:
    """Whether the stored status record holds a stop for the live gather that
    `status` records, which the owner has not yet seen."""
    token_hash = status.get("cancel_token_sha256")
    if not token_hash or status.get("state") not in ("queued", "running"):
        return False
    try:
        held = json.loads(stored)
    except ValueError:
        return False
    return (
        isinstance(held, dict)
        and held.get("cancel_requested") is True
        and held.get("cancel_token_sha256") == token_hash
    )


class CloudCorpusStore(CorpusStore):
    """CorpusStore over a compare-and-swap control plane + an immutable blob
    store, materialising versions onto `scratch_dir`."""

    capabilities = CLOUD

    def __init__(
        self,
        control: KvControlPlane,
        blobs: BlobStore,
        scratch_dir: str,
        *,
        resolve_ttl: float = 0.0,
        retain_versions: int = 2,
        cache_key: str = "",
        kv: Optional[KvStore] = None,
    ) -> None:
        self._control = control
        self._blobs = blobs
        self._scratch = scratch_dir
        # The raw KvStore, for the gather-cache sync's auxiliary keys. Optional so
        # tests can construct a store without one (gather-cache sync then no-ops);
        # `build_cloud_stores` always supplies the bucket-backed store.
        self._kv = kv
        # Current-version caching is opt-in: off (ttl 0) for direct construction,
        # configured to a short TTL by `build_cloud_stores`. `cache_key` scopes the
        # process-global cache to this control plane.
        self._resolve_ttl = resolve_ttl
        # How many published versions a publish keeps before reaping older blobs
        # (current + previous by default); floored at 1 so the current version is
        # never a reap candidate. See `service_config.retain_versions`.
        self._retain_versions = max(1, retain_versions)
        self._cache_key = cache_key
        # corpus -> (version, files the version's manifest lists). One slot per
        # corpus: a version is immutable, so its manifest never goes stale, and
        # a newer version simply replaces it. See `_version_files`.
        self._manifests: Dict[str, Tuple[str, FrozenSet[str]]] = {}
        self._manifests_lock = threading.Lock()
        # The last corpus listing and its monotonic expiry; see `_published`.
        self._corpora: Optional[Tuple[Dict[str, str], float]] = None
        self._corpora_gen = 0
        self._corpora_lock = threading.Lock()

    def list_corpora(self) -> List[str]:
        return list(self._published())

    @override
    def gathered_times(self) -> Dict[str, Optional[datetime]]:
        # From the listing's pointer values, so a sweep over every corpus adds no
        # requests of its own and stages nothing.
        return {n: _version_time(v) for n, v in self._published().items()}

    def _published(self) -> Dict[str, str]:
        # Cached for the resolve TTL: a new corpus shows within that bound, as a
        # new version does, and a publish here drops the entry so the publisher
        # sees its own first publish at once. Failures are never cached, and a
        # listing that overlapped a publish is not cached either: it may predate
        # the flip.
        if self._resolve_ttl <= 0:
            return self._control.published_versions()
        with self._corpora_lock:
            cached, gen = self._corpora, self._corpora_gen
        if cached is not None and cached[1] > time.monotonic():
            return dict(cached[0])
        found = self._control.published_versions()
        with self._corpora_lock:
            if gen == self._corpora_gen:
                self._corpora = (found, time.monotonic() + self._resolve_ttl)
        return dict(found)

    def resolve_current(self, corpus: str) -> Optional[str]:
        # A short-TTL cache so a burst of reads coalesces to one control-plane
        # call (the cloud control plane is a per-request HTTP hop to the object
        # store). Versions are immutable and the pointer changes only on publish,
        # so a stale hit just serves a valid older version for up to the TTL;
        # the publishing process
        # refreshes its own entry immediately (see `publish`). Concurrent misses
        # may each resolve within the window — no single-flight, which a short
        # TTL makes cheap.
        checked_corpus(corpus)
        if self._resolve_ttl <= 0:
            return self._control.resolve_current(corpus)
        key = (self._cache_key, corpus)
        with _RESOLVE_LOCK:
            entry = _RESOLVE_CACHE.get(key)
            if entry is not None and entry[1] > time.monotonic():
                return entry[0]
        # Resolve outside the lock so a slow control-plane call doesn't serialise
        # every reader.
        version = self._control.resolve_current(corpus)
        with _RESOLVE_LOCK:
            _RESOLVE_CACHE[key] = (version, time.monotonic() + self._resolve_ttl)
        return version

    def _cache_version(self, corpus: str, version: Optional[str]) -> None:
        """Write `version` straight into the current-version cache (write-through
        on publish), so the publishing process serves what it just published with
        no extra control-plane round trip. No-op when caching is off."""
        if self._resolve_ttl <= 0:
            return
        with _RESOLVE_LOCK:
            _RESOLVE_CACHE[(self._cache_key, corpus)] = (
                version,
                time.monotonic() + self._resolve_ttl,
            )

    def _cached_current_version(self, corpus: str) -> Optional[str]:
        """`corpus`'s pinned or cached current version, *without ever making a
        live control-plane call* — unlike `resolve_current`, a cache miss (a
        cold cache, an expired TTL, or resolve-caching disabled entirely)
        answers None rather than resolving. "Unknown without asking", not "no
        current version": a real read elsewhere in the same TTL window keeps
        this warm.

        For `materialised_cache_dir` / `materialised_corpus_dir`, whose whole
        point is to answer a per-corpus sweep (`/health`, `/metrics`,
        `list_corpora`) with zero upstream calls (R18) — resolving a version
        live on a cache miss would turn that guarantee into "no *blob*
        download", which the sweep's own docstrings don't promise and a slow
        or unreachable control plane can still turn into per-corpus latency
        or failures on an endpoint that must never flap for that reason."""
        pinned = pinned_version(corpus)
        if pinned is not None:
            return pinned
        if self._resolve_ttl <= 0:
            return None
        with _RESOLVE_LOCK:
            entry = _RESOLVE_CACHE.get((self._cache_key, corpus))
        if entry is not None and entry[1] > time.monotonic():
            return entry[0]
        return None

    def _staged_root(self, corpus: str, version: str) -> str:
        """Stage `version` on this replica's scratch and return its root dir.
        Versions are immutable, so a materialised copy is reusable — only fetch
        on a miss. Raises FileNotFoundError if the version's blobs are absent or
        incomplete (e.g. reaped by version GC)."""
        dest_root = os.path.join(self._scratch, checked_corpus(corpus), version)
        if os.path.isdir(dest_root):
            return dest_root
        # One download per version per process: concurrent first reads wait for
        # the first rather than each fetching (and writing) their own copy.
        with staging(corpus), _stage_lock(dest_root):
            if not os.path.isdir(dest_root):
                self._materialise_version(corpus, version, dest_root)
        return dest_root

    def _stage_current(self, corpus: str) -> Optional[Tuple[str, str]]:
        """Resolve `corpus`'s version and stage it, returning (version, dest_root)
        — or None when the corpus has no current version. Recovery from a reaped
        version is `_with_current`'s."""
        return self._with_current(
            corpus, lambda version: (version, self._staged_root(corpus, version))
        )

    def _with_current(self, corpus: str, read: Callable[[str], _T]) -> Optional[_T]:
        """Run `read(version)` against `corpus`'s version (honouring a
        request-scoped pin so all of a request's reads stay on one version even
        if a publish lands mid-request, G-1) — or return None when the corpus has
        no current version.

        Recovers from the version being reaped out from under a cold read (the
        couple-with-GC case): on a FileNotFoundError from `read`, re-resolve
        the pointer **cache-bypassing** and write it through the resolve cache
        (without the write-through, every retry re-resolves the same dead version
        until the TTL lapses). Then:
          - a *different* version is now current → the read was stale: for an
            unpinned read retry the materialise once on it; for a pinned read
            raise VersionVanished so the tool wrapper can re-run on a fresh pin
            (we must not silently swap versions inside one pinned read).
          - the *same* version comes back → it is still the live pointer, so this
            is genuine data loss, not supersession: re-raise the hard error
            rather than dressing it up as 'a newer version exists'."""
        pinned = pinned_version(corpus)
        version = pinned or self.resolve_current(corpus)
        if version is None:
            return None
        try:
            return read(version)
        except FileNotFoundError:
            fresh = self._control.resolve_current(corpus)
            self._cache_version(corpus, fresh)
            if fresh is None or fresh == version:
                raise
            if pinned is not None:
                raise VersionVanished(corpus, version, fresh) from None
            return read(fresh)

    def _version_files(self, corpus: str, version: str) -> FrozenSet[str]:
        """The version-relative paths `version`'s manifest lists, fetched with one
        GET and kept per corpus for as long as that version stays the one asked
        about. Raises FileNotFoundError when the manifest is gone (reaped), like
        a materialise of the same version would."""
        with self._manifests_lock:
            held = self._manifests.get(corpus)
        if held is not None and held[0] == version:
            return held[1]
        try:
            raw = self._blobs.get(_content_prefix(corpus, version) + _MANIFEST)
        except FileNotFoundError:
            raise FileNotFoundError(
                f"version {version} of '{corpus}' is incomplete: no manifest"
            ) from None
        files = frozenset(json.loads(raw).get("files") or [])
        with self._manifests_lock:
            self._manifests[corpus] = (version, files)
        return files

    def has_file(self, corpus: str, relpath: str) -> bool:
        # Answered from the manifest -- the version's own list of what it holds
        # -- so it costs one small GET per version rather than the version's
        # content. A version already staged here is checked on disk instead,
        # which needs no round trip at all and agrees with the manifest (a stage
        # is verified against it). Not a networked-read exception: it is the same
        # storage-seam read as `local_cache_dir`, just narrower.
        rel = clean_relpath(relpath)
        if rel is None:
            return False

        def _present(version: str) -> bool:
            root = os.path.join(self._scratch, corpus, version)
            if os.path.isdir(root):
                return os.path.isfile(os.path.join(root, "files", rel))
            return f"files/{rel}" in self._version_files(corpus, version)

        return bool(self._with_current(corpus, _present))

    def list_files(self, corpus: str, subdir: str) -> List[str]:
        # Like `has_file`: a staged version is listed on disk, anything else from
        # the manifest (one small GET, kept per version), never the content.
        rel = clean_relpath(subdir)
        if rel is None:
            return []

        def _listed(version: str) -> List[str]:
            root = os.path.join(self._scratch, corpus, version)
            if os.path.isdir(root):
                directory = os.path.join(root, "files", rel)
                if not os.path.isdir(directory):
                    return []
                return sorted(
                    name
                    for name in os.listdir(directory)
                    if os.path.isfile(os.path.join(directory, name))
                )
            prefix = f"files/{rel}/"
            return sorted(
                path[len(prefix) :]
                for path in self._version_files(corpus, version)
                if path.startswith(prefix) and "/" not in path[len(prefix) :]
            )

        return self._with_current(corpus, _listed) or []

    def local_cache_dir(self, corpus: str) -> Optional[str]:
        staged = self._stage_current(corpus)
        if staged is None:
            return None
        files_dir = os.path.join(staged[1], "files")
        return files_dir if os.path.isdir(files_dir) else None

    def local_corpus_dir(self, corpus: str) -> Optional[str]:
        # The staged version root itself — `<scratch>/<corpus>/<version>/` — so a
        # reader of a root-level artifact (`documents.json`) reads the *published
        # version's* copy rather than a `<cache>/<corpus>/…` path that never
        # exists on a reader replica. Resolved through the same stage-and-recover
        # path as local_cache_dir, so it honours the request pin; unlike that
        # method it does not require `files/`, since a root artifact is
        # independent of it.
        staged = self._stage_current(corpus)
        return staged[1] if staged is not None else None

    @override
    def materialised_cache_dir(self, corpus: str) -> Optional[str]:
        # Read-only, non-fetching, and never a live control-plane call either
        # (_cached_current_version, not resolve_current): return the version's
        # files dir only if it is already staged on this replica's scratch.
        # Cheap discovery paths (the `list_corpora` classification) use this
        # so they never download every corpus's blobs -- or block on the
        # control plane -- just to read group.md; they degrade to
        # config-only on a None. (Unlike `local_cache_dir`, which
        # materialises on a miss.)
        version = self._cached_current_version(corpus)
        if version is None:
            return None
        files_dir = os.path.join(self._scratch, corpus, version, "files")
        return files_dir if os.path.isdir(files_dir) else None

    @override
    def materialised_corpus_dir(self, corpus: str) -> Optional[str]:
        # The corpus-root counterpart of materialised_cache_dir, same
        # non-fetching, no-live-call contract: the version root only if
        # already staged on this replica's scratch, so freshness.py's
        # sentinel readers (used from /health, /metrics, and other
        # per-corpus sweeps) can never turn into a blob download *or* a
        # control-plane round trip (R18: no upstream call, not "no blob
        # download"). Unlike materialised_cache_dir it does not require
        # `files/`, matching local_corpus_dir.
        version = self._cached_current_version(corpus)
        if version is None:
            return None
        root = os.path.join(self._scratch, corpus, version)
        return root if os.path.isdir(root) else None

    def local_index_dir(self, corpus: str) -> Optional[str]:
        # The version's `embeddings.db` sits directly under the version root, so
        # this is the corpus root — same answer, said once. (The two diverge on
        # the local backend, where the index dir is relocatable via
        # IETF_LLM_INDEX_DIR; here the index travels inside the version.)
        return self.local_corpus_dir(corpus)

    def _fetch_version_to(self, corpus: str, version: str, tmp: str) -> None:
        """Materialise a version's content into `tmp` and verify every file the
        manifest lists is present. The manifest travels with the content (a blob
        in the version prefix); it is read for the expected-file list and then
        removed from `tmp`, so it never lands in the served tree or re-enters a
        re-gather workspace. Raises FileNotFoundError on an incomplete version (a
        lost manifest or blob) so a caller never stages a partial tree as whole."""
        self._blobs.materialise_prefix(_content_prefix(corpus, version), tmp)
        manifest_path = os.path.join(tmp, _MANIFEST)
        if not os.path.isfile(manifest_path):
            raise FileNotFoundError(
                f"version {version} of '{corpus}' is incomplete: no manifest"
            )
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        os.remove(manifest_path)
        expected = list(manifest.get("files") or [])
        missing = [f for f in expected if not os.path.isfile(os.path.join(tmp, f))]
        if missing:
            raise FileNotFoundError(
                f"version {version} of '{corpus}' is incomplete: missing "
                + ", ".join(sorted(missing)[:5])
            )

    def _materialise_version(self, corpus: str, version: str, dest_root: str) -> None:
        """Materialise a version onto local scratch **atomically and verified**:
        fetch into a temp dir, check every file the manifest lists is present,
        then rename into place. So a present `dest_root` is always a complete,
        verified copy — a crash or a concurrent fetch cannot leave a partial tree
        that a reader serves as if whole, and a lost blob fails loudly rather than
        silently dropping a file from the materialised tree."""
        tmp = f"{dest_root}.tmp.{uuid.uuid4().hex[:8]}"
        try:
            os.makedirs(tmp)
            with hold_dir(tmp):
                self._fetch_version_to(corpus, version, tmp)
            os.makedirs(os.path.dirname(dest_root), exist_ok=True)
            try:
                os.rename(tmp, dest_root)
            except OSError:
                # Another materialise won the race and dest_root now exists; use
                # it. Re-raise only if it genuinely failed to appear.
                if not os.path.isdir(dest_root):
                    raise
        finally:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
        # A new version just landed on this replica's scratch; sweep older ones.
        self._reap_scratch(corpus, version)

    def _current_uncached(self, corpus: str) -> Optional[str]:
        # Past the resolve cache: a version another host published since this
        # process last looked must not be mistaken for the one held here. The
        # gather holds the lease, so nothing moves the pointer after this.
        version = self._control.resolve_current(corpus)
        self._cache_version(corpus, version)
        return version

    @override
    def held_version(self, corpus: str, dest_root: str) -> Optional[str]:
        version = self._current_uncached(corpus)
        if version is None or not _holds(corpus, dest_root, version):
            return None
        return version

    @override
    def seed_workspace(self, corpus: str, dest_root: str) -> Optional[str]:
        # Materialise the current published version into the gather workspace so
        # an incremental gather on a fresh replica builds on prior output
        # instead of starting cold. Returns the version seeded, or None if none
        # is published yet (first-ever gather — nothing to seed) or the
        # workspace already holds it.
        version = self._current_uncached(corpus)
        if version is None or _holds(corpus, dest_root, version):
            return None
        index_dir = os.path.join(get_index_dir(), corpus)
        # In the default layout the index dir *is* the workspace, so the
        # version's top-level `embeddings.db` belongs in the swapped tree. When
        # IETF_LLM_INDEX_DIR splits the index onto a separate (e.g. tmpfs) dir,
        # the DB must instead land where build_index reads/writes it.
        split_index = os.path.realpath(index_dir) != os.path.realpath(dest_root)
        tmp = scratch_sibling_name(dest_root, "seed")
        index_tmp: Optional[str] = None
        try:
            os.makedirs(tmp)
            with hold_dir(tmp):
                self._fetch_version_to(corpus, version, tmp)
            if split_index:
                # Relocate the version's index files (only) so `files/` plus
                # the root-level machinery a gather writes beside it
                # (`documents.json`, `materials.json`, the freshness
                # sentinels) stay in the swapped workspace — the version root
                # is the corpus root, so all of that rode along with
                # `embeddings.db` and is otherwise indistinguishable from it
                # (issue #224). `INDEX_FILE_NAMES` is the one list shared with
                # `gather.lifecycle.index_extra_files`, the write side of this
                # same round trip.
                new_names = {
                    name
                    for name in os.listdir(tmp)
                    if name in INDEX_FILE_NAMES
                    and os.path.isfile(os.path.join(tmp, name))
                }
                # Nothing to relocate: leave index_dir untouched rather than
                # staging and swapping it for an unchanged copy of itself —
                # a version that carries no index files (e.g. an
                # externally-sourced member) needs no index-dir swap at all.
                # Staged into a fresh temp dir, not the live index_dir: two
                # directory renames (this one, the workspace swap below)
                # can't happen as one atomic step, so both new trees are
                # fully ready *before* either swap touches live state.
                if new_names:
                    index_tmp = stage_split_dir(index_dir, "seed", tmp, new_names)
            os.makedirs(os.path.dirname(dest_root), exist_ok=True)

            # Both new trees (and their parents) are fully ready; only the
            # swaps themselves remain. The index swaps in first so a
            # concurrent reader can only ever see a stale workspace paired
            # with an already-updated index, never the reverse (a fresh
            # workspace paired with a stale index would be a materially
            # worse inconsistency — search results referencing content the
            # index doesn't have). `swap_dirs` treats the two as one unit: if
            # the later swap fails, the first is unwound too, so a seed
            # either lands as a whole or leaves dest_root/index_dir exactly
            # as they were,
            # never a mix of two versions.
            swaps: List[Tuple[str, str]] = []
            if index_tmp is not None:
                swaps.append((index_dir, index_tmp))
            swaps.append((dest_root, tmp))
            # An older version can carry the publishing gather's record,
            # `running` included; keep this gather's own record instead. Last
            # before the swap, so a status write is rarely lost in between.
            carry_over_file(GATHER_STATUS_NAME, dest_root, tmp)
            swap_dirs(swaps)
        finally:
            for path in (tmp, index_tmp):
                if path is not None and os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
        try:
            _record_held(
                dest_root, version, _held_digest(_held_paths(corpus, dest_root))
            )
        except OSError:
            pass
        return version

    @override
    def hydrate_gather_caches(self, corpus: str) -> List[str]:
        # Restore the gather accelerator caches from the KvStore before a gather,
        # so a fresh replica revalidates instead of re-hitting rate-limited
        # upstreams. Lazily imported so the read-only serve path never pulls the
        # gather modules (consistent with the import dodge in get_corpus_store).
        if self._kv is None:
            return []
        from . import cache_sync  # noqa: PLC0415

        return cache_sync.hydrate(self._kv, corpus)

    @override
    def persist_gather_caches(self, corpus: str) -> List[str]:
        if self._kv is None:
            return []
        from . import cache_sync  # noqa: PLC0415

        return cache_sync.persist(self._kv, corpus)

    @override
    def clear_gather_caches(self, corpus: str) -> None:
        if self._kv is None:
            return
        from . import cache_sync  # noqa: PLC0415

        cache_sync.clear(self._kv, corpus)

    @override
    def routing_fleet_table(self) -> Optional[Dict[str, Dict[str, Any]]]:
        # One GET of the fleet key routes the whole fleet — no per-corpus version
        # materialisation. publish() merged each corpus's entry. An empty dict
        # (not None) even when _kv is absent: the cloud reader must not fall back
        # to a local topics.json scan, which would materialise versions.
        if self._kv is None:
            return {}
        from ..corpus import routing  # noqa: PLC0415

        return routing.read_fleet_table(self._kv)

    def _merge_routing_entry(self, corpus: str) -> None:
        # Merge this corpus's routing centroids into the fleet key, so
        # which_corpus can rank the version we just published. Read the sidecar
        # straight off local scratch (it sits beside the index the gather just
        # wrote) rather than through local_index_dir, which would materialise a
        # version. Best-effort: never fail an already-succeeded publish.
        if self._kv is None:
            return
        from ..corpus import routing  # noqa: PLC0415
        from ..embeddings.topics import (  # noqa: PLC0415
            routing_projection,
        )

        path = os.path.join(get_index_dir(), corpus, "topics.json")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                topics = json.load(handle)
        except (OSError, ValueError):
            return
        entry = routing_projection(topics)
        if entry is not None:
            routing.persist_corpus_entry(self._kv, corpus, entry)

    def _use_lock_path(self, corpus: str, version: str) -> str:
        """The file whose flock marks `version` of `corpus` as in use by some
        process sharing this scratch dir. Dot-prefixed and not a directory, so
        the reaper's own listing passes over it."""
        return os.path.join(self._scratch, checked_corpus(corpus), f".{version}.use")

    @override
    def hold_version(self, corpus: str, version: str) -> "AbstractContextManager[None]":
        return self._hold_version(corpus, version)

    @contextmanager
    def _hold_version(self, corpus: str, version: str) -> Generator[None, None, None]:
        with ExitStack() as stack:
            try:
                stack.enter_context(shared_lock(self._use_lock_path(corpus, version)))
            except OSError as err:
                # Only the in-process pin protects this read from now on.
                _warn_flock_unavailable(err)
            yield

    def _reap_scratch(self, corpus: str, current_version: str) -> None:
        """Delete this host's materialised version dirs for `corpus` that are no
        longer in use, bounding scratch (otherwise every gather leaves one full
        corpus copy on local disk forever — RAM, if scratch is tmpfs).

        Keeps the version just materialised, the resolve-cache current one (about
        to be served to imminent reads), and any held by an in-flight request —
        in this process (`pinned_versions_in_use`) or another one sharing the
        scratch dir (`hold_version`'s flock, which the OS drops if its holder
        dies). Without flock there is no way to tell, so nothing is reaped.
        Best-effort: a failure never breaks a read, and reaping is
        non-destructive anyway — blobs are immutable and retained, so a reaped
        version re-materialises on demand if read again. (The durable *blobs* are
        reaped separately on the write path by `_reap_versions` after each
        publish. See `docs/architecture.md`.)"""
        if not FLOCK_AVAILABLE:
            return
        keep = {current_version} | pinned_versions_in_use(corpus)
        with _RESOLVE_LOCK:
            cached = _RESOLVE_CACHE.get((self._cache_key, corpus))
        if cached and cached[0]:
            keep.add(cached[0])
        corpus_root = os.path.join(self._scratch, corpus)
        try:
            names = os.listdir(corpus_root)
        except OSError:
            return
        for name in names:
            if name in keep:
                continue
            full = os.path.join(corpus_root, name)
            if ".tmp." in name:
                # A staging dir: the owning materialise cleans its own, so only
                # one whose owner died (no `hold_dir`, long idle) is removed.
                # Another process on this scratch dir may be fetching into it.
                if _STAGING_TMP_RE.fullmatch(name):
                    try:
                        remove_if_abandoned(full, STALE_STAGING_SECONDS)
                    except OSError:
                        pass
                continue
            if not os.path.isdir(full):
                self._reap_orphan_lock(corpus_root, name, keep)
                continue
            lock = self._use_lock_path(corpus, name)
            with exclusive_if_free(lock) as free:
                if free is False:
                    continue
                if free is None:
                    _warn_flock_unavailable(None)
                # Unlink first: a reader already waiting on this file sees the
                # inode change and re-takes its hold on a fresh one.
                try:
                    os.unlink(lock)
                except OSError:
                    pass
                shutil.rmtree(full, ignore_errors=True)

    @staticmethod
    def _reap_orphan_lock(corpus_root: str, name: str, keep: Set[str]) -> None:
        """Remove the `.<version>.use` file `name` when nothing is staged for its
        version and nobody holds it: a pin on a version that was never (or no
        longer is) staged leaves one behind."""
        if not (name.startswith(".") and name.endswith(".use")):
            return
        version = name[1:-4]
        if version in keep or os.path.isdir(os.path.join(corpus_root, version)):
            return
        lock = os.path.join(corpus_root, name)
        with exclusive_if_free(lock) as free:
            if free is True:
                try:
                    os.unlink(lock)
                except OSError:
                    pass

    def _scan_versions(self, corpus: str) -> Tuple[List[str], Set[str]]:
        """Every version id that has content staged under `corpus`'s versions
        prefix, sorted ascending (the id embeds a UTC timestamp, so sort order is
        publish order), plus the subset that lists a manifest. The manifest is
        written after the last file and before the pointer flip, so a prefix
        without one is a failed publish's orphan: it carries a version id but
        was never complete or pointed to."""
        prefix = _versions_prefix(corpus)
        seen: Set[str] = set()
        complete: Set[str] = set()
        for key in self._blobs.list_prefix(prefix):
            rest = key[len(prefix) :] if key.startswith(prefix) else ""
            head, _, tail = rest.partition("/")
            if head:
                seen.add(head)
                if tail == _MANIFEST:
                    complete.add(head)
        return sorted(seen), complete

    def _list_versions(self, corpus: str) -> List[str]:
        """Every version id with content staged under `corpus`, ascending,
        including failed-publish orphans. Used by tests."""
        return self._scan_versions(corpus)[0]

    @override
    def stored_corpora(self) -> List[str]:
        return self._control.stored_corpora()

    @override
    def list_versions(
        self, corpus: str, *, manifests: bool = True
    ) -> List[VersionInfo]:
        # A delimiter listing names the versions without listing their files
        # (`_scan_versions` pages through every file of every version); the
        # manifest check is then one HEAD per version.
        prefix = _versions_prefix(checked_corpus(corpus))
        current = self._control.resolve_current(corpus)
        return [
            VersionInfo(
                v,
                self._blobs.exists(f"{prefix}{v}/{_MANIFEST}") if manifests else None,
                v == current,
                _version_time(v),
            )
            for v in self._blobs.list_children(prefix)
        ]

    @override
    def pointer(self, corpus: str) -> Optional[str]:
        return self._control.resolve_current(checked_corpus(corpus))

    @override
    def gather_status_record(self, corpus: str) -> Optional[Dict[str, Any]]:
        raw = self._control.get_gather_status(corpus)
        if raw is None:
            return None
        data: Dict[str, Any] = json.loads(raw)
        return data

    @override
    def singleton_confirmed(self, name: str) -> Optional[datetime]:
        check = self.singleton_checked(name)
        return check.at if check is not None else None

    @override
    def lease(self, corpus: str) -> Optional[LeaseInfo]:
        return self._control.lease_info(checked_corpus(corpus))

    @override
    def gather_slots(self) -> Dict[str, SlotInfo]:
        return self._control.gather_slots()

    @override
    def conditional_write_problems(self) -> List[str]:
        return self._control.conditional_write_problems()

    @override
    def probe_reads(self) -> int:
        return self._control.probe_reads()

    @override
    def delete_problems(self) -> List[str]:
        return self._blobs.delete_problems(f"{PROBE_PREFIX}{uuid.uuid4().hex}/")

    @override
    def set_current_version(
        self, corpus: str, version: str, expect: Optional[str]
    ) -> bool:
        prefix = _versions_prefix(checked_corpus(corpus))
        if not self._blobs.exists(f"{prefix}{version}/{_MANIFEST}"):
            raise ValueError(f"version {version} of {corpus!r} is not stored complete")
        record = self._control.pointer_record(corpus)
        if (None if record is None else record[0]) != expect:
            return False
        token: object = ABSENT if record is None else record[1]
        if not self._control.set_current(corpus, version, expect=token):
            # A transport retry of a flip that landed fails its own
            # precondition, so a refusal is a lost race only if the pointer
            # names something else.
            landed = self._control.pointer_record(corpus)
            if landed is None or landed[0] != version:
                return False
        self._cache_version(corpus, version)
        return True

    @override
    def break_lease(self, corpus: str, seen: LeaseInfo) -> bool:
        return self._control.break_lease(checked_corpus(corpus), seen)

    @override
    def remove_corpus(self, corpus: str, owner: str) -> None:
        name = checked_corpus(corpus)
        if is_singleton(name):
            raise ValueError(f"{name!r} is a shared mirror, not a corpus")

        def still_ours(step: str) -> None:
            # Also extends the lease, so a large corpus can't outlive it.
            if not self._control.confirm_lease(name, owner):
                raise LeaseLost(name, f"rm stopped before {step}")

        still_ours("deleting anything")
        self._control.delete_pointer(name)
        self._cache_version(name, None)
        with self._corpora_lock:
            self._corpora = None
            self._corpora_gen += 1
        prefix = _versions_prefix(name)
        versions = self._blobs.list_children(prefix)
        # Manifests first, as the reaper does: a version interrupted part-way
        # then reads as an unfinished upload, never as complete.
        parallel_each(
            lambda v: self._blobs.delete(f"{prefix}{v}/{_MANIFEST}"), versions
        )
        for version in versions:
            still_ours(f"deleting version {version}")
            self._blobs.delete_prefix(f"{prefix}{version}/")
        still_ours("deleting its records")
        self._control.delete_records(name)
        if self._kv is not None:
            from ..corpus import routing  # noqa: PLC0415

            from . import cache_sync  # noqa: PLC0415

            cache_sync.clear(self._kv, name)
            routing.drop_corpus_entry(self._kv, name)
        # The store has no conditional delete. Just confirmed, the lease is live
        # and ours, so only an `unlock` and a new acquire inside this gap could
        # put another holder's record here.
        still_ours("deleting its lease")
        self._control.delete_lease(name)

    @override
    def delete_stray_access(self, corpus: str) -> bool:
        return self._control.delete_stray_access(checked_corpus(corpus))

    def _reap_versions(
        self, corpus: str, current_version: str, previous: Optional[str] = None
    ) -> None:
        """Delete the blob content of `corpus`'s superseded versions, keeping the
        current one plus `retain_versions - 1` complete ones: `previous`, the
        version the pointer named before this publish, then the next-newest.

        Run on the write path **after** the pointer flip, under the gather lease,
        so no other publish is staging a prefix for this corpus concurrently —
        which means every non-retained prefix is either a fully-superseded version
        or a dead orphan from a failed publish, both safe to drop. Best-effort: a
        failure here never fails the already-succeeded publish, and blobs are
        immutable, so a missed reap just leaves cost to clean up on the next one.

        The keep-set ranks the *current* version off the control-plane pointer
        (not its id age): a version that stayed current for months then got
        superseded has an ancient id but its predecessor is the one a stale
        replica might still read, so the rule is `current + next-newest`, never
        `anything newer than X`. `previous` ranks first because it need not be
        the next-newest id: after `ietf-llm rollback` the pointer named an older
        version than the one rolled back from. Only versions with a manifest
        count as "next-newest": a half-uploaded orphan's newer id would otherwise
        take the slot of the real previous version, which is what a stale
        replica needs. A prefix that has a manifest but was never flipped is
        indistinguishable here without extra requests, and can still take a
        slot after `previous`: after a hard kill between the manifest write and
        the flip, or after a pointer write whose outcome could not be read back
        (the prefix is then kept).

        A manifest-less prefix with an id above the current version is left
        alone: it may be a peer's upload still in progress."""
        versions, complete = self._scan_versions(corpus)
        keep = {current_version}
        # Next-newest first; current may or may not be the lexically-highest
        # (it usually is), so exclude it before taking the previous ones.
        others = [
            v for v in reversed(versions) if v != current_version and v in complete
        ]
        if previous in others:
            others.remove(previous)
            others.insert(0, previous)
        keep.update(others[: max(0, self._retain_versions - 1)])
        failed: List[Tuple[str, Exception]] = []
        for version in versions:
            if version in keep or (
                version not in complete and version > current_version
            ):
                continue
            content = _content_prefix(corpus, version)
            # Manifest first: a reap that dies part-way must leave an orphan, not
            # a manifest-bearing prefix with its files gone. One version that
            # cannot be deleted must not stop the others being reaped.
            try:
                self._blobs.delete(content + _MANIFEST)
                self._blobs.delete_prefix(content)
            except Exception as err:  # noqa: BLE001
                failed.append((version, err))
        if failed:
            version, err = failed[0]
            raise RuntimeError(
                f"{len(failed)} version(s) not reaped; first: {version}: "
                f"{type(err).__name__}: {err}"
            )

    def _discard_staged(self, prefix: str) -> None:
        """Best-effort removal of a refused publish's own staged version. Only
        for a publish that has definitely not flipped the pointer: nothing
        references the prefix, so deleting it cannot hurt a reader."""
        try:
            # Manifest first, as in the reap: a partial refusal must leave an
            # orphan, not a manifest-bearing prefix with files missing.
            self._blobs.delete(prefix + _MANIFEST)
            self._blobs.delete_prefix(prefix)
        except Exception as err:  # noqa: BLE001
            log(
                f"store: could not remove the refused publish at {prefix}: "
                f"{type(err).__name__}: {err}",
                Verbosity.STATUS,
                level=LogLevel.WARN,
            )

    def _discard_unless_flipped(self, corpus: str, version: str, prefix: str) -> None:
        """Remove a staged version after a pointer write that raised. The write may
        have landed before the error, so discard only if the pointer is readable
        and names something else; otherwise keep the prefix, since a leftover
        orphan costs storage but a deleted live version loses data."""
        try:
            if self._control.resolve_current(corpus) == version:
                return
        except Exception:  # noqa: BLE001
            return
        self._discard_staged(prefix)

    def publish(
        self,
        corpus: str,
        workspace: str,
        version: Optional[str] = None,
        *,
        extra_files: Optional[Dict[str, str]] = None,
        lease_owner: Optional[str] = None,
    ) -> str:
        version = version or _new_version()
        prefix = _content_prefix(corpus, version)
        # Recorded again below only once the flip lands.
        _forget_held(workspace)
        # Fence the flip (see the end of this method). The holder check here only
        # lets a zombie refuse before, rather than after, minutes of uploading;
        # the pointer token is read first so that a pass proves nobody else held
        # the lease, hence nobody else published, since the token was read.
        prior = self._control.pointer_record(corpus)
        expect_pointer: object = ABSENT if prior is None else prior[1]
        if lease_owner is not None and (
            self._control.lease_holder(corpus, expired_ok=True) != lease_owner
        ):
            raise LeaseLost(corpus, "another gatherer holds it; nothing published")
        staged: Dict[str, str] = {}
        # Stage every file in the workspace to the fresh version prefix, plus any
        # extra_files (e.g. an index living outside the cache), keyed by their
        # version-relative path. Nothing references this prefix yet, so a partial
        # upload is invisible. Workspace files win on a key clash.
        for rel, abs_path in (extra_files or {}).items():
            staged[rel.replace(os.sep, "/")] = abs_path
        for dirpath, _dirs, names in os.walk(workspace):
            for name in names:
                if name.endswith(TMP_SUFFIX):
                    continue  # an in-flight or leaked atomic-write temp
                abs_path = os.path.join(dirpath, name)
                rel = os.path.relpath(abs_path, workspace).replace(os.sep, "/")
                if rel in (GATHER_STATUS_NAME, HELD_VERSION_NAME):
                    continue  # this host's own records, not corpus content
                staged[rel] = abs_path
        held: Optional[str] = None
        if is_singleton(corpus):
            staged = {
                rel: path for rel, path in staged.items() if publishable(corpus, rel)
            }
        elif staged == _held_paths(corpus, workspace):
            # Taken before the upload, so a file that changes during it no
            # longer matches when the next gather checks.
            try:
                held = _held_digest(staged)
            except OSError:
                pass
        files: List[str] = list(staged.keys())
        vanished: Set[str] = set()

        def _upload(rel: str) -> None:
            try:
                self._blobs.put_file(prefix + rel, staged[rel])
            except FileNotFoundError:
                # Only the specific sidecar names in _VANISH_TOLERANT_EXTRA_FILES
                # are tolerated, and only when `rel` is a genuine SQLite sidecar
                # of a real embeddings.db in this same version (a sibling check,
                # not just any file anywhere that happens to share the
                # basename) — never embeddings.db or topics.json themselves,
                # whose disappearance means genuine corruption and must still
                # raise (see the constant's docstring). Gated on the basename
                # plus the sibling check, not on whether `rel` came from
                # extra_files (the split layout) or the workspace walk (the
                # default layout): the same SQLite WAL/SHM checkpoint race is
                # equally benign either way, so tolerating it only for one
                # layout left the more common default layout failing publishes
                # on nothing actually wrong.
                rel_dir, _, _ = rel.rpartition("/")
                sibling_db = f"{rel_dir}/embeddings.db" if rel_dir else "embeddings.db"
                if (
                    os.path.basename(rel) in _VANISH_TOLERANT_EXTRA_FILES
                    and sibling_db in staged
                ):
                    vanished.add(rel)
                    return
                raise

        # Upload the staged blobs concurrently — a version is hundreds of small
        # objects, and serialising a round-trip each made publish minutes-long
        # against a remote bucket. Still invisible until the pointer flip below;
        # parallel_each raises on the first failure, so a partial upload never
        # reaches set_current.
        parallel_each(_upload, files)
        if vanished:
            files = [f for f in files if f not in vanished]
        # The manifest is a blob in the version prefix — immutable content, like
        # the files it lists. Written before the pointer flip. Excludes anything
        # that vanished above, so a reader materialising this version later never
        # finds the manifest naming a blob that was never actually uploaded.
        self._blobs.put(
            prefix + _MANIFEST,
            json.dumps(
                {"version": version, "files": sorted(files)}, sort_keys=True
            ).encode("utf-8"),
        )
        # Flip the pointer last. If this raises, the staged blobs are orphaned and
        # the prior version stays current — never a torn read. The lease is
        # re-proven by a compare-and-swap that also extends it (a taker's acquire
        # races that write on the record, so one of them loses; the extension
        # keeps the flip and reap under a live lease) and the pointer
        # flips only if still at the token read above, so a publisher that
        # stalled past its lease cannot overwrite a newer gather's version.
        # A confirmed refusal is definitive (nothing was flipped), so the refused
        # publish removes its own staged prefix: left behind, its newer id would rank as
        # the "previous" version and the reap would drop the real one.
        if lease_owner is not None:
            try:
                confirmed = self._control.confirm_lease(corpus, lease_owner)
            except BaseException:
                self._discard_staged(prefix)
                raise
            if not confirmed:
                self._discard_staged(prefix)
                raise LeaseLost(
                    corpus, "taken over during the upload; nothing published"
                )
        try:
            flipped = self._control.set_current(corpus, version, expect=expect_pointer)
        except BaseException:
            self._discard_unless_flipped(corpus, version, prefix)
            raise
        if not flipped:
            # A transport retry of a flip that already landed fails its own
            # precondition, so a refusal is only a lost race if the pointer
            # names something else. Generated ids carry a random suffix, so
            # only this publisher can have written one.
            if self._control.resolve_current(corpus) != version:
                self._discard_staged(prefix)
                raise LeaseLost(
                    corpus,
                    "the current version changed during publish; nothing flipped",
                )
        # Write-through so this process serves the version it just published
        # immediately, without waiting out the resolve TTL. Other replicas /
        # processes pick it up within the TTL.
        self._cache_version(corpus, version)
        if held is not None and not vanished:
            _record_held(workspace, version, held)
        if not is_singleton(corpus):  # a singleton is never in the listing
            with self._corpora_lock:
                self._corpora = None
                self._corpora_gen += 1
        # Reap superseded version blobs (and any failed-publish orphans), keeping
        # current + previous. Best-effort: the publish has already succeeded, so a
        # reap failure must never surface as a publish failure (mirrors
        # `_reap_scratch`'s stance for local scratch).
        # The failure is logged: a role that cannot delete otherwise accumulates a
        # full copy per publish with no other sign.
        try:
            self._reap_versions(corpus, version, prior[0] if prior else None)
        except Exception as err:  # noqa: BLE001
            log(
                f"store: could not reap old versions of {corpus}: "
                f"{type(err).__name__}: {err}",
                Verbosity.STATUS,
                level=LogLevel.WARN,
            )
        # Make the just-published version routable: merge its centroids into the
        # fleet routing key. Best-effort, like the reap — the publish has already
        # succeeded, so a routing-merge failure must never surface as one.
        if not is_singleton(corpus):
            try:
                self._merge_routing_entry(corpus)
            except Exception as err:  # noqa: BLE001
                log(
                    f"store: could not merge the routing entry for {corpus}: "
                    f"{type(err).__name__}: {err}",
                    Verbosity.STATUS,
                    level=LogLevel.WARN,
                )
        return version

    @override
    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        return self._control.acquire_lease(corpus, owner, ttl)

    @override
    def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        return self._control.renew_lease(corpus, owner, ttl)

    @override
    def release_lease(self, corpus: str, owner: str) -> None:
        self._control.release_lease(corpus, owner)

    @override
    def acquire_gather_slot(
        self, owner: str, corpus: str, ttl: float, max_inflight: int
    ) -> bool:
        return self._control.acquire_gather_slot(owner, corpus, ttl, max_inflight)

    @override
    def renew_gather_slot(self, owner: str, ttl: float) -> bool:
        return self._control.renew_gather_slot(owner, ttl)

    @override
    def release_gather_slot(self, owner: str) -> None:
        self._control.release_gather_slot(owner)

    @override
    def record_access(self, corpus: str) -> None:
        # The one control-plane write the read fleet makes: an LWW timestamp
        # under corpora/<corpus>/access. Not best-effort-wrapped here — the
        # caller (access_stamp.note_access) swallows failures, so a read-only IAM
        # deployment that rejects the PUT degrades to "never recorded".
        # A corpus with no pointer was removed (`ietf-llm rm`) while this
        # replica still had it cached: a stamp would leave a stray key behind.
        if self._control.resolve_current(corpus) is None:
            return
        self._control.set_access(corpus, freshness.iso_now())

    @override
    def last_accessed(self, corpus: str) -> Optional[datetime]:
        raw = self._control.get_access(corpus)
        return freshness.parse_iso(raw) if raw else None

    @override
    def record_last_run(self, run: Dict[str, Any]) -> Optional[str]:
        return self._control.set_last_run(run)

    @override
    def last_run(self) -> Optional[Dict[str, Any]]:
        return self._control.get_last_run()

    @override
    def gathered_at(self, corpus: str) -> Optional[datetime]:
        version = self.resolve_current(corpus)
        return _version_time(version) if version else None

    @override
    def singleton_checked(self, name: str) -> Optional[SingletonCheck]:
        version = self.resolve_current(name)
        if version is None:
            return None
        raw = self._control.get_checked(name)
        if raw:
            info = _checked_info(raw)
            at = freshness.parse_iso(str(info.pop("at", "")))
            info.pop("attempted", None)
            if at is not None:
                return SingletonCheck(at, info)
        # Published but never confirmed since: the publish is the last time the
        # content was known current.
        published = _version_time(version)
        return SingletonCheck(published, {}) if published else None

    @override
    def record_singleton_check(
        self,
        name: str,
        at: datetime,
        info: Optional[Dict[str, Any]] = None,
        *,
        lease_owner: Optional[str] = None,
    ) -> None:
        stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = json.dumps({**(info or {}), "at": stamp}, sort_keys=True)
        if lease_owner is None:
            self._control.set_checked(name, payload)
            return
        # A host that lost the lease would overwrite the new holder's record
        # with a stamp (and build) for content that may no longer be published.
        # The token is read before the lease is proven, so a holder that takes
        # over after the proof (`ietf-llm unlock` frees a lease at any moment)
        # and records its own check makes this put fail.
        record = self._control.checked_record(name)
        if not self._control.confirm_lease(name, lease_owner):
            raise LeaseLost(name, "taken over; the check was not recorded")
        expect: object = ABSENT if record is None else record[1]
        if not self._control.set_checked(name, payload, expect=expect):
            # A transport retry of a put that landed fails its own precondition.
            landed = self._control.checked_record(name)
            if landed is None or landed[0] != payload:
                raise LeaseLost(name, "the check record changed; not recorded")

    @override
    def fresh_singleton_version(self, name: str) -> Optional[str]:
        version = self._control.resolve_current(checked_corpus(name))
        self._cache_version(name, version)
        return version

    @override
    def singleton_attempted(self, name: str) -> Optional[datetime]:
        raw = self._control.get_checked(name)
        if not raw:
            return None
        return freshness.parse_iso(str(_checked_info(raw).get("attempted", "")))

    @override
    def record_singleton_attempt(self, name: str, at: datetime) -> None:
        info = _checked_info(self._control.get_checked(name))
        info["attempted"] = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._control.set_checked(name, json.dumps(info, sort_keys=True))

    @override
    def singleton_has_file(self, name: str, rel: str) -> bool:
        # The manifest answers it (one small GET per version); a version already
        # on disk is checked there. Never materialises the version.
        def _present(version: str) -> bool:
            root = os.path.join(self._scratch, name, version)
            if os.path.isdir(root):
                return os.path.isfile(os.path.join(root, rel))
            return rel in self._version_files(name, version)

        return bool(self._with_current(name, _present))

    @override
    def singleton_staged(self, name: str) -> bool:
        version = pinned_version(name) or self.resolve_current(name)
        return version is not None and os.path.isdir(
            os.path.join(self._scratch, name, version)
        )

    @override
    def put_gather_status(self, corpus: str, status: Dict[str, Any]) -> None:
        """The owning gather's write. A stop from another host sets
        `cancel_requested` on the stored record (`swap_gather_status`); it is
        carried into this write, or the owner's next progress write would erase
        it before the owner polls for it. One read and one conditional write;
        after `_STATUS_RETRIES` lost swaps the last one is written regardless."""
        payload = status
        for _ in range(_STATUS_RETRIES):
            record = self._control.status_record(corpus)
            payload, expect = status, ABSENT
            if record is not None:
                expect = record[1]
                if _carries_stop(record[0], status):
                    payload = {**status, "cancel_requested": True}
            body = json.dumps(payload, sort_keys=True)
            if self._control.set_gather_status(corpus, body, expect=expect):
                return
        self._control.set_gather_status(corpus, json.dumps(payload, sort_keys=True))

    @override
    def versioned_gather_status(
        self, corpus: str
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        record = self._control.status_record(corpus)
        if record is None:
            return None
        data: Dict[str, Any] = json.loads(record[0])
        return data, record[1]

    @override
    def swap_gather_status(
        self, corpus: str, status: Dict[str, Any], token: str
    ) -> bool:
        payload = json.dumps(status, sort_keys=True)
        return self._control.set_gather_status(corpus, payload, expect=token)

    @override
    def list_gather_statuses(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for _corpus, raw in self._control.list_gather_statuses():
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
        return out

    @override
    def get_gather_status(self, corpus: str) -> Optional[Dict[str, Any]]:
        data = self.gather_status_record(corpus)
        if data is None:
            return None
        # Liveness: a non-terminal (`queued`/`running`) record with no live lease
        # is a crashed gatherer. The cloud topology shares the control plane, not
        # the cache, so the lease — held from enqueue through completion — is the
        # authoritative liveness signal.
        if (
            data.get("state") in ("queued", "running")
            and self._control.lease_holder(corpus) is None
        ):
            data["state"] = "interrupted"
        return data

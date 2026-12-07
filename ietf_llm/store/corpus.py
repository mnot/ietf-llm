"""The CorpusStore seam: where a corpus's files and index live, and how a
gather is published.

This is deliberately *coarse-grained*. The store does not mediate individual
file reads or writes — those still go through `paths.py` against a local
directory. It answers two questions instead:

  - **read side** — "give me the local directory for the current version of
    corpus X" (`resolve_current` + `local_cache_dir`). Callers then read it with
    the `paths.py` helpers exactly as before.
  - **write side** — "publish this local workspace as a new version" (added in a
    later step; not yet part of the interface).

The local filesystem is the default backend and the only one the laptop CLI
uses: the live cache *is* the single version, so `resolve_current` returns a
constant sentinel and `local_cache_dir` returns the real
`~/.cache/ietf-llm/<corpus>/files`. A cloud backend (SQL control plane +
object-store blob plane) resolves a version pointer and materialises the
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
from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from datetime import datetime
from types import MappingProxyType
from typing import (
    Any,
    Dict,
    Generator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    cast,
)

from typing_extensions import override

from .. import freshness
from ..atomicio import LockHeld, file_lock
from ..config import service as service_config
from ..last_run import read_local as read_local_last_run
from ..last_run import write_local as write_local_last_run
from ..log import LogLevel, log
from ..paths import cached_wg_names, checked_corpus, get_cache_dir, get_index_dir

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


class SingletonCheck(NamedTuple):
    """When a fleet singleton was last confirmed current against its upstream,
    and whatever the writer recorded with it (`build`, `again_after`)."""

    at: datetime
    info: Dict[str, Any]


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
#: `file_lock`). Module-level because the local store is built per call and
#: `flock` handles from separate opens of one file exclude each other even
#: within a process; keyed by path so a test's fresh cache dir starts clean.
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


class CorpusStore(ABC):
    """Brokers materialisation (read) and publication (write) of a corpus.

    Backends: `LocalCorpusStore` (filesystem, single-version) today; a SQL +
    object-store backend for cloud deployments (`docs/architecture.md`).

    A deliberately wide seam: read (resolve/materialise), write (publish/lease/
    slot), fleet-visible status, the read-path access marker, and routing all
    cross the local/cloud line here, so the public-method count runs past the
    default lint cap.
    """

    @abstractmethod
    def list_corpora(self) -> List[str]:
        """Names of every gathered corpus, sorted."""

    def hold_version(self, corpus: str, version: str) -> "AbstractContextManager[None]":
        """Keep `version`'s materialised copy alive for the `with` body against
        other processes sharing this store's scratch. `pin_corpus_version` enters
        it; the in-process registry covers this process. Nothing to do by default
        (the local backend has one version)."""
        return nullcontext()

    @abstractmethod
    def resolve_current(self, corpus: str) -> Optional[str]:
        """Current version token for `corpus`, or None if it is not present.

        Read-only — never creates anything. A non-None token identifies the
        version a request should read and can be pinned for that request's
        duration; the local backend is single-version, so the token is a
        constant sentinel.
        """

    @abstractmethod
    def local_cache_dir(self, corpus: str) -> Optional[str]:
        """Local filesystem path to the `files/` tree for the current version
        of `corpus`, or None if the corpus is not present.

        Callers read it through the `paths.py` helpers. Read-only — never
        creates the directory. The local backend returns the existing tree; a
        cloud backend materialises the version's blobs here first.
        """

    @abstractmethod
    def has_file(self, corpus: str, relpath: str) -> bool:
        """True if the current version of `corpus` holds `relpath`, a path inside
        its `files/` tree (what `local_cache_dir` points at; the same relpath
        `read_file_section` takes). False for an absent corpus, an absent file,
        or a path that is not inside `files/`.

        Exact, and answered without fetching the version's content: a caller
        that only needs to know whether a file is there must not pay for the
        bytes of a corpus it will never read. `local_cache_dir` stages the whole
        version on the cloud backend (`files/` and `embeddings.db`), which is
        the cost this method exists to avoid. Read-only — never creates
        anything. Honours the request pin like the other read accessors.
        """

    @abstractmethod
    def list_files(self, corpus: str, subdir: str) -> List[str]:
        """Sorted names of the files directly inside `subdir` (a path inside
        `files/`, e.g. `drafts`) in the current version of `corpus`. Empty for
        an absent corpus or directory, or a `subdir` that is not inside `files/`.

        The listing counterpart of `has_file`, with the same contract: answered
        without fetching the version's content, so a caller hunting for a file
        whose exact name it cannot yet build (a draft's newest revision) can ask
        every corpus and stage only the one that has it. Read-only; honours the
        request pin like the other read accessors.
        """

    @abstractmethod
    def local_corpus_dir(self, corpus: str) -> Optional[str]:
        """Local filesystem path to the corpus *root* for the current version of
        `corpus` — the directory that holds `files/` plus the root-level
        machinery a gather writes beside it (`documents.json`, …) — or None if
        the corpus is not present.

        `local_cache_dir` answers "where is the corpus text"; this answers "where
        is the version's tree", which is what a reader of a root-level artifact
        needs. Composing such a path from `get_cache_dir()` is wrong on any
        backend whose current version is not the live cache: the cloud backend
        materialises into per-version scratch, so a `<cache>/<corpus>/x.json`
        read there silently finds nothing.

        Read-only — never creates the directory. Abstract rather than derived
        from `local_cache_dir`: that derivation happens to hold for both backends
        today, but it is the exact assumption ("the root is wherever files/ is")
        that produced the bug this method exists to prevent, so a new backend
        should answer it deliberately.
        """

    @abstractmethod
    def local_index_dir(self, corpus: str) -> Optional[str]:
        """Local filesystem directory holding the current version's
        `embeddings.db`, or None if the corpus has no current version.

        The read side of the search index resolves the DB path through this, so
        a cloud reader replica serves the *version's* index rather than an empty
        local index dir. The local backend returns its index dir directly; a
        cloud backend materialises the version (same as `local_cache_dir`) and
        returns the dir that holds `embeddings.db`. (The *write* path —
        `build_index` during a gather — does not use this; it writes the local
        index dir.)
        """

    @abstractmethod
    def publish(
        self,
        corpus: str,
        workspace: str,
        *,
        extra_files: Optional[Dict[str, str]] = None,
        lease_owner: Optional[str] = None,
    ) -> str:
        """Publish the gathered tree at local `workspace` as a new version of
        `corpus`, atomically, and return its version token.

        `lease_owner` is the owner the caller took the gather lease under. A
        cloud backend refuses to flip the pointer (raising `LeaseLost`) unless
        that owner still holds the lease and no one else has moved the pointer
        since publish began; without it only the pointer check applies.

        `extra_files` maps a version-relative path to an absolute local path for
        files that live *outside* `workspace` but belong in the version — notably
        the embeddings index when `IETF_LLM_INDEX_DIR` points away from the cache
        (so a cloud reader replica still gets the version's `embeddings.db`).

        This is the write-side seam. The local backend treats it as a no-op
        finalise (the workspace already *is* the live cache, and the index is
        read from its own dir). A cloud backend uploads the workspace plus any
        `extra_files` as a fresh immutable version and flips the current-version
        pointer in one transaction, so readers see the old version or the new,
        never a half-published one.
        """

    def corpus_exists(self, corpus: str) -> bool:
        """True if `corpus` has a resolvable current version. Defined in terms
        of `resolve_current` so a backend implements only the primitive;
        read-only, creates nothing."""
        return self.resolve_current(corpus) is not None

    def materialised_cache_dir(self, corpus: str) -> Optional[str]:
        """Local `files/` dir for the current version **only if it is already
        present on local disk** — never fetches, never creates. None otherwise.

        This is the accessor for cheap discovery paths (the corpus-listing
        classification in `corpus.py`): unlike `local_cache_dir`, it must not
        trigger a per-corpus blob download when a listing classifies every
        corpus the control plane knows about. Callers degrade gracefully when
        it returns None (classify from config alone).

        The default delegates to `local_cache_dir`, correct for any backend
        whose `local_cache_dir` does not itself fetch — the local backend,
        whose `local_cache_dir` is already a read-only existence check. The
        cloud backend overrides it to consult only staged scratch."""
        return self.local_cache_dir(corpus)

    def materialised_corpus_dir(self, corpus: str) -> Optional[str]:
        """The corpus-root counterpart of `materialised_cache_dir`: the current
        version's root **only if already staged on local disk** — never
        fetches, never creates. None otherwise.

        This is the accessor a reader of a root-level artifact (`documents.json`,
        the `last-gathered` / `seed-source` sentinels) uses when the read is
        best-effort discovery rather than a request that has already committed
        to materialising the corpus — `freshness.py`'s sentinel readers, so a
        `/health` or `/metrics` scrape (documented as making no upstream call)
        or a `list_corpora` sweep across every cached corpus cannot turn into a
        per-corpus blob download. Callers degrade gracefully on None (no
        freshness info recorded yet on this replica), exactly like an absent
        sentinel file always has.

        The default delegates to `local_corpus_dir`, correct for the local
        backend (already a read-only existence check). The cloud backend
        overrides it to consult only staged scratch, mirroring
        `materialised_cache_dir`."""
        return self.local_corpus_dir(corpus)

    def seed_workspace(self, corpus: str, dest_root: str) -> Optional[str]:
        """Pre-populate a gather workspace at `dest_root` with the current
        published version of `corpus`, before the gather runs. Returns the
        seeded version token, or None when there is nothing to seed (no current
        version) or the backend needs no seeding.

        This is what makes an incremental gather pay off on a *fresh* host: with
        the prior version's `files/` and `embeddings.db` in place, the gather
        skips re-downloading immutable inputs (drafts, RFCs — existence-checked)
        and skips re-embedding unchanged files (the index keys on content hash,
        so identical bytes are recognised even on new local files). Without it,
        a second gather on a different replica starts cold on every axis.

        Default (local backend): a no-op returning None — the live cache under
        `dest_root` already *is* the workspace, so there is nothing to fetch.
        The cloud backend overrides this to materialise the current version's
        blobs into `dest_root` (and the index into its configured dir). It only
        reads the published version; it never publishes."""
        return None

    # --- gather accelerator caches (default: persistent local disk) -------

    def hydrate_gather_caches(self, corpus: str) -> List[str]:
        """Pull the gather accelerator caches (the datatracker ETag store, the
        GitHub/datatracker identity maps, the effort catalog, and the IMAP mail
        cache) into the local cache dir before a gather of `corpus`, so an
        ephemeral host revalidates instead of re-hitting rate-limited upstreams
        to rebuild them (issues #82, #260). Returns notes for failures to
        surface. Raises `GatherCacheRestoreError` when the IMAP mail cache could
        not be fetched, since publishing without it would drop threads.

        Default no-op: the local backend keeps these caches on persistent disk
        under `get_cache_dir()`, so there is nothing to fetch. The cloud backend
        overrides this to restore them from durable object storage."""
        return []

    def persist_gather_caches(self, corpus: str) -> List[str]:
        """Push the gather accelerator caches back to durable storage after a
        gather of `corpus`; returns notes for failures worth surfacing. Default
        no-op (local backend); the cloud backend overrides it. Best-effort — a
        failure must never fail the gather."""
        return []

    def clear_gather_caches(self, corpus: str) -> None:
        """Delete the gather state the store holds for `corpus` between gathers
        (`--clear-cache`), so the next gather can't restore it: on the cloud
        backend the mailing-list mail and the per-corpus conditional-GET store.
        Called under the gather lease. Raises if the store can't be cleared --
        the caller must not carry on as if it had been. Default no-op: the local
        backend's caches are plain files the caller removes itself."""

    # --- write-side gather lease (default: no-op single writer) -----------

    def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        """Take the cross-host gather lease for `corpus` on behalf of `owner`
        for `ttl` seconds; return True if granted.

        The default always grants. The local backend overrides it with a file
        lock, so two gather processes on one box exclude each other; a cloud
        backend overrides it with a real lease in its control plane so two
        hosts (a cron gather and the serve fleet's in-session gather) cannot
        write the same corpus at once.
        """
        return True

    def renew_lease(self, corpus: str, owner: str, ttl: float) -> bool:
        """Extend `owner`'s lease by `ttl` seconds; True if still held. Default
        no-op grants."""
        return True

    def release_lease(self, corpus: str, owner: str) -> None:
        """Release `owner`'s lease on `corpus`. Default no-op."""

    # --- fleet-wide gather concurrency cap (default: no global limit) ------

    def acquire_gather_slot(
        self, owner: str, corpus: str, ttl: float, max_inflight: int
    ) -> bool:
        """Claim one of `max_inflight` fleet-wide gather slots for `owner`;
        True if granted.

        The default always grants: a single-box backend has no fleet to bound —
        the per-host worker already serialises its own gathers. A cloud backend
        overrides this with a real global slot in its control plane so the whole
        deployment runs at most `max_inflight` gathers at once (politeness toward
        shared upstreams like datatracker)."""
        return True

    def renew_gather_slot(self, owner: str, ttl: float) -> bool:
        """Extend `owner`'s gather slot; True if still held. Default no-op
        grants."""
        return True

    def release_gather_slot(self, owner: str) -> None:
        """Release `owner`'s gather slot. Default no-op."""

    # --- fleet-visible gather status (default: backend keeps it locally) ---

    def put_gather_status(self, corpus: str, status: Dict[str, Any]) -> None:
        """Record fleet-visible gather status for `corpus`. Default no-op: the
        local backend keeps status in the per-corpus `gather-status.json` (one
        host), so there is nothing to share across replicas."""

    def get_gather_status(self, corpus: str) -> Optional[Dict[str, Any]]:
        """Fleet-visible gather status, or None when the backend keeps status
        locally (the local backend — callers then fall back to the local file)."""
        return None

    def list_gather_statuses(self) -> List[Dict[str, Any]]:
        """All fleet-visible gather statuses. Default empty: the local backend
        keeps status in per-corpus files, which `gather_runner.all_statuses`
        enumerates by walking the cache."""
        return []

    # --- read-path access marker (drives the --used-within refresh filter) --

    def record_access(self, corpus: str) -> None:
        """Record that a reader resolved `corpus` just now, so a refresh cron
        (`--all --used-within N`) can tell active corpora from zombies.

        Best-effort — the caller (`access.note_access`) swallows failures, so a
        read never fails on a stamp write. Default no-op; each backend overrides:
        the local backend writes a `last-accessed` sentinel, the cloud backend
        the `access` control-plane key. This is the one write the read path
        makes; it touches no version, blob, or pointer."""

    def last_accessed(self, corpus: str) -> Optional[datetime]:
        """The most recent `record_access` time for `corpus`, or None if never
        recorded. Default None; backends override."""
        return None

    def gathered_at(self, corpus: str) -> Optional[datetime]:
        """When `corpus`'s current version was gathered, or None if unknown.

        The `--used-within` fallback for a corpus gathered before `created` was
        recorded (`freshness.corpus_created`) and never read. Default None; the
        local backend reads the `last-gathered` sentinel, the cloud backend
        parses the publish timestamp embedded in the version token."""
        return None

    # --- the last `--all` sweep (`last_run`; the fleet dead-man's switch) ---

    def record_last_run(self, run: Dict[str, Any]) -> Optional[str]:
        """Store `run`, the record of an `--all` sweep that just finished, or
        return why it was not stored (`last_run.declined`, or a lost write
        race). Written only by the sweep. Default no-op; each backend
        overrides."""
        return None

    def last_run(self) -> Optional[Dict[str, Any]]:
        """The latest `--all` sweep record, or None if none is stored."""
        return None

    def gathered_times(self) -> Optional[Dict[str, Optional[datetime]]]:
        """When each corpus's current version was gathered, from one listing
        and without staging anything; None when the backend has no such cheap
        bulk answer, so a caller asks per corpus. A corpus whose time is unknown
        maps to None. Default None; the cloud backend reads the version tokens
        its listing already holds."""
        return None

    # --- fleet singletons (`store.singleton`; default: the local cache) ----

    def holds_singletons(self) -> bool:
        """True when readers get the fleet singletons (`_rfc`, `_catalog`,
        `_groups`, `rfcs`) from published versions, so a writer must publish its
        refresh for anyone to see it. False for the local backend, where the
        writer's cache directory is what readers read."""
        return False

    def singleton_checked(self, name: str) -> Optional[SingletonCheck]:
        """When the published version of singleton `name` was last confirmed
        current (its publish time if it never has been), or None when nothing is
        published or the backend keeps no such record (the local backend: callers
        use the mirror's file mtime, as they always have)."""
        return None

    def record_singleton_check(
        self, name: str, at: datetime, info: Optional[Dict[str, Any]] = None
    ) -> None:
        """Record that singleton `name` was confirmed current at `at`, with
        `info` alongside. Default no-op; written by the refresh that did the
        confirming, never by a reader."""

    def fresh_singleton_version(self, name: str) -> Optional[str]:
        """The current version of singleton `name`, read past any resolve cache
        (and written through it). For a writer that holds the lease and must act
        on what is published now, not what was published up to a TTL ago."""
        return self.resolve_current(name)

    def singleton_attempted(self, name: str) -> Optional[datetime]:
        """When a refresh of singleton `name` last tried and did not confirm it
        current, or None. Lets a failing upstream be backed off fleet-wide."""
        return None

    def record_singleton_attempt(self, name: str, at: datetime) -> None:
        """Record a refresh attempt that did not confirm `name` current, leaving
        the rest of its record alone. Default no-op."""

    def singleton_has_file(self, name: str, rel: str) -> bool:
        """Whether the current version of singleton `name` holds `rel` (a path
        under its root), without fetching the version."""
        root = self.local_corpus_dir(name)
        return root is not None and os.path.isfile(os.path.join(root, rel))

    def singleton_staged(self, name: str) -> bool:
        """Whether the current version of singleton `name` is already on this
        host's disk, so that reading it costs no download. Always true where a
        singleton is just the local cache."""
        return True

    # --- cross-corpus routing table (default: scan local topics.json) ------

    def routing_fleet_table(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """The cross-corpus centroid routing table when the backend keeps one as
        shared state — `{corpus: raw entry}`, `routing.read_fleet_table`'s shape
        — or None when it does not, signalling the caller to assemble the table
        by scanning each corpus's local `topics.json` instead.

        Default None: the local backend has every sidecar on local disk, so
        `routing.route` scans them directly (cheap, single host). The cloud
        backend overrides this to return its one fleet key, so a reader routes
        the whole fleet with a single GET instead of materialising every version
        to reach its sidecar. Keeping the topics-sidecar read in `routing` (not
        here) avoids a corpus_store → embeddings import cycle."""
        return None


class LocalCorpusStore(CorpusStore):
    """Filesystem backend: the live cache under `get_cache_dir()` is the corpus,
    single-version. The laptop-CLI default; behaviour matches the direct
    `utils` / `paths.py` access it stands in front of."""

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


#: The one memoized cloud store: `{store_config_key(): store}`, holding at most
#: one entry. Reusing it keeps one boto3 client (and its connection pool) per
#: process instead of one per call; a changed config is a different key, so it
#: replaces the entry rather than serving a store built for the old config.
_CLOUD_STORE: Dict[Tuple[Any, ...], CorpusStore] = {}
_CLOUD_STORE_LOCK = threading.Lock()


def get_corpus_store() -> CorpusStore:
    """The `CorpusStore` selected by service config.

    `store_backend` (an explicit `IETF_LLM_STORE_BACKEND`, else `cloud` when a
    store URL is set, else `local`)
    chooses the backend: `local` (the laptop / single-box default, today's
    behaviour) or `cloud` (a SQL control plane + object-store blob plane; see
    `corpus_store_cloud`). The local store is a stateless handle, built per
    call. The cloud store owns an S3 client, so it is memoized on the config it
    was built from (`cloud.store_config_key`): repeated calls under unchanged
    config share one store, and a changed config builds a fresh one. An
    unrecognised backend value **raises** rather than silently falling back to
    local — so a typo (e.g. `Cloud`) on a cron/CLI gather fails loudly instead
    of writing to a local cache and never publishing to the fleet."""
    backend = service_config.store_backend()
    if backend == "local":
        return LocalCorpusStore()
    if backend == "cloud":
        # Loaded dynamically rather than with a static
        # `from .cloud import ...`: that module imports CorpusStore
        # from here, so a static back-import would be a cycle. The cloud
        # machinery stays out of the default local path entirely.
        cloud = importlib.import_module(f"{__package__}.cloud")
        key = cloud.store_config_key()
        with _CLOUD_STORE_LOCK:
            store = _CLOUD_STORE.get(key)
            if store is None:
                # An under-configured build raises and leaves the cache as it was.
                store = cast(CorpusStore, cloud.build_cloud_store())
                _CLOUD_STORE.clear()
                _CLOUD_STORE[key] = store
            return store
    raise ValueError(
        f"unrecognised IETF_LLM_STORE_BACKEND={backend!r} (expected 'local' or 'cloud')"
    )

"""What a store backend can do, and the method groups callers type against.

`StoreCapabilities` answers the questions callers used to answer by asking
which backend is configured ("does a gather's output wait for a publish?",
"are the singletons served from the store?"). `store.corpus.store_capabilities`
reads it for the configured backend without building the store.

The groups split `CorpusStore` (`store.corpus`) by what a caller uses. It
inherits every group; a caller that needs one annotates with that group, so
its dependency on the store is no wider than what it calls. There are two
backends, `LocalCorpusStore` and `CloudCorpusStore`, and no third is planned:
the cloud backend is scoped to S3-compatible buckets that honour conditional
writes (issue #533).

Only names and types live here, so the backends and the control plane can
import this without importing each other.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

#: Where `ietf-llm doctor` writes its throwaway probes: outside `corpora/` and
#: `fleet/`, so no listing ever sees them.
PROBE_PREFIX = "doctor/"

# --- capabilities -----------------------------------------------------------


@dataclass(frozen=True)
class StoreCapabilities:
    """What a backend does, as distinct from what it is called."""

    #: The `IETF_LLM_STORE_BACKEND` value that selects it. For reporting only:
    #: decide on the fields below.
    name: str
    #: Readers see published versions, not the gathering host's cache, so a
    #: gather's output is invisible until it publishes and a missing corpus or
    #: singleton is one nobody has published to this deployment yet.
    publishes_remotely: bool
    #: Reads stage an immutable version onto local scratch, so readiness is a
    #: writable scratch dir and a reachable store rather than an index dir.
    stages_versions: bool
    #: Readers get the fleet singletons (`_rfc`, `_catalog`, `_groups`,
    #: `rfcs`) from published versions, so a write to this host's copy reaches
    #: no reader until it is published.
    serves_singletons: bool
    #: The gather accelerator caches live in the store between gathers and are
    #: restored before each one, per corpus.
    syncs_gather_caches: bool
    #: Gather status lives in the store, where every host reads and writes it,
    #: rather than in a per-host file.
    shares_gather_status: bool


LOCAL = StoreCapabilities(
    name="local",
    publishes_remotely=False,
    stages_versions=False,
    serves_singletons=False,
    syncs_gather_caches=False,
    shares_gather_status=False,
)

CLOUD = StoreCapabilities(
    name="cloud",
    publishes_remotely=True,
    stages_versions=True,
    serves_singletons=True,
    syncs_gather_caches=True,
    shares_gather_status=True,
)

# --- records ----------------------------------------------------------------


class SingletonCheck(NamedTuple):
    """When a fleet singleton was last confirmed current against its upstream,
    and whatever the writer recorded with it (`build`, `again_after`)."""

    at: datetime
    info: Dict[str, Any]


class VersionInfo(NamedTuple):
    """One stored version of a corpus."""

    version: str
    #: It has a manifest. A prefix without one is a failed publish's orphan
    #: (or a peer's upload still in progress) and was never current. None when
    #: the listing did not check.
    complete: Optional[bool]
    #: The pointer names it.
    current: bool
    #: When it was gathered, if known: the cloud backend reads it from the
    #: version id, the local backend from the `last-gathered` sentinel.
    published: Optional[datetime] = None


class LeaseInfo(NamedTuple):
    """A corpus's gather lease record, as stored. `expires_at` is 0.0 once the
    holder released it; a past `expires_at` is a lease anyone may take."""

    owner: str
    acquired_at: float
    expires_at: float


class SlotInfo(NamedTuple):
    """One holder's entry in the fleet-wide gather semaphore."""

    corpus: str
    expires_at: float


# --- method groups ----------------------------------------------------------


class VersionReads(ABC):
    """Resolve and read the current version of a corpus. Read-only: nothing
    here creates a cache or writes a version."""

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

    def gathered_at(self, corpus: str) -> Optional[datetime]:
        """When `corpus`'s current version was gathered, or None if unknown.

        The `--used-within` fallback for a corpus gathered before `created` was
        recorded (`freshness.corpus_created`) and never read. Default None; the
        local backend reads the `last-gathered` sentinel, the cloud backend
        parses the publish timestamp embedded in the version token."""
        return None

    def gathered_times(self) -> Optional[Dict[str, Optional[datetime]]]:
        """When each corpus's current version was gathered, from one listing
        and without staging anything; None when the backend has no such cheap
        bulk answer, so a caller asks per corpus. A corpus whose time is unknown
        maps to None. Default None; the cloud backend reads the version tokens
        its listing already holds."""
        return None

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


class Publishing(ABC):
    """The write→read handoff: publish a gathered workspace as a version, and
    seed a workspace from the current one."""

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

        The local backend treats it as a no-op finalise (the workspace already
        *is* the live cache, and the index is read from its own dir). A cloud
        backend uploads the workspace plus any `extra_files` as a fresh immutable
        version and flips the current-version pointer in one compare-and-swap, so
        readers see the old version or the new, never a half-published one.
        """

    def seed_workspace(self, corpus: str, dest_root: str) -> Optional[str]:
        """Pre-populate a gather workspace at `dest_root` with the current
        published version of `corpus`, before the gather runs. Returns the
        seeded version token, or None when there is nothing to seed (no current
        version, or `dest_root` already holds it) or the backend needs no
        seeding.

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

    def held_version(self, corpus: str, dest_root: str) -> Optional[str]:
        """The current published version of `corpus` if the gather workspace at
        `dest_root` already holds it unchanged, so `seed_workspace` would fetch
        nothing; otherwise None. Default (local backend): None, as there is
        nothing to seed."""
        return None


class GatherCoordination:
    """What keeps gathers from colliding: the per-corpus lease, the fleet-wide
    slot semaphore, gather status, and the record of the last `refresh` sweep."""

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

    def versioned_gather_status(
        self, corpus: str
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """The status as stored (no liveness relabel) and a token for
        `swap_gather_status`; None when no record is stored. Only for a backend
        whose `capabilities.shares_gather_status`."""
        raise NotImplementedError("gather status is not kept in the store")

    def swap_gather_status(
        self, corpus: str, status: Dict[str, Any], token: str
    ) -> bool:
        """Record `status` only if the stored record still carries `token`;
        False when another write has landed since it was read, or the record
        has been deleted. Only for a backend whose
        `capabilities.shares_gather_status`."""
        raise NotImplementedError("gather status is not kept in the store")

    # --- the last `refresh` sweep (`last_run`; the fleet dead-man's switch) ---

    def record_last_run(self, run: Dict[str, Any]) -> Optional[str]:
        """Store `run`, the record of a `refresh` sweep that just finished, or
        return why it was not stored (`last_run.declined`, or a lost write
        race). Written only by the sweep. Default no-op; each backend
        overrides."""
        return None

    def last_run(self) -> Optional[Dict[str, Any]]:
        """The latest `refresh` sweep record, or None if none is stored."""
        return None


class AccessLog:
    """The read-path access marker that drives the `--used-within` refresh
    filter."""

    def record_access(self, corpus: str) -> None:
        """Record that a reader resolved `corpus` just now, so a refresh cron
        (`refresh --used-within N`) can tell active corpora from zombies.

        Best-effort — the caller (`access_stamp.note_access`) swallows failures, so a
        read never fails on a stamp write. Default no-op; each backend overrides:
        the local backend writes the corpus's `access` config scope, the cloud
        backend the `access` control-plane key. This is the one write the read path
        makes; it touches no version, blob, or pointer."""

    def last_accessed(self, corpus: str) -> Optional[datetime]:
        """The most recent `record_access` time for `corpus`, or None if never
        recorded. Default None; backends override."""
        return None


class Singletons(VersionReads):
    """The fleet singletons (`store.singleton`; default: the local cache).
    Read through the same accessors as a corpus, so this group extends
    `VersionReads`."""

    def singleton_checked(self, name: str) -> Optional[SingletonCheck]:
        """When the published version of singleton `name` was last confirmed
        current (its publish time if it never has been), or None when nothing is
        published or the backend keeps no such record (the local backend: callers
        use the mirror's file mtime, as they always have)."""
        return None

    def record_singleton_check(
        self,
        name: str,
        at: datetime,
        info: Optional[Dict[str, Any]] = None,
        *,
        lease_owner: Optional[str] = None,
    ) -> None:
        """Record that singleton `name` was confirmed current at `at`, with
        `info` alongside. Default no-op; written by the refresh that did the
        confirming, never by a reader. With `lease_owner`, raises `LeaseLost`
        and writes nothing unless that owner still holds `name`'s lease, as
        `publish` does."""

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


class GatherCacheSync:
    """The gather accelerator caches (default: persistent local disk)."""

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


class Inspection:
    """Views of the store's own records, for operators. Never used on the
    read or gather path. Everything here only reads, except
    `conditional_write_problems` and `delete_problems`, which write and delete
    probe keys under a scratch prefix outside the corpora and fleet keys."""

    def stored_corpora(self) -> List[str]:
        """Every corpus the store holds anything for, sorted, including one
        with versions, a lease or a status record but no pointer (a failed
        first gather). Default empty."""
        return []

    def list_versions(
        self, corpus: str, *, manifests: bool = True
    ) -> List[VersionInfo]:
        """Every stored version of `corpus`, oldest first, with the current one
        read from the pointer itself rather than any resolve cache. Without
        `manifests`, `complete` is None and the cloud backend skips a request
        per version. Default empty."""
        return []

    def pointer(self, corpus: str) -> Optional[str]:
        """The version `corpus`'s pointer names, read past any cache, even one
        that is no longer stored; None when it has no pointer. The local
        backend has no pointer, so the default refuses rather than answer
        None, which would read every corpus as pointerless."""
        raise NotImplementedError("this store has no pointer")

    def lease(self, corpus: str) -> Optional[LeaseInfo]:
        """`corpus`'s gather lease record, live, lapsed or released; None when
        there is none. Default None: the local backend's lease is a file lock,
        which records no holder."""
        return None

    def gather_status_record(self, corpus: str) -> Optional[Dict[str, Any]]:
        """`corpus`'s gather status as the store holds it, with no liveness
        relabel (`get_gather_status` adds one, at the cost of a lease read).
        Default None: the local backend keeps status in a file."""
        return None

    def gather_lock_held(self, corpus: str) -> Optional[bool]:
        """Whether a gather holds `corpus`'s local file lock; None when the
        backend has no such lock (the cloud backend: see `lease`) or it cannot
        tell. The local probe takes the lock for an instant, so a gather
        starting in that window (microseconds) finds the corpus busy."""
        return None

    def singleton_confirmed(self, name: str) -> Optional[datetime]:
        """When singleton `name` was last confirmed current, or None if it has
        never been. Default None."""
        return None

    def gather_slots(self) -> Dict[str, SlotInfo]:
        """The fleet-wide gather semaphore's entries by owner, including any that
        have lapsed. Default empty: one host has no fleet semaphore."""
        return {}

    def conditional_write_problems(self) -> List[str]:
        """Exercise the store's compare-and-swap writes, racing concurrent
        writers on one probe key that is deleted afterwards, and return what it
        got wrong; empty when it enforces them atomically. The lease, the slot
        semaphore and the pointer flip all depend on it. Default empty: the
        local backend has no bucket to check."""
        return []

    def probe_reads(self) -> int:
        """List the corpora and read one pointer; returns how many corpora are
        listed. Raises what the store raises, so a credentials or endpoint
        fault surfaces here. Default 0: the local backend has no bucket."""
        return 0

    def delete_problems(self) -> List[str]:
        """Write and delete a probe object the way the version reaper does,
        and abort a multipart upload, under a scratch prefix; return what the
        store refused. Without these, old versions and failed uploads stay in
        the bucket. Default empty: the local backend has no bucket."""
        return []


class Administration:
    """Operator changes to the store's own records: `ietf-llm rollback`,
    `unlock` and `rm`. Never used on the read or gather path. The defaults
    refuse: the local backend has one version, a lease its holder's exit
    releases, and a cache the operator can delete."""

    def set_current_version(
        self, corpus: str, version: str, expect: Optional[str]
    ) -> bool:
        """Point `corpus` at `version`, which must be stored with a manifest, by
        compare-and-swap from `expect`, the version the caller saw the pointer
        name (None: no pointer); False if the pointer has moved since. `expect`
        need not be stored: a pointer whose version is gone can be replaced.
        Raises ValueError for a version that is not stored complete."""
        raise NotImplementedError("this store keeps one version")

    def break_lease(self, corpus: str, seen: LeaseInfo) -> bool:
        """Mark `corpus`'s gather lease released, by compare-and-swap, if the
        record is still `seen`; False if it changed (renewed, released or taken
        over) since the caller read it. Its holder's next renewal or publish then
        fails as a lost lease."""
        raise NotImplementedError("this store keeps no lease record")

    def remove_corpus(self, corpus: str, owner: str) -> None:
        """Delete everything the store holds for `corpus`: the pointer first, so
        readers stop resolving it, then its versions (each one's manifest
        before its files), status, access stamp, saved config and gather
        caches, and the lease record last. The caller holds the lease as
        `owner`; it is confirmed, and so extended, before each step, and
        `LeaseLost` raised if it is no longer `owner`'s, so no gather of
        `corpus` can publish meanwhile."""
        raise NotImplementedError("this store has no corpora to remove")

    def delete_stray_access(self, corpus: str) -> bool:
        """If the access stamp is the only thing stored for `corpus` (a replica
        wrote it after the corpus was removed), delete it and return True."""
        raise NotImplementedError("this store has no corpora to remove")

"""Publishing the fleet singletons from the host that refreshes them.

On the local backend a singleton writer refreshes the cache directory readers
read, and nothing here runs. On the cloud backend that directory is scratch, so
a refresh only reaches readers once it is published (`store.singleton`). `run`
wraps a writer's own refresh with the steps around it: the fleet-wide freshness
check, the lease, restoring the published version into the workspace (so ETags
and the writer's incremental state survive a wiped host), and publishing if the
refresh changed anything. The refresh itself is unchanged.

Best-effort throughout, like the writers it wraps: a failure here logs and
leaves the published version as it was, and never fails the gather that ran
the housekeeping.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Dict, Iterator, Optional

from ...log import LogLevel, Verbosity, log
from ...paths import INDEX_FILE_NAMES, get_index_dir
from ...store.corpus import CorpusStore, LeaseLost, get_corpus_store
from ...store.singleton import marker, publishable

if TYPE_CHECKING:
    from ...store.corpus import SingletonCheck  # pragma: no cover

#: How long a refresh holds a singleton's lease before it must renew it. A
#: crashed holder frees the lease on its own once this lapses.
LEASE_TTL = 3600.0

#: How often a running refresh renews its lease. A refresh is usually a few
#: requests and one upload, but a forced charter drain can run for much longer
#: than the TTL.
RENEW_INTERVAL = LEASE_TTL / 4

#: After a refresh that confirmed nothing (the upstream failed or refused), no
#: host retries for this long unless forced. The writers' own backoff stamps are
#: host-local, so a host with wiped scratch would not otherwise have them.
ATTEMPT_BACKOFF = 3600.0


def run(
    name: str,
    refresh: Callable[[], None],
    *,
    workspace: str,
    ttl: float,
    verbosity: Verbosity,
    force: bool = False,
) -> None:
    """Run `refresh` (a writer that works on `workspace`) for singleton `name`,
    publishing what it changes when the store holds singletons. On the local
    backend this is just `refresh()`.

    The freshness check uses the store's shared record, not file mtimes: on a
    host with wiped scratch every file looks new, and every host in the fleet
    would otherwise refresh and upload on its own schedule. `force` skips it."""
    store = get_corpus_store()
    if not store.holds_singletons():
        refresh()
        return
    try:
        _run_published(store, name, refresh, workspace, ttl, verbosity, force)
    except Exception as err:  # noqa: BLE001
        log(
            f"{name}: refresh through the store failed: {type(err).__name__}: {err}",
            verbosity,
            LogLevel.PROGRESS,
        )


def _too_soon(
    store: CorpusStore, name: str, ttl: float, force: bool
) -> Optional["SingletonCheck"]:
    """The published check, or None; raises `_Skip` when the fleet confirmed the
    singleton current within `ttl`, or a refresh was attempted and failed within
    `ATTEMPT_BACKOFF`, and the run is not forced."""
    check = store.singleton_checked(name)
    if force:
        return check
    now = datetime.now(timezone.utc)
    if check is not None and (now - check.at).total_seconds() < ttl:
        raise _Skip()
    attempted = store.singleton_attempted(name)
    if attempted is not None and (now - attempted).total_seconds() < ATTEMPT_BACKOFF:
        raise _Skip()
    return check


class _Skip(Exception):
    """Nothing to do: the fleet has this singleton in hand."""


def _run_published(
    store: CorpusStore,
    name: str,
    refresh: Callable[[], None],
    workspace: str,
    ttl: float,
    verbosity: Verbosity,
    force: bool,
) -> None:
    try:
        _too_soon(store, name, ttl, force)  # cheap exit before taking the lease
    except _Skip:
        return
    owner = _owner()
    if not store.acquire_lease(name, owner, LEASE_TTL):
        log(
            f"{name}: another host is refreshing it; leaving it to them",
            verbosity,
            LogLevel.PROGRESS,
        )
        return
    try:
        # Another host may have refreshed and published between the check above
        # and the lease. Everything from here must start from what is published
        # now, not from what the resolve cache remembers.
        store.fresh_singleton_version(name)
        try:
            check = _too_soon(store, name, ttl, force)
        except _Skip:
            return
        with _Heartbeat(store, name, owner, verbosity):
            before: Dict[str, str] = {}
            if check is not None:
                _restore(store, name, workspace, check.at)
                before = _digests(name, workspace)
            try:
                refresh()
                if _digests(name, workspace) != before:
                    _publish(store, name, workspace, owner, verbosity)
            except LeaseLost:
                raise
            except Exception:
                _note_attempt(store, name)
                raise
            stamp = _marker_time(name, workspace)
            if stamp is not None and (check is None or stamp > check.at):
                store.record_singleton_check(name, stamp)
            else:
                _note_attempt(store, name)
    finally:
        try:
            store.release_lease(name, owner)
        except Exception:  # noqa: BLE001
            pass


def _note_attempt(store: CorpusStore, name: str) -> None:
    try:
        store.record_singleton_attempt(name, datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001
        pass


class _Heartbeat:
    """Renews a singleton's lease while a refresh runs, so one that outlasts
    `LEASE_TTL` still holds it when it publishes."""

    def __init__(
        self, store: CorpusStore, name: str, owner: str, verbosity: Verbosity
    ) -> None:
        self._store, self._name, self._owner = store, name, owner
        self._verbosity = verbosity
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True)

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _beat(self) -> None:
        while not self._stop.wait(RENEW_INTERVAL):
            try:
                if not self._store.renew_lease(self._name, self._owner, LEASE_TTL):
                    log(
                        f"{self._name}: lost the lease; the publish will be refused",
                        self._verbosity,
                        LogLevel.PROGRESS,
                    )
                    return
            except Exception:  # noqa: BLE001
                pass


class Held:
    """A singleton's lease, held by this host for the length of a `leased` block."""

    def __init__(
        self, store: CorpusStore, name: str, owner: str, verbosity: Verbosity
    ) -> None:
        self._store, self._name, self._owner = store, name, owner
        self._verbosity = verbosity

    def publish_index(
        self, directory: str, info: Optional[Dict[str, str]] = None
    ) -> bool:
        """Publish the index `directory` under the held lease, then record `info`
        with the freshness check. Returns whether it was published; a lease lost
        meanwhile refuses the publish, which is reported the same way."""
        try:
            _publish(self._store, self._name, directory, self._owner, self._verbosity)
            self._store.record_singleton_check(
                self._name, datetime.now(timezone.utc), info
            )
        except Exception as err:  # noqa: BLE001
            log(
                f"{self._name}: not published: {type(err).__name__}: {err}",
                self._verbosity,
                LogLevel.STATUS,
            )
            return False
        return True


@contextmanager
def leased(name: str, verbosity: Verbosity) -> Iterator[Optional[Held]]:
    """Hold singleton `name`'s lease, renewed while the block runs, and release
    it when the block ends, by error or interrupt as well. The `ietf-llm` entry
    point turns SIGTERM into an interrupt (`log.graceful_termination`), so a
    stopped job releases it too. A process killed outright (SIGKILL, power loss)
    releases nothing; the lease expires after `LEASE_TTL`.

    Yields None when another host holds it, and when the backend keeps no
    singletons in the store (the local one).

    For work that must not start until the lease is held, such as a download
    that only one host in the fleet should make. The published version is
    re-read past the resolve cache on entry, so what the block checks is what
    is published now, not what was published up to a TTL ago.

    Not re-entrant: a lease is re-acquirable by the same owner, so nesting a
    `leased` block would release the outer lease when the inner one exits."""
    store = get_corpus_store()
    if not store.holds_singletons():
        yield None
        return
    owner = _owner()
    # The `try` opens before the lease is taken, so a stop landing as
    # `acquire_lease` returns still reaches the release. `unheld` marks the two
    # cases with nothing to release: another host holds it, or the store failed.
    unheld = False
    try:
        try:
            acquired = store.acquire_lease(name, owner, LEASE_TTL)
        except Exception:
            unheld = True
            raise
        if not acquired:
            unheld = True
            log(
                f"{name}: another host holds it; leaving it to them",
                verbosity,
                LogLevel.PROGRESS,
            )
            yield None
            return
        store.fresh_singleton_version(name)
        with _Heartbeat(store, name, owner, verbosity):
            yield Held(store, name, owner, verbosity)
    finally:
        if not unheld:
            try:
                store.release_lease(name, owner)
            except Exception:  # noqa: BLE001
                pass


def _owner() -> str:
    from ..lifecycle import process_owner  # noqa: PLC0415

    return process_owner()


def _publish(
    store: CorpusStore, name: str, workspace: str, owner: str, verbosity: Verbosity
) -> None:
    from ..lifecycle import index_extra_files  # noqa: PLC0415

    version = store.publish(
        name,
        workspace,
        extra_files=index_extra_files(name, workspace) or None,
        lease_owner=owner,
    )
    log(f"{name}: published as version {version}", verbosity, LogLevel.STATUS)


def _marker_time(name: str, workspace: str) -> Optional[datetime]:
    try:
        mtime = os.path.getmtime(os.path.join(workspace, *marker(name).split("/")))
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, timezone.utc)


def _local_files(name: str, workspace: str) -> Dict[str, str]:
    """Version-relative path -> local path for what a publish of `workspace`
    would upload: the workspace tree, plus the index files a split
    `IETF_LLM_INDEX_DIR` keeps beside it."""
    from ..lifecycle import index_extra_files  # noqa: PLC0415

    found: Dict[str, str] = {}
    for dirpath, _dirs, names in os.walk(workspace):
        for base in names:
            path = os.path.join(dirpath, base)
            rel = os.path.relpath(path, workspace).replace(os.sep, "/")
            if publishable(name, rel):
                found[rel] = path
    for rel, path in index_extra_files(name, workspace).items():
        if publishable(name, rel):
            found[rel] = path
    return found


def _digests(name: str, workspace: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for rel, path in _local_files(name, workspace).items():
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        out[rel] = digest.hexdigest()
    return out


def _restore(store: CorpusStore, name: str, workspace: str, at: datetime) -> None:
    """Make `workspace` hold exactly the published version of `name`, with every
    file's mtime set to `at`, when the mirror was last confirmed current.

    The writers decide whether to refresh from file mtimes; a copy made now would
    look brand new and never be refreshed. Files the version lacks are removed,
    so a leftover from an earlier run is not published as if it were current. The
    rest of `workspace` (the RFC publisher's `text/` tree, say) is left alone."""
    staged = store.local_corpus_dir(name)
    if staged is None:
        return
    wanted: Dict[str, str] = {}
    for dirpath, _dirs, names in os.walk(staged):
        for base in names:
            path = os.path.join(dirpath, base)
            rel = os.path.relpath(path, staged).replace(os.sep, "/")
            if publishable(name, rel):
                wanted[rel] = path
    for rel, path in _local_files(name, workspace).items():
        if rel not in wanted:
            os.remove(path)
    stamp = at.timestamp()
    for rel, src in wanted.items():
        dest = _destination(name, workspace, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = f"{dest}.{uuid.uuid4().hex[:8]}.tmp"
        shutil.copyfile(src, tmp)
        os.utime(tmp, (stamp, stamp))
        os.replace(tmp, dest)


def _destination(name: str, workspace: str, rel: str) -> str:
    """Where a restored file lands: beside the workspace, except an index file
    when `IETF_LLM_INDEX_DIR` keeps the index elsewhere."""
    if "/" not in rel and rel in INDEX_FILE_NAMES:
        return os.path.join(get_index_dir(), name, rel)
    return os.path.join(workspace, *rel.split("/"))

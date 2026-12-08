"""Fleet singletons as store citizens: the RFC metadata mirror, the effort
catalog, the chartered-group mirror, the RFC full-text index and the IETF
meeting attendance record.

They are not corpora, but they travel the same way on the cloud backend: an
immutable version published under a compare-and-swap pointer, read through the
same `local_corpus_dir` / `local_index_dir` accessors a corpus uses. The store
keys them under `fleet/singletons/<name>/` instead of `corpora/<name>/` (see
`control.key_prefix`), so a singleton never shows up in `list_corpora`. On the local
backend the names resolve to the paths they have always had.

Only names and layout live here, so the control plane can import this without
pulling in the store.
"""

from __future__ import annotations

import functools
import os
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, TypeVar, cast

if TYPE_CHECKING:
    from .capabilities import SingletonCheck  # pragma: no cover

#: The rfc.fyi metadata mirror (`rfcs.json`, `refs.json`, `tags.json`).
RFC_META = "_rfc"
#: The active-effort catalog behind `find_efforts`.
CATALOG = "_catalog"
#: The chartered-group mirror: `files/` plus the charter `embeddings.db`.
GROUPS = "_groups"
#: The RFC full-text index: an `embeddings.db` and nothing else. Also the name
#: `grep_corpus` and the search layer already use for it.
RFC_TEXT = "rfcs"
#: IETF plenary attendance and meeting registration, behind `person_attendance`.
ATTENDANCE = "_attendance"

SINGLETONS = frozenset({RFC_META, CATALOG, GROUPS, RFC_TEXT, ATTENDANCE})

#: The metadata files a version of `_rfc` carries, each with its ETag sidecar.
#: `_rfc/` also holds the publisher's `text/` and `upstream/` trees, hundreds of
#: megabytes that a replica never reads and a writer must never upload.
_RFC_META_FILES = frozenset(
    {"rfcs.json", "refs.json", "tags.json"}
    | {f"{name}.etag" for name in ("rfcs.json", "refs.json", "tags.json")}
)

#: Host-local throttles in `_groups/files/state/`: they pace one machine's
#: charter batches and refresh failures, and a stamp restored from a version
#: would mislead the next host about when it last ran. (`index-pending` is not
#: one of them: it says an index pass is owed, which the next host must know.)
_GROUPS_LOCAL_STATE = frozenset({"last-charter-batch", "last-failed-refresh"})

#: Stamped on every refresh, whether or not anything changed. Not content:
#: publishing it would make every refresh a new version.
_STAMPS = frozenset({"last-gathered"})
#: The singletons whose writers stamp `_STAMPS`.
_STAMPED = frozenset({GROUPS, ATTENDANCE})

#: Leftovers of an index build or an interrupted write; never content.
_SCRATCH_SUFFIXES = (".lock", ".building", ".tmp", "-wal", "-shm")

#: The file whose mtime says when the mirror was last confirmed current, as
#: the writers' own TTL checks read it.
_MARKERS = {
    RFC_META: "rfcs.json",
    CATALOG: "catalog.json",
    GROUPS: "files/groups.json",
    RFC_TEXT: "embeddings.db",
    ATTENDANCE: "files/plenary.json",
}


def is_singleton(name: str) -> bool:
    return name in SINGLETONS


def marker(name: str) -> str:
    """The version-relative path whose mtime is the singleton's freshness."""
    return _MARKERS[name]


def publishable(name: str, rel: str) -> bool:
    """Whether `rel` (a `/`-separated path under the version root) belongs in a
    published version of singleton `name`."""
    base = rel.rsplit("/", 1)[-1]
    if base.endswith(_SCRATCH_SUFFIXES):
        return False
    if name == RFC_META:
        return rel in _RFC_META_FILES
    if name == RFC_TEXT:
        return rel == "embeddings.db"
    if name in _STAMPED and rel in _STAMPS:
        return False
    if name == GROUPS:
        return not (rel.startswith("files/state/") and base in _GROUPS_LOCAL_STATE)
    return True


# --- pinning ----------------------------------------------------------------

_F = TypeVar("_F", bound=Callable[..., Any])


def pins_singletons(*names: str) -> Callable[[_F], _F]:
    """Decorate a `tool_*` so every read in one call uses one version of each
    named singleton, as `requires_corpus` does for a corpus.

    Without the pin a publish landing mid-call could mix two versions in one
    answer (the JSON from one, the index from the next), and the scratch reaper
    would be free to delete a version the call is still reading. If the pinned
    version is reaped anyway, the call re-runs once on a fresh pin. A no-op on
    the local backend, where a singleton has no version to resolve."""

    def decorate(fn: _F) -> _F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            from .corpus import VersionVanished  # noqa: PLC0415

            try:
                with _pinned(names):
                    return fn(*args, **kwargs)
            except VersionVanished:
                with _pinned(names):
                    return fn(*args, **kwargs)

        return cast(_F, wrapper)

    return decorate


def _pinned(names: "tuple[str, ...]") -> "ExitStack":
    from . import corpus  # noqa: PLC0415

    store = corpus.get_corpus_store()
    stack = ExitStack()
    versions: Dict[str, Optional[str]] = {
        n: corpus.pinned_version(n) or store.resolve_current(n) for n in names
    }
    for name, version in versions.items():
        if version is not None:
            stack.enter_context(corpus.pin_corpus_version(name, version))
    return stack


def read_dir(name: str) -> Optional[str]:
    """The local directory holding the current version of singleton `name`, or
    None when none has been published. On the local backend, the live cache path
    whether or not it exists yet, as a reader has always composed it.

    Raises on a store failure rather than answering None: an outage is not an
    absent singleton."""
    from . import corpus  # noqa: PLC0415

    return corpus.get_corpus_store().local_corpus_dir(name)


def index_dir(name: str) -> Optional[str]:
    """`read_dir`'s counterpart for the `embeddings.db` of `name`."""
    from . import corpus  # noqa: PLC0415

    return corpus.get_corpus_store().local_index_dir(name)


def join(name: str, rel: str) -> Optional[str]:
    """`rel` under the current version of `name`, or None when none is published."""
    root = read_dir(name)
    return os.path.join(root, *rel.split("/")) if root else None


def checked(name: str) -> "Optional[SingletonCheck]":
    """When the published singleton `name` was last confirmed current, or None
    (see `CorpusStore.singleton_checked`)."""
    from . import corpus  # noqa: PLC0415

    return corpus.get_corpus_store().singleton_checked(name)


def corpus_published(corpus_name: str) -> bool:
    """Whether the gathered corpus `corpus_name` has a current version in the
    store, as a read-only pointer lookup (covered by `IETF_LLM_RESOLVE_TTL` on
    the cloud backend). What a singleton reader asks to tag an effort as
    gathered: the local cache directory is empty on a replica."""
    from . import corpus  # noqa: PLC0415

    return corpus.get_corpus_store().corpus_exists(corpus_name)


def holds_singletons() -> bool:
    """Whether readers get singletons from the store rather than the local cache
    (see `CorpusStore.holds_singletons`)."""
    from . import corpus  # noqa: PLC0415

    return corpus.get_corpus_store().holds_singletons()

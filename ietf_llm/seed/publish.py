"""Seed-store publisher: build/refresh a static seed-store directory from the
local cache. The logic behind `scripts/publish_seeds.py`.

Producer-only. Nothing on the read-only serve path imports this module (it
reaches the gather pipeline and shells out), so it stays dormant in the package
until the operator runs the script. It never writes the cache itself — a
`--gather` run *invokes* the normal gather CLI (`python -m ietf_llm <corpus>`),
so "one writer to the cache is the gather pipeline" still holds; publishing only
*reads* the cache. See `docs/seed-store.md`.

Membership (the operator's intended set + per-corpus window) persists in
`<store>/members.json`; the consumer-facing `<store>/index.json` lists only the
corpora actually published. A run gathers each member (by default), bundles what
changed, prunes on request, and rebuilds `index.json`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404 — used only to invoke our own gather CLI
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable, ContextManager, Dict, List, Optional, Set, Tuple

from .. import atomicio, freshness
from ..corpus import identity
from ..months import DEFAULT_MONTHS
from ..paths import get_cache_dir, get_index_dir
from . import format as fmt
from . import generation as seed_generation

#: Operator-side membership file at the store root (not consumed by clients).
MEMBERS_NAME = "members.json"

#: Lock file at the store root serialising publishers (not consumed by clients).
PUBLISH_LOCK_NAME = ".publish.lock"

#: A gather step: run an incremental gather of `corpus` on `months`. Raises on
#: failure. Injectable so tests can stub it; the default shells out to the CLI.
GatherFn = Callable[[str, int], None]


class PublishError(Exception):
    """A publish run cannot proceed (e.g. a corpus was named that is not a
    member, or the store directory is unusable)."""


#: A member built by gathering it — the ordinary case, and the default for
#: any spec written before `source` existed.
SOURCE_GATHER = "gather"
#: A member assembled from an upstream artifact instead. It has no gather, so
#: no window and nothing to freshen: a refresh means rebuilding it from
#: whatever upstream has published since (issue #230).
SOURCE_RFC_INDEX = "rfc-index"


@dataclass
class MemberSpec:
    """One member's persisted publish settings."""

    window_months: int = DEFAULT_MONTHS
    source: str = SOURCE_GATHER

    @property
    def externally_sourced(self) -> bool:
        return self.source != SOURCE_GATHER


@dataclass
class PublishReport:
    """What a run did, for the CLI to print. Every corpus lands in exactly one
    bucket."""

    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    published: List[Tuple[str, str, int]] = field(
        default_factory=list
    )  # name, ver, bytes
    uptodate: List[str] = field(default_factory=list)
    pruned: List[str] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)  # name, reason


def _refresh_groups() -> None:
    """Bring the chartered-group mirror fully up to date, charters and index
    included. It has no gather of its own to shell out to; this runs the same
    writer the housekeeping step runs, without the per-run charter cap, so a
    published snapshot is complete and no client has to trickle it in."""
    # Lazy: the gather path stays off the seed module's import.
    from ..gather.sequencer import embed_settings  # noqa: PLC0415
    from ..gather.sources.groups import ensure_groups_index  # noqa: PLC0415
    from ..log import Verbosity  # noqa: PLC0415
    from ..singletons import groups as group_mirror  # noqa: PLC0415

    model, embed = embed_settings()
    ensure_groups_index(
        Verbosity.STATUS,
        force=True,
        embed_model=model,
        embed=embed,
        batch=sys.maxsize,
        seed=False,
    )
    if not os.path.isfile(
        os.path.join(group_mirror.groups_files_dir(), group_mirror.GROUPS_FILE)
    ):
        raise PublishError("refresh of the chartered-group mirror failed")


def _refresh_attendance() -> None:
    """Bring the attendance record up to date with the writer the housekeeping
    step runs, forced past its TTL and never seeded from the store it is about
    to publish to."""
    # Lazy: the gather path stays off the seed module's import.
    from ..gather.sources.attendance import ensure_attendance_index  # noqa: PLC0415
    from ..log import Verbosity  # noqa: PLC0415
    from ..singletons import attendance as attendance_mirror  # noqa: PLC0415

    ensure_attendance_index(Verbosity.STATUS, force=True, seed=False)
    if (
        attendance_mirror.load_plenary() is None
        or attendance_mirror.load_registration() is None
    ):
        raise PublishError("refresh of the attendance record failed")


def _default_gather(corpus: str, months: int) -> None:
    """Run an incremental gather of `corpus` via the normal CLI, so the publisher
    is not a second cache writer. Raises `PublishError` on a non-zero exit."""
    from ..singletons.groups import GROUPS_CORPUS  # noqa: PLC0415
    from ..store.singleton import ATTENDANCE  # noqa: PLC0415

    if corpus == GROUPS_CORPUS:
        _refresh_groups()
        return
    if corpus == ATTENDANCE:
        _refresh_attendance()
        return
    cmd = [sys.executable, "-m", "ietf_llm", corpus, "--months", str(months)]
    result = subprocess.run(cmd, check=False)  # nosec B603 — fixed argv, our CLI
    if result.returncode != 0:
        raise PublishError(f"gather of {corpus!r} failed (exit {result.returncode})")


# --------------------------------------------------------------------------- #
# Membership persistence
# --------------------------------------------------------------------------- #


def _members_path(store_dir: str) -> str:
    return os.path.join(store_dir, MEMBERS_NAME)


def load_members(store_dir: str) -> Dict[str, MemberSpec]:
    """Read the store's membership, or an empty mapping for a fresh store."""
    path = _members_path(store_dir)
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    out: Dict[str, MemberSpec] = {}
    for name, spec in (data.get("members") or {}).items():
        months = spec.get("window_months") if isinstance(spec, dict) else None
        source = spec.get("source") if isinstance(spec, dict) else None
        out[str(name)] = MemberSpec(
            window_months=int(months or DEFAULT_MONTHS),
            source=str(source or SOURCE_GATHER),
        )
    return out


def save_members(store_dir: str, members: Dict[str, MemberSpec]) -> None:
    os.makedirs(store_dir, exist_ok=True)
    payload = {
        "format": fmt.FORMAT_VERSION,
        "members": {
            name: {"window_months": spec.window_months, "source": spec.source}
            for name, spec in sorted(members.items())
        },
    }
    tmp = _members_path(store_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, _members_path(store_dir))


def _load_index(store_dir: str) -> Optional[fmt.Index]:
    path = os.path.join(store_dir, fmt.INDEX_NAME)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return fmt.Index.from_json(handle.read())


def _write_index(store_dir: str, index: fmt.Index) -> None:
    tmp = os.path.join(store_dir, fmt.INDEX_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(index.to_json())
    os.replace(tmp, os.path.join(store_dir, fmt.INDEX_NAME))


# --------------------------------------------------------------------------- #
# Per-member publish
# --------------------------------------------------------------------------- #


def _corpus_paths(corpus: str) -> Tuple[str, str, str]:
    """`(corpus_dir, index_dir, db_path)` for `corpus` under the local cache."""
    corpus_dir = os.path.join(get_cache_dir(), corpus)
    index_dir = os.path.join(get_index_dir(), corpus)
    return corpus_dir, index_dir, os.path.join(index_dir, "embeddings.db")


def _write_member(
    store_dir: str, corpus: str, spec: MemberSpec, compat: fmt.CompatTuple, version: str
) -> fmt.IndexEntry:
    """Bundle `corpus`, write its manifest, and return the index entry. Assumes
    the corpus is gathered and compatible (the caller checked)."""
    corpus_dir, index_dir, _ = _corpus_paths(corpus)
    if spec.externally_sourced:
        # No `files/` tree: this corpus is an index and nothing else. The
        # seed-store non-goal against embeddings-only bundles is about the
        # per-file gather skip making the saving unreliable, which cannot
        # apply to a member that is never gathered. See docs/seed-store.md.
        members = fmt.iter_index_members(index_dir)
    else:
        members = fmt.iter_bundle_members(corpus_dir, index_dir)
    manifest_abs = os.path.join(store_dir, fmt.manifest_relpath(corpus))
    previous = _published_bundle(manifest_abs)
    os.makedirs(os.path.join(store_dir, corpus), exist_ok=True)
    _reap_stale_temps(os.path.join(store_dir, corpus))
    bundle_rel = _new_bundle_relpath(store_dir, corpus, version, previous)
    bundle_abs = os.path.join(store_dir, bundle_rel)
    digest, size = fmt.build_bundle(members, bundle_abs)
    gathered = freshness.local_last_gathered(corpus)
    manifest = fmt.Manifest(
        name=corpus,
        version=version,
        compat=compat,
        window_months=spec.window_months,
        gathered=freshness.iso_now() if gathered is None else gathered.isoformat(),
        bundle=bundle_rel,
        bundle_sha256=digest,
        bundle_bytes=size,
    )
    manifest_tmp = manifest_abs + ".tmp"
    with open(manifest_tmp, "w", encoding="utf-8") as handle:
        handle.write(fmt.manifest_to_json(manifest))
    os.replace(manifest_tmp, manifest_abs)
    # The old bundle stays until the next publish, so a client holding the old
    # manifest can finish its download; anything older goes now.
    _drop_old_bundles(
        os.path.dirname(bundle_abs),
        keep={os.path.basename(bundle_abs), os.path.basename(previous or "")},
    )
    return fmt.IndexEntry(
        name=corpus,
        kind=identity.kind_status(corpus)[0],
        subject=identity.describe(corpus),
        window_months=spec.window_months,
        gathered=manifest.gathered,
        version=version,
        manifest=fmt.manifest_relpath(corpus),
        bytes=size,
    )


def _published_bundle(manifest_abs: str) -> Optional[str]:
    """The bundle path the manifest at `manifest_abs` names, if it is readable."""
    try:
        with open(manifest_abs, "r", encoding="utf-8") as handle:
            return fmt.manifest_from_json(handle.read()).bundle
    except (OSError, fmt.SeedFormatError):
        return None


def _new_bundle_relpath(
    store_dir: str, corpus: str, version: str, previous: Optional[str]
) -> str:
    """A bundle path for `version` that has never been published: the plain
    name the first time, then `-<n>` above the highest suffix in use. Bundles
    are served as immutable, so a name must never carry different bytes; the
    manifest names the bundle, so clients never construct the path."""
    stem = os.path.basename(fmt.bundle_relpath(corpus, version))[: -len(".tar.gz")]
    names = os.listdir(os.path.join(store_dir, corpus))
    names += [os.path.basename(previous)] if previous else []
    used = [-1]
    for name in names:
        if name == f"{stem}.tar.gz":
            used.append(0)
        elif name.startswith(f"{stem}-") and name.endswith(".tar.gz"):
            n = name[len(stem) + 1 : -len(".tar.gz")]
            if n.isdigit():
                used.append(int(n))
    n = max(used) + 1
    return fmt.bundle_relpath(corpus, version if n == 0 else f"{version}-{n}")


def _reap_stale_temps(corpus_store_dir: str) -> None:
    """Remove `*.tar.gz.tmp.<pid>` left by a killed build. The publish lock
    means no other build is running."""
    for name in os.listdir(corpus_store_dir):
        base, _, pid = name.rpartition(".tmp.")
        if base.endswith(".tar.gz") and pid.isdigit():
            _rm(os.path.join(corpus_store_dir, name))


def _drop_old_bundles(corpus_store_dir: str, keep: Set[str]) -> None:
    if not os.path.isdir(corpus_store_dir):
        return
    for name in os.listdir(corpus_store_dir):
        if name.endswith(".tar.gz") and name not in keep:
            _rm(os.path.join(corpus_store_dir, name))


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


def publish_store(
    store_dir: str,
    *,
    process: Optional[List[str]] = None,
    add: Optional[List[str]] = None,
    remove: Optional[List[str]] = None,
    months: Optional[int] = None,
    no_gather: bool = False,
    force: bool = False,
    prune: bool = False,
    dry_run: bool = False,
    gather: Optional[GatherFn] = None,
) -> PublishReport:
    """Gather (unless `no_gather`), bundle, and publish members of the seed store
    at `store_dir`; rebuild `index.json`. `process` scopes the run to a subset of
    members (default: all). `add`/`remove` edit membership first. Returns a
    `PublishReport`; raises `PublishError` only on an unusable request.

    Holds an exclusive lock on the store for the whole run: two publishers
    interleaving would each drop the bundle the other's manifest names.

    Refused when the cloud backend is configured. The run bundles the local
    cache, which on cloud is scratch, and its gathers and in-process singleton
    refreshes would publish into the bucket; a refresh that finds another
    host holding the lease refreshes nothing, leaving a stale workspace to be
    bundled."""
    _refuse_cloud()
    lock: ContextManager[None] = (
        nullcontext()
        if dry_run
        else atomicio.file_lock(os.path.join(store_dir, PUBLISH_LOCK_NAME))
    )
    with lock:
        return _publish_store(
            store_dir,
            process=process,
            add=add,
            remove=remove,
            months=months,
            no_gather=no_gather,
            force=force,
            prune=prune,
            dry_run=dry_run,
            gather=gather,
        )


def _refuse_cloud() -> None:
    # Read from config rather than by building the store, so a cloud backend
    # with no store URL is refused here too instead of failing mid-run.
    from ..store.capabilities import LOCAL  # noqa: PLC0415
    from ..store.corpus import store_capabilities  # noqa: PLC0415

    if store_capabilities().name != LOCAL.name:
        raise PublishError(
            "the cloud store backend is configured (IETF_LLM_STORE_BACKEND, "
            "IETF_LLM_STORE_URL or config.json); seeds are published from the "
            "local backend"
        )


def _publish_store(
    store_dir: str,
    *,
    process: Optional[List[str]],
    add: Optional[List[str]],
    remove: Optional[List[str]],
    months: Optional[int],
    no_gather: bool,
    force: bool,
    prune: bool,
    dry_run: bool,
    gather: Optional[GatherFn],
) -> PublishReport:
    gather = gather or _default_gather
    report = PublishReport()
    members = load_members(store_dir)

    for name in remove or []:
        if members.pop(name, None) is not None:
            report.removed.append(name)
    for name in add or []:
        members[name] = MemberSpec(
            window_months=months or DEFAULT_MONTHS, source=_source_for(name)
        )
        report.added.append(name)
    if (add or remove) and not dry_run:
        save_members(store_dir, members)

    if process:
        unknown = [n for n in process if n not in members]
        if unknown:
            raise PublishError(
                "not a member of this store (add it first): " + ", ".join(unknown)
            )
        targets = list(process)
    else:
        targets = sorted(members)
    # Index-less members take the store's tuple, so they go after the members
    # that establish it.
    targets.sort(key=_indexless)

    prev_index = _load_index(store_dir)
    prev_entries = {e.name: e for e in prev_index.corpora} if prev_index else {}
    store_compat = prev_index.compat if prev_index else None
    # Carry forward entries for members not processed this run; drop non-members.
    entries: Dict[str, fmt.IndexEntry] = {
        n: e for n, e in prev_entries.items() if n in members
    }

    for corpus in targets:
        spec = members[corpus]
        outcome = _publish_one(
            store_dir,
            corpus,
            spec,
            prev_entries.get(corpus),
            store_compat,
            no_gather=no_gather,
            force=force,
            dry_run=dry_run,
            gather=gather,
            report=report,
        )
        if outcome is None:
            continue
        entry, store_compat = outcome
        entries[corpus] = entry

    if prune and not dry_run:
        for corpus in _published_corpus_dirs(store_dir):
            if corpus not in members:
                shutil.rmtree(os.path.join(store_dir, corpus), ignore_errors=True)
                report.pruned.append(corpus)

    if not dry_run and store_compat is not None:
        index = fmt.Index(
            generated=freshness.iso_now(),
            compat=store_compat,
            corpora=[entries[n] for n in sorted(entries)],
        )
        _write_index(store_dir, index)
    return report


def _publish_one(  # noqa: PLR0911
    store_dir: str,
    corpus: str,
    spec: MemberSpec,
    prev: Optional[fmt.IndexEntry],
    store_compat: Optional[fmt.CompatTuple],
    *,
    no_gather: bool,
    force: bool,
    dry_run: bool,
    gather: GatherFn,
    report: PublishReport,
) -> Optional[Tuple[fmt.IndexEntry, fmt.CompatTuple]]:
    """Publish one member. Returns `(entry, store_compat)` on publish/up-to-date,
    or None when skipped (already recorded in `report`)."""
    _, _, db_path = _corpus_paths(corpus)
    if spec.externally_sourced:
        if dry_run:
            # Reported here rather than falling through to the compat read
            # below. That read needs an `embeddings.db` this member does not
            # have yet — it is built from upstream by the run itself — so a
            # dry run would report a skip for the one thing it is about to
            # do, which is worse than saying nothing.
            report.published.append((corpus, "(build from upstream)", 0))
            return None
        version = _refresh_external(corpus, spec, db_path, report, dry_run, force)
        if version is None:
            return None
    else:
        if not no_gather and not dry_run:
            try:
                gather(corpus, spec.window_months)
            except PublishError as err:
                report.skipped.append((corpus, str(err)))
                return None
        gathered = freshness.local_last_gathered(corpus)
        if gathered is None:
            report.skipped.append((corpus, "not gathered locally (no last-gathered)"))
            return None
        version = fmt.version_stamp(gathered)

    if _indexless(corpus):
        if store_compat is None:
            report.skipped.append(
                (corpus, "no indexed member has set this store's compat tuple yet")
            )
            return None
        if prev is not None and prev.version == version and not force:
            report.uptodate.append(corpus)
            return prev, store_compat
        if dry_run:
            report.published.append((corpus, version, 0))
            return None
        entry = _write_member(store_dir, corpus, spec, store_compat, version)
        report.published.append((corpus, version, entry.bytes))
        return entry, store_compat

    if prev is not None and prev.version == version and not force:
        # Unchanged since its published version — skip re-bundling. Establish the
        # store tuple from this corpus only if it is not known yet (avoids a DB
        # read on every up-to-date member once the store tuple is set).
        compat = store_compat
        if compat is None:
            try:
                compat = fmt.read_compat_tuple(db_path)
            except fmt.SeedFormatError as err:
                report.skipped.append((corpus, str(err)))
                return None
        report.uptodate.append(corpus)
        return prev, compat

    try:
        compat = fmt.read_compat_tuple(db_path)
    except fmt.SeedFormatError as err:
        report.skipped.append((corpus, str(err)))
        return None
    if store_compat is not None and not store_compat.matches(compat):
        report.skipped.append(
            (
                corpus,
                f"index compat differs from this store "
                f"({store_compat.describe_mismatch(compat)}) — a store holds one "
                "embedding generation; rebuild it (remove index.json) or publish "
                "to a separate store dir",
            )
        )
        return None

    if dry_run:
        report.published.append((corpus, version, 0))
        return None

    entry = _write_member(store_dir, corpus, spec, compat, version)
    report.published.append((corpus, version, entry.bytes))
    return entry, compat


def _indexless(corpus: str) -> bool:
    """Members with no embedding index: data a reader loads whole, not searches.
    Nothing in them depends on an embedding generation, so they take the
    store's compatibility tuple rather than reading one."""
    from ..store.singleton import ATTENDANCE  # noqa: PLC0415

    return corpus == ATTENDANCE


def _source_for(corpus: str) -> str:
    """How a member is built, from its name.

    Implied rather than a flag: `rfcs` is the RFC series and there is exactly
    one way to build it, so making an operator say so is a way to get it
    wrong. A name that is not a known external corpus is gathered, which is
    every other member.
    """
    from ..mcp.rfc_text import RFC_CORPUS  # noqa: PLC0415

    return SOURCE_RFC_INDEX if corpus == RFC_CORPUS else SOURCE_GATHER


def _refresh_external(
    corpus: str,
    spec: MemberSpec,
    db_path: str,
    report: PublishReport,
    dry_run: bool,
    force: bool,
) -> Optional[str]:
    """Rebuild an externally-sourced member and return its version stamp.

    The version is the *upstream build id*, not a gather time: this member has
    no gather, and what makes one snapshot different from another is which
    upstream artifact it was assembled from. That also makes an unchanged
    upstream a no-op end to end — same version, so `_publish_one` skips the
    re-bundle exactly as it does for a corpus that has not moved.
    """
    if spec.source != SOURCE_RFC_INDEX:
        report.skipped.append((corpus, f"unknown member source {spec.source!r}"))
        return None
    # Imported here so the ordinary publish path does not pay for the network
    # stack this pulls in, and so `seed` stays importable without it.
    from ..rfcindex.publish import build_from_upstream  # noqa: PLC0415

    if dry_run:
        return "dry-run"
    try:
        built = build_from_upstream(db_path, force=force)
    except Exception as err:  # noqa: BLE001
        report.skipped.append((corpus, f"upstream build failed: {err}"))
        return None
    if built is None:
        report.skipped.append((corpus, "no RFC index published upstream yet"))
        return None
    from ..rfcindex.build import assembly_version  # noqa: PLC0415

    return assembly_version(built.release.build)


def generation_dir(base_dir: str, dry_run: bool = False) -> str:
    """The subdirectory of `base_dir` this build's stores belong in.

    A store holds one compatibility tuple, so a schema bump makes every
    bundle in it unusable to the new code. Publishing each generation into
    its own subdirectory lets both be served at once — the consumer reads
    `<base>/<generation>/` (`seed.generation.store_url`), so an old
    client keeps reading the store built for it while a new one reads
    the store built for it.

    It also means the operator's rsync is unchanged: the whole base tree is
    still one managed directory, so `--delete` stays safe and the previous
    generation keeps being served from where it already is.

    Membership is inherited from the base on first use — a new generation
    covers the same corpora as the one before it, and asking an operator to
    re-add two dozen members after a schema bump is a way to lose one.
    """
    target = os.path.join(base_dir, seed_generation.generation())
    if dry_run:
        # `--dry-run` prints the plan and writes nothing; creating the
        # directory and copying membership into it are writes.
        return target
    os.makedirs(target, exist_ok=True)
    inherited = _members_path(base_dir)
    if not os.path.isfile(_members_path(target)) and os.path.isfile(inherited):
        shutil.copyfile(inherited, _members_path(target))
    return target


def _published_corpus_dirs(store_dir: str) -> List[str]:
    """Names of corpora that have a directory in the store (a manifest present)."""
    out: List[str] = []
    if not os.path.isdir(store_dir):
        return out
    for name in sorted(os.listdir(store_dir)):
        if os.path.isfile(os.path.join(store_dir, name, "manifest.json")):
            out.append(name)
    return out

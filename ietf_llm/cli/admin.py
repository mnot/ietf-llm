"""The operator's commands for the store: `ietf-llm status` and `versions`,
which only read, and `rollback`, `unlock` and `rm`, which change it; and
`reap_pointerless`, the `rm` that `refresh` runs on failed first gathers.

Everything goes through the configured `CorpusStore` (its `Inspection` and
`Administration` groups and the read accessors), never the bucket directly, so
the same code reports on the local cache and on a cloud bucket.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..config import service as service_config
from ..gather import lifecycle, runner
from ..log import LogLevel, Verbosity, log
from ..paths import get_cache_dir
from ..store.capabilities import LeaseInfo, VersionInfo
from ..store.corpus import CorpusStore, LeaseLost, get_corpus_store
from ..store.singleton import (
    ATTENDANCE,
    CATALOG,
    GROUPS,
    RFC_META,
    RFC_TEXT,
    is_singleton,
)

#: The fleet singletons, in the order `status` lists them.
_SINGLETONS = (RFC_META, RFC_TEXT, CATALOG, GROUPS, ATTENDANCE)

#: How long `rollback` and `rm` hold a corpus's gather lease; `rm` extends it
#: before each version it deletes. A killed command leaves the corpus locked
#: for this long, or until `unlock`.
ADMIN_LEASE_TTL = 600.0

#: How long a pointerless corpus's newest version and its lease must have been
#: idle before `refresh` deletes it: far longer than any gather runs.
REAP_AFTER = 86400.0


def run(args: argparse.Namespace) -> int:
    """Run the admin subcommand `args` names; returns the exit status."""
    try:
        store = get_corpus_store()
        if args.action == "status":
            return _print(store_status(store), render_status, args.json)
        if args.action == "versions":
            return _versions(store, args.corpus, args.json)
        if args.action == "rollback":
            return rollback(store, args.corpus, args.to, force=args.force)
        if args.action == "unlock":
            return unlock(store, args.corpus, yes=args.yes)
        return remove(store, args.corpus, yes=args.yes)
    except Exception as exc:  # noqa: BLE001
        print(f"ietf-llm {args.action}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _print(
    report: Dict[str, Any], render: Callable[[Dict[str, Any]], str], as_json: bool
) -> int:
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report))
    return 0


# --- status -----------------------------------------------------------------


def store_status(store: CorpusStore, now: Optional[float] = None) -> Dict[str, Any]:
    """What `status` reports, as a JSON-ready dict."""
    clock = time.time() if now is None else now
    report: Dict[str, Any] = {"backend": store.capabilities.name}
    if store.capabilities.publishes_remotely:
        report["store"] = service_config.store_url()
    else:
        report["cache"] = get_cache_dir()
    report["corpora"] = [
        corpus_status(store, name, clock) for name in store.stored_corpora()
    ]
    report["slots"] = [
        {
            "owner": owner,
            "corpus": slot.corpus,
            "expires_at": _iso_epoch(slot.expires_at),
            "live": slot.expires_at > clock,
        }
        for owner, slot in sorted(store.gather_slots().items())
    ]
    report["last_run"] = _last_run(store.last_run())
    report["singletons"] = {
        name: _iso(store.singleton_confirmed(name)) for name in _SINGLETONS
    }
    return report


def corpus_status(store: CorpusStore, name: str, now: float) -> Dict[str, Any]:
    """One corpus's line of `status`."""
    versions = store.list_versions(name, manifests=False)
    current = next((v for v in versions if v.current), None)
    lease = _lease(store.lease(name), now)
    lock: Optional[str] = None
    if store.capabilities.publishes_remotely:
        # A queued or running record with no live lease is a gatherer that
        # died, as `gather_status` reports it.
        gather = store.gather_status_record(name) or {}
        if gather.get("state") in ("queued", "running") and not (
            lease and lease["state"] == "live"
        ):
            gather["state"] = "interrupted"
    else:
        # A file the runner reads, relabelling a dead writer's record likewise.
        gather = runner.read_status(name) or {}
        held = store.gather_lock_held(name)
        lock = "unknown" if held is None else ("held" if held else "free")
    return {
        "corpus": name,
        "version": current.version if current else None,
        "gathered_at": _iso(current.published) if current else None,
        "versions": len(versions),
        # A failed first gather (issue #547): content stored, nothing current.
        "pointerless": current is None and bool(versions),
        "lease": lease,
        "lock": lock,
        "gather_state": gather.get("state"),
        "gather_updated": gather.get("updated"),
        "last_access": _iso(store.last_accessed(name)),
    }


#: The fields of a sweep record (`last_run`) that `status` reports.
_LAST_RUN_FIELDS = (
    "started_at",
    "ended_at",
    "host",
    "version",
    "gathered",
    "fresh",
    "busy",
    "retired",
    "failed",
    "busy_corpora",
    "failed_corpora",
    "exit_status",
)


def _last_run(run: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return None if run is None else {k: run.get(k) for k in _LAST_RUN_FIELDS}


def _lease(lease: Optional[LeaseInfo], now: float) -> Optional[Dict[str, Any]]:
    if lease is None:
        return None
    if lease.expires_at == 0.0:
        state = "released"
    elif lease.expires_at > now:
        state = "live"
    else:
        state = "lapsed"
    return {
        "owner": lease.owner,
        "acquired_at": _iso_epoch(lease.acquired_at),
        "expires_at": _iso_epoch(lease.expires_at) if state != "released" else None,
        "state": state,
    }


def render_status(report: Dict[str, Any]) -> str:
    where = report.get("store") or report.get("cache")
    lines = [f"store: {report['backend']}, {where}"]
    rows = [_corpus_row(c) for c in report["corpora"]]
    if rows:
        lines.append(
            _table(
                ["corpus", "version", "gathered", "lease", "last gather", "last read"],
                rows,
            )
        )
    else:
        lines.append("no corpora stored")
    live = [s for s in report["slots"] if s["live"]]
    lines.append(
        "gather slots: "
        + (
            ", ".join(
                f"{s['owner']} ({s['corpus']}, until {_short(s['expires_at'])})"
                for s in live
            )
            if live
            else "none in use"
        )
    )
    lines.append("last sweep: " + _sweep(report["last_run"]))
    lines.append(
        "mirrors confirmed: "
        + ", ".join(
            f"{name} {_short(at) if at else 'never'}"
            for name, at in report["singletons"].items()
        )
    )
    return "\n".join(lines)


def _corpus_row(c: Dict[str, Any]) -> List[str]:
    version = c["version"] or "-"
    if c["pointerless"]:
        version = f"none ({c['versions']} stored, no pointer)"
    lease = c["lease"]
    if c["lock"] is not None:
        held = c["lock"]
    elif lease is None or lease["state"] == "released":
        held = "free"
    elif lease["state"] == "live":
        held = f"{lease['owner']} until {_short(lease['expires_at'])}"
    else:
        held = f"lapsed ({lease['owner']})"
    return [
        c["corpus"],
        version,
        _short(c["gathered_at"]),
        held,
        c["gather_state"] or "-",
        _short(c["last_access"]),
    ]


def _sweep(run: Optional[Dict[str, Any]]) -> str:
    if not run:
        return "none recorded"
    counts = ", ".join(
        f"{run.get(key) or 0} {label}"
        for key, label in (
            ("gathered", "gathered"),
            ("fresh", "not due"),
            ("busy", "busy"),
            ("retired", "retired"),
            ("failed", "failed"),
        )
    )
    return (
        f"ended {_short(run.get('ended_at'))}, exit {run.get('exit_status')}: {counts}"
    )


# --- versions ---------------------------------------------------------------


def versions_report(store: CorpusStore, corpus: str) -> Dict[str, Any]:
    """What `versions` reports, as a JSON-ready dict."""
    return {
        "corpus": corpus,
        "versions": [
            {
                "version": v.version,
                "gathered_at": _iso(v.published),
                "complete": v.complete,
                "current": v.current,
            }
            for v in store.list_versions(corpus)
        ],
    }


def render_versions(report: Dict[str, Any]) -> str:
    rows = [
        [
            v["version"],
            _short(v["gathered_at"]),
            "yes" if v["complete"] else "no",
            "current" if v["current"] else "",
        ]
        for v in report["versions"]
    ]
    return _table(["version", "gathered", "manifest", ""], rows)


def _versions(store: CorpusStore, corpus: str, as_json: bool) -> int:
    report = versions_report(store, corpus)
    if not report["versions"]:
        print(f"no versions of {corpus!r} are stored", file=sys.stderr)
        return 1
    return _print(report, render_versions, as_json)


# --- rollback, unlock, rm ---------------------------------------------------


class _Refused(Exception):
    """Why a write command did nothing; printed, and the command exits 1."""


def _refusals(fn: Callable[..., int]) -> Callable[..., int]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> int:
        try:
            return fn(*args, **kwargs)
        except _Refused as why:
            print(why, file=sys.stderr)
            return 1

    return wrapper


@_refusals
def rollback(
    store: CorpusStore, corpus: str, to: Optional[str] = None, *, force: bool = False
) -> int:
    """Point `corpus` at `to`, or the newest complete version older than the
    one the pointer names, whether or not that version is still stored. With
    no pointer, the newest complete version.
    Taken under the corpus's gather lease, so a gather can't start meanwhile;
    `force` skips the lease and relies on the pointer's compare-and-swap
    alone."""
    if not store.capabilities.publishes_remotely:
        raise _Refused(
            "the local backend keeps one version; there is none to roll back to"
        )
    pointer = store.resolve_current(corpus)
    versions = store.list_versions(corpus)
    target = _rollback_target(corpus, versions, pointer, to)
    lease = store.lease(corpus)
    if _live(lease) and not force:
        raise _Refused(
            f"{_held_by(corpus, lease)}; a gather's publish would replace the "
            "rollback. Wait for it to finish, or pass --force"
        )
    if force:
        moved = store.set_current_version(corpus, target.version, pointer)
    else:
        owner = f"{lifecycle.process_owner()}:rollback"
        with lifecycle.held_lease(store, corpus, owner, ADMIN_LEASE_TTL) as acquired:
            if not acquired:
                lease = store.lease(corpus)
                raise _Refused(
                    f"{_held_by(corpus, lease)}, taken since it was read; "
                    "nothing changed"
                )
            moved = store.set_current_version(corpus, target.version, pointer)
    if not moved:
        raise _Refused(
            f"{corpus}'s current version changed while rolling back (a publish "
            "landed); nothing changed"
        )
    print(
        f"{corpus}: {target.version} is current (was {pointer or 'no pointer'}). "
        f"Replicas switch within {service_config.resolve_ttl():g} seconds."
    )
    return 0


def _rollback_target(
    corpus: str, versions: List[VersionInfo], pointer: Optional[str], to: Optional[str]
) -> VersionInfo:
    complete = [v for v in versions if v.complete]
    if to is not None:
        match = next((v for v in complete if v.version == to), None)
        if match is None:
            raise _Refused(f"{to} is not a complete stored version")
        if match.version == pointer:
            raise _Refused(f"{to} is already current")
        return match
    if pointer is None:
        if not complete:
            raise _Refused(f"no complete version of {corpus} is stored")
        return complete[-1]
    # Ids sort by when they were published, so this holds whether or not the
    # pointer's own version is still stored. A newer complete version may be
    # the one an earlier rollback moved away from; it takes --to.
    earlier = [v for v in complete if v.version < pointer]
    if not earlier:
        listed = ", ".join(v.version for v in complete) or "none"
        raise _Refused(
            f"no complete version older than {pointer} is stored (complete: "
            f"{listed}); pass --to VERSION to choose one"
        )
    return earlier[-1]


@_refusals
def unlock(
    store: CorpusStore, corpus: str, *, yes: bool = False, now: Optional[float] = None
) -> int:
    """Release `corpus`'s gather lease and its holder's gather slot, after
    showing them and asking."""
    clock = time.time() if now is None else now
    lease = store.lease(corpus)
    if lease is None:
        if store.gather_lock_held(corpus) is not None:
            raise _Refused(
                f"{corpus}'s gather lock is a file lock, released when its holder "
                "exits; there is nothing to unlock"
            )
        raise _Refused(f"{corpus} has no gather lease")
    shown = _lease(lease, clock)
    assert shown is not None
    if shown["state"] == "released":
        raise _Refused(f"{corpus}'s gather lease is not held")
    ends = "expires" if shown["state"] == "live" else "lapsed"
    print(
        f"{corpus}: gather lease held by {lease.owner} since "
        f"{_short(shown['acquired_at'])}, {ends} {_short(shown['expires_at'])}"
    )
    slot = lifecycle.slot_owner(lease.owner, corpus)
    has_slot = slot in store.gather_slots()
    if has_slot:
        print(f"It also holds the gather slot {slot}.")
    print(
        "If that gather is still running, it stops without publishing when it "
        "next renews."
    )
    _confirm("Release the lease?", yes)
    if not store.break_lease(corpus, lease):
        raise _Refused(
            f"{corpus}'s lease changed since it was read (renewed, released or "
            "taken over); nothing changed. Run unlock again to see it"
        )
    if has_slot:
        store.release_gather_slot(slot)
    print(f"{corpus}: lease released")
    return 0


@_refusals
def remove(store: CorpusStore, corpus: str, *, yes: bool = False) -> int:
    """Delete everything the store holds for `corpus`, after asking, under its
    gather lease."""
    if not store.capabilities.publishes_remotely:
        raise _Refused(
            "rm works on the cloud store; on the local backend a corpus is the "
            f"directory {get_cache_dir()}/{corpus}"
        )
    if is_singleton(corpus):
        raise _Refused(f"{corpus} is a shared mirror, not a corpus")
    if corpus not in store.stored_corpora():
        if store.delete_stray_access(corpus):
            print(f"{corpus}: removed a stray access stamp; nothing else was stored")
            return 0
        raise _Refused(f"nothing is stored for {corpus}")
    lease = store.lease(corpus)
    if _live(lease):
        raise _Refused(
            f"{_held_by(corpus, lease)}. Wait for it to finish, or run "
            f"`ietf-llm unlock {corpus}` if its holder is dead"
        )
    versions = store.list_versions(corpus)
    current = next((v.version for v in versions if v.current), "none")
    print(
        f"{corpus}: {len(versions)} version(s) stored, current {current}.\n"
        "This deletes its versions, gather status, access stamp, saved config "
        "and stored gather caches. Stored mailing-list mail older than the "
        "--months window can't be fetched again."
    )
    _confirm(f"Delete {corpus}?", yes)
    owner = f"{lifecycle.process_owner()}:rm"
    with lifecycle.held_lease(store, corpus, owner, ADMIN_LEASE_TTL) as acquired:
        if not acquired:
            raise _Refused(
                f"{_held_by(corpus, store.lease(corpus))}, taken since it was "
                "read; nothing removed"
            )
        try:
            store.remove_corpus(corpus, owner)
        except LeaseLost as lost:
            raise _Refused(
                f"{lost}. {_held_by(corpus, store.lease(corpus))}; run "
                f"`ietf-llm rm {corpus}` again once it is free"
            ) from lost
    print(f"{corpus}: removed")
    return 0


def reap_pointerless(
    store: CorpusStore, verbosity: Verbosity, *, after: float = REAP_AFTER
) -> List[str]:
    """Delete, as `rm` does, each corpus with stored versions and no pointer (a
    first gather that failed after uploading) whose newest version and lease are
    both more than `after` seconds old. Run by `refresh`. Returns the names
    removed; a corpus that fails is logged and the rest carry on.

    The checks are made again under the corpus's lease, since a gather may have
    published or uploaded between the scan and the acquire. The lease stops a
    gather starting or publishing, but not `rollback --force`, so a corpus with
    a complete version is never reaped: only that can be rolled back to, and
    it is also what a restore that lost its pointer leaves (a version id gives
    its original publish time, so restored data is never young). Such a corpus
    is logged for the operator instead."""
    if not store.capabilities.publishes_remotely:
        return []
    cutoff = time.time() - after
    published = set(store.list_corpora())
    removed: List[str] = []
    for name in store.stored_corpora():
        if name in published:
            continue
        try:
            lease = store.lease(name)
            if (
                lease is not None and max(lease.acquired_at, lease.expires_at) > cutoff
            ) or not _idle_pointerless(store, name, cutoff):
                continue
            owner = f"{lifecycle.process_owner()}:reap"
            with lifecycle.held_lease(store, name, owner, ADMIN_LEASE_TTL) as acquired:
                if not acquired or not _idle_pointerless(store, name, cutoff):
                    continue
                if any(v.complete for v in store.list_versions(name)):
                    log(
                        f"{name}: has a complete version but no pointer; not "
                        f"removed. Run `ietf-llm rollback {name}` to serve it, "
                        f"or `ietf-llm rm {name}` to delete it",
                        verbosity,
                        level=LogLevel.WARN,
                    )
                    continue
                store.remove_corpus(name, owner)
        except Exception as exc:  # noqa: BLE001
            log(
                f"{name}: could not remove the failed first gather: "
                f"{type(exc).__name__}: {exc}",
                verbosity,
                level=LogLevel.WARN,
            )
            continue
        log(
            f"{name}: removed a failed first gather (versions but no pointer)",
            verbosity,
            level=LogLevel.STATUS,
        )
        removed.append(name)
    return removed


def _idle_pointerless(store: CorpusStore, name: str, cutoff: float) -> bool:
    if store.pointer(name) is not None:
        return False
    times = [v.published for v in store.list_versions(name, manifests=False)]
    return bool(times) and all(t is not None and t.timestamp() < cutoff for t in times)


def _live(lease: Optional[LeaseInfo]) -> bool:
    return lease is not None and lease.expires_at > time.time()


#: Owner suffixes of the leases this module takes, and what each holder is.
_ADMIN_HOLDERS = {":rollback": "a rollback", ":rm": "an rm", ":reap": "a reap"}


def _held_by(corpus: str, lease: Optional[LeaseInfo]) -> str:
    if lease is None:
        return f"another process holds {corpus}'s lease"
    holder = next(
        (what for tag, what in _ADMIN_HOLDERS.items() if lease.owner.endswith(tag)),
        "a gather",
    )
    until = _short(_iso_epoch(lease.expires_at))
    return f"{holder} holds {corpus}'s lease ({lease.owner}, until {until})"


def _confirm(question: str, yes: bool) -> None:
    """Go on only if the operator agrees. Without `yes`, only a terminal can
    agree: a script that forgot `--yes` is refused rather than left waiting."""
    if yes:
        return
    if not sys.stdin.isatty():
        raise _Refused("not run interactively; pass --yes to go ahead")
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise _Refused("nothing changed")


# --- formatting -------------------------------------------------------------


def _iso(when: Optional[datetime]) -> Optional[str]:
    if when is None:
        return None
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_epoch(epoch: float) -> Optional[str]:
    return _iso(datetime.fromtimestamp(epoch, timezone.utc))


def _short(iso: Optional[str]) -> str:
    """An ISO time from the report as `YYYY-MM-DD HH:MMZ`, or `-`."""
    if not iso:
        return "-"
    return f"{iso[:10]} {iso[11:16]}Z" if len(iso) >= 16 else iso


def _table(header: Sequence[str], rows: List[List[str]]) -> str:
    widths = [max(len(r[i]) for r in [list(header), *rows]) for i in range(len(header))]

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            c.ljust(w) for c, w in zip(cells, widths, strict=True)
        ).rstrip()

    return "\n".join([line(header), *(line(r) for r in rows)])

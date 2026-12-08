"""Concurrency-safe filesystem primitives.

Atomic writes (`atomic_open` / `atomic_open_binary` / `write_if_changed`) so a
reader — an MCP tool reading the corpus while a gather runs — never sees a
partial file, and `sweep_stale_tmp` to reap the temp a killed writer leaves
behind; `swap_dir` / `swap_dirs` / `scratch_sibling_name` for the
directory-level equivalent (moving one or several whole trees into place as
one unit, or naming the scratch/backup dirs that must never be mistaken for a
real one); and best-effort cross-process advisory locks (`file_lock` /
`lock_is_held`) to serialise access to a shared resource across concurrent
gathers. Stdlib-only; sits at the bottom of the import graph (imports nothing
from the rest of the package but the stdlib-only `log` leaf).
"""

from __future__ import annotations

import errno
import itertools
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from typing import Any, Generator, List, Optional, Set, Tuple

from .log import LogLevel, Verbosity, log

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX (e.g. Windows)
    _fcntl = None

#: Whether `shared_lock` / `exclusive_if_free` really lock; False off POSIX.
FLOCK_AVAILABLE = _fcntl is not None


class LockHeld(Exception):
    """Raised by `file_lock(..., blocking=False)` when the lock is already
    held by another owner (process or, with separate handles, this one)."""


@contextmanager
def file_lock(lock_path: str, blocking: bool = True) -> "Generator[None, None, None]":
    """Best-effort cross-process exclusive lock (flock) held for the
    `with` body. Used to serialise access to a shared resource across
    concurrent gathers — notably the single transcripts git clone, where
    two simultaneous clone/pull operations would collide on git's
    index.lock and corrupt the tree.

    With `blocking=False` the lock is taken non-blocking (LOCK_NB): if
    another holder has it, `LockHeld` is raised instead of waiting. The
    MCP gather runner uses this to answer "is a gather of this corpus
    already running?" without stalling. Any other `OSError` (the lock
    unsupported on this filesystem, the file uncreatable) propagates.

    A no-op where `fcntl` is unavailable (non-POSIX); the lock file
    itself is just a handle and is left in place between runs.
    """
    if _fcntl is None:
        yield
        return
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as handle:
        if blocking:
            _fcntl.flock(handle, _fcntl.LOCK_EX)
        else:
            try:
                _fcntl.flock(handle, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except OSError as err:
                # Only contention means held; anything else (ENOLCK on NFS
                # without lockd, an unsupported FUSE mount) is a failure of
                # the lock itself and must not read as "someone has it".
                if err.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
                raise LockHeld(lock_path) from err
        try:
            yield
        finally:
            _fcntl.flock(handle, _fcntl.LOCK_UN)


#: How often `shared_lock` re-takes a lock whose file was replaced under it
#: before it gives up and reports flock unusable.
_LOCK_RETRIES = 10

#: Open flags for a lock file: never inherited across an exec.
_LOCK_FLAGS = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)


class FlockUnavailable(OSError):
    """flock cannot be relied on for this lock: the filesystem refuses it, or
    the lock file keeps being replaced. Callers fall back to not locking."""


def _same_file(fd: int, path: str) -> bool:
    """Whether the open `fd` is still the file at `path`."""
    try:
        held, current = os.fstat(fd), os.stat(path)
    except FileNotFoundError:
        return False
    return (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)


def _discard(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@contextmanager
def shared_lock(lock_path: str) -> "Generator[None, None, None]":
    """Hold a shared flock on `lock_path` for the `with` body, creating the file
    if absent. Pairs with `exclusive_if_free`, whose holder may unlink the file:
    the lock is only trusted once the open handle is still the file at the path,
    else it is taken again on the replacement, a bounded number of times. A
    no-op without `fcntl`. Raises OSError, before the body runs, when the lock
    cannot be taken (`FlockUnavailable` for a refusing filesystem or a file that
    keeps changing); a file this call created is not left behind."""
    if _fcntl is None:
        yield
        return
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    for _ in range(_LOCK_RETRIES):
        fd = os.open(lock_path, _LOCK_FLAGS, 0o644)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_SH)
        except OSError as err:
            os.close(fd)
            _discard(lock_path)
            raise FlockUnavailable(str(err)) from err
        except BaseException:
            os.close(fd)
            raise
        if _same_file(fd, lock_path):
            break
        os.close(fd)
    else:
        raise FlockUnavailable(f"{lock_path} keeps being replaced")
    try:
        yield
    finally:
        os.close(fd)  # closing releases the flock


@contextmanager
def exclusive_if_free(lock_path: str) -> "Generator[Optional[bool], None, None]":
    """Try, without blocking, for an exclusive flock on `lock_path`; yield True
    if taken and False if a `shared_lock` holder (in any process, this one
    included) has it. None when flock cannot be used at all (no `fcntl`, or the
    filesystem refuses it), in which case no lock file is left behind. The holder
    of a True may unlink `lock_path` while it holds the lock."""
    if _fcntl is None:
        yield None
        return
    try:
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        fd = os.open(lock_path, _LOCK_FLAGS, 0o644)
    except OSError:
        yield None
        return
    try:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            held: Optional[bool] = True
        except BlockingIOError:
            held = False
        except OSError:
            held = None
            _discard(lock_path)
        yield held
    finally:
        os.close(fd)


def lock_is_held(lock_path: str) -> "Optional[bool]":
    """Non-blocking probe of a `file_lock`: True if currently held by some
    owner, False if free, None if undeterminable.

    This is the authoritative liveness signal for a resource guarded by
    `file_lock` — a held flock is released by the OS the instant its holder
    dies, and (unlike a recorded pid) it is meaningful across hosts sharing
    the cache filesystem and immune to pid reuse. Opens the lock file
    read-only so it works on a read-only mount, and returns None rather than
    guessing when it cannot tell: `fcntl` unavailable (non-POSIX), or the
    file cannot be opened. (Reliability still depends on the filesystem's
    flock support — a guess-free None on exotic mounts is the honest answer.)
    """
    if _fcntl is None:
        return None
    if not os.path.exists(lock_path):
        return False
    try:
        with open(lock_path, "r", encoding="utf-8") as handle:
            try:
                _fcntl.flock(handle, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except OSError:
                return True
            _fcntl.flock(handle, _fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def scratch_sibling_name(path: str, tag: str) -> str:
    """A dot-prefixed sibling of `path`: `.<basename>.<tag>.<hex>` in the
    same parent directory.

    Every scratch or backup directory created *beside* a live one (a
    staging tree about to replace it, an "old" copy set aside during
    `swap_dir`) should be named this way. A leaked one — a killed process,
    a `shutil.rmtree(..., ignore_errors=True)` that silently failed — is
    then invisible to anything that walks the parent directory expecting
    only real entries and skips dot-prefixed ones (`paths.cached_wg_names`,
    which already documents this exact convention), rather than surfacing
    as a phantom corpus or a phantom index.
    """
    parent, name = os.path.split(path)
    return os.path.join(parent, f".{name}.{tag}.{uuid.uuid4().hex[:8]}")


def stage_split_dir(live_dir: str, tag: str, source: str, new_names: "Set[str]") -> str:
    """Stage a fresh scratch sibling of `live_dir`, seeded with whatever
    `live_dir` already holds that isn't in `new_names` (a `.building`
    scratch file from an interrupted rebuild, a sidecar this version didn't
    regenerate — copied via `copy2`/`copytree` so `live_dir` itself stays
    untouched), then move each `new_names` entry in from `source`. Returns
    the staged path; the caller swaps it into place (typically via
    `swap_dir`/`swap_dirs`) once every tree it needs is fully ready.

    Shared by `CloudCorpusStore.seed_workspace` and `seed.fetch._install_tree`
    — two independent call sites for the identical split-index round trip
    (issue #224) — so the staging procedure itself has one implementation to
    keep correct rather than two that can silently drift apart.

    Cleans up `staged` itself on any failure, rather than leaving the
    caller to notice: a caller only learns `staged`'s path from this
    function's return value, so a mid-call failure (this function never
    returning) would otherwise leave a scratch dir neither side has a
    reference to clean up.
    """
    staged = scratch_sibling_name(live_dir, tag)
    os.makedirs(staged, exist_ok=True)
    try:
        if os.path.isdir(live_dir):
            for name in os.listdir(live_dir):
                if name in new_names:
                    continue
                src = os.path.join(live_dir, name)
                dst = os.path.join(staged, name)
                if os.path.isfile(src):
                    shutil.copy2(src, dst)
                elif os.path.isdir(src):
                    shutil.copytree(src, dst)
        for name in new_names:
            shutil.move(os.path.join(source, name), os.path.join(staged, name))
    except Exception:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return staged


def carry_over_file(name: str, live_dir: str, staged: str) -> None:
    """Replace `staged`'s top-level `name` with `live_dir`'s copy, or with
    none, before `staged` is swapped in over `live_dir`. The copy is
    best-effort: a caller uses this only for a file its writer rewrites."""
    dest = os.path.join(staged, name)
    if os.path.lexists(dest):
        os.remove(dest)
    try:
        shutil.copy2(os.path.join(live_dir, name), dest)
    except OSError:
        # A truncated copy would be swapped in as the record.
        try:
            os.remove(dest)
        except OSError:
            pass


def swap_dir(dest: str, new_tree: str) -> Optional[str]:
    """Rename `new_tree` into place at `dest`, moving any existing `dest`
    aside first so a failed rename restores it rather than leaving `dest`
    half populated.

    Returns the aside path (still on disk) if there was one, or None. The
    caller decides when it is safe to remove the aside copy — `swap_dirs`
    below may still need an earlier aside to undo that swap if a later one
    in the same batch fails, so this function never assumes it is done
    with it.

    Directory-level counterpart to `atomic_open`'s file-level swap: for
    moving a whole tree into place instead of a single file.

    The restore-on-failure is itself guarded: if it *also* fails (the same
    transient condition that broke the swap-in can just as easily break the
    very next rename), `dest` ends up absent rather than restored — a worse
    outcome than "half populated" that deserves its own, clearly-labelled
    exception naming where the content actually is, rather than surfacing as
    whatever unrelated-looking error the second rename happened to raise.
    """
    old: Optional[str] = None
    if os.path.exists(dest):
        old = scratch_sibling_name(dest, "old")
        os.rename(dest, old)
    try:
        os.rename(new_tree, dest)
    except OSError as err:
        if old is not None:
            try:
                os.rename(old, dest)
            except OSError as restore_err:
                raise OSError(
                    f"swap into {dest!r} failed ({err}) and restoring the "
                    f"prior content also failed ({restore_err}); {dest!r} is "
                    f"now absent -- recover it from {old!r}"
                ) from restore_err
        raise
    return old


def swap_dirs(swaps: "List[Tuple[str, str]]") -> None:
    """Perform every `(dest, new_tree)` swap in `swaps`, in order, as one
    unit: if any swap fails, every swap that already succeeded is undone, in
    reverse, before an exception (always `OSError`) propagates — so the
    whole batch either lands or leaves every `dest` exactly as it was before
    this call, never a mix of some swapped and some not.

    For coordinating a version's several root-level trees (a corpus's
    content, its index) that cannot rename into place as one atomic step
    but must never end up serving a mix of two versions —
    `CloudCorpusStore.seed_workspace` and `seed.fetch._install_tree` both
    seed-workspace their new trees fully *before* calling this, so only the
    renames themselves remain and a failure here never has to redo any
    fetching or staging.

    A swap that can't be undone (a second, independent failure during the
    unwind) does not leave that failure silent: the propagated exception
    names every `dest` the unwind could not restore, so a caller's own
    error handling (this module is stdlib-only and cannot log) has what it
    needs to surface a real operator-facing signal instead of treating the
    batch as cleanly rolled back. `dest` itself is left as `swap_dir`'s own
    failure mode leaves it (see its docstring) — never destroyed data, but
    possibly absent rather than restored.
    """
    done: List[Tuple[str, Optional[str]]] = []
    try:
        for dest, new_tree in swaps:
            done.append((dest, swap_dir(dest, new_tree)))
    except OSError as err:
        unwound_failures: List[str] = []
        for dest, old in reversed(done):
            if old is None:
                if os.path.isdir(dest):
                    shutil.rmtree(dest, ignore_errors=True)
                if os.path.isdir(dest):
                    unwound_failures.append(f"{dest!r}: leftover content after cleanup")
                continue
            try:
                discard = swap_dir(dest, old)
            except OSError as unwind_err:
                unwound_failures.append(f"{dest!r}: {unwind_err}")
                continue
            if discard is not None and os.path.isdir(discard):
                shutil.rmtree(discard, ignore_errors=True)
        if unwound_failures:
            raise OSError(
                f"swap failed ({err}) and rollback could not fully restore: "
                + "; ".join(unwound_failures)
            ) from err
        raise
    for _dest, old in done:
        if old is not None and os.path.isdir(old):
            shutil.rmtree(old, ignore_errors=True)


#: Per-process counter making each `atomic_open` temp name unique even across
#: threads writing the same path; `next()` is atomic under the GIL.
_atomic_tmp_counter = itertools.count()

#: Suffix of every atomic-write temp. Listers and publish walks skip on it.
#: (Matches earlier undotted `<name>.<pid>.<n>.tmp` leftovers too.)
TMP_SUFFIX = ".tmp"

#: A temp this old is presumed to belong to a dead writer. An `atomic_open`
#: write takes seconds, so an hour leaves a wide margin for a concurrent gather
#: that is still writing (and for clock skew on a shared filesystem).
STALE_TMP_SECONDS = 3600.0

#: Exactly the names `_atomic_tmp_path` produces.
_ATOMIC_TMP_RE = re.compile(r"\..+\.\d+\.\d+" + re.escape(TMP_SUFFIX))


def _atomic_tmp_path(path: str) -> str:
    """`.<name>.<pid>.<n>.tmp` beside `path`. Dot-prefixed (like
    `scratch_sibling_name`) because a process killed mid-write leaves its temp
    behind, and every walker that skips dotfiles then ignores the leftover
    rather than listing, reading or publishing a partial file."""
    parent, name = os.path.split(path)
    return os.path.join(
        parent, f".{name}.{os.getpid()}.{next(_atomic_tmp_counter)}{TMP_SUFFIX}"
    )


@contextmanager
def atomic_open(
    path: str, encoding: str = "utf-8", newline: Optional[str] = None
) -> "Generator[Any, None, None]":
    """Open a text file for writing such that readers never see a
    partial result: writes go to a temp file in the same directory and
    are `os.replace`d into place (atomic on POSIX) only on clean close.

    The temp name carries the pid *and* a per-process counter so concurrent
    writers — two processes, or two threads of one process writing the same
    path (e.g. the gather worker and an enqueue both touching a status file) —
    never share a temp and clobber each other's rename. On error the temp is
    removed and the original left intact. Load-bearing for the
    MCP-reads-during-gather case.

    `newline` is passed through to `open` — `write_if_changed` uses
    `"\n"` so the bytes written match its LF-normalised comparison.
    """
    tmp = _atomic_tmp_path(path)
    handle = open(tmp, "w", encoding=encoding, newline=newline)
    try:
        yield handle
        handle.close()
        os.replace(tmp, path)
    except BaseException:
        handle.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


@contextmanager
def atomic_open_binary(path: str) -> "Generator[Any, None, None]":
    """Binary counterpart of `atomic_open`: yields a file handle opened for
    `wb` writing into a same-directory temp that is `os.replace`d into place
    only on clean close. On error (including a download that raises partway)
    the temp is removed and any prior file is left intact — so a crash or a
    truncated transfer never leaves a partial blob cached under the final name.
    """
    tmp = _atomic_tmp_path(path)
    handle = open(tmp, "wb")
    try:
        yield handle
        handle.close()
        os.replace(tmp, path)
    except BaseException:
        handle.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def sweep_stale_tmp(
    root: str,
    max_age: float = STALE_TMP_SECONDS,
    recursive: bool = True,
    now: Optional[float] = None,
) -> Tuple[List[str], List[str]]:
    """Delete `atomic_open` temps under `root` that are older than `max_age`
    seconds; returns `(removed_paths, error_messages)`. Never raises.

    A writer killed mid-write (SIGKILL, power loss) leaves its temp behind:
    invisible to readers (dot-prefixed, skipped by every walker) but never
    reclaimed. Only names `_atomic_tmp_path` generates are touched, and only
    once their mtime is past `max_age`, because a concurrent gather may be
    writing a younger one right now. Nothing at or below `root` is followed
    through a symlink: a symlinked `root` is skipped (reported in the errors),
    and below it a symlink, to a file or a directory, is neither deleted nor
    descended into, so the walk cannot leave `root` through a planted link.
    (A symlink in a parent of `root` is not examined.) This module cannot log,
    so the caller reports what came back.
    """
    removed: List[str] = []
    errors: List[str] = []
    if os.path.islink(root):
        return removed, [f"{root}: is a symlink; not swept"]
    cutoff = (time.time() if now is None else now) - max_age
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = list(scan)
        except FileNotFoundError:
            continue
        except OSError as err:
            errors.append(f"{directory}: {err}")
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if recursive:
                        pending.append(entry.path)
                elif _is_stale_tmp(entry, cutoff):
                    os.unlink(entry.path)
                    removed.append(entry.path)
            except FileNotFoundError:
                continue  # a concurrent writer renamed or removed it
            except OSError as err:
                errors.append(f"{entry.path}: {err}")
    return removed, errors


def _is_stale_tmp(entry: "os.DirEntry[str]", cutoff: float) -> bool:
    return bool(
        _ATOMIC_TMP_RE.fullmatch(entry.name)
        and entry.is_file(follow_symlinks=False)
        and entry.stat(follow_symlinks=False).st_mtime < cutoff
    )


#: A staging directory younger than this (by mtime and ctime) is never removed,
#: whoever holds it: longer than any realistic download, and the margin for the
#: moments a dir exists before its owner has taken `hold_dir`.
STALE_STAGING_SECONDS = 6 * 3600.0

#: The sibling dirs a killed seed or install leaves (`scratch_sibling_name` with
#: tag seed/install/old, 8 hex digits) and `seed.fetch.install`'s `.ietf-seed-`
#: `mkdtemp` dir. Any other dot-prefixed name is not ours.
_STAGING_DIR_RE = re.compile(
    r"\..+\.(?:seed|install|old)\.[0-9a-f]{8}|\.ietf-seed-[a-z0-9_]{8}"
)

#: `swap_dir`'s aside, capturing the name of the tree it replaced.
_OLD_DIR_RE = re.compile(r"\.(.+)\.old\.[0-9a-f]{8}")

_warned_no_flock: Set[bool] = set()  # non-empty once warned


def _warn_no_dir_flock(reason: str) -> None:
    """Say once per process that staging cleanup cannot run here. Silence would
    leave staging dirs leaking with nothing to explain why."""
    if _warned_no_flock:
        return
    _warned_no_flock.add(True)
    log(
        "staging cleanup disabled: scratch filesystem does not support flock on "
        f"directories ({reason}); use a local filesystem (tmpfs, ext4, overlayfs)",
        Verbosity.STATUS,
        LogLevel.WARN,
    )


@contextmanager
def hold_dir(path: str) -> "Generator[None, None, None]":
    """Mark the staging directory `path` as in use for the `with` body, so no
    sweeper removes it however old it looks (a download can outlast any age
    cutoff). Takes an exclusive `flock` on the directory itself: the OS drops it
    the instant this process exits or is killed, so a dead owner never keeps its
    dir alive, and other processes sharing the filesystem see it. Best-effort:
    where the lock cannot be taken (no `fcntl`, a filesystem such as NFS that
    refuses `flock` on a directory) the body still runs, a warning is logged
    once, and nothing protects the dir -- but `remove_if_abandoned` needs the
    same lock, so no sweeper removes anything there either, and abandoned
    staging dirs on such a filesystem simply stay."""
    fd = _lock_dir(path, blocking=True)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _lock_dir(path: str, blocking: bool) -> Optional[int]:
    """Open `path` (never through a symlink) and flock it exclusively. Returns
    the descriptor holding the lock, or None if the lock is not ours."""
    if _fcntl is None:
        _warn_no_dir_flock("no fcntl on this platform")
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | (0 if blocking else _fcntl.LOCK_NB))
    except OSError as err:
        os.close(fd)
        if err.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):  # else: held
            _warn_no_dir_flock(err.strerror or type(err).__name__)
        return None
    return fd


def remove_if_abandoned(
    path: str, max_age: float = STALE_STAGING_SECONDS, now: Optional[float] = None
) -> bool:
    """Remove the staging directory `path` if nothing is using it; True if it
    was removed. Never follows a symlink; a vanished `path` is not an error.

    "Nothing is using it" means both: no process holds `hold_dir` on it (the
    exclusive flock below succeeds, and stays held while the tree is removed),
    and neither its mtime nor its ctime is within `max_age`. The age test covers
    what the lock cannot: a dir its owner has not yet locked, a holder running
    code without `hold_dir`, and an `.old.` aside, whose mtime is the live tree's
    (a rename keeps it) but whose ctime is the moment it was set aside. Where the
    lock cannot be taken (no `fcntl`, or a filesystem without `flock` on
    directories) nothing is removed, because a held dir would look free.
    """
    fd = _lock_dir(path, blocking=False)
    if fd is None:
        return False
    try:
        st = os.fstat(fd)
        cutoff = (time.time() if now is None else now) - max_age
        if max(st.st_mtime, st.st_ctime) >= cutoff:
            return False
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return False
    finally:
        os.close(fd)


def sweep_abandoned_dirs(
    root: str, max_age: float = STALE_STAGING_SECONDS, now: Optional[float] = None
) -> Tuple[List[str], List[str]]:
    """Reap the staging directories a killed seed or install left directly
    under `root` (`_STAGING_DIR_RE` has the exact names) through
    `remove_if_abandoned`; returns `(removed_paths, error_messages)`. Not
    recursive; a symlinked `root` or entry is skipped. An `.old.` aside whose
    sibling tree is absent is kept and warned about: a `swap_dir` killed between
    its two renames leaves that aside as the only copy. Never raises."""
    removed: List[str] = []
    errors: List[str] = []
    if os.path.islink(root):
        return removed, [f"{root}: is a symlink; not swept"]
    try:
        with os.scandir(root) as scan:
            entries = list(scan)
    except FileNotFoundError:
        return removed, errors
    except OSError as err:
        return removed, [f"{root}: {err}"]
    for entry in entries:
        try:
            if _STAGING_DIR_RE.fullmatch(entry.name) and entry.is_dir(
                follow_symlinks=False
            ):
                aside = _OLD_DIR_RE.fullmatch(entry.name)
                if aside and not os.path.lexists(os.path.join(root, aside[1])):
                    log(
                        f"keeping {entry.path}: '{aside[1]}' is missing, so this "
                        "may be the only copy (an interrupted swap); restore or "
                        "remove it by hand",
                        Verbosity.STATUS,
                        LogLevel.WARN,
                    )
                elif remove_if_abandoned(entry.path, max_age, now):
                    removed.append(entry.path)
        except OSError as err:
            errors.append(f"{entry.path}: {err}")
    return removed, errors


def normalise_newlines(content: str) -> str:
    """`content` with CRLF and lone CR line endings made LF."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


def write_if_changed(path: str, content: str) -> bool:
    """Write `content` to `path` only if it differs from what's there
    (or the file is missing). Returns True if a write happened.

    The write is atomic (temp + rename), so a concurrent reader — an
    MCP tool reading the corpus while a gather runs — sees either the
    old bytes or the new, never a truncated file.

    Still useful to the incremental embedder, though no longer load-
    bearing for it: the embedder keys its skip on each file's content
    hash, so a byte-identical re-render is a no-op for embedding whether
    or not it rewrites. The per-thread / per-issue writers regenerate
    every file each gather; this guard avoids the needless rewrite (and
    the mtime churn other consumers may watch) when the render is
    unchanged.

    Line endings are normalised to LF. Source data carries CRLF (GitHub
    comment bodies, RFC 5322 mail) which would otherwise re-trigger a
    write every gather: the file is stored with CRLF, but reading it
    back in text mode translates CRLF→LF (universal newlines), so a
    naive `read() == content` never matched and the file churned
    forever. Normalising both the stored bytes and the comparison to LF
    fixes that and keeps the corpus single-newline.
    """
    normalised = normalise_newlines(content)
    data = normalised.encode("utf-8")
    try:
        with open(path, "rb") as fh:
            if fh.read() == data:
                return False
    except OSError:
        pass  # missing / unreadable → fall through and write
    with atomic_open(path, newline="\n") as fh:
        fh.write(normalised)
    return True

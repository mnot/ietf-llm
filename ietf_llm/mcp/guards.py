"""Corpus guards and store reads for the MCP tools: resolving a corpus's files
and digests, and `@requires_corpus`, which refuses an unknown corpus or one
whose first gather is still running and pins one version for the call."""

from __future__ import annotations

import datetime
import functools
import os
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, TypeVar

from .. import serve_metrics
from ..access_stamp import note_access
from ..config.service import gather_enabled, gather_suggestion
from ..embeddings import probe_index, stale_files
from ..freshness import seed_source
from ..paths import digest_path, readable_corpus_name
from ..store.corpus import VersionVanished, get_corpus_store, pin_corpus_version
from .session import gather_elapsed, gather_status_call, stage_phrase


def list_wgs() -> List[str]:
    return serve_metrics.timed_store(
        "list_corpora", lambda: get_corpus_store().list_corpora()
    )


def gathered_times() -> Optional[Dict[str, Optional[datetime.datetime]]]:
    """Every corpus's gather time from one store listing, or None when the
    backend has no such bulk answer (the caller then asks per corpus). Timed as
    `list_corpora` only when it answered, so a backend that returns None adds
    nothing to the store series."""
    start = time.monotonic()
    try:
        times = get_corpus_store().gathered_times()
    except Exception:
        serve_metrics.record_store("list_corpora", time.monotonic() - start, error=True)
        raise
    if times is not None:
        serve_metrics.record_store(
            "list_corpora", time.monotonic() - start, error=False
        )
    return times


def resolve_current(wg: str) -> Optional[str]:
    return serve_metrics.timed_store(
        "resolve_current", lambda: get_corpus_store().resolve_current(wg)
    )


def store_last_run() -> Optional[Dict[str, Any]]:
    return serve_metrics.timed_store("last_run", lambda: get_corpus_store().last_run())


def corpus_files_dir(wg: str) -> str:
    """The local `files/` directory for `wg`'s current version, via the corpus
    store — which materialises a cloud version onto local scratch, or returns
    the live cache dir for the local backend. Every read tool is guarded by
    `requires_corpus`, so the corpus is known to exist by the time this is
    called; a None here means it vanished mid-request and is a real error.

    The version is resolved per call. Pinning one version across all of a
    request's reads — so a concurrent publish cannot tear a multi-read tool —
    is a later refinement (a request-scoped version context) and affects only
    the cloud backend; the local backend is single-version.
    """
    cache = serve_metrics.timed_store(
        "local_cache_dir", lambda: get_corpus_store().local_cache_dir(wg)
    )
    if cache is None:
        raise FileNotFoundError(f"no current version for corpus {wg!r}")
    return cache


def materialised_files_dir(wg: str) -> Optional[str]:
    """`wg`'s `files/` dir if it is already local, else None — never fetches.

    The non-forcing counterpart to `corpus_files_dir`: on the cloud backend that one
    materialises a version's blobs onto scratch, so calling it across every
    gathered corpus turns a cheap sweep into downloading the whole fleet. A
    discovery path that visits many corpora uses this and degrades to "not
    here" for anything unstaged. Identical to `corpus_files_dir` on the local
    backend, where there is nothing to materialise.
    """
    return serve_metrics.timed_store(
        "materialised_cache_dir", lambda: get_corpus_store().materialised_cache_dir(wg)
    )


def stale_indexed_files(wg: str, files: Iterable[str]) -> "set[str]":
    """The `files` rewritten since `wg`'s index was built, whose stored line
    ranges therefore point at other text. Never fetches: a version that is not
    on local disk is immutable, so its index still matches it."""
    cache = materialised_files_dir(wg)
    if cache is None:
        return set()
    return stale_files(wg, cache, files)


def list_corpus_files(wg: str, subdir: str) -> List[str]:
    """Names of the files directly inside `files/<subdir>` of `wg`'s current
    version, without staging it (the listing counterpart of the store's
    `has_file`). For a sweep across corpora that wants to stage only the hit."""
    return serve_metrics.timed_store(
        "list_files", lambda: get_corpus_store().list_files(wg, subdir)
    )


def safe_path(wg: str, file: str) -> Optional[str]:
    """Resolve `file` inside the corpus's file cache; refuse path escapes."""
    cache = corpus_files_dir(wg)
    candidate = os.path.realpath(os.path.join(cache, file))
    if not candidate.startswith(os.path.realpath(cache) + os.sep):
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


DIGEST_KINDS = ("index", "issues", "pulls", "threads", "people", "timeline")


def corpus_digest_path(wg: str, kind: str) -> Optional[str]:
    if kind not in DIGEST_KINDS:
        return None
    cache = corpus_files_dir(wg)
    path = digest_path(cache, kind)
    return path if os.path.isfile(path) else None


def _available_digest_kinds(wg: str) -> List[str]:
    """The digest kinds this corpus actually has on disk."""
    cache = corpus_files_dir(wg)
    return [k for k in DIGEST_KINDS if os.path.isfile(digest_path(cache, k))]


def missing_digest_message(wg: str, kind: str) -> str:
    """Explain a missing digest by what the corpus *has*, not the
    universal kind list — so a valid-but-ungathered kind (e.g. `issues`
    for a corpus with no GitHub repos) reads as absent, not invalid."""
    if kind not in DIGEST_KINDS:
        valid = ", ".join((*DIGEST_KINDS, "labels"))
        return f"Unknown digest kind '{kind}'. Valid kinds: {valid}."
    available = _available_digest_kinds(wg)
    if not available:
        return (
            f"No digests for {wg} yet — "
            f"{gather_suggestion(wg, purpose='to generate them')}."
        )
    hint = ""
    if kind in ("issues", "pulls"):
        add_repos = (
            f'`start_gather(corpus="{wg}", github=["owner/repo"])`'
            if gather_enabled()
            else f"`ietf-llm gather {wg} --github owner/repo`"
        )
        noun = "Issues" if kind == "issues" else "Pull requests"
        hint = (
            f" ({noun} come from GitHub; none were gathered for this corpus — "
            f"add repos with {add_repos}.)"
        )
        if kind == "pulls":
            # A repo with no gh-pages archive.json falls back to the REST
            # API, which we deliberately don't ask for PRs — so "no pulls
            # digest" can also mean "this repo publishes no archive".
            hint += (
                " PRs are read from the repo's published `archive.json`; a "
                "repo without one has issues but no PR record here."
            )
    return (
        f"{wg} has no '{kind}' digest. "
        f"This corpus has: {', '.join(available)}.{hint}"
    )


def unknown_corpus_message(corpus: str) -> str:
    """What a read tool says for a corpus that is not cached, or whose name
    could not be one (no gather command is suggested for that: it would not
    run)."""
    if not readable_corpus_name(corpus):
        return (
            f"{corpus[:80]!r} is not a valid corpus name: it must be a single "
            "plain name, not a path. Call `list_corpora` to see what is available."
        )
    return (
        f"Unknown corpus '{corpus}'. Nothing is cached under that name — "
        f"{gather_suggestion(corpus, purpose='to gather it')}, or call "
        "`list_corpora` to see what is available."
    )


def corpus_exists(wg: str) -> bool:
    """True if `wg` has a cache directory. Read-only: unlike
    `get_wg_file_cache_dir`, it never creates one — so a typo'd corpus
    name is not silently materialised by a query. Unlike the store's
    `corpus_exists`, it first refuses a name `readable_corpus_name` rejects."""
    return readable_corpus_name(wg) and serve_metrics.timed_store(
        "corpus_exists", lambda: get_corpus_store().corpus_exists(wg)
    )


_R = TypeVar("_R")


def requires_corpus(fn: Callable[..., _R]) -> Callable[..., _R | str]:
    """Guard a `tool_*(wg, ...)` so an unknown corpus returns a clear message —
    rather than creating a junk cache dir and rendering a hollow result from it.

    Also resolves the corpus's current version **once** and pins it for the
    whole tool call, so every read in the request (files and the search index)
    stays on one version even if a publish lands mid-call (G-1). No-op pin on
    the single-version local backend.

    If a concurrent re-gather reaps the pinned version mid-call (only possible on
    the cloud backend, and only when two publishes land during a single call — a
    correctness backstop, not a hot path), the read raises `VersionVanished`; we
    re-run the whole call once on a fresh pin of the now-current version. The pin
    lasts only one call, so this is just 're-resolve and retry'. If the retry
    also can't get a good version, surface the actionable message instead."""

    @functools.wraps(fn)
    def wrapper(wg: str, *args: Any, **kwargs: Any) -> _R | str:
        # Before any path is built: `os.path.join` drops the cache root for an
        # absolute name, and `..` climbs out of it.
        if not readable_corpus_name(wg):
            return unknown_corpus_message(wg)
        version = serve_metrics.timed_store(
            "resolve_current", lambda: get_corpus_store().resolve_current(wg)
        )
        if version is None:
            return unknown_corpus_message(wg)

        def _guarded_call() -> _R | str:
            # Refuse rather than serve half-built content while a corpus's
            # *first* gather runs — there is no prior snapshot to fall back
            # on, so the cache is being built in place. A re-gather is not
            # guarded: a completed version exists to read (see
            # `_inflight_refresh_note` for what a reader can see meanwhile).
            # Runs inside the caller's `pin_corpus_version` block so its own
            # freshness read resolves against the same pinned version already
            # chosen above, not a second, independently-resolved one.
            first_gather = _first_gather_guard(wg)
            if first_gather is not None:
                return first_gather
            # Record the access now the corpus is known to exist: this guard
            # fronts every per-corpus read tool but not the cross-corpus
            # discovery tools (list_corpora / search_corpora / which_corpus),
            # so listing never counts as use. Coarsened, best-effort — see
            # access_stamp.note_access.
            note_access(wg)
            return fn(wg, *args, **kwargs)

        try:
            with pin_corpus_version(wg, version):
                return _guarded_call()
        except VersionVanished as vanished:
            try:
                with pin_corpus_version(wg, vanished.new_version):
                    return _guarded_call()
            except VersionVanished:
                return (
                    f"Corpus '{wg}' was re-gathered while this request ran and "
                    "the version being read was retired before a new one settled. "
                    "Re-run the request."
                )

    return wrapper


def first_gather_running(wg: str) -> bool:
    """True while `requires_corpus` refuses reads of `wg` because its first
    gather is running."""
    return _first_gather_guard(wg) is not None


def _first_gather_guard(wg: str) -> Optional[str]:
    """Refuse a read while the corpus's *first* gather is still running, else
    None.

    A first gather has no previously-published snapshot to fall back on, so the
    cache is being built in place and any read would serve half-built content
    that reads like a real answer. Refuse, naming the stage, rather than return
    it. A re-gather (a completed version exists — `store.gathered_at` is set) is
    not guarded here: it is served with the in-flight caveat from
    `_inflight_refresh_note`. The exception is a corpus seeded without its
    index: it has a `last-gathered` but nothing to search until its first
    index build finishes, so it is refused like a first gather.

    Uses `CorpusStore.gathered_at`, not `freshness.last_gathered`: the latter
    answers "is a version already staged on *this* replica's scratch", which a
    cold replica reading an already-published corpus mid-re-gather would fail
    even though a complete version genuinely exists — wrongly reporting a first
    gather in progress. `gathered_at` answers "was the current version actually
    gathered" without requiring local staging (the cloud backend derives it from
    the version token itself, cheaply, since `resolve_current` was just warmed
    by this same request in `requires_corpus`)."""
    from ..gather import runner as gather_runner  # noqa: PLC0415

    status = gather_runner.local_inflight(wg)
    if not status:
        return None
    phrase = stage_phrase(status) or "starting"
    total = status.get("stage_total")
    idx = status.get("stage_index") or 0
    left = f", {total - idx} stage(s) left" if total and idx else ""
    elapsed = gather_elapsed(status)
    so_far = f", {elapsed} so far" if elapsed else ""
    if get_corpus_store().gathered_at(wg) is not None:
        # A seed without its index installs a `last-gathered`, so the corpus
        # looks previously gathered, but there is no index to fall back on
        # until the first build finishes.
        if not _index_pending_after_seed(wg):
            return None
        return (
            f"'{wg}' was seeded from the public seed store without its index, "
            f"and the index is still being built ({phrase}{left}{so_far}); the "
            "corpus is not queryable yet. Tell the user and offer to check "
            f"back once it reports `done`. Call {gather_status_call(wg)} and "
            "retry once it reports `done`."
        )
    return (
        f"First gather of '{wg}' is still in progress ({phrase}{left}{so_far}); "
        "the corpus is not queryable yet — its search index and digests are built "
        "in the final stages. This is a one-time cold fetch that could take a few "
        "minutes; tell the user that and offer to check back once it reports "
        f"`done`, rather than waiting silently. Call {gather_status_call(wg)} "
        "and retry once it reports `done`."
    )


def _index_pending_after_seed(wg: str) -> bool:
    """True for a corpus seeded without its index whose own index does not
    exist yet (the first build is still running, or never finished)."""
    src = seed_source(wg)
    return bool(src) and src.get("index_seeded", True) is False and not probe_index(wg)

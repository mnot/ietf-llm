"""Build the per-WG embedding index, and query it.

`build_index(wg, cache_dir, ...)` walks the cache, chunks each eligible
file, embeds the chunks, and stores them in the WG's sqlite DB. The
operation is incremental: a file whose content hash matches the one
recorded at its last embed is skipped. Keying on content (not mtime)
keeps the skip stable across hosts -- a cloud replica that materialises
a published version onto fresh local files recognises the identical
bytes as already-embedded, so it doesn't re-embed the whole corpus.

`search(wg, query, ...)` scores every stored embedding against a
freshly-embedded query (a dot product, since vectors were stored
normalised) and returns the top-k hits. The scan is streamed and scored
in batches, so it holds one float per candidate rather than its vector;
embeddings and display columns are read back only for the handful of rows
that ranking actually selects. See `_rank`.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

import numpy as np

from ..atomicio import file_lock
from ..log import LogLevel, Verbosity, log
from ..formats.transcripts import page_key
from ..pathglob import path_matcher
from .chunking import CHUNKER_VERSION, _chunk_file, _eligible_files
from .models import (
    DEFAULT_EMBED_MODEL,
    _get_embed_model,
    embed_concurrency,
    is_remote_embed_model,
    query_prefix,
)
from .oai_compat import UpstreamRateLimited
from .query_model import query_model_for
from .snippet import make_snippet
from .storage import (
    FLOAT32_CODEC,
    VectorCodec,
    _SCHEMA_VERSION,
    _db_path,
    _open_db,
    _pack,
    _try_connect_ro,
    _unpack_matrix,
    chunk_hash,
    discard_build_db,
    promote_build_db,
    DEFAULT_NPROBE,
    META_BUILD_ID,
    META_NPROBE,
    load_centroids,
    read_codec,
    seed_build_db,
    stored_file_hashes,
    try_upgrade_schema,
)

#: Emit an embed-progress update (STATUS log + gather_status detail) at most
#: this often. Short enough that a slow embed doesn't look like the gather has
#: hung, long enough that small WGs don't get spammed.
_PROGRESS_SECS = 20.0
#: Commit the in-flight transaction (and evict the allocator cache) on a dual
#: cadence: after this many chunks written since the last flush, OR after
#: `_FLUSH_EVERY_FILES` files — whichever comes first.
#:
#: This bounds the WRITE phase: it caps the in-flight SQLite transaction / WAL
#: size and is a durability floor (a crash discards at most ~this many chunks'
#: writes). MPS peak during embedding is bounded separately, by `_EMBED_BUFFER`
#: (evicted per window), so the eviction here is now just cleanup. The value is
#: inherited from when embed and write were interleaved per file and this
#: trigger *was* the MPS bound: on the httpbis rebuild the dense-draft region
#: cost ~4 MB of driver memory per chunk above a ~2 GB floor, so 500 held the
#: peak near ~4 GB — and it stays a safe write-batch size regardless.
_FLUSH_EVERY_CHUNKS = 500
#: The file-count trigger is a durability floor for the opposite regime — a
#: long run of small/sparse files (threads, issues) that never reaches the
#: chunk threshold still commits periodically, so a crash doesn't discard much
#: and the on-disk WAL stays bounded.
_FLUSH_EVERY_FILES = 25
#: On-device path: how many chunks to buffer across files before an embed
#: flush. Chunks are pooled to ~this many and embedded in one batched call, so
#: sentence-transformers gets a wide window to length-sort internally — tight
#: padding and few calls, most of the speed of sorting the whole corpus but
#: with bounded memory: only ~this many chunks (plus the few files feeding
#: them) are ever resident, and each flush commits, so the build stays
#: streaming and crash-durable. Also the progress cadence. 512 gives ST a deep
#: sort window while keeping each flush short.
_EMBED_BUFFER = 512
#: Also flush a window once it holds this many planned files. `_EMBED_BUFFER`
#: counts only chunks to embed, so a run of fully-reused files (a re-chunk that
#: keeps every vector) adds nothing to it and would otherwise sit in memory,
#: unwritten, until the end of the corpus.
_EMBED_BUFFER_FILES = 128


def _mps_empty_cache() -> Optional[Callable[[], None]]:
    """Return torch's MPS `empty_cache`, or None when MPS isn't in play.

    MPS is opt-in now (`IETF_LLM_EMBED_DEVICE=mps`; the default is CPU — see
    `models._embed_device`), but on that path the MPS caching allocator holds
    freed blocks and forward passes leak a little, so a long build's high-water
    mark climbs — and because torch's default `PYTORCH_MPS_HIGH_WATERMARK_RATIO`
    (1.7) only errors *above* physical RAM, an overrun thrashes swap rather than
    raising. The on-device build evicts per window (`_flush_window`) to cap it.

    torch is imported lazily (only when a build actually runs) so the CLI and
    the torch-free remote-embedding path pay nothing. Returns None on CPU/CUDA
    or when torch is absent (or lacks MPS), so callers no-op transparently.
    """
    try:
        import torch  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError:
        return None
    mps = getattr(torch, "mps", None)
    try:
        available = mps is not None and torch.backends.mps.is_available()
    except (AttributeError, RuntimeError):
        available = False
    if not available:
        return None
    return getattr(mps, "empty_cache", None)


@dataclass
class Hit:
    score: float
    file: str
    chunk_idx: int
    title: str
    snippet: str
    # 1-indexed inclusive line range within `file`. May be None for
    # chunks indexed before line tracking was added (schema v1) until
    # the user runs `--rebuild-embeddings`.
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    # Comma-separated lowercased GitHub labels, only set for chunks
    # from per-issue files. None for thread/draft/transcript chunks.
    # Surfaced in the search output so the caller can see at-a-glance
    # why an issue chunk matched a topical query.
    labels: Optional[str] = None
    # Normalised issue state ('open' / 'closed') for issue chunks; None
    # everywhere else. Helps callers prefer the chairs' resolution over
    # older mid-debate threads.
    state: Optional[str] = None
    # Citation URL for the chunk's source — a GitHub issue URL for
    # issue chunks, an IETF Archived-At permalink for thread message
    # chunks, None for RFC bodies. Surfaced in MCP search
    # output so a citing LLM doesn't have to reconstruct it.
    url: Optional[str] = None
    # Issue-cluster signals (issue chunks only). `duplicate_of` is the
    # #N this issue is marked as a dup of (file-level); the consuming
    # LLM can skip reading dup issues. `closing_rationale` is the last
    # comment on a closed issue, useful as a one-line "why" indicator.
    duplicate_of: Optional[int] = None
    closing_rationale: Optional[str] = None
    # Document section label ("7.2", "A.1") for chunks from a corpus that
    # has one — today only the imported RFC series. None for everything a
    # gather writes, which has no such structure.
    section: Optional[str] = None


def _file_hash(path: str) -> Optional[str]:
    """SHA-256 hex digest of a file's bytes, or None if it can't be read.

    The incremental-rebuild key: a file whose hash matches the value stored at
    its last embed is unchanged and skipped. Content-based (not mtime) so the
    skip survives a cross-host copy -- a cloud replica materialises a published
    version onto fresh local files (new mtimes, identical bytes) and still
    recognises them as already-embedded. Streamed so a large draft doesn't load
    whole into memory."""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


def stale_files(wg: str, cache_dir: str, files: Iterable[str]) -> set[str]:
    """The named files (relative to `cache_dir`) whose bytes no longer match
    what was indexed, so stored line spans and chunk indexes no longer describe
    them. A file the index has no stamp for cannot be vouched for and counts as
    stale without being read, so a caller-supplied name never opens a path the
    index does not know."""
    names = list(dict.fromkeys(files))
    if not names:
        return set()
    stored = stored_file_hashes(wg, names)
    return {
        name
        for name in names
        if name not in stored
        or stored[name] != _file_hash(os.path.join(cache_dir, name))
    }


def _page_hashes(file_hashes: Dict[str, Optional[str]]) -> Dict[str, str]:
    """For each transcript, a digest of the other cached sessions on its
    ietfminutes.org page. Its citation anchors are unique across those
    (`formats.transcripts`), so a sibling gathered, changed or dropped later
    must re-plan it even though its own bytes are unchanged."""
    pages: Dict[str, List[str]] = {}
    for relpath in file_hashes:
        key = page_key(relpath)
        if key is not None:
            pages.setdefault(key, []).append(relpath)
    out: Dict[str, str] = {}
    for relpaths in pages.values():
        for relpath in relpaths:
            digest = hashlib.sha256()
            for other in sorted(relpaths):
                if other != relpath:
                    digest.update(f"{other}\0{file_hashes[other] or ''}\n".encode())
            out[relpath] = digest.hexdigest()
    return out


def _meta_value(cur: sqlite3.Cursor, key: str) -> Optional[str]:
    cur.execute("SELECT value FROM meta WHERE key=?", (key,))
    row = cur.fetchone()
    return str(row[0]) if row else None


def _unchanged(
    cur: sqlite3.Cursor,
    relpath: str,
    cur_hash: Optional[str],
    page_hash: Optional[str],
    already: "set[str]",
) -> bool:
    """Whether `relpath` is indexed as it is now: same bytes and, for a
    transcript, the same sibling sessions."""
    if relpath not in already or cur_hash is None:
        return False
    if _meta_value(cur, f"hash:{relpath}") != cur_hash:
        return False
    return page_hash is None or _meta_value(cur, f"page:{relpath}") == page_hash


@dataclass
class _FilePlan:
    """One changed file's embedding work, prepared on the main thread (DB
    skip-check + chunking + per-chunk reuse) so only the network embed runs
    off-thread.

    `chunks` is the file's full new chunk set, in order. `reused[i]` is the
    stored embedding blob to keep for `chunks[i]` (its embedded text is unchanged
    since last build), or None when the chunk must be embedded. `texts` holds only
    the to-embed texts, in `chunks` order; `hashes[i]` is `chunks[i]`'s content
    hash, stored on write for the next build's reuse."""

    relpath: str
    hash_key: str
    cur_hash: Optional[str]
    chunks: List[Any]
    texts: List[str]
    reused: List[Optional[bytes]]
    hashes: List[str]
    # `_page_hashes` value to stamp, for a transcript.
    page_hash: Optional[str] = None


def _embed_text_of(chunk: Any) -> str:
    """The exact text embedded for a chunk: a split section's `sub_idx 0` sets
    `embed_text` to just its first window; everything else embeds its full
    `text`."""
    return str(chunk.embed_text if chunk.embed_text is not None else chunk.text)


def _plan_file(
    cur: sqlite3.Cursor,
    wg: str,
    path: str,
    cache_dir: str,
    file_hashes: Dict[str, Optional[str]],
    page_hashes: Dict[str, str],
    already: "set[str]",
) -> Optional[_FilePlan]:
    """Skip-check (unchanged content already indexed) and chunk one file.

    Returns a `_FilePlan` for a file that needs (re-)embedding, or None to
    skip. Runs on the main thread — it reads the cursor and the chunker, but
    never embeds, so the slow network call can be dispatched off-thread.

    For a changed file, diffs the new chunks against the stored ones by content
    hash (issue #183): a chunk whose embedded text is unchanged reuses its stored
    vector, so only genuinely new/changed chunks are embedded."""
    relpath = os.path.relpath(path, cache_dir)
    hash_key = f"hash:{relpath}"
    cur_hash = file_hashes[relpath]
    page_hash = page_hashes.get(relpath)
    if _unchanged(cur, relpath, cur_hash, page_hash, already):
        return None
    chunks = _chunk_file(path, relpath, wg)
    if not chunks:
        return None
    # Stored vectors keyed by their content hash, for reuse. NULL hashes (legacy
    # rows not yet backfilled, or windowed chunks) don't participate.
    reuse: Dict[str, bytes] = {}
    for stored_hash, embedding in cur.execute(
        "SELECT chunk_hash, embedding FROM chunks WHERE file=?", (relpath,)
    ):
        if stored_hash is not None and stored_hash not in reuse:
            reuse[stored_hash] = embedding
    hashes = [chunk_hash(_embed_text_of(c)) for c in chunks]
    reused: List[Optional[bytes]] = [reuse.get(h) for h in hashes]
    texts = [
        _embed_text_of(c) for c, r in zip(chunks, reused, strict=True) if r is None
    ]
    return _FilePlan(
        relpath, hash_key, cur_hash, chunks, texts, reused, hashes, page_hash
    )


def _pack_usable(vec: Any, width: int) -> Optional[bytes]:
    """`_pack` of `vec`, or None when it is not `width` wide or not finite."""
    if len(vec) != width:
        return None
    try:
        return _pack(vec)
    except ValueError:
        return None


def _write_file(
    cur: sqlite3.Cursor,
    plan: _FilePlan,
    vectors: List[Any],
    verbose: Verbosity,
    embed_dim: Optional[int] = None,
) -> int:
    """Replace one file's chunk rows with the freshly embedded set and stamp
    its content hash. Returns chunks written, or 0 when the file is skipped
    (a vector/chunk count mismatch, no chunk with a usable vector, or a
    duplicate key). A chunk whose vector is the wrong width or non-finite is
    dropped and the rest kept. DB-only and main-thread; the caller owns
    commit cadence and progress."""
    n_embed = sum(1 for r in plan.reused if r is None)
    if len(vectors) != n_embed:
        # A short vector list would silently drop the trailing chunks (zip
        # stops at the shorter sequence) while a hash stamp would mark the file
        # fully indexed. Skip instead, so it is retried next run.
        log(
            f"Embedding returned {len(vectors)} vectors for {n_embed} to-embed "
            f"chunks in {plan.relpath}; skipping (retried next run).",
            verbose,
            level=LogLevel.ERROR,
        )
        return 0
    # One stored vector of another width makes every scan batch holding it
    # raise on reshape, and a non-finite one poisons ranking and per-file
    # pooling. Such a chunk is dropped (the provider's `[]` for an unusable
    # row lands here too) and the rest of the file kept; only a file left with
    # no chunk at all counts as failed. `embed_dim` is None when no width is
    # known, in which case the first usable vector sets it.
    width = embed_dim
    if width is None:
        width = next((len(v) for v in vectors if len(v)), 0)
    packed = iter(_pack_usable(v, width) for v in vectors)
    blobs = [r if r is not None else next(packed) for r in plan.reused]
    skipped = [
        c.chunk_idx for c, blob in zip(plan.chunks, blobs, strict=True) if not blob
    ]
    if len(skipped) == len(blobs):
        log(
            f"No usable embedding vector for any chunk of {plan.relpath}; "
            "skipping (retried next run).",
            verbose,
            level=LogLevel.ERROR,
        )
        return 0
    if skipped:
        log(
            f"Skipping {len(skipped)} chunk(s) of {plan.relpath} whose embedding "
            f"vector was unusable (chunk_idx {', '.join(map(str, skipped[:10]))}"
            f"{', ...' if len(skipped) > 10 else ''}).",
            verbose,
            level=LogLevel.WARN,
        )
    try:
        # Drop any stale chunks for this file, then insert the new set — each
        # chunk carrying either its reused stored vector or a freshly embedded
        # one, plus its content hash for the next build's reuse (issue #183).
        cur.execute("DELETE FROM chunks WHERE file=?", (plan.relpath,))
        for chunk, embedding, chash in zip(
            plan.chunks, blobs, plan.hashes, strict=True
        ):
            if not embedding:
                continue
            cur.execute(
                "INSERT INTO chunks "
                "(file, chunk_idx, sub_idx, title, text, embedding, "
                " start_line, end_line, chunk_date, labels, state, "
                " url, duplicate_of, closing_rationale, chunk_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    chunk.file,
                    chunk.chunk_idx,
                    chunk.sub_idx,
                    chunk.title,
                    chunk.text,
                    embedding,
                    chunk.start_line,
                    chunk.end_line,
                    chunk.chunk_date,
                    chunk.labels,
                    chunk.state,
                    chunk.url,
                    chunk.duplicate_of,
                    chunk.closing_rationale,
                    chash,
                ),
            )
    except sqlite3.IntegrityError as err:
        # A duplicate (file, chunk_idx, sub_idx) — a renderer bug or a corrupt
        # cache file with two `[N]` sections — must not abort the whole build.
        # Skip this file (its partial rows carry no hash stamp, so it retries).
        log(
            f"Duplicate chunk key in {plan.relpath} ({err}); skipping file.",
            verbose,
            level=LogLevel.ERROR,
        )
        return 0
    # Stamp the file's hash so an unchanged file is skipped next run. cur_hash
    # is None only if hashing failed (a rare read race); leave it unstamped
    # then so the file is retried rather than stored as NULL (value NOT NULL).
    if plan.cur_hash is not None:
        cur.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (plan.hash_key, plan.cur_hash),
        )
        if plan.page_hash is not None:
            cur.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (f"page:{plan.relpath}", plan.page_hash),
            )
    reused = len(plan.chunks) - n_embed
    suffix = f" ({reused} reused)" if reused else ""
    log(
        f"  embedded {plan.relpath}: {n_embed}/{len(plan.chunks)} chunks{suffix}",
        verbose,
        level=LogLevel.PROGRESS,
    )
    return len(plan.chunks) - len(skipped)


def _flush_window(
    model: Any,
    plans: List[_FilePlan],
    window: List[Tuple[int, int, str]],
    mps_empty: Optional[Callable[[], None]],
    verbose: Verbosity,
) -> Iterator[Tuple[_FilePlan, List[Any]]]:
    """Embed one buffered window and yield `(plan, vectors)` for each file whose
    chunks all landed. `window` is `(plan_pos, chunk_idx, text)` triples into
    `plans`; the whole window goes to one `embed_multi` call, which lets
    sentence-transformers length-sort it for tight padding. A file with a chunk
    in a failed call is not yielded (no hash stamp → retried next run). A file
    whose chunks were all reused has nothing to embed but is still yielded, so
    its rows are rewritten and stamped."""
    if not plans:
        return
    results: List[List[Any]] = [[None] * len(plan.texts) for plan in plans]
    try:
        vectors = (
            list(model.embed_multi([text for _, _, text in window])) if window else []
        )
    except Exception as err:  # noqa: BLE001
        # The window failed (OOM, a provider error); drop the files it touched
        # so none is stamped half-embedded, and keep going.
        log(
            f"Embedding failed for a batch of {len(window)} chunks: "
            f"{type(err).__name__}: {err}",
            verbose,
            level=LogLevel.ERROR,
        )
    else:
        # Not strict: a short result leaves None slots, and the check below
        # then withholds those files rather than stamping them half-embedded.
        for (pos, li, _), vec in zip(window, vectors, strict=False):
            results[pos][li] = vec
    # Evict the allocator cache between windows so its high-water stays near one
    # window's footprint (no-op off MPS / on the remote backend).
    if mps_empty is not None:
        mps_empty()
    for pos, plan in enumerate(plans):
        buf = results[pos]
        if all(vec is not None for vec in buf):
            yield plan, buf


def _stream_embed(
    model: Any,
    plans: Iterator[_FilePlan],
    mps_empty: Optional[Callable[[], None]],
    verbose: Verbosity,
) -> Iterator[Tuple[_FilePlan, List[Any]]]:
    """Embed planned files in a bounded streaming pass, yielding `(plan,
    vectors)` as each file completes.

    Embedding file by file fed the model — and, on MPS, its caching allocator —
    a jarring short/tall sequence of batch shapes (a two-line issue, then a
    200-message thread), fragmenting it into a multi-GB peak. Here chunks are
    buffered across files up to `_EMBED_BUFFER`, then embedded in one call —
    giving sentence-transformers a wide length-sort window (tight padding, few
    calls) without pooling the whole corpus. At most one buffer's worth of
    chunks (plus the files feeding it) is resident, so memory is bounded by the
    buffer, not the corpus, and the caller commits per window. Whole files are
    added before the size check, so a window holds only complete files — none
    straddles two windows. Vectors are padding- and order-invariant, so the
    output matches any other batching (no re-embed)."""
    window_plans: List[_FilePlan] = []
    window: List[Tuple[int, int, str]] = []
    for plan in plans:
        pos = len(window_plans)
        window_plans.append(plan)
        window.extend((pos, li, text) for li, text in enumerate(plan.texts))
        if len(window) >= _EMBED_BUFFER or len(window_plans) >= _EMBED_BUFFER_FILES:
            yield from _flush_window(model, window_plans, window, mps_empty, verbose)
            window_plans.clear()
            window.clear()
    yield from _flush_window(model, window_plans, window, mps_empty, verbose)


def _file_bytes(cache_dir: str, relpath: str) -> int:
    """A planned file's byte size, or 0 if unreadable. The numerator unit for
    the byte-weighted embed progress — matches the `pending_bytes` denominator,
    which is summed the same way."""
    try:
        return os.path.getsize(os.path.join(cache_dir, relpath))
    except OSError:
        return 0


#: Don't show the embed ETA below this percent. A linear extrapolation from
#: the first few percent is dominated by startup/warm-up and reads as wildly
#: wrong; by ~a fifth of the way in enough of the run has been observed for it
#: to be worth showing.
_ETA_MIN_PCT = 20


def _fmt_secs(secs: float) -> str:
    """`45s` / `3m12s` — matches gather_status's own elapsed format so the two
    times in one status line read consistently."""
    whole = max(0, int(secs))
    return f"{whole // 60}m{whole % 60:02d}s" if whole >= 60 else f"{whole}s"


def _embed_progress(
    done_bytes: int,
    pending_bytes: int,
    start: float,
    verbose: Verbosity,
    detail: Optional[Callable[[str], None]],
) -> None:
    """Emit a byte-weighted embed progress line — to the STATUS log and, when
    the gather passed one, to `detail` (which `gather_status` surfaces as
    `stage_detail`). Shared by the on-device and remote paths so both report
    identically.

    The `detail` phrase is self-describing (`"7% embedded, ~2m10s left"`)
    because it lands in gather_status next to a *gather*-total elapsed with no
    label — so it names its own baseline (embedding progress) and carries a
    stage ETA. The ETA is a linear extrapolation from bytes done; the embed
    rate is ~constant, so it is a reasonable estimate, marked `~` — but withheld
    below `_ETA_MIN_PCT`, where the extrapolation is still noise. Bytes track
    embed cost better than a file count and are known up front without
    pre-chunking."""
    elapsed = time.time() - start
    pct = 100 * done_bytes // pending_bytes if pending_bytes else 100
    eta = ""
    # Withhold the ETA until enough of the run has been seen (see _ETA_MIN_PCT);
    # an estimate from the first few percent is noise and misleads the reader.
    if done_bytes > 0 and _ETA_MIN_PCT <= pct < 100:
        remaining = (pending_bytes - done_bytes) * elapsed / done_bytes
        eta = f", ~{_fmt_secs(remaining)} left"
    phrase = f"{pct}% embedded{eta}"
    log(
        f"  …embedding {phrase} "
        f"({done_bytes >> 20}/{pending_bytes >> 20} MB, {elapsed:.0f}s)",
        verbose,
        level=LogLevel.STATUS,
    )
    if detail is not None:
        # Also a cancellation checkpoint on the long embed stage: the gather
        # runner polls the stop flag on each detail call.
        detail(phrase)


class EmbeddingIncomplete(RuntimeError):
    """A build embedded too little to use: failed files left the index empty, or
    a rebuild with a smaller result than the index it would replace. Raised so
    the gather reports it instead of finishing clean."""


class _BuildResult(NamedTuple):
    changed: bool
    limited: Optional[UpstreamRateLimited]
    #: Files planned but not written (embed failure, short vector list,
    #: duplicate key); with `limited` set, includes files the rate limit cancelled.
    failed: List[str]
    #: Files failed and the result is empty or, for a rebuild, smaller than the
    #: index it would replace: promoting it would lose a usable index.
    discard: bool


def build_index(
    wg: str,
    cache_dir: str,
    model_name: str = DEFAULT_EMBED_MODEL,
    rebuild: bool = False,
    verbose: Verbosity = Verbosity.STATUS,
    detail: Optional[Callable[[str], None]] = None,
) -> bool:
    """Embed all eligible files. Returns True if the index changed this run (any
    chunk embedded or pruned, or a full rebuild), False if it was already up to
    date — the caller uses this to skip the topic-map recompute (issue #190).

    Incremental: chunks for an unchanged file (same content, same model) are
    skipped. Pass rebuild=True to drop and re-embed everything.

    Files that fail to embed are logged and retried on the next run, and the rest
    are kept. Raises `EmbeddingIncomplete` only when nothing usable resulted: the
    index would be empty, or a rebuild embedded fewer files than the index it
    replaces. The scratch build is then discarded and the live index kept.

    `detail`, if given, is called (throttled) with a short progress string like
    `"45%"` during the on-device embed — the gather passes its stage tracker's
    `detail` so the percentage surfaces through `gather_status`. It doubles as a
    cancellation checkpoint on the otherwise-opaque embed stage.
    """
    model = _get_embed_model(model_name, verbose)
    if model is None:
        return False
    # Serialise concurrent builds of the same corpus -- a second gather, or
    # a future gather-triggering MCP tool -- so they don't interleave writes
    # to one scratch DB.
    with file_lock(_db_path(wg) + ".lock"):
        # Build into a scratch copy and swap it in atomically, so a concurrent
        # reader (an MCP query mid-gather) never sees the half-populated index
        # the periodic-commit build would otherwise expose. The scratch is
        # seeded from the live index, so the build stays incremental.
        build_path = seed_build_db(wg)
        try:
            result = _build_index_locked(
                wg, cache_dir, model, model_name, rebuild, verbose, build_path, detail
            )
        except BaseException:
            discard_build_db(wg)
            raise
        failed = result.failed
        if result.discard:
            discard_build_db(wg)
            if result.limited is not None:
                raise result.limited
            raise EmbeddingIncomplete(
                f"{wg}: {len(failed)} file(s) not embedded and nothing usable was "
                "built; the existing index (if any) was kept. Check the "
                "embedding errors above."
            )
        # Files embedded before a rate limit stopped the build are kept (each
        # is hash-stamped on its own), then the stop is raised so the gather
        # reports why the stage did not finish.
        promote_build_db(wg)
        if result.limited is not None:
            raise result.limited
        if failed:
            shown = ", ".join(failed[:5])
            more = f" and {len(failed) - 5} more" if len(failed) > 5 else ""
            log(
                f"{len(failed)} file(s) not embedded, retried on the next "
                f"gather: {shown}{more}",
                verbose,
                level=LogLevel.WARN,
            )
        return result.changed


def _build_index_locked(  # noqa: PLR0912, PLR0915
    wg: str,
    cache_dir: str,
    model: Any,
    model_name: str,
    rebuild: bool,
    verbose: Verbosity,
    build_path: Optional[str] = None,
    detail: Optional[Callable[[str], None]] = None,
) -> _BuildResult:
    """Build into `build_path`. `limited` is set when the remote embedder was
    rate limited beyond what we will wait and the build stopped early (the files
    done so far are written and consistent)."""
    conn = _open_db(wg, build_path)
    cur = conn.cursor()

    # Track which model produced the existing index; rebuild if it changed.
    cur.execute("SELECT value FROM meta WHERE key='model'")
    row = cur.fetchone()
    existing_model = row[0] if row else None
    if existing_model and existing_model != model_name:
        log(
            f"Model changed ({existing_model} -> {model_name}); rebuilding index.",
            verbose,
            level=LogLevel.STATUS,
        )
        rebuild = True

    # A chunker change alters how text is cut (or the line spans stored with
    # it) but not the model id, so the model check above can't catch it.
    # Record the chunker version and, on mismatch, re-chunk every file on this
    # gather. Stored vectors are kept: they are keyed by the hash of the text
    # embedded, so a chunk whose text survives the change is reused and only
    # genuinely new text is embedded (a metadata-only change costs no embeds).
    # A pre-versioning index (an existing `model` row but no `chunker_version`)
    # counts as a mismatch -- it was built by the old char-window chunker.
    cur.execute("SELECT value FROM meta WHERE key='chunker_version'")
    row = cur.fetchone()
    existing_chunker = row[0] if row else None
    rechunk = False
    if existing_model and existing_chunker != CHUNKER_VERSION:
        log(
            f"Chunker changed ({existing_chunker or 'pre-v2'} -> "
            f"{CHUNKER_VERSION}); re-chunking index.",
            verbose,
            level=LogLevel.STATUS,
        )
        rechunk = True

    # Probe the embedding dimension up front (one embed; negligible against
    # a bulk build). Recording it is provenance beyond the model-id string;
    # comparing it catches a silent backend change that keeps the same id
    # but emits a different width -- mixing widths would corrupt the packed
    # matrix, so a dimension change forces a rebuild.
    embed_dim: Optional[int] = None
    try:
        embed_dim = len(list(model.embed("dimension probe"))) or None
    except Exception as err:  # noqa: BLE001
        # If the probe fails the per-file embeds below will too; don't abort
        # here, just skip the dimension guard for this run.
        log(
            f"Could not probe embedding dimension: {type(err).__name__}: {err}",
            verbose,
            level=LogLevel.PROGRESS,
        )
    if embed_dim is not None:
        cur.execute("SELECT value FROM meta WHERE key='embed_dim'")
        row = cur.fetchone()
        existing_dim = int(row[0]) if row and row[0] else None
        if existing_model and existing_dim and existing_dim != embed_dim:
            log(
                f"Embedding dimension changed ({existing_dim} -> {embed_dim}); "
                "rebuilding index.",
                verbose,
                level=LogLevel.STATUS,
            )
            rebuild = True

    # The files a rebuild replaces, to tell afterwards whether it embedded fewer.
    prior_files: Set[str] = set()
    # The width fresh vectors must match: the probe's, else the stored one (a
    # rebuild discards it, so only a build that keeps the index can lean on it).
    check_dim = embed_dim
    if check_dim is None and not rebuild:
        cur.execute("SELECT value FROM meta WHERE key='embed_dim'")
        row = cur.fetchone()
        check_dim = int(row[0]) if row and row[0] else None

    if rebuild:
        prior_files = {
            row[0] for row in cur.execute("SELECT DISTINCT file FROM chunks")
        }
        cur.execute("DELETE FROM chunks")
        cur.execute("DELETE FROM meta")
    elif rechunk:
        # Dropping the per-file content stamps makes every file replan; the
        # rows stay so _plan_file can reuse their vectors by chunk hash.
        cur.execute("DELETE FROM meta WHERE key LIKE 'hash:%'")

    cur.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('model', ?)", (model_name,)
    )
    # A rebuild clears meta (above), which would drop the schema_version the
    # read-only search path checks. The physical schema is current (_open_db
    # created / migrated it), so restamp it to keep meta consistent with the
    # table; otherwise a rebuilt index reads as an outdated schema.
    cur.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(_SCHEMA_VERSION),),
    )
    cur.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('chunker_version', ?)",
        (CHUNKER_VERSION,),
    )
    if embed_dim is not None:
        cur.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('embed_dim', ?)",
            (str(embed_dim),),
        )

    files = _eligible_files(cache_dir, wg)
    log(
        f"Embedding scan: {len(files)} files in cache, model={model_name}",
        verbose,
        level=LogLevel.STATUS,
    )

    cur.execute("SELECT DISTINCT file FROM chunks")
    already = {row[0] for row in cur.fetchall()}

    # Prune chunks for files no longer eligible: a draft that has since
    # become `rfc`/`repl` (now skipped by _eligible_files) or a file
    # removed from the cache. The incremental path keys on content hash, so
    # it would otherwise never re-touch these and their stale chunks would
    # linger. Doing it here migrates an existing index on the next gather
    # with no --rebuild. (No-op after a rebuild — chunks was just cleared.)
    eligible_rel = {os.path.relpath(p, cache_dir) for p in files}
    orphans = already - eligible_rel
    if orphans:
        for orphan in orphans:
            cur.execute("DELETE FROM chunks WHERE file=?", (orphan,))
        already -= orphans
        log(
            f"Pruned {len(orphans)} now-ineligible file(s) from the index.",
            verbose,
            level=LogLevel.STATUS,
        )

    # Did the vector set change this run? A rebuild or a prune already changed it;
    # any written file below sets it too. Lets the caller skip the topic-map
    # recompute when nothing changed (issue #190).
    changed = rebuild or rechunk or bool(orphans)

    # Content hashes for every eligible file, computed once and reused by both
    # the pending-count pass and the embed pass below, so each file is read at
    # most once for hashing. None means the file couldn't be read; treated as
    # changed so it is retried (the chunker then skips it cleanly).
    file_hashes: Dict[str, Optional[str]] = {
        os.path.relpath(p, cache_dir): _file_hash(p) for p in files
    }
    page_hashes = _page_hashes(file_hashes)

    # One-time migration: older indexes keyed incremental skips on file mtime
    # (`mtime:<relpath>` rows). The switch to content hashes makes those rows
    # dead weight, and their absence as `hash:` rows means every file re-embeds
    # once on this first post-upgrade gather (correct — same effect as a
    # rebuild, file by file). Sweep the stale rows so meta carries one scheme.
    cur.execute("DELETE FROM meta WHERE key LIKE 'mtime:%'")

    # Quick first pass: how many files actually need re-embedding?
    # The cache is incremental, so most re-gathers touch only a handful
    # of files — let the user see that up front instead of waiting
    # silently through 280 unchanged-file skips.
    pending = 0
    # Total bytes of files that need embedding — the denominator for the
    # on-device byte-weighted progress %. File bytes (a cheap stat, no read)
    # track embed cost better than a file count, and are known here without
    # pre-chunking; the on-device path advances the numerator as each file's
    # bytes are written.
    pending_bytes = 0
    for path in files:
        relpath = os.path.relpath(path, cache_dir)
        if _unchanged(
            cur, relpath, file_hashes[relpath], page_hashes.get(relpath), already
        ):
            continue
        pending += 1
        try:
            pending_bytes += os.path.getsize(path)
        except OSError:
            pass
    if pending == 0:
        log(
            "Embedding index already up to date.",
            verbose,
            level=LogLevel.STATUS,
        )
    else:
        log(
            f"Embedding {pending} new / changed file(s)...",
            verbose,
            level=LogLevel.STATUS,
        )

    total_new = 0
    start = time.time()
    files_done = 0
    # Set by the remote path when the embedder is rate limited past what we wait.
    limited: Optional[UpstreamRateLimited] = None
    # Chunks written since the last flush — drives the chunk-count side of the
    # write-commit cadence (see `_FLUSH_EVERY_CHUNKS`).
    chunks_since_flush = 0
    # Byte-weighted embed progress, shared by both paths: the numerator accrues
    # each written file's bytes against `pending_bytes`, emitted (STATUS log +
    # gather_status `detail`) at most every `_PROGRESS_SECS`.
    done_bytes = 0
    embed_last = start
    # On-device only: the MPS allocator evictor, to cap the reserved pool on the
    # opt-in `=mps` path (`_flush_window` and the flush cadence call it). None
    # off MPS and on the remote backend (embedding happens over HTTP).
    if is_remote_embed_model(model_name):
        mps_empty = None
    else:
        mps_empty = _mps_empty_cache()
    # Embed the planned files and write each result on this (main) thread, so
    # SQLite stays single-writer. The on-device model streams the corpus through
    # a bounded length-sort buffer (`_stream_embed`); the remote backend overlaps
    # its per-file network round-trips through a bounded pool. `workers` sizes
    # that pool and is used on the remote path only (it can be 1 — serial per
    # file — which is NOT the on-device path).
    workers = embed_concurrency() if is_remote_embed_model(model_name) else 1

    def _record(plan: _FilePlan, vectors: List[Any]) -> None:
        """Write one file's result and advance the flush cadence. Called from
        the main thread by both paths, so the counters and the cursor need no
        locking. Progress is reported by the caller (byte-weighted, via
        `_embed_progress`); this only writes and commits."""
        nonlocal total_new, files_done, chunks_since_flush, changed
        # A planned file reaching here means its content changed; mark the index
        # changed before writing, so the topic-map recompute still fires even if
        # the write returns 0 after mutating (the IntegrityError path DELETEs the
        # file's old chunks first). Conservative: the rare no-mutation skip (a
        # vector/chunk count mismatch, checked before any DELETE) also flips it,
        # which only over-recomputes — the safe direction.
        changed = True
        n_written = _write_file(cur, plan, vectors, verbose, check_dim)
        if not n_written:
            return
        total_new += n_written
        files_done += 1
        written.add(plan.relpath)
        chunks_since_flush += n_written
        # Periodic maintenance: commit so a crash doesn't discard the whole
        # build (we'd otherwise commit only at the end, and a WAL rollback loses
        # every embedded file), and evict the MPS allocator cache (opt-in =mps
        # path) so its high-water doesn't climb. Dual cadence: the chunk count
        # bounds a dense window, the file count is a durability floor over
        # sparse files.
        if (
            chunks_since_flush >= _FLUSH_EVERY_CHUNKS
            or files_done % _FLUSH_EVERY_FILES == 0
        ):
            conn.commit()
            gc.collect()
            if mps_empty is not None:
                mps_empty()
            chunks_since_flush = 0

    # Lazily plan (skip-check + chunk) each file on the main thread; the embed
    # call is the only off-thread work. The skip-unchanged and empty-file cases
    # fall out as a None plan.
    planned: List[str] = []
    written: Set[str] = set()

    def _plan_all() -> Iterator[_FilePlan]:
        for path in files:
            plan = _plan_file(
                cur, wg, path, cache_dir, file_hashes, page_hashes, already
            )
            if plan is not None:
                planned.append(plan.relpath)
                yield plan

    plans = _plan_all()

    if not is_remote_embed_model(model_name):
        # On-device: stream the corpus through a bounded length-sort buffer
        # (`_stream_embed`) — bounded memory — writing each file via `_record`
        # as it completes, reporting a byte-weighted % (`_embed_progress`).
        for plan, vectors in _stream_embed(model, plans, mps_empty, verbose):
            _record(plan, vectors)
            done_bytes += _file_bytes(cache_dir, plan.relpath)
            if time.time() - embed_last >= _PROGRESS_SECS:
                _embed_progress(done_bytes, pending_bytes, start, verbose, detail)
                embed_last = time.time()
    else:
        # Bounded fan-out: keep at most 2x workers in flight so memory stays
        # bounded (only that many files' chunks held at once), writing each
        # result as it completes. Planning and writing stay on this thread;
        # only embed_multi runs in the pool. Completion order is arbitrary —
        # the DB content is order-independent.
        max_inflight = workers * 2
        with ThreadPoolExecutor(max_workers=workers) as pool:
            inflight: Dict[Any, _FilePlan] = {}

            def _fill() -> None:
                if limited is not None:
                    return
                for plan in plans:
                    inflight[pool.submit(model.embed_multi, plan.texts)] = plan
                    if len(inflight) >= max_inflight:
                        return

            _fill()
            while inflight:
                done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
                for fut in done:
                    plan = inflight.pop(fut)
                    try:
                        vectors = list(fut.result())
                    except UpstreamRateLimited as err:
                        # Every further request would be refused too: stop
                        # submitting and cancel what has not started. Running
                        # files fail fast (the model refuses new requests while
                        # blocked); any that still complete are kept.
                        if limited is None:
                            limited = err
                            log(
                                f"Embedding stopped: {err}",
                                verbose,
                                level=LogLevel.ERROR,
                            )
                            for pending in list(inflight):
                                if pending.cancel():
                                    del inflight[pending]
                        continue
                    except Exception as err:  # noqa: BLE001
                        log(
                            f"Embedding failed for {plan.relpath}: "
                            f"{type(err).__name__}: {err}",
                            verbose,
                            level=LogLevel.ERROR,
                        )
                        continue
                    _record(plan, vectors)
                    done_bytes += _file_bytes(cache_dir, plan.relpath)
                    if time.time() - embed_last >= _PROGRESS_SECS:
                        _embed_progress(
                            done_bytes, pending_bytes, start, verbose, detail
                        )
                        embed_last = time.time()
                _fill()

    if changed:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (META_BUILD_ID, uuid.uuid4().hex),
        )
    conn.commit()
    failed = [relpath for relpath in planned if relpath not in written]
    kept = cur.execute("SELECT COUNT(DISTINCT file) FROM chunks").fetchone()[0]
    # A rebuild that embedded fewer files than the index it replaces would lose
    # content; one that merely fails the same files each time (a permanently bad
    # file) matches it and is promoted, so a rebuild can converge.
    discard = bool(failed) and (
        kept == 0 or (rebuild and kept < len(prior_files & eligible_rel))
    )
    # Finalise into a standalone single file: fold the WAL back in, then switch
    # to DELETE journal mode so the promoted DB carries no -wal/-shm sidecar.
    # That makes the atomic swap (`promote_build_db`) a single-file `os.replace`
    # a reader can never catch mid-flight, and keeps the shipped object
    # self-contained for a cloud copy or a read-only immutable replica.
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    elapsed = time.time() - start
    log(
        f"Embedding done: {total_new} new chunks in {elapsed:.1f}s",
        verbose,
        level=LogLevel.STATUS,
    )
    if limited is not None:
        limited = UpstreamRateLimited(
            f"embedding stopped, rate limited: {limited} "
            f"({files_done} files embedded and kept; the rest are retried on "
            "the next gather)",
            limited.retry_after,
        )
    return _BuildResult(changed, limited, failed, discard)


def index_model(wg: str) -> Optional[str]:
    """Return the embedding-model id recorded in `wg`'s index, or None
    when there is no index (or no `model` row).

    Cross-corpus search uses this to decide whose scores are directly
    comparable: cosine scores from two corpora are only comparable when
    both were embedded with the same model id (see architecture.md —
    vectors are not portable across backends, and the "same" model is
    not bit-identical across runtimes). Read-only: never creates or
    migrates the DB.
    """
    conn = _try_connect_ro(wg)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='model'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return row[0] if row else None


#: Relevance/diversity tradeoff for MMR result selection. 1.0 is pure
#: relevance (the old top-k behaviour); 0.0 is pure novelty. 0.7 keeps
#: relevance dominant while breaking up near-duplicate clusters — the
#: common failure mode of plain top-k, where five chunks of one thread
#: crowd out the other threads that also matched.
_MMR_LAMBDA = 0.7
#: MMR selects its diverse k from the top-N candidates by relevance, so
#: a genuinely off-topic-but-novel chunk can't be promoted over the
#: relevant set. Also bounds the pairwise-similarity cost (an N×k matmul).
_MMR_POOL = 50


_BARE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _until_clause(until: str) -> Tuple[str, str]:
    """WHERE clause and bind arg for an `until` bound. `chunk_date` is a full
    UTC timestamp, so a bare `YYYY-MM-DD` compared with `<=` would drop that
    whole day; it is widened to the last second of the day. A value that
    carries a time stays an inclusive instant."""
    bound = f"{until}T23:59:59Z" if _BARE_DATE.fullmatch(until) else until
    return "chunk_date IS NOT NULL AND chunk_date <= ?", bound


def _matching_files(conn: sqlite3.Connection, file_pattern: str) -> str:
    """The indexed files matching the glob, as a JSON array. The names are read
    as one row and matched in one pass: a Python function called per chunk, or
    a row per name, stalls on the GIL while other threads are busy."""
    (names,) = conn.execute(
        "SELECT json_group_array(file) FROM (SELECT DISTINCT file FROM chunks)"
    ).fetchone()
    return json.dumps(list(filter(path_matcher(file_pattern), json.loads(names))))


def _build_where(
    conn: sqlite3.Connection,
    file_pattern: Optional[str],
    since: Optional[str],
    until: Optional[str],
    label: Optional[str],
    state: Optional[str],
    sort: Optional[str],
    author: Optional[str],
    role: Optional[str],
) -> Tuple[List[str], List[str]]:
    """Translate the faceted-search arguments into a list of SQL WHERE
    clauses and their bind args. Shared by `search` (query-string) and
    `related` (by-example) so both honour the same facets."""
    where_clauses: List[str] = []
    where_args: List[str] = []
    if file_pattern:
        where_clauses.append("file IN (SELECT value FROM json_each(?))")
        where_args.append(_matching_files(conn, file_pattern))
    if since:
        where_clauses.append("chunk_date IS NOT NULL AND chunk_date >= ?")
        where_args.append(since)
    if until:
        clause, bound = _until_clause(until)
        where_clauses.append(clause)
        where_args.append(bound)
    if label:
        # Substring match on the comma-separated label column. Lowercased
        # at index time so the caller doesn't have to match case.
        where_clauses.append("labels IS NOT NULL AND labels LIKE ?")
        where_args.append(f"%{label.lower()}%")
    if state:
        # Exact match on normalised state. NULL chunks (drafts, threads,
        # transcripts) are implicitly excluded.
        where_clauses.append("state = ?")
        where_args.append(state.lower())
    if sort == "date":
        # Chronological mode excludes undated chunks — a draft windowed
        # chunk has no place in a timeline view of a debate.
        where_clauses.append("chunk_date IS NOT NULL")
    if author:
        # Substring match against chunk title — thread / issue
        # message-section titles carry the sender name. Windowed
        # draft / transcript chunks have no name in the title so
        # they implicitly drop out.
        where_clauses.append("title LIKE ?")
        where_args.append(f"%{author}%")
    if role:
        # The title's role tag is "(Chair/Editor of x, y/Author of 3 drafts)".
        # A role starts at "(" or "/" and must end as a whole word, or "AD"
        # would match "(Adj-SID)" and "(name-addr/addr-spec)". A caller who
        # names documents ("Author of x") can be followed by more of them.
        ends = ("",) if " of" in role else (")", "/", " of ")
        patterns = [f"%{start}{role}{end}%" for start in ("(", "(%/") for end in ends]
        where_clauses.append("(" + " OR ".join(["title LIKE ?"] * len(patterns)) + ")")
        where_args.extend(patterns)
    return where_clauses, where_args


def _open_query_db(wg: str, verbose: Verbosity) -> Optional[sqlite3.Connection]:
    """Open `wg`'s index read-only for a query, or return None with a
    logged reason (no index on disk, or a schema older than this build can
    read). Shared by `search` and `related`.

    Read-only path: the index is built and migrated by gather
    (build_index), apart from the cheap schema upgrade below.
    `_try_connect_ro` avoids the makedirs / WAL / ALTER-TABLE migration
    `_open_db` performs, which is unnecessary for a query and unsafe against
    an immutable index.
    """
    conn = _try_connect_ro(wg)
    if conn is None:
        log(
            f"No embeddings index for {wg}. Run `ietf-llm gather {wg} --embed` first.",
            verbose,
            level=LogLevel.ERROR,
        )
        return None
    # An index predating this version may lack columns the query selects. We
    # cannot migrate on a read-only connection -- but for the cheap, additive
    # steps we can do it on a fresh write connection first and carry on, so a
    # schema bump does not take search away from someone who never gathers.
    # See `try_upgrade_schema` for what it will and will not do.
    cur = conn.cursor()
    cur.execute("SELECT value FROM meta WHERE key='schema_version'")
    sv_row = cur.fetchone()
    current = int(sv_row[0]) if sv_row else 1
    if current < _SCHEMA_VERSION:
        conn.close()
        if try_upgrade_schema(wg, current):
            log(
                f"Upgraded {wg}'s embeddings index from schema {current} to "
                f"{_SCHEMA_VERSION}.",
                verbose,
                level=LogLevel.PROGRESS,
            )
            return _try_connect_ro(wg)
        log(
            f"Embeddings index for {wg} is an older schema; re-run "
            f"`ietf-llm gather {wg}` (or --rebuild-embeddings) to upgrade it.",
            verbose,
            level=LogLevel.ERROR,
        )
        return None
    return conn


def _mmr_select(
    order: List[int],
    scores: "np.ndarray[Any, np.dtype[np.float32]]",
    pool_vecs: "np.ndarray[Any, np.dtype[np.float32]]",
    k: int,
    lam: float = _MMR_LAMBDA,
) -> List[int]:
    """Maximal Marginal Relevance: greedily pick k row indices from
    `order` (pre-sorted by descending relevance) that trade query
    relevance against similarity to the already-picked results, so the
    returned set covers the query rather than clustering on its single
    most-relevant facet.

    `pool_vecs[j]` is the vector for `order[:_MMR_POOL][j]` — the caller
    takes the same slice to fetch them. Only the pool needs vectors: the
    scan scores each batch and drops it (see `_scan_candidates`), so this is
    the one place ranking reads embeddings back, and it reads `_MMR_POOL` of
    them rather than the corpus. They are L2-normalised, so a dot product is
    cosine similarity. If k runs past the pool the remainder is filled in
    plain relevance order.
    """
    pool = order[:_MMR_POOL]
    local = {row: j for j, row in enumerate(pool)}
    selected: List[int] = []
    remaining = list(pool)
    while remaining and len(selected) < k:
        if not selected:
            # Seed with the single most relevant candidate.
            selected.append(remaining.pop(0))
            continue
        sel_vecs = pool_vecs[[local[i] for i in selected]]  # (s, dim)
        cand_vecs = pool_vecs[[local[i] for i in remaining]]  # (c, dim)
        # Each candidate's similarity to its nearest already-picked result.
        max_sim = (cand_vecs @ sel_vecs.T).max(axis=1)  # (c,)
        rel = scores[remaining]  # (c,)
        mmr = lam * rel - (1.0 - lam) * max_sim
        selected.append(remaining.pop(int(np.argmax(mmr))))
    # k beyond the diversified pool: top up in relevance order.
    for i in order[_MMR_POOL:]:
        if len(selected) >= k:
            break
        selected.append(i)
    return selected


#: Display columns for a hit — everything `Hit` needs that ranking does
#: not. Fetched in a second pass for the selected rows only (see `_rank`).
_HIT_COLUMN_NAMES = (
    "title",
    "text",
    "start_line",
    "end_line",
    "labels",
    "state",
    "chunk_date",
    "url",
    "duplicate_of",
    "closing_rationale",
    "section",
)
_HIT_COLUMNS = ", ".join(_HIT_COLUMN_NAMES)
#: Position of `chunk_date` in a fetched row, which `id` prefixes. Derived
#: rather than counted, so reordering the columns cannot silently desync it.
_HIT_CHUNK_DATE = 1 + _HIT_COLUMN_NAMES.index("chunk_date")

#: Bind-variable batch for the second pass. SQLite's default
#: SQLITE_MAX_VARIABLE_NUMBER is 999; a caller can ask for k up to
#: `_MAX_SEARCH_K` × the over-fetch factor, so batch rather than assume.
_ROWID_BATCH = 400

#: Rows scored per `fetchmany` during the scan. Wide enough that each step
#: is a real matrix multiply, narrow enough that only this many vectors are
#: ever resident: the scan's memory is this batch, not the corpus.
_SCAN_BATCH = 4096


@dataclass
class _Candidates:
    """What the scan keeps: one entry per candidate row, vectors dropped.

    `ids`, `keys` and `scores` are index-aligned, and that shared index is
    what ranking sorts, diversifies and finally resolves back to rows.
    """

    ids: List[int]
    keys: List[Tuple[str, int]]
    scores: "np.ndarray[Any, np.dtype[np.float32]]"


def _scan_candidates(
    cur: sqlite3.Cursor,
    q_vec: "np.ndarray[Any, np.dtype[np.float32]]",
    codec: VectorCodec = FLOAT32_CODEC,
) -> _Candidates:
    """Score an open scan cursor batch by batch, keeping no vectors.

    Scoring is a dot product per row, so it can be done incrementally and
    the batch discarded — leaving one float per candidate instead of one
    384-dim vector. Materialising every vector to score them made a query
    hold ~1.5 KB per chunk in the corpus; this holds 4 bytes, and the
    embeddings the ranking actually needs are read back for the MMR pool
    alone.
    """
    ids: List[int] = []
    keys: List[Tuple[str, int]] = []
    blocks: List["np.ndarray[Any, np.dtype[np.float32]]"] = []
    # sqlite hands back a fresh str per row, but a corpus has far fewer
    # files than chunks (~50 chunks per file at RFC-series scale), so
    # interning collapses the key list to one string per file.
    seen_files: Dict[str, str] = {}
    while True:
        batch = cur.fetchmany(_SCAN_BATCH)
        if not batch:
            break
        for row in batch:
            ids.append(int(row[0]))
            name = seen_files.setdefault(row[1], row[1])
            keys.append((name, int(row[2])))
        # cosine, since both sides are normalised
        blocks.append(_unpack_matrix([r[3] for r in batch], codec) @ q_vec)
    scores = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
    return _Candidates(ids=ids, keys=keys, scores=scores)


def _fetch_vectors(
    conn: sqlite3.Connection,
    ids: List[int],
    verbose: Verbosity = Verbosity.STATUS,
) -> Optional["np.ndarray[Any, np.dtype[np.float32]]"]:
    """Embeddings for `ids`, in that order, or None if any has gone.

    Only the MMR pool comes through here. None means a row vanished between
    the scan and this read, which the read-only query path cannot cause;
    the caller falls back to undiversified selection rather than failing a
    query over it. It is logged because a silent fallback would show up as
    results that quietly stopped being diverse, with nothing to point at.
    """
    by_id: Dict[int, bytes] = {}
    for start in range(0, len(ids), _ROWID_BATCH):
        batch = ids[start : start + _ROWID_BATCH]
        placeholders = ",".join("?" * len(batch))
        for row in conn.execute(
            f"SELECT id, embedding FROM chunks WHERE id IN ({placeholders})",
            batch,
        ):
            by_id[int(row[0])] = row[1]
    missing = [i for i in ids if i not in by_id]
    if missing:
        log(
            f"{len(missing)} of {len(ids)} ranked chunks vanished between the "
            "scan and the vector read; returning results without "
            "diversification.",
            verbose,
            level=LogLevel.WARN,
        )
        return None
    return _unpack_matrix([by_id[i] for i in ids], read_codec(conn))


def _fetch_hit_rows(
    conn: sqlite3.Connection, ids: List[int]
) -> Dict[int, Tuple[Any, ...]]:
    """Second pass: the display columns for `ids` only, keyed by row id.

    `text` is by far the widest column in the table, so selecting it for
    every candidate is what made ranking's memory scale with corpus size
    rather than with k. Ranking needs only the vectors; this fetches the
    rest once the survivors are known.
    """
    out: Dict[int, Tuple[Any, ...]] = {}
    for start in range(0, len(ids), _ROWID_BATCH):
        batch = ids[start : start + _ROWID_BATCH]
        placeholders = ",".join("?" * len(batch))
        cur = conn.execute(
            f"SELECT id, {_HIT_COLUMNS} FROM chunks WHERE id IN ({placeholders})",
            batch,
        )
        for row in cur.fetchall():
            out[int(row[0])] = row
    return out


def _probe_count(conn: sqlite3.Connection) -> int:
    try:
        row = (
            conn.cursor()
            .execute("SELECT value FROM meta WHERE key=?", (META_NPROBE,))
            .fetchone()
        )
        return max(1, int(row[0])) if row else DEFAULT_NPROBE
    except (sqlite3.Error, TypeError, ValueError):
        return DEFAULT_NPROBE


def _restrict_to_probed_clusters(
    conn: sqlite3.Connection,
    q_vec: "np.ndarray[Any, np.dtype[np.float32]]",
    codec: VectorCodec,
    where_clauses: List[str],
    where_args: List[str],
) -> Tuple[List[str], List[str]]:
    """Narrow the scan to the clusters a query actually needs, when the index
    has an IVF partition.

    An index of the whole RFC series is ~457k vectors; scanning all of them
    reads 167 MiB per query. The partition that came with it says which ~2,300
    are worth looking at, for the cost of scoring 4,337 centroids first.

    Left alone in two cases. An index with no partition (every gathered
    corpus) is scanned whole, which is right at its size. And a query that
    *already* has a restriction — searching within one RFC, say — keeps the
    exhaustive scan: the existing filter is far more selective than the
    partition, and probing on top of it would drop matching chunks that
    happen to live in unprobed clusters, trading exactness for a saving the
    filter has already made.
    """
    if where_clauses:
        return where_clauses, where_args
    loaded = load_centroids(conn, codec)
    if loaded is None:
        return where_clauses, where_args
    centroids, ids = loaded
    if centroids.shape[1] != q_vec.shape[0]:
        return where_clauses, where_args  # mismatched index; scan it all
    nprobe = min(_probe_count(conn), len(ids))
    scores = centroids @ q_vec
    top = np.argpartition(-scores, nprobe - 1)[:nprobe] if nprobe < len(ids) else None
    chosen = [ids[i] for i in top] if top is not None else ids
    placeholders = ",".join("?" * len(chosen))
    return (
        where_clauses + [f"cluster_id IN ({placeholders})"],
        where_args + [str(c) for c in chosen],
    )


def _rank(
    conn: sqlite3.Connection,
    q_vec: "np.ndarray[Any, np.dtype[np.float32]]",
    *,
    k: int,
    where_clauses: List[str],
    where_args: List[str],
    sort: Optional[str] = None,
    snippet_chars: Optional[int] = None,
    exclude: Optional["set[Tuple[str, int]]"] = None,
    diversify: bool = True,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[Hit]:
    """Score every candidate chunk against `q_vec`, collapse a long
    message's sub_idx fragments to one logical hit, select k (diversified
    by default), and build the `Hit` list.

    Nothing that scales with the corpus is held. The scan selects only what
    ranking needs — id, the collapse key, the vector — and `_scan_candidates`
    scores each batch and drops it, so a candidate costs one float rather
    than a 384-dim vector. Vectors are read back for the MMR pool alone, and
    the display columns (`text` above all) for the ≤ k survivors. Holding
    either for every candidate made a query allocate in proportion to the
    corpus rather than to k, which does not survive an index of the whole
    RFC series.

    The query vector is the only thing that varies between callers:
    `search` embeds a query string, `related` reads an existing chunk's
    stored vector. `exclude` drops (file, chunk_idx) keys from the result
    (used to keep a `related` seed from being its own top hit).
    """
    cur = conn.cursor()
    # Read once, outside the scan: the codec is per-index, and asking per
    # batch would put a meta query in the hot loop.
    codec = read_codec(conn)
    where_clauses, where_args = _restrict_to_probed_clusters(
        conn, q_vec, codec, where_clauses, where_args
    )
    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    cur.execute(
        f"SELECT id, file, chunk_idx, embedding FROM chunks{where_sql}",
        where_args,
    )
    cand = _scan_candidates(cur, q_vec, codec)
    if not cand.ids:
        return []
    scores = cand.scores
    # Collapse a long message's sub_idx fragments to a single hit — its
    # best-scoring fragment — so search returns one row per logical
    # message/window (the one-hit-per-message shape the reader tools rely
    # on), with the snippet and line range taken from whichever fragment
    # actually matched. Short, unsplit chunks are their own sole fragment.
    best_by_key: Dict[Tuple[str, int], int] = {}
    for i, key in enumerate(cand.keys):
        if exclude and key in exclude:
            continue
        best = best_by_key.get(key)
        if best is None or scores[i] > scores[best]:
            best_by_key[key] = i
    order: List[int] = sorted(best_by_key.values(), key=lambda i: -scores[i])
    # Diversify by default (MMR), so a breadth query doesn't return the
    # same thread five times. Suppressed under sort="date": that mode is a
    # timeline, and dropping topically-adjacent messages would break the
    # early-objection → settled-position arc it exists to show.
    top = order[:k]
    if diversify and sort != "date" and len(order) > k:
        pool_ids = [cand.ids[i] for i in order[:_MMR_POOL]]
        pool_vecs = _fetch_vectors(conn, pool_ids, verbose)
        if pool_vecs is not None:
            top = _mmr_select(order, scores, pool_vecs, k)
    # Final pass: the display columns, for the survivors only.
    detail = _fetch_hit_rows(conn, [cand.ids[i] for i in top])
    top = [i for i in top if cand.ids[i] in detail]
    # Chronological mode: pick top-k by relevance (so the query still
    # filters what's "about" the topic), then re-order those survivors
    # by date so the consumer reads early-objection → settled-position
    # rather than most-salient-first. Hit.score is preserved either way
    # so the caller can tell the underlying ranking apart.
    if sort == "date":
        top = sorted(top, key=lambda i: detail[cand.ids[i]][_HIT_CHUNK_DATE] or "")
    hits: List[Hit] = []
    for i in top:
        file, chunk_idx = cand.keys[i]
        (
            _,
            title,
            text,
            start_line,
            end_line,
            labels,
            state_val,
            _chunk_date,
            url,
            duplicate_of,
            closing_rationale,
            section,
        ) = detail[cand.ids[i]]
        # Structure-aware snippet: prefer tables / lists when present,
        # since those carry the most ranking information per byte.
        # `snippet_chars` lets the caller override the default budget
        # (consumer feedback: defaults truncate too aggressively for
        # long-form synthesis).
        snippet = make_snippet(text, max_chars=snippet_chars)
        hits.append(
            Hit(
                score=float(scores[i]),
                file=file,
                chunk_idx=chunk_idx,
                title=title,
                snippet=snippet,
                start_line=int(start_line) if start_line is not None else None,
                end_line=int(end_line) if end_line is not None else None,
                labels=labels if labels else None,
                state=state_val if state_val else None,
                url=url if url else None,
                duplicate_of=(int(duplicate_of) if duplicate_of is not None else None),
                closing_rationale=closing_rationale if closing_rationale else None,
                section=section if section else None,
            )
        )
    return hits


def embed_query(
    model_id: str,
    query: str,
    verbose: Verbosity = Verbosity.STATUS,
    *,
    corpus: Optional[str] = None,
    query_model: Optional[str] = None,
) -> Optional["np.ndarray[Any, np.dtype[np.float32]]"]:
    """Embed and L2-normalise `query` for an index recorded with `model_id`
    (instruction prefix applied), or None if the model can't load or the
    embed fails.

    Given the `corpus` whose index that is, the query is embedded with
    `IETF_LLM_QUERY_MODEL` instead once that model has been checked against
    the index (`query_model.query_model_for`). The instruction prefix still
    follows the index's model: the check established they are the same model,
    and an endpoint may serve it under a name the prefix match misses.

    A caller that has already resolved the query model (so it can group
    corpora by it) passes it as `query_model`."""
    # bge retrieval models want their instruction on the query side only.
    # Empty string for models that take no instruction.
    prefix = query_prefix(model_id)
    if query_model is None and corpus is not None:
        query_model = query_model_for(corpus, model_id, verbose)
    model = _get_embed_model(query_model or model_id, verbose)
    if model is None:
        return None
    try:
        q_vec = np.asarray(list(model.embed(prefix + query)), dtype=np.float32)
    except Exception as err:  # noqa: BLE001
        # Same provider-variability story as build_index().
        log(
            f"Query embedding failed: {type(err).__name__}: {err}",
            verbose,
            level=LogLevel.ERROR,
        )
        return None
    q_norm = float(np.linalg.norm(q_vec))
    if q_norm:
        q_vec = q_vec / q_norm
    return q_vec


def search(  # noqa: PLR0913, PLR0917
    wg: str,
    query: str,
    model_name: Optional[str] = None,
    k: int = 10,
    file_pattern: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    label: Optional[str] = None,
    state: Optional[str] = None,
    sort: Optional[str] = None,
    author: Optional[str] = None,
    role: Optional[str] = None,
    snippet_chars: Optional[int] = None,
    diversify: bool = True,
    verbose: Verbosity = Verbosity.STATUS,
    q_vec: Optional["np.ndarray[Any, np.dtype[np.float32]]"] = None,
    q_model: Optional[str] = None,
) -> List[Hit]:
    """Return top-k chunks for a query. Returns [] if no index exists.

    Optional facets:
      - file_pattern: glob matched against the file column (e.g.
        "threads/*"), as `pathglob.path_matcher` reads it.
      - since / until: ISO 8601 date strings, both inclusive (a bare
        `until` date includes that whole day); only chunks whose
        chunk_date falls in the range are considered. Chunks with
        chunk_date NULL (e.g. windowed draft chunks) are excluded when
        either bound is set, since they have no time semantics.
      - label: substring match against the (lowercased, comma-separated)
        labels column. Restricts to issue chunks tagged with that
        GitHub label — the curation work the WG already did.
      - state: 'open' or 'closed' — restricts to issue chunks with
        that resolution status. Useful for preferring the chairs'
        decision (closed issues) over older mid-debate threads, or
        vice versa.
      - sort: None (default) returns top-k by relevance.
        'date' returns the top-k by relevance then re-sorts the
        survivors chronologically (oldest first), so a consumer
        reading top-to-bottom sees how a debate evolved rather than
        what's currently most salient. NULL-dated chunks (drafts,
        transcripts, windowed) are excluded under 'date' since they
        have no place in the chronology.
      - author: substring match against the chunk title, which for
        thread / issue chunks contains the sender / commenter name
        ("Alice Chen"). Lets a consumer ask "what did Alice say
        about X" without knowing the file. Windowed draft / transcript
        chunks have no author in the title so the filter drops them.
      - role: one of the roles in the chunk title's role tag, whole —
        the registry renders role-bearing messages as
        "... — Alice Chen (Chair)" / "(Chair/Author of rfc1)" /
        "(Editor of 3 drafts)" / etc. `role="Chair"` shortlists messages by people the WG
        considers procedurally responsible — high-value for "what
        did the chairs say about X" / "did anyone with formal
        responsibility weigh in" questions.
      - snippet_chars: override the default snippet budget. Useful
        when the default snippet truncates content the consumer
        wants visible inline. Applies to BOTH structured (table /
        list) and prose snippet paths.
      - diversify: when True (default), select the top-k with Maximal
        Marginal Relevance so the results cover the query rather than
        clumping on its single most-relevant facet (five chunks of one
        thread crowding out the others). Pass False for the plain
        relevance top-k. Ignored under sort="date" (a timeline must keep
        topically-adjacent messages).
      - q_vec, q_model: the query already embedded by `embed_query` with
        model `q_model`, so a caller searching several indexes that share
        a model embeds once. Used only when `q_model` is the model this
        index records (a re-gather may have swapped it since the caller
        looked); otherwise the query is embedded here.
    """
    conn = _open_query_db(wg, verbose)
    if conn is None:
        return []
    try:
        cur = conn.cursor()
        cur.execute("SELECT value FROM meta WHERE key='model'")
        row = cur.fetchone()
        if not row:
            return []
        indexed_model = row[0]
        if model_name and model_name != indexed_model:
            log(
                f"Query model '{model_name}' != index model '{indexed_model}'; "
                "using index model.",
                verbose,
                level=LogLevel.PROGRESS,
            )

        if q_vec is None or q_model != indexed_model:
            q_vec = embed_query(indexed_model, query, verbose, corpus=wg)
            if q_vec is None:
                return []

        where_clauses, where_args = _build_where(
            conn, file_pattern, since, until, label, state, sort, author, role
        )
        return _rank(
            conn,
            q_vec,
            k=k,
            where_clauses=where_clauses,
            where_args=where_args,
            sort=sort,
            snippet_chars=snippet_chars,
            diversify=diversify,
            verbose=verbose,
        )
    finally:
        conn.close()


def related(  # noqa: PLR0913, PLR0917
    wg: str,
    file: str,
    chunk_idx: int,
    k: int = 10,
    file_pattern: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    label: Optional[str] = None,
    state: Optional[str] = None,
    snippet_chars: Optional[int] = None,
    diversify: bool = True,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[Hit]:
    """Return the top-k chunks most similar to an existing chunk — a
    nearest-neighbour-by-example search. Returns [] if no index exists or
    the seed chunk isn't in it.

    The seed is identified by `(file, chunk_idx)` — the same identity the
    reader tools use (get_chunk_text, read_file_section). Its stored
    vector is read straight from the index (a long message's sub_idx
    fragments are averaged into one representative), so unlike `search`
    this needs no embedding backend and works even when the model can't
    load. The seed itself is excluded from the results.

    The faceted arguments (`file_pattern`, `since`/`until`, `label`,
    `state`, `snippet_chars`, `diversify`) behave exactly as in `search`.
    `file_pattern` is the lever for cross-surface bridging: seed on a
    mailing-list thread with `file_pattern="issues/*"` to find the GitHub
    issue(s) that capture the same topic, or the reverse.
    """
    conn = _open_query_db(wg, verbose)
    if conn is None:
        return []
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT embedding FROM chunks WHERE file=? AND chunk_idx=?",
            (file, chunk_idx),
        )
        vecs = [r[0] for r in cur.fetchall()]
        if not vecs:
            log(
                f"No chunk {chunk_idx} in {file!r} for {wg}.",
                verbose,
                level=LogLevel.ERROR,
            )
            return []
        # A split message owns several fragment vectors; average them into
        # one representative of the whole message, then renormalise so the
        # dot product against the (normalised) corpus stays a cosine.
        seed = _unpack_matrix(vecs, read_codec(conn)).mean(axis=0)
        seed_norm = float(np.linalg.norm(seed))
        if seed_norm:
            seed = seed / seed_norm

        where_clauses, where_args = _build_where(
            conn, file_pattern, since, until, label, state, None, None, None
        )
        return _rank(
            conn,
            seed,
            k=k,
            where_clauses=where_clauses,
            where_args=where_args,
            snippet_chars=snippet_chars,
            exclude={(file, chunk_idx)},
            diversify=diversify,
            verbose=verbose,
        )
    finally:
        conn.close()

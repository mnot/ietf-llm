"""Embedding queries for an index with a model other than the one that built it.

An index records the model that embedded it, and a query has to be embedded in
the same vector space. The seeded `rfcs` and `_groups` indexes are built with
the on-device model, which a torch-free replica cannot load (#384).
`IETF_LLM_QUERY_MODEL` names a model to embed queries with instead, typically
the same model served by an OpenAI-compatible endpoint.

A matching name does not establish a matching space. A remote endpoint can serve
the same weights with different pooling (Cloudflare Workers AI pools
`bge-small-en-v1.5` by mean unless asked for CLS, while sentence-transformers
uses CLS), and any other model's scores are meaningless against the index while
still looking plausible. So the override is used for an index only once it has
re-embedded some of that index's own chunks and come close to the stored
vectors. The verdict is a property of the pair of models, so it is cached per
pair for the process's lifetime.
"""

from __future__ import annotations

import sqlite3
import statistics
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..config.registry import env_get
from ..log import LogLevel, Verbosity, log
from .chunking import EMBED_CHAR_BUDGET
from .models import _get_embed_model
from .storage import _try_connect_ro, _unpack_matrix, read_codec

#: How many stored chunks the probe re-embeds, spread evenly across the index.
_PROBE_CHUNKS = 12

#: Probe chunks are at least this long, so a heading-sized fragment, which
#: embeds noisily, isn't one of them. The upper bound is the embedding budget:
#: a chunk within it was embedded whole, so its stored text is what was
#: embedded.
_PROBE_MIN_CHARS = 200

#: The lowest median cosine between a probe chunk's stored vector and its
#: re-embedding that counts as the same vector space. Calibrated against the
#: real indexes with bge-small-en-v1.5: the model itself scored a median of
#: 1.0 on `_groups` and `httpbis` and 0.97 on `rfcs` (whose vectors come from
#: rfc.fyi's ONNX build, from text that differs slightly from the stored text).
#: The same weights with mean pooling scored 0.885 to 0.91, and another
#: 384-wide model (all-MiniLM-L6-v2) about 0.2.
_MIN_MEDIAN_COSINE = 0.94

#: Seconds an undecided probe (endpoint failure, nothing to sample) is
#: remembered, so a down endpoint costs one probe per interval rather than
#: one per query.
_UNDECIDED_TTL_S = 60.0

_clock = time.monotonic

#: (index model, query model) -> (verdict, expiry). A True or False verdict
#: never expires; None (undecided) does, at `_UNDECIDED_TTL_S`.
_VERDICTS: Dict[Tuple[str, str], Tuple[Optional[bool], float]] = {}
#: One lock per model pair, so a probe holds up only the searches that need
#: its answer, and they take that answer rather than probing again.
_PAIR_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_PAIR_LOCKS_LOCK = threading.Lock()


def configured_query_model() -> Optional[str]:
    """The model `IETF_LLM_QUERY_MODEL` names, or None when it is unset."""
    value = env_get("IETF_LLM_QUERY_MODEL", "").strip()
    return value or None


def query_model_for(
    corpus: str, index_model: str, verbose: Verbosity = Verbosity.QUIET
) -> str:
    """The model to embed a query for `corpus`, whose index records
    `index_model`.

    That is the configured query model when one is set and it has matched
    an index recorded with `index_model`; otherwise `index_model` itself. A
    mismatch is logged once and leaves the index's own model in use, which on
    a torch-free server means the search reports itself unavailable rather
    than returning results from the wrong space. When the endpoint fails
    during the probe, the index's model is used and the probe is tried again
    after `_UNDECIDED_TTL_S`. Searches arriving while a probe runs wait for
    its answer. A corpus with no chunks to probe decides nothing, so the next
    corpus with the same model can still settle it.
    """
    override = configured_query_model()
    if override is None or override == index_model:
        return index_model
    key = (index_model, override)
    found = _cached(key)
    if found is None:
        with _pair_lock(key):
            found = _cached(key)
            if found is None:
                samples = _probe_samples(corpus)
                if not samples:
                    log(
                        f"IETF_LLM_QUERY_MODEL={override}: {corpus} has no "
                        f"chunks to check it against {index_model} with; not "
                        "using it there.",
                        verbose,
                        level=LogLevel.WARN,
                    )
                    return index_model
                verdict = _probe(samples, corpus, index_model, override, verbose)
                expiry = (
                    float("inf") if verdict is not None else _clock() + _UNDECIDED_TTL_S
                )
                _VERDICTS[key] = (verdict, expiry)
                found = (verdict,)
    return override if found[0] else index_model


def accepted_query_model(index_model: str) -> Optional[str]:
    """The configured query model if it has already been accepted for
    indexes recorded with `index_model`, else None. Never probes, so a
    failure message can name the model that actually failed."""
    override = configured_query_model()
    if override is None or override == index_model:
        return None
    found = _cached((index_model, override))
    return override if found is not None and found[0] else None


def _cached(key: Tuple[str, str]) -> Optional[Tuple[Optional[bool]]]:
    """The verdict cached for `key` as a 1-tuple, or None when there is
    none or it has expired."""
    entry = _VERDICTS.get(key)
    if entry is None or entry[1] <= _clock():
        return None
    return (entry[0],)


def _pair_lock(key: Tuple[str, str]) -> threading.Lock:
    with _PAIR_LOCKS_LOCK:
        return _PAIR_LOCKS.setdefault(key, threading.Lock())


def _probe(
    samples: List[Tuple[str, "np.ndarray[Any, np.dtype[np.float32]]"]],
    corpus: str,
    index_model: str,
    override: str,
    verbose: Verbosity,
) -> Optional[bool]:
    """Whether `override` reproduces the stored vectors of `samples`, taken
    from `corpus`; None when the model could not be reached."""
    model = _get_embed_model(override, verbose)
    if model is None:
        return None
    cosines: List[float] = []
    for text, stored in samples:
        try:
            fresh = np.asarray(list(model.embed(text)), dtype=np.float32)
        except Exception as err:  # noqa: BLE001
            # Providers share no exception hierarchy; see build_index().
            log(
                f"IETF_LLM_QUERY_MODEL={override}: checking it against "
                f"{index_model} failed: {type(err).__name__}: {err}",
                verbose,
                level=LogLevel.WARN,
            )
            return None
        if fresh.shape != stored.shape:
            cosines.append(0.0)
            continue
        denom = float(np.linalg.norm(fresh) * np.linalg.norm(stored))
        cosines.append(float(fresh @ stored) / denom if denom else 0.0)
    median = statistics.median(cosines)
    if median >= _MIN_MEDIAN_COSINE:
        log(
            f"Embedding queries for {index_model} indexes with {override} "
            f"(median cosine {median:.3f} over {len(cosines)} chunks of {corpus}).",
            verbose,
            level=LogLevel.STATUS,
        )
        return True
    log(
        f"IETF_LLM_QUERY_MODEL={override} does not match {index_model}: "
        f"re-embedding {len(cosines)} chunks of {corpus} gave a median cosine "
        f"of {median:.3f} against the stored vectors (needs "
        f"{_MIN_MEDIAN_COSINE}). It is a different model, or the same one with "
        "different pooling or normalisation; queries for those indexes keep "
        f"using {index_model}.",
        verbose,
        level=LogLevel.WARN,
    )
    return False


def _probe_samples(
    corpus: str,
) -> List[Tuple[str, "np.ndarray[Any, np.dtype[np.float32]]"]]:
    """Up to `_PROBE_CHUNKS` (text, stored vector) pairs from `corpus`, each a
    chunk embedded from exactly its stored text.

    The first eligible chunk at or after each of `_PROBE_CHUNKS` evenly spaced
    points in the id range, so the sample spans the index (the first few
    hundred ids of `rfcs` are all RFC 1) and every host checks the same chunks
    of a given index. Each lookup is a rowid range scan, so this stays cheap
    on a large index."""
    try:
        conn = _try_connect_ro(corpus)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        lo, hi = conn.execute("SELECT min(id), max(id) FROM chunks").fetchone()
        if lo is None:
            return []
        step = max(1, (hi - lo + 1) // _PROBE_CHUNKS)
        seen: Dict[int, Tuple[str, bytes]] = {}
        for start in range(lo, hi + 1, step):
            row = conn.execute(
                "SELECT id, text, embedding FROM chunks WHERE id >= ? "
                "AND sub_idx = 0 AND length(text) BETWEEN ? AND ? "
                "ORDER BY id LIMIT 1",
                (start, _PROBE_MIN_CHARS, EMBED_CHAR_BUDGET),
            ).fetchone()
            if row is not None:
                seen.setdefault(int(row[0]), (str(row[1]), row[2]))
            if len(seen) >= _PROBE_CHUNKS:
                break
        rows = [seen[i] for i in sorted(seen)]
        if not rows:
            return []
        vectors = _unpack_matrix([row[1] for row in rows], read_codec(conn))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [(row[0], vectors[i]) for i, row in enumerate(rows)]


def summary() -> Optional[Dict[str, Any]]:
    """What `/health` reports: None when `IETF_LLM_QUERY_MODEL` is unset;
    otherwise the model and, per index model it has been checked against,
    `accepted`, `refused` or `failed` (the endpoint could not be reached;
    retried later). No entry yet means nothing has been checked."""
    override = configured_query_model()
    if override is None:
        return None
    checks: Dict[str, str] = {}
    for (index_model, query_model), (verdict, _expiry) in list(_VERDICTS.items()):
        if query_model != override:
            continue
        checks[index_model] = (
            "accepted" if verdict else "refused" if verdict is False else "failed"
        )
    return {"model": override, "checks": checks}


def reset_verdicts() -> None:
    """Forget every verdict. For tests."""
    with _PAIR_LOCKS_LOCK:
        _VERDICTS.clear()
        _PAIR_LOCKS.clear()

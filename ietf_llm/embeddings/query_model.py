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
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..config.registry import env_get
from ..log import LogLevel, Verbosity, log
from .chunking import EMBED_CHAR_BUDGET
from .models import _get_embed_model
from .storage import _try_connect_ro, _unpack_matrix, read_codec

#: How many stored chunks the probe re-embeds.
_PROBE_CHUNKS = 8

#: Probe chunks are at least this long, so a heading-sized fragment, which
#: embeds noisily, isn't one of them. The upper bound is the embedding budget:
#: a chunk within it was embedded whole, so its stored text is what was
#: embedded.
_PROBE_MIN_CHARS = 200

#: The lowest median cosine between a probe chunk's stored vector and its
#: re-embedding that counts as the same vector space. Calibrated against the
#: real seeded indexes with bge-small-en-v1.5: the model itself scored a
#: median of 1.0 on `_groups` and 0.97 on `rfcs` (whose vectors come from
#: rfc.fyi's ONNX build, from text that differs slightly from the stored text).
#: The same weights with mean pooling scored 0.90 and 0.88, and another 384-wide
#: model (all-MiniLM-L6-v2) about 0.2.
_MIN_MEDIAN_COSINE = 0.94

#: (index model, query model) -> whether the query model matches the index.
_VERDICTS: Dict[Tuple[str, str], bool] = {}
_VERDICT_LOCK = threading.Lock()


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
    than returning results from the wrong space. When the probe can't decide
    (the endpoint failed, or the index has no suitable chunks), the next
    query tries again.
    """
    override = configured_query_model()
    if override is None or override == index_model:
        return index_model
    key = (index_model, override)
    verdict = _VERDICTS.get(key)
    if verdict is None:
        with _VERDICT_LOCK:
            verdict = _VERDICTS.get(key)
            if verdict is None:
                verdict = _probe(corpus, index_model, override, verbose)
                if verdict is not None:
                    _VERDICTS[key] = verdict
    return override if verdict else index_model


def _probe(
    corpus: str, index_model: str, override: str, verbose: Verbosity
) -> Optional[bool]:
    """Whether `override` reproduces `corpus`'s stored vectors; None when it
    could not be tested."""
    samples = _probe_samples(corpus)
    if not samples:
        log(
            f"IETF_LLM_QUERY_MODEL={override}: {corpus} has no chunks to check "
            f"it against {index_model} with; not using it there yet.",
            verbose,
            level=LogLevel.WARN,
        )
        return None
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
            level=LogLevel.PROGRESS,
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
    chunk embedded from exactly its stored text. Taken in id order, so every
    host checks the same chunks of a given index."""
    try:
        conn = _try_connect_ro(corpus)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT text, embedding FROM chunks WHERE sub_idx = 0 "
            "AND length(text) BETWEEN ? AND ? ORDER BY id LIMIT ?",
            (_PROBE_MIN_CHARS, EMBED_CHAR_BUDGET, _PROBE_CHUNKS),
        ).fetchall()
        if not rows:
            return []
        vectors = _unpack_matrix([row[1] for row in rows], read_codec(conn))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [(str(row[0]), vectors[i]) for i, row in enumerate(rows)]


def reset_verdicts() -> None:
    """Forget every verdict. For tests."""
    with _VERDICT_LOCK:
        _VERDICTS.clear()

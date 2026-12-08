"""Tests for cross-corpus semantic search (`tool_search_corpora`).

Uses the same stub-embedding-model approach as test_search_filters: the
stub returns a constant vector, so every chunk scores 1.0. That can't
exercise *ranking* (all scores tie), but it's enough to assert the
cross-corpus plumbing — which corpora contribute, how hits are tagged,
how the model-id grouping renders, and how skips/caps are reported.
"""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path
from typing import Iterable

from ietf_llm import embeddings
from ietf_llm.embeddings.search import build_index
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file
from test_search_filters import _StubModel  # noqa: F401


def _build(wg: str, model_name: str = "stub") -> None:
    """Build an embedding index for an already-seeded corpus under a named
    stub model, so the index records `model_name` in its meta."""
    embeddings._MODEL_CACHE[model_name] = _StubModel()
    build_index(wg, get_wg_file_cache_dir(wg), model_name=model_name, verbose=Verbosity.QUIET)


def _seed_thread(isolated_home: Path, wg: str, slug: str, body: str) -> None:
    write_cache_file(
        isolated_home, wg, f"threads/2026-01-01-{slug}.md",
        (
            f"# {slug}\n\n## Messages\n\n"
            "### [1] 2026-01-01 10:00 — Alice\n\n"
            f"{body}\n"
        ),
    )


def test_empty_corpora_returns_guidance() -> None:
    out = mcp.search.tool_search_corpora([], "anything")
    assert "find_efforts" in out
    assert "list_corpora" in out


def test_merges_hits_tagged_by_corpus(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha discusses the topic")
    _seed_thread(isolated_home, "beta", "topic-b", "beta discusses the topic")
    _build("alpha")
    _build("beta")
    out = mcp.search.tool_search_corpora(["alpha", "beta"], "topic")
    # Hits from both corpora, each tagged with its origin.
    assert "corpus=alpha" in out
    assert "corpus=beta" in out
    # Same model → one comparable ranking.
    assert "directly comparable" in out


def test_k_bounds_total_hits(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _seed_thread(isolated_home, "beta", "topic-b", "beta body")
    _build("alpha")
    _build("beta")
    out = mcp.search.tool_search_corpora(["alpha", "beta"], "topic", k=1)
    # k caps the merged total, not per-corpus.
    assert "[1]" in out
    assert "[2]" not in out


def test_unknown_corpus_reported_not_silent(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _build("alpha")
    out = mcp.search.tool_search_corpora(["alpha", "nope"], "topic")
    assert "corpus=alpha" in out
    assert "Skipped" in out
    assert "nope" in out


def test_no_index_corpus_reported(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _build("alpha")
    # gamma has cached files but was never embedded.
    _seed_thread(isolated_home, "gamma", "topic-g", "gamma body")
    out = mcp.search.tool_search_corpora(["alpha", "gamma"], "topic")
    assert "corpus=alpha" in out
    assert "no embedding index" in out
    assert "gamma" in out


def test_mixed_models_grouped_and_interleaved(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _seed_thread(isolated_home, "beta", "topic-b", "beta body")
    _build("alpha", model_name="model-a")
    _build("beta", model_name="model-b")
    out = mcp.search.tool_search_corpora(["alpha", "beta"], "topic")
    # Different models → not merged on raw score; grouped + interleaved.
    assert "different embedding models" in out
    assert "`model-a`" in out
    assert "`model-b`" in out
    assert "corpus=alpha" in out
    assert "corpus=beta" in out


def test_no_results_still_reports_skips(isolated_home: Path) -> None:
    # All requested corpora are unknown → a no-results body that still
    # names why each was skipped.
    out = mcp.search.tool_search_corpora(["nope1", "nope2"], "topic")
    assert "no results" in out
    assert "nope1" in out
    assert "nope2" in out


def test_caps_fanout_and_reports_drop() -> None:
    # 13 names exceeds the 12-corpus cap; the overflow is reported, not
    # silently dropped. (All unknown here — the point is the cap note.)
    names = [f"c{i}" for i in range(13)]
    out = mcp.search.tool_search_corpora(names, "topic")
    assert "cap" in out
    assert "c12" in out


def test_dedups_corpus_names(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _build("alpha")
    out = mcp.search.tool_search_corpora(["alpha", "alpha", " alpha "], "topic")
    # De-duped to a single corpus; renders once in the comparable ranking.
    assert out.count("Ranked across 1 corpora") == 1


class _CountingModel(_StubModel):
    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed(self, text: str) -> Iterable[float]:
        self.queries.append(text)
        return super().embed(text)


def _build_counting(wgs: list[str], model_name: str) -> _CountingModel:
    """Index each of `wgs` under one model, then swap in a counting model so
    only query embeds are counted."""
    for wg in wgs:
        _build(wg, model_name=model_name)
    model = _CountingModel()
    embeddings._MODEL_CACHE[model_name] = model
    return model


def test_query_embedded_once_per_shared_model(isolated_home: Path) -> None:
    for wg in ("alpha", "beta", "gamma"):
        _seed_thread(isolated_home, wg, f"topic-{wg}", f"{wg} body")
    model = _build_counting(["alpha", "beta", "gamma"], "shared")
    out = mcp.search.tool_search_corpora(["alpha", "beta", "gamma"], "topic")
    assert len(model.queries) == 1
    for wg in ("alpha", "beta", "gamma"):
        assert f"corpus={wg}" in out


def test_query_embedded_once_per_model_when_mixed(isolated_home: Path) -> None:
    for wg in ("alpha", "beta", "gamma"):
        _seed_thread(isolated_home, wg, f"topic-{wg}", f"{wg} body")
    model_a = _build_counting(["alpha", "gamma"], "model-a")
    model_b = _build_counting(["beta"], "model-b")
    out = mcp.search.tool_search_corpora(["alpha", "beta", "gamma"], "topic")
    assert len(model_a.queries) == 1
    assert len(model_b.queries) == 1
    assert "different embedding models" in out
    for wg in ("alpha", "beta", "gamma"):
        assert f"corpus={wg}" in out


class _FailingModel(_StubModel):
    def __init__(self) -> None:
        self.calls = 0

    def embed(self, _text: str) -> Iterable[float]:
        self.calls += 1
        raise RuntimeError("endpoint down")


def test_failed_embed_skips_that_models_corpora_once(isolated_home: Path) -> None:
    for wg in ("alpha", "beta", "gamma", "delta"):
        _seed_thread(isolated_home, wg, f"topic-{wg}", f"{wg} body")
    bad = _build_counting(["alpha", "beta", "gamma"], "bad-model")
    good = _build_counting(["delta"], "good-model")
    failing = _FailingModel()
    embeddings._MODEL_CACHE["bad-model"] = failing
    out = mcp.search.tool_search_corpora(["alpha", "beta", "gamma", "delta"], "topic")
    assert bad.queries == [] and failing.calls == 1
    assert len(good.queries) == 1
    assert "corpus=delta" in out
    assert "query could not be embedded with `bad-model`" in out
    assert "alpha, beta, gamma" in out
    # An outage is not reported as "no matching hits".
    assert "no matching hits" not in out


def test_every_model_failing_reports_skips_not_an_error(isolated_home: Path) -> None:
    _seed_thread(isolated_home, "alpha", "topic-a", "alpha body")
    _build("alpha", model_name="bad-model")
    embeddings._MODEL_CACHE["bad-model"] = _FailingModel()
    out = mcp.search.tool_search_corpora(["alpha"], "topic")
    assert "no results" in out
    assert "query could not be embedded with `bad-model`" in out


def test_embed_query_applies_the_prefix_by_model_id() -> None:
    from ietf_llm.embeddings.models import query_prefix
    from ietf_llm.embeddings.search import embed_query

    seen = _CountingModel()
    ids = ("openai-embed/BAAI/bge-small-en-v1.5", "BAAI/bge-small-en-v1.5", "openai-embed/m")
    for model_id in ids:
        embeddings._MODEL_CACHE[model_id] = seen
        assert embed_query(model_id, "q", Verbosity.QUIET) is not None
    assert seen.queries == [query_prefix(i) + "q" for i in ids]
    assert seen.queries[0] != "q" and seen.queries[2] == "q"


class _VaryingModel:
    """Text-dependent vectors, so scores differ and ranking is observable."""

    def embed(self, text: str) -> Iterable[float]:
        v = [0.0] * 8
        for i, ch in enumerate(text):
            v[(i + ord(ch)) % 8] += 1.0 + (ord(ch) % 5)
        return v

    def embed_multi(self, texts: list[str]) -> Iterable[list[float]]:
        return [list(self.embed(t)) for t in texts]


def _seed_varied(isolated_home: Path, wg: str) -> None:
    for slug, body in (
        ("one", "caching of responses and validators"),
        ("two", "cookie scope and the public suffix list"),
        ("three", "retry semantics for idempotent methods"),
    ):
        _seed_thread(isolated_home, wg, f"{wg}-{slug}", body)
    embeddings._MODEL_CACHE["varied"] = _VaryingModel()
    build_index(wg, get_wg_file_cache_dir(wg), model_name="varied", verbose=Verbosity.QUIET)


def test_precomputed_vector_gives_the_same_hits_as_embedding_in_search(
    isolated_home: Path,
) -> None:
    from ietf_llm.embeddings.search import embed_query

    _seed_varied(isolated_home, "alpha")
    plain = embeddings.search("alpha", "cookie scope", k=5, verbose=Verbosity.QUIET)
    vec = embed_query("varied", "cookie scope", Verbosity.QUIET)
    given = embeddings.search(
        "alpha", "cookie scope", k=5, verbose=Verbosity.QUIET, q_vec=vec, q_model="varied"
    )
    assert len({h.score for h in plain}) > 1  # ranking is actually exercised
    assert given == plain


def test_vector_from_another_model_is_discarded(isolated_home: Path) -> None:
    import numpy as np

    _seed_varied(isolated_home, "alpha")
    plain = embeddings.search("alpha", "cookie scope", k=5, verbose=Verbosity.QUIET)
    # A re-gather swapped the index's model after the caller embedded: the
    # stale vector (even of a different dimension) must not reach the scan.
    stale = np.ones(3, dtype=np.float32)
    given = embeddings.search(
        "alpha", "cookie scope", k=5, verbose=Verbosity.QUIET, q_vec=stale, q_model="old"
    )
    assert given == plain

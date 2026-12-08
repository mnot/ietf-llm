"""Embedding queries with `IETF_LLM_QUERY_MODEL` for an index built by another
model (#384).

The index here records `local-model`, which nothing registers, so loading it
fails as the on-device model does on a torch-free replica. The override is
used only when re-embedding the index's own chunks reproduces their stored
vectors.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest

from ietf_llm import embeddings, mcp
from ietf_llm.embeddings import query_model
from ietf_llm.embeddings.chunking import EMBED_CHAR_BUDGET
from ietf_llm.embeddings.storage import _open_db
from ietf_llm.log import Verbosity
from ietf_llm.mcp import rfc_text

INDEX_MODEL = "local-model"
OVERRIDE = "openai-embed/same-model"

#: Probe-eligible texts (within the length bounds) and their stored vectors.
TEXTS: Dict[str, List[float]] = {
    "a" * 300: [1.0, 0.0, 0.0, 0.0],
    "b" * 300: [0.0, 1.0, 0.0, 0.0],
    "c" * 300: [0.0, 0.0, 1.0, 0.0],
}
#: Ineligible: too short, and too long to have been embedded whole.
SHORT = "short"
LONG = "d" * (EMBED_CHAR_BUDGET + 1)


class _SameModel:
    """Reproduces the stored vectors, as the index's own model would."""

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, text: str) -> List[float]:
        self.calls += 1
        return TEXTS.get(text, [1.0, 0.0, 0.0, 0.0])


class _OtherModel:
    """A different vector space: every probe text lands somewhere else."""

    def embed(self, text: str) -> List[float]:
        vec = TEXTS.get(text, [1.0, 0.0, 0.0, 0.0])
        return vec[-1:] + vec[:-1]


class _DownModel:
    def __init__(self) -> None:
        self.calls = 0

    def embed(self, _text: str) -> List[float]:
        self.calls += 1
        raise RuntimeError("endpoint down")


def _seed(corpus: str, texts: Dict[str, List[float]]) -> None:
    conn = _open_db(corpus)
    try:
        rows = [
            (
                f"rfc{9000 + i}.txt",
                0,
                "Section",
                text,
                np.asarray(vec, dtype=np.float32).tobytes(),
                "1",
            )
            for i, (text, vec) in enumerate(texts.items())
        ]
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
            [("model", INDEX_MODEL), ("embed_dim", "4")],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(name="rfcs")
def _rfcs(isolated_home: Path) -> Path:
    _seed(rfc_text.RFC_CORPUS, {SHORT: [0.0, 0.0, 0.0, 1.0], LONG: [0.0, 0.0, 0.0, 1.0], **TEXTS})
    return isolated_home


def test_unset_uses_the_index_model(rfcs: Path) -> None:
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL


def test_a_matching_override_serves_search_rfc_text(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    out = rfc_text.tool_search_rfc_text("caching")
    assert "unavailable" not in out
    assert "## RFC 900" in out


def test_without_the_override_search_rfc_text_is_unavailable(rfcs: Path) -> None:
    out = rfc_text.tool_search_rfc_text("caching")
    assert "unavailable" in out and f"`{INDEX_MODEL}`" in out


def test_a_different_model_is_refused(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _OtherModel()
    got = query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL, Verbosity.STATUS)
    assert got == INDEX_MODEL
    assert "does not match" in capsys.readouterr().err
    # The tool then reports the outage rather than ranking by the wrong space.
    out = rfc_text.tool_search_rfc_text("caching")
    assert "unavailable" in out and f"`{INDEX_MODEL}`" in out


def test_the_verdict_is_cached_per_model_pair(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    model = _SameModel()
    embeddings._MODEL_CACHE[OVERRIDE] = model
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == OVERRIDE
    probed = model.calls
    assert probed == len(TEXTS)
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == OVERRIDE
    assert model.calls == probed


def test_a_failed_probe_is_retried_after_a_while(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(query_model, "_clock", lambda: now[0])
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    down = _DownModel()
    embeddings._MODEL_CACHE[OVERRIDE] = down
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL
    assert down.calls == 1
    # Within the interval the failure is remembered: no second probe.
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL
    assert down.calls == 1
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    now[0] += query_model._UNDECIDED_TTL_S
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == OVERRIDE


def test_concurrent_searches_share_one_failing_probe(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _SlowDown:
        def __init__(self) -> None:
            self.calls = 0

        def embed(self, _text: str) -> List[float]:
            self.calls += 1
            time.sleep(0.2)
            raise RuntimeError("endpoint down")

    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    slow = _SlowDown()
    embeddings._MODEL_CACHE[OVERRIDE] = slow
    got: List[str] = []
    threads = [
        threading.Thread(
            target=lambda: got.append(
                query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL)
            )
        )
        for _ in range(5)
    ]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == [INDEX_MODEL] * 5
    assert slow.calls == 1
    assert time.monotonic() - start < 1.0


def test_the_query_instruction_follows_the_index_model(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint serving bge under an alias still gets bge's instruction."""
    bge = "sentence-transformers/BAAI/bge-small-en-v1.5"
    _seed(rfc_text.RFC_CORPUS, TEXTS)
    sent: List[str] = []

    class _Alias(_SameModel):
        def embed(self, text: str) -> List[float]:
            sent.append(text)
            return super().embed(text)

    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", "openai-embed/my-alias")
    embeddings._MODEL_CACHE["openai-embed/my-alias"] = _Alias()
    vec = embeddings.embed_query(bge, "caching", corpus=rfc_text.RFC_CORPUS)
    assert vec is not None
    assert sent[-1] == embeddings.models.query_prefix(bge) + "caching"
    assert sent[-1] != "caching"


def test_the_probe_uses_only_chunks_embedded_whole(rfcs: Path) -> None:
    texts = [text for text, _vec in query_model._probe_samples(rfc_text.RFC_CORPUS)]
    assert sorted(texts) == sorted(TEXTS)


def test_the_probe_samples_across_the_index(isolated_home: Path) -> None:
    texts = {f"{n:04d}" + "x" * 300: [1.0, 0.0, 0.0, 0.0] for n in range(240)}
    _seed(rfc_text.RFC_CORPUS, texts)
    picked = [int(t[:4]) for t, _vec in query_model._probe_samples(rfc_text.RFC_CORPUS)]
    assert len(picked) == query_model._PROBE_CHUNKS
    assert picked[0] < 20 and picked[-1] > 200


def test_an_index_with_nothing_to_probe_keeps_its_model(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(rfc_text.RFC_CORPUS, {SHORT: [1.0, 0.0, 0.0, 0.0]})
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL


def test_a_vector_of_another_width_is_a_mismatch(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Wider:
        def embed(self, _text: str) -> List[float]:
            return [1.0] * 8

    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _Wider()
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL


def test_the_override_reaches_search_corpus(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any index, not only `rfcs`: the generic search path resolves it too."""
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    hits = embeddings.search(rfc_text.RFC_CORPUS, "caching", k=3, verbose=Verbosity.QUIET)
    assert hits


def test_http_refuses_a_remote_override_without_an_endpoint(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    errors: Any = mcp.http_app._serve_config_problems("127.0.0.1")[0]
    assert any("IETF_LLM_QUERY_MODEL" in e for e in errors)
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://embed.example/v1")
    errors = mcp.http_app._serve_config_problems("127.0.0.1")[0]
    assert not any("IETF_LLM_QUERY_MODEL" in e for e in errors)

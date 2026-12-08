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

from conftest import write_cache_file

from ietf_llm import embeddings, mcp
from ietf_llm.embeddings import query_model
from ietf_llm.embeddings.chunking import EMBED_CHAR_BUDGET
from ietf_llm.embeddings.storage import _open_db
from ietf_llm.log import Verbosity
from ietf_llm.mcp import groups as groups_tool
from ietf_llm.mcp import rfc_text
from ietf_llm.mcp import search as search_tool

INDEX_MODEL = "local-model"
OVERRIDE = "openai-embed/same-model"

#: Probe-eligible texts (within the length bounds) and their stored vectors.
TEXTS: Dict[str, List[float]] = {
    "a" * 300: [1.0, 0.0, 0.0, 0.0],
    "b" * 300: [0.0, 1.0, 0.0, 0.0],
    "c" * 300: [0.0, 0.0, 1.0, 0.0],
    "e" * 300: [0.0, 0.0, 0.0, 1.0],
    "f" * 300: [1.0, 1.0, 0.0, 0.0],
    "g" * 300: [0.0, 0.0, 1.0, 1.0],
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


class _QueryDown(_SameModel):
    """Passes the probe, then fails every query: an endpoint that went down
    after the override was accepted."""

    def embed(self, text: str) -> List[float]:
        if text not in TEXTS:
            raise RuntimeError("endpoint down")
        return super().embed(text)


def _seed(corpus: str, texts: Dict[str, List[float]], model: str = INDEX_MODEL) -> None:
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
            [("model", model), ("embed_dim", "4")],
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


# --- failure messages name the model that failed ---------------------------


def _accept_then_fail(monkeypatch: pytest.MonkeyPatch, corpus: str) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _QueryDown()
    assert query_model.query_model_for(corpus, INDEX_MODEL) == OVERRIDE


def test_search_rfc_text_names_the_stand_in_that_failed(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accept_then_fail(monkeypatch, rfc_text.RFC_CORPUS)
    out = rfc_text.tool_search_rfc_text("caching")
    assert "unavailable" in out
    assert f"`{OVERRIDE}`" in out and "IETF_LLM_QUERY_MODEL" in out
    assert "cannot load the model" not in out


def test_embed_failed_message_names_the_stand_in(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert f"`{INDEX_MODEL}`: the model is unavailable" in (
        search_tool.embed_failed_message(INDEX_MODEL)
    )
    _accept_then_fail(monkeypatch, rfc_text.RFC_CORPUS)
    out = search_tool.embed_failed_message(INDEX_MODEL)
    assert f"`{OVERRIDE}`, which stands in for the index's `{INDEX_MODEL}`" in out


def test_the_charter_fallback_note_names_the_stand_in(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.singletons import groups as mirror  # noqa: PLC0415

    _seed(mirror.GROUPS_CORPUS, TEXTS)
    assert "cannot load" in groups_tool._fallback_note()
    _accept_then_fail(monkeypatch, mirror.GROUPS_CORPUS)
    note = groups_tool._fallback_note()
    assert f"`{OVERRIDE}`, which stands in" in note


# --- search_corpora groups by the query model ------------------------------


def _corpus(home: Path, name: str, texts: Dict[str, List[float]], model: str) -> None:
    write_cache_file(home, name, "notes.md", "# notes\n")
    _seed(name, texts, model)


def test_search_corpora_embeds_once_for_a_stand_in_and_its_own_model(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An index built on-device and one built with the endpoint model share
    the endpoint's query vector once the stand-in is accepted."""
    _corpus(isolated_home, "seeded", TEXTS, INDEX_MODEL)
    _corpus(isolated_home, "gathered", TEXTS, OVERRIDE)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    queries: List[str] = []

    class _Counting(_SameModel):
        def embed(self, text: str) -> List[float]:
            if text not in TEXTS:
                queries.append(text)
            return super().embed(text)

    embeddings._MODEL_CACHE[OVERRIDE] = _Counting()
    out = search_tool.tool_search_corpora(["seeded", "gathered"], "caching", k=4)
    assert "could not be embedded" not in out
    assert "seeded" in out and "gathered" in out
    assert len(queries) == 1


def test_a_corpus_with_nothing_to_probe_does_not_fail_its_neighbours(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _corpus(isolated_home, "tiny", {SHORT: [1.0, 0.0, 0.0, 0.0]}, INDEX_MODEL)
    _corpus(isolated_home, "seeded", TEXTS, INDEX_MODEL)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    out = search_tool.tool_search_corpora(["tiny", "seeded"], "caching", k=4)
    # `tiny` can't be checked, so it stays on the unloadable index model...
    assert f"`{INDEX_MODEL}`" in out and "tiny" in out
    # ...while `seeded`, probed on its own chunks, is searched.
    assert "could not be embedded with `" + INDEX_MODEL + "`" in out
    skipped = out.split("could not be embedded with")[1].split("\n")[0]
    assert "seeded" not in skipped


# --- startup check and /health ---------------------------------------------


def test_health_reports_no_query_model_when_unset(isolated_home: Path) -> None:
    _ready, detail = mcp.http_app._readiness()
    assert detail["query_model"] is None


def test_the_startup_check_settles_the_verdict_and_health_shows_it(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.mcp import server  # noqa: PLC0415
    from ietf_llm.singletons import groups as mirror  # noqa: PLC0415

    _seed(mirror.GROUPS_CORPUS, TEXTS)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    assert query_model.summary() == {"model": OVERRIDE, "checks": {}}
    server._check_query_model_at_startup()
    expected = {"model": OVERRIDE, "checks": {INDEX_MODEL: "accepted"}}
    assert query_model.summary() == expected
    _ready, detail = mcp.http_app._readiness()
    assert detail["query_model"] == expected


def test_the_startup_check_reports_a_refusal_and_a_failure(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no charter index, a local server checks against the RFC index."""
    from ietf_llm.mcp import server  # noqa: PLC0415

    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _OtherModel()
    server._check_query_model_at_startup()
    assert query_model.summary() == {"model": OVERRIDE, "checks": {INDEX_MODEL: "refused"}}
    query_model.reset_verdicts()
    embeddings._MODEL_CACHE[OVERRIDE] = _DownModel()
    server._check_query_model_at_startup()
    assert query_model.summary() == {"model": OVERRIDE, "checks": {INDEX_MODEL: "failed"}}


def test_a_cloud_replica_does_not_stage_the_rfc_index_at_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from ietf_llm.mcp import server  # noqa: PLC0415

    monkeypatch.setattr(
        server, "store_capabilities", lambda: SimpleNamespace(stages_versions=True)
    )
    assert server._startup_check_corpora() == ["_groups"]
    monkeypatch.setattr(
        server, "store_capabilities", lambda: SimpleNamespace(stages_versions=False)
    )
    assert server._startup_check_corpora() == ["_groups", "rfcs"]


def test_no_startup_check_without_the_setting(isolated_home: Path) -> None:
    from ietf_llm.mcp import server  # noqa: PLC0415

    before = {t.name for t in threading.enumerate()}
    server._check_query_model_async()
    assert "ietf-llm-query-model-check" not in {
        t.name for t in threading.enumerate()
    } - before


# --- second review: logging, time limits, replies, grouping, sample size ---


def test_a_verdict_reached_by_a_quiet_search_is_logged_at_the_server_level(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(query_model, "_log_verbosity", lambda: Verbosity.STATUS)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _OtherModel()
    rfc_text.tool_search_rfc_text("caching")
    err = capsys.readouterr().err
    assert "does not match" in err and "median cosine" in err


def test_without_a_registered_level_the_caller_decides(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _OtherModel()
    query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL, Verbosity.QUIET)
    assert "does not match" not in capsys.readouterr().err


def test_a_probe_over_its_time_budget_counts_as_failed(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(query_model, "_clock", lambda: now[0])

    class _Slow(_SameModel):
        def embed(self, text: str) -> List[float]:
            now[0] += query_model._PROBE_BUDGET_S / 2 + 1
            return super().embed(text)

    slow = _Slow()
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = slow
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL
    assert slow.calls == 2
    assert query_model.summary() == {"model": OVERRIDE, "checks": {INDEX_MODEL: "failed"}}


def test_a_search_stops_waiting_for_a_slow_probe(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query_model, "_WAIT_S", 0.05)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    lock = query_model._pair_lock((INDEX_MODEL, OVERRIDE))
    lock.acquire()
    try:
        start = time.monotonic()
        got = query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL)
        assert got == INDEX_MODEL
        assert time.monotonic() - start < 1.0
    finally:
        lock.release()
    # Nothing was decided on the waiter's behalf; the next search probes.
    assert query_model.summary() == {"model": OVERRIDE, "checks": {}}
    assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == OVERRIDE


def test_replies_say_the_stand_in_was_refused(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.singletons import groups as mirror  # noqa: PLC0415

    _seed(mirror.GROUPS_CORPUS, TEXTS)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _OtherModel()
    out = rfc_text.tool_search_rfc_text("caching")
    assert f"`IETF_LLM_QUERY_MODEL` (`{OVERRIDE}`) was checked" in out
    assert "refused" in out
    assert "refused" in search_tool.embed_failed_message(INDEX_MODEL)
    assert "refused" in groups_tool._fallback_note()


def test_replies_say_the_check_failed(
    rfcs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _DownModel()
    out = rfc_text.tool_search_rfc_text("caching")
    assert "could not finish" in out and f"`{OVERRIDE}`" in out


def test_no_note_before_any_check(rfcs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    assert query_model.stand_in_note(INDEX_MODEL) == ""


def test_search_corpora_keeps_prefixed_and_unprefixed_queries_apart(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bge index whose stand-in is an alias gets the bge instruction; an index
    built with the alias itself does not. Same model, different query vectors:
    not one comparable group."""
    bge = "sentence-transformers/BAAI/bge-small-en-v1.5"
    alias = "openai-embed/my-alias"
    _corpus(isolated_home, "seeded", TEXTS, bge)
    _corpus(isolated_home, "gathered", TEXTS, alias)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", alias)
    queries: List[str] = []

    class _Counting(_SameModel):
        def embed(self, text: str) -> List[float]:
            if text not in TEXTS:
                queries.append(text)
            return super().embed(text)

    embeddings._MODEL_CACHE[alias] = _Counting()
    out = search_tool.tool_search_corpora(["seeded", "gathered"], "caching", k=4)
    assert sorted(queries) == sorted(
        ["caching", embeddings.models.query_prefix(bge) + "caching"]
    )
    assert "NOT comparable" in out
    assert f"`{alias}` (with the query instruction)" in out
    assert f"`{alias}` (without the query instruction)" in out


def test_too_few_chunks_decide_nothing_and_warn_once(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    few = dict(list(TEXTS.items())[: query_model._MIN_PROBE_SAMPLES - 1])
    _seed(rfc_text.RFC_CORPUS, few)
    monkeypatch.setattr(query_model, "_log_verbosity", lambda: Verbosity.STATUS)
    monkeypatch.setenv("IETF_LLM_QUERY_MODEL", OVERRIDE)
    embeddings._MODEL_CACHE[OVERRIDE] = _SameModel()
    for _ in range(2):
        assert query_model.query_model_for(rfc_text.RFC_CORPUS, INDEX_MODEL) == INDEX_MODEL
    assert query_model.summary() == {"model": OVERRIDE, "checks": {}}
    assert capsys.readouterr().err.count("chunks to check it against") == 1

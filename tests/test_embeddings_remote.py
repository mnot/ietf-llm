"""Tests for the OpenAI-compatible remote embedding backend.

No network: requests.Session.post is stubbed (the backend reuses one
keep-alive session, so that — not the module-level requests.post — is the
seam). Verifies the embed / embed_multi surface, input-order preservation
when the server reorders, batching to the configured size, and 429 / 5xx
retry-then-succeed, plus that _load_openai_compat reads endpoint + header-map
config from the env and self-disables when the base URL is missing.
"""

from __future__ import annotations

import pytest
import requests

from ietf_llm.embeddings import oai_compat
from ietf_llm.embeddings import models
from ietf_llm.embeddings.models import (
    _OpenAICompatEmbeddingModel,
    _embed_device,
    _load_openai_compat,
)
from ietf_llm.log import Verbosity


class _FakeResp:
    def __init__(self, status, data=None, headers=None):
        self.status_code = status
        self._data = data if data is not None else []
        self.headers = headers or {}

    def json(self):
        return {"data": self._data}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def _echo(inputs, reverse=False):
    # One row per input; embedding[0] encodes input length so a test can
    # tell which vector came from which input.
    rows = [{"index": i, "embedding": [float(len(s)), 1.0]}
            for i, s in enumerate(inputs)]
    return list(reversed(rows)) if reverse else rows


def _model(**kw):
    opts = dict(batch_size=96, timeout=5.0, max_retries=3)
    opts.update(kw)
    return _OpenAICompatEmbeddingModel("m", "https://host/v1", {}, **opts)


def test_embed_single(monkeypatch):
    monkeypatch.setattr(requests.Session, "post",
                        lambda self, url, headers, json, timeout: _FakeResp(200, _echo(json["input"])))
    assert _model().embed("hello") == [5.0, 1.0]


def test_embed_multi_preserves_input_order(monkeypatch):
    # Server returns rows in reversed index order; backend must reorder.
    monkeypatch.setattr(requests.Session, "post",
                        lambda self, url, headers, json, timeout: _FakeResp(200, _echo(json["input"], reverse=True)))
    out = _model().embed_multi(["a", "bb", "ccc"])
    assert [v[0] for v in out] == [1.0, 2.0, 3.0]


def test_embed_multi_raises_on_short_response(monkeypatch):
    # A server returning fewer vectors than inputs would misalign every
    # chunk<->vector pair the caller zips; the backend must fail loudly.
    monkeypatch.setattr(requests.Session, "post",
                        lambda self, url, headers, json, timeout: _FakeResp(200, _echo(json["input"])[:-1]))
    with pytest.raises(ValueError):
        _model().embed_multi(["a", "bb", "ccc"])


def test_embed_multi_raises_on_duplicate_index(monkeypatch):
    # Two rows claiming the same index leave another input with no vector;
    # silently accepting it would shift the alignment.
    def dup(self, url, headers, json, timeout):
        rows = _echo(json["input"])
        rows[1]["index"] = 0
        return _FakeResp(200, rows)

    monkeypatch.setattr(requests.Session, "post", dup)
    with pytest.raises(ValueError):
        _model().embed_multi(["a", "bb", "ccc"])


@pytest.mark.parametrize(
    "bad",
    [[], [float("nan"), 1.0], [float("inf"), 1.0]],
    ids=["empty", "nan", "inf"],
)
def test_unusable_row_is_blanked_not_fatal(monkeypatch, bad):
    # An empty or non-finite row must not be stored, but must not fail the
    # batch either: the caller drops just that chunk.
    def odd_one_out(self, url, headers, json, timeout):
        rows = _echo(json["input"])
        rows[1]["embedding"] = bad
        return _FakeResp(200, rows)

    monkeypatch.setattr(requests.Session, "post", odd_one_out)
    out = _model().embed_multi(["a", "bb", "ccc"])
    assert out == [[1.0, 1.0], [], [3.0, 1.0]]


def test_query_embed_raises_on_unusable_vector(monkeypatch):
    def nan_row(self, url, headers, json, timeout):
        rows = _echo(json["input"])
        rows[0]["embedding"] = [float("nan"), 1.0]
        return _FakeResp(200, rows)

    monkeypatch.setattr(requests.Session, "post", nan_row)
    with pytest.raises(ValueError, match="empty or non-finite"):
        _model().embed("hello")


def test_embed_multi_batches_to_configured_size(monkeypatch):
    calls = []

    def fake(self, url, headers, json, timeout):
        calls.append(len(json["input"]))
        return _FakeResp(200, _echo(json["input"]))

    monkeypatch.setattr(requests.Session, "post", fake)
    out = _model(batch_size=2).embed_multi(["a", "b", "c", "d", "e"])
    assert calls == [2, 2, 1]
    assert len(out) == 5


def test_reuses_one_session_across_batches(monkeypatch):
    # Connection reuse is the point: every batch goes through the model's one
    # keep-alive session, not a fresh connection per call.
    sessions = []

    def fake(self, url, headers, json, timeout):
        sessions.append(self)
        return _FakeResp(200, _echo(json["input"]))

    monkeypatch.setattr(requests.Session, "post", fake)
    m = _model(batch_size=1)
    m.embed_multi(["a", "b", "c"])
    assert len(sessions) == 3
    assert all(s is m._session for s in sessions)


def test_url_model_id_and_header_map_sent(monkeypatch):
    seen = {}

    def fake(self, url, headers, json, timeout):
        seen.update(url=url, headers=headers, model=json["model"])
        return _FakeResp(200, _echo(json["input"]))

    monkeypatch.setattr(requests.Session, "post", fake)
    _OpenAICompatEmbeddingModel(
        "@cf/baai/bge-small-en-v1.5", "https://host/v1",
        {"Authorization": "Bearer tok", "cf-aig-authorization": "g"},
        batch_size=96, timeout=5.0, max_retries=0,
    ).embed("q")
    assert seen["url"] == "https://host/v1/embeddings"
    assert seen["model"] == "@cf/baai/bge-small-en-v1.5"
    assert seen["headers"]["Authorization"] == "Bearer tok"
    assert seen["headers"]["cf-aig-authorization"] == "g"


@pytest.mark.parametrize("status", [429, 503])
def test_retry_then_succeed(monkeypatch, status):
    monkeypatch.setattr(oai_compat.time, "sleep", lambda *a, **k: None)
    n = {"i": 0}

    def fake(self, url, headers, json, timeout):
        n["i"] += 1
        return _FakeResp(status) if n["i"] <= 2 else _FakeResp(200, _echo(json["input"]))

    monkeypatch.setattr(requests.Session, "post", fake)
    assert _model(max_retries=3).embed_multi(["hi"]) == [[2.0, 1.0]]
    assert n["i"] == 3


def test_query_embed_has_its_own_small_retry_budget(monkeypatch):
    # `embed` is the query path, with a caller waiting: one retry by default
    # however large the bulk budget is; `embed_multi` keeps the full budget.
    monkeypatch.setattr(oai_compat.time, "sleep", lambda *a, **k: None)
    n = {"i": 0}

    def fake(self, url, headers, json, timeout):
        n["i"] += 1
        return _FakeResp(503)

    monkeypatch.setattr(requests.Session, "post", fake)
    with pytest.raises(requests.HTTPError):
        _model(max_retries=3).embed("hi")
    assert n["i"] == 2
    n["i"] = 0
    with pytest.raises(requests.HTTPError):
        _model(max_retries=3).embed_multi(["hi"])
    assert n["i"] == 4
    n["i"] = 0
    with pytest.raises(requests.HTTPError):
        _model(max_retries=3, query_retries=0).embed("hi")
    assert n["i"] == 1


def test_query_retries_never_exceed_bulk_retries(monkeypatch):
    monkeypatch.setattr(oai_compat.time, "sleep", lambda *a, **k: None)
    n = {"i": 0}

    def fake(self, url, headers, json, timeout):
        n["i"] += 1
        return _FakeResp(503)

    monkeypatch.setattr(requests.Session, "post", fake)
    with pytest.raises(requests.HTTPError):
        _model(max_retries=0, query_retries=5).embed("hi")
    assert n["i"] == 1


def test_query_embed_does_not_wait_out_a_long_retry_after(monkeypatch):
    slept = []
    monkeypatch.setattr(oai_compat.time, "sleep", slept.append)
    n = {"i": 0}

    def fake(self, url, headers, json, timeout):
        n["i"] += 1
        return _FakeResp(429, headers={"Retry-After": "45"})

    monkeypatch.setattr(requests.Session, "post", fake)
    with pytest.raises(requests.HTTPError):
        _model(max_retries=3).embed("hi")
    # 45 s is over the 30 s query-path cap: fail at once, no sleep.
    assert (n["i"], slept) == (1, [])
    # The same header is within the bulk cap, so ingest waits it out.
    with pytest.raises(requests.HTTPError):
        _model(max_retries=1).embed_multi(["hi"])
    assert len(slept) == 1 and 45.0 <= slept[0] <= 46.0


def test_load_reads_query_retries_from_env(monkeypatch):
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    monkeypatch.setenv("IETF_LLM_EMBED_RETRIES", "5")
    monkeypatch.setenv("IETF_LLM_EMBED_QUERY_RETRIES", "2")
    m = _load_openai_compat("openai-embed/m", Verbosity.QUIET)
    assert (m._max_retries, m._query_retries) == (5, 2)
    monkeypatch.delenv("IETF_LLM_EMBED_QUERY_RETRIES")
    m = _load_openai_compat("openai-embed/m", Verbosity.QUIET)
    assert m._query_retries == 1


def test_retry_exhausted_raises(monkeypatch):
    monkeypatch.setattr(oai_compat.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(requests.Session, "post",
                        lambda self, url, headers, json, timeout: _FakeResp(500))
    with pytest.raises(requests.HTTPError):
        _model(max_retries=1).embed("hi")


def test_load_requires_base_url(monkeypatch):
    monkeypatch.delenv("IETF_LLM_EMBED_BASE_URL", raising=False)
    assert _load_openai_compat("openai-embed/m", Verbosity.QUIET) is None


def test_load_builds_from_env(monkeypatch):
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    monkeypatch.setenv("IETF_LLM_EMBED_TOKEN", "tok")
    monkeypatch.setenv("IETF_LLM_EMBED_HEADERS", '{"cf-aig-authorization": "g"}')
    m = _load_openai_compat("openai-embed/@cf/baai/bge-small-en-v1.5", Verbosity.QUIET)
    assert isinstance(m, _OpenAICompatEmbeddingModel)
    assert m._model_id == "@cf/baai/bge-small-en-v1.5"
    assert m._headers["Authorization"] == "Bearer tok"
    assert m._headers["cf-aig-authorization"] == "g"


def _pool_maxsize(model: _OpenAICompatEmbeddingModel) -> int:
    return model._session.get_adapter("https://host/v1")._pool_maxsize


def test_pool_tracks_concurrency(monkeypatch):
    # Raising the embed concurrency raises the session pool with it, so the
    # keep-alive connections don't run short of the fan-out.
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    monkeypatch.setenv("IETF_LLM_EMBED_CONCURRENCY", "32")
    assert _pool_maxsize(_load_openai_compat("openai-embed/m", Verbosity.QUIET)) == 32


def test_pool_never_below_default(monkeypatch):
    # A low (or serial) concurrency keeps requests' stock pool, so the
    # single-input query path is unaffected.
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    monkeypatch.setenv("IETF_LLM_EMBED_CONCURRENCY", "1")
    assert _pool_maxsize(_load_openai_compat("openai-embed/m", Verbosity.QUIET)) == 10


def test_load_bad_headers_json_ignored(monkeypatch):
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    monkeypatch.setenv("IETF_LLM_EMBED_HEADERS", "not-json")
    m = _load_openai_compat("openai-embed/m", Verbosity.QUIET)
    assert isinstance(m, _OpenAICompatEmbeddingModel)
    assert "Authorization" not in m._headers


# --- local embedding device selection (IETF_LLM_EMBED_DEVICE) ---------------


def test_embed_device_override_wins(monkeypatch):
    for want in ("cpu", "mps", "cuda"):
        monkeypatch.setenv("IETF_LLM_EMBED_DEVICE", want)
        assert _embed_device() == want


def test_embed_device_override_normalised(monkeypatch):
    monkeypatch.setenv("IETF_LLM_EMBED_DEVICE", "  MPS ")
    assert _embed_device() == "mps"


def test_embed_device_defaults_to_cpu_without_cuda(monkeypatch):
    # Torch-free: the cuda probe is stubbed, so no torch import happens. The
    # default deliberately avoids MPS (fragmentation); see _embed_device.
    monkeypatch.delenv("IETF_LLM_EMBED_DEVICE", raising=False)
    monkeypatch.setattr(models, "_cuda_available", lambda: False)
    assert _embed_device() == "cpu"


def test_embed_device_prefers_cuda_when_present(monkeypatch):
    monkeypatch.delenv("IETF_LLM_EMBED_DEVICE", raising=False)
    monkeypatch.setattr(models, "_cuda_available", lambda: True)
    assert _embed_device() == "cuda"


def test_embed_device_accepts_indexed_form(monkeypatch):
    monkeypatch.setenv("IETF_LLM_EMBED_DEVICE", "cuda:1")
    assert _embed_device() == "cuda:1"


def test_embed_device_unknown_falls_back(monkeypatch):
    # A typo like `gpu` is dropped to the default rather than handed to torch
    # to fail with a raw error.
    monkeypatch.setenv("IETF_LLM_EMBED_DEVICE", "gpu")
    monkeypatch.setattr(models, "_cuda_available", lambda: False)
    assert _embed_device() == "cpu"


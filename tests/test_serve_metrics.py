"""Serve-side RED metrics and the GET /metrics scrape route (issue #40).

Covers the in-memory registry (per-tool RED + embed backend), the
Prometheus text exposition (histogram cumulativity, error counters,
label escaping), the two instrumented chokepoints (`offload_tool` and the
remote `_embed_batch`) actually recording, and that the route emits the
metric families plus a per-corpus freshness gauge derived from the
last-gathered sentinels.
"""

from __future__ import annotations
from ietf_llm import mcp

import asyncio
import os
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ietf_llm import serve_metrics
from ietf_llm.embeddings import oai_compat
from ietf_llm.embeddings.models import _OpenAICompatEmbeddingModel
from ietf_llm.paths import get_cache_dir


@pytest.fixture(autouse=True)
def _reset_metrics():
    # The registry is process-global; isolate every test from the others.
    serve_metrics.reset()
    yield
    serve_metrics.reset()


class _FakeServer:
    def streamable_http_app(self, **_kwargs: Any) -> Any:
        return Starlette(routes=[])


def _seed_corpus(wg: str, sentinel: str | None) -> None:
    base = os.path.join(get_cache_dir(), wg)
    os.makedirs(os.path.join(base, "files"), exist_ok=True)
    if sentinel is not None:
        path = os.path.join(base, "last-gathered")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(sentinel)


def _metric_value(body: str, line_prefix: str) -> float:
    for line in body.splitlines():
        if line.startswith(line_prefix) and not line.startswith("#"):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"no metric line starting {line_prefix!r}")


# --- registry + exposition --------------------------------------------------


def test_render_empty_has_families_but_no_series():
    body = serve_metrics.render()
    assert "# TYPE ietf_llm_tool_requests_total counter" in body
    assert "# TYPE ietf_llm_embed_latency_seconds histogram" in body
    # No tool recorded => no per-tool series line.
    assert "ietf_llm_tool_requests_total{" not in body
    # Embed counters always present (single series, no label).
    assert "ietf_llm_embed_requests_total 0" in body


def test_record_tool_counts_requests_and_errors():
    serve_metrics.record_tool("overview", 0.2, error=False)
    serve_metrics.record_tool("overview", 0.3, error=True)
    serve_metrics.record_tool("search_corpus", 1.0, error=False)
    body = serve_metrics.render()
    assert _metric_value(body, 'ietf_llm_tool_requests_total{tool="overview"}') == 2
    assert _metric_value(body, 'ietf_llm_tool_errors_total{tool="overview"}') == 1
    assert _metric_value(
        body, 'ietf_llm_tool_errors_total{tool="search_corpus"}'
    ) == 0
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_count{tool="overview"}'
    ) == 2
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_sum{tool="overview"}'
    ) == pytest.approx(0.5)


def test_timeout_counts_as_error_and_timeout():
    serve_metrics.record_tool("search_corpus", 0.1, error=False)
    serve_metrics.record_tool("search_corpus", 99.0, error=True, timeout=True)
    serve_metrics.record_tool("search_corpus", 0.2, error=True)  # plain exception
    body = serve_metrics.render()
    # Two failures total (one timeout, one exception); one of them a timeout.
    assert _metric_value(
        body, 'ietf_llm_tool_errors_total{tool="search_corpus"}'
    ) == 2
    assert _metric_value(
        body, 'ietf_llm_tool_timeouts_total{tool="search_corpus"}'
    ) == 1


def test_histogram_buckets_are_cumulative():
    # 0.2 lands in le="0.25"+; 3.0 lands in le="5"+; both in +Inf.
    serve_metrics.record_tool("t", 0.2, error=False)
    serve_metrics.record_tool("t", 3.0, error=False)
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="t",le="0.1"}'
    ) == 0
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="t",le="0.25"}'
    ) == 1
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="t",le="5"}'
    ) == 2
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="t",le="+Inf"}'
    ) == 2


def test_histogram_buckets_reach_the_tool_deadline():
    # A near-deadline call (default IETF_LLM_TOOL_TIMEOUT is 120s) must land
    # in a real bucket, not collapse into +Inf — so the 60/120 bounds exist
    # and a 90s observation sits above le="60" but at/below le="120".
    serve_metrics.record_tool("slow", 90.0, error=False)
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="slow",le="60"}'
    ) == 0
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="slow",le="120"}'
    ) == 1
    assert _metric_value(
        body, 'ietf_llm_tool_latency_seconds_bucket{tool="slow",le="+Inf"}'
    ) == 1


def test_embed_metrics_recorded():
    serve_metrics.record_embed(0.05, error=False)
    serve_metrics.record_embed(0.5, error=True)
    body = serve_metrics.render()
    assert _metric_value(body, "ietf_llm_embed_requests_total") == 2
    assert _metric_value(body, "ietf_llm_embed_errors_total") == 1
    assert _metric_value(body, "ietf_llm_embed_latency_seconds_count") == 2


def test_label_value_escaping():
    serve_metrics.record_tool('weird"name', 0.1, error=False)
    body = serve_metrics.render()
    assert 'tool="weird\\"name"' in body


def test_freshness_gauge_emitted_for_passed_ages():
    body = serve_metrics.render([("tls", 3600), ("httpbis", 10)])
    assert _metric_value(
        body, 'ietf_llm_corpus_last_gathered_age_seconds{corpus="tls"}'
    ) == 3600
    assert _metric_value(
        body, 'ietf_llm_corpus_last_gathered_age_seconds{corpus="httpbis"}'
    ) == 10


def test_timed_store_records_success_and_error():
    assert serve_metrics.timed_store("resolve_current", lambda: "v1") == "v1"
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_store_requests_total{op="resolve_current"}'
    ) == 1
    assert _metric_value(
        body, 'ietf_llm_store_errors_total{op="resolve_current"}'
    ) == 0

    def boom():
        raise RuntimeError("object store down")

    with pytest.raises(RuntimeError):
        serve_metrics.timed_store("local_cache_dir", boom)
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_store_errors_total{op="local_cache_dir"}'
    ) == 1
    assert _metric_value(
        body, 'ietf_llm_store_latency_seconds_count{op="local_cache_dir"}'
    ) == 1


def test_serve_boundary_records_store_op(isolated_home):
    # Going through the serve read boundary records the store op it invoked.
    _seed_corpus("tls", "2025-01-01T00:00:00Z")
    assert "tls" in mcp.guards.list_wgs()
    assert mcp.guards.corpus_exists("tls")
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_store_requests_total{op="list_corpora"}'
    ) == 1
    assert _metric_value(
        body, 'ietf_llm_store_requests_total{op="corpus_exists"}'
    ) == 1


def test_build_info_emitted_only_when_version_passed():
    assert "ietf_llm_build_info" not in serve_metrics.render()
    body = serve_metrics.render(version="9.9.9")
    assert 'ietf_llm_build_info{version="9.9.9"} 1' in body


def test_inflight_gauge_tracks_adjustments():
    assert _metric_value(serve_metrics.render(), "ietf_llm_inflight_requests") == 0
    serve_metrics.adjust_inflight(1)
    serve_metrics.adjust_inflight(1)
    assert _metric_value(serve_metrics.render(), "ietf_llm_inflight_requests") == 2
    serve_metrics.adjust_inflight(-1)
    assert _metric_value(serve_metrics.render(), "ietf_llm_inflight_requests") == 1


def test_gather_lifecycle_metrics():
    # Nothing yet: gauge 0, no terminal series.
    body = serve_metrics.render()
    assert _metric_value(body, "ietf_llm_gathers_inflight") == 0
    assert _metric_value(body, "ietf_llm_gathers_started_total") == 0

    serve_metrics.record_gather_started()
    serve_metrics.record_gather_started()
    body = serve_metrics.render()
    assert _metric_value(body, "ietf_llm_gathers_inflight") == 2
    assert _metric_value(body, "ietf_llm_gathers_started_total") == 2

    serve_metrics.record_gather_finished("done", 42.0)
    serve_metrics.record_gather_finished("failed", 5.0)
    body = serve_metrics.render()
    # Both finished: gauge back to 0, one of each outcome recorded.
    assert _metric_value(body, "ietf_llm_gathers_inflight") == 0
    assert _metric_value(body, 'ietf_llm_gathers_total{state="done"}') == 1
    assert _metric_value(body, 'ietf_llm_gathers_total{state="failed"}') == 1
    assert _metric_value(body, "ietf_llm_gather_duration_seconds_count") == 2
    assert _metric_value(
        body, "ietf_llm_gather_duration_seconds_sum"
    ) == pytest.approx(47.0)


def test_gather_duration_uses_coarse_buckets():
    # A 20-minute gather must land in a real bucket, not +Inf — the per-call
    # buckets (max 120s) would pin every gather there.
    serve_metrics.record_gather_finished("done", 1200.0)
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_gather_duration_seconds_bucket{le="600"}'
    ) == 0
    assert _metric_value(
        body, 'ietf_llm_gather_duration_seconds_bucket{le="1200"}'
    ) == 1


# --- chokepoint wiring ------------------------------------------------------


def test_offload_records_tool_metric():
    def my_tool() -> str:
        return "ok"

    result = asyncio.run(mcp.offload.offload_tool(my_tool))
    assert result == "ok"
    body = serve_metrics.render()
    assert _metric_value(
        body, 'ietf_llm_tool_requests_total{tool="my_tool"}'
    ) == 1
    assert _metric_value(body, 'ietf_llm_tool_errors_total{tool="my_tool"}') == 0
    # The in-flight gauge is balanced back to zero once the call returns.
    assert _metric_value(body, "ietf_llm_inflight_requests") == 0


def test_offload_records_error_on_raise():
    def boom() -> str:
        raise ValueError("nope")

    with pytest.raises(ValueError):
        asyncio.run(mcp.offload.offload_tool(boom))
    body = serve_metrics.render()
    assert _metric_value(body, 'ietf_llm_tool_errors_total{tool="boom"}') == 1


def test_offload_records_timeout_as_timeout_and_error(monkeypatch):
    import time as _time

    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "0.05")

    def slow() -> str:
        _time.sleep(0.5)
        return "too late"

    result = asyncio.run(mcp.offload.offload_tool(slow))
    assert "timed out" in result.lower()
    body = serve_metrics.render()
    assert _metric_value(body, 'ietf_llm_tool_errors_total{tool="slow"}') == 1
    assert _metric_value(body, 'ietf_llm_tool_timeouts_total{tool="slow"}') == 1


def test_offload_exception_is_error_but_not_timeout():
    def boom() -> str:
        raise ValueError("nope")

    with pytest.raises(ValueError):
        asyncio.run(mcp.offload.offload_tool(boom))
    body = serve_metrics.render()
    assert _metric_value(body, 'ietf_llm_tool_errors_total{tool="boom"}') == 1
    assert _metric_value(body, 'ietf_llm_tool_timeouts_total{tool="boom"}') == 0


def _model() -> _OpenAICompatEmbeddingModel:
    return _OpenAICompatEmbeddingModel(
        "m", "https://host/v1", {}, batch_size=96, timeout=5.0, max_retries=0
    )


def test_embed_batch_records_success(monkeypatch):
    monkeypatch.setattr(
        oai_compat,
        "post_json_with_retry",
        lambda *a, **k: {"data": [{"index": 0, "embedding": [1.0]}]},
    )
    _model().embed("hi")
    body = serve_metrics.render()
    assert _metric_value(body, "ietf_llm_embed_requests_total") == 1
    assert _metric_value(body, "ietf_llm_embed_errors_total") == 0


def test_embed_batch_records_error(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(oai_compat, "post_json_with_retry", boom)
    with pytest.raises(RuntimeError):
        _model().embed("hi")
    body = serve_metrics.render()
    assert _metric_value(body, "ietf_llm_embed_requests_total") == 1
    assert _metric_value(body, "ietf_llm_embed_errors_total") == 1


# --- the /metrics route -----------------------------------------------------


def test_metrics_route_content_type_and_families(isolated_home):
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert "version=0.0.4" in resp.headers["content-type"]
    assert "ietf_llm_tool_latency_seconds" in resp.text
    assert "ietf_llm_embed_requests_total" in resp.text
    # The route passes the package version through, so build_info is present.
    assert "ietf_llm_build_info{version=" in resp.text
    assert "ietf_llm_inflight_requests" in resp.text


def test_metrics_route_freshness_gauge(isolated_home):
    _seed_corpus("tls", "2025-01-01T00:00:00Z")
    _seed_corpus("quic", None)  # counts as a corpus but no sentinel
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    body = client.get("/metrics").text
    assert (
        'ietf_llm_corpus_last_gathered_age_seconds{corpus="tls"}' in body
    )
    # Untracked corpus is omitted from the gauge.
    assert "corpus=\"quic\"" not in body

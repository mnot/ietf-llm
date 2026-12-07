"""R18: health/readiness endpoint. A GET /health route reports readiness
(index dir mounted + usable) with no upstream embed call, so a fronting
load balancer / orchestrator can probe the container.
"""

from __future__ import annotations
from ietf_llm import mcp

import asyncio
import os
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ietf_llm import __version__, serve_metrics
from ietf_llm.paths import get_cache_dir
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore


def _seed_corpus(home: Any, wg: str, sentinel: str | None) -> None:
    """Materialise a corpus under the sandbox cache: a `files/` dir (what
    `_list_wgs` keys on) and, when given, a `last-gathered` sentinel."""
    base = os.path.join(get_cache_dir(), wg)
    os.makedirs(os.path.join(base, "files"), exist_ok=True)
    if sentinel is not None:
        with open(os.path.join(base, "last-gathered"), "w", encoding="utf-8") as fh:
            fh.write(sentinel)


class _FakeServer:
    """streamable_http_app() returns a plain Starlette app, so /health can
    be exercised without the real MCP session-manager lifespan."""

    def streamable_http_app(self, **_kwargs: Any) -> Any:
        return Starlette(routes=[])


def test_readiness_ready(isolated_home):
    ready, detail = mcp.http_app._readiness()
    assert ready is True
    assert detail["index_dir_usable"] is True
    assert "embed_endpoint_configured" in detail


def test_readiness_not_ready_when_index_dir_missing(monkeypatch):
    monkeypatch.setattr(mcp.http_app, "get_index_dir", lambda: "/no/such/dir/xyzzy")
    ready, detail = mcp.http_app._readiness()
    assert ready is False
    assert detail["index_dir_usable"] is False


def test_readiness_reports_remote_endpoint(monkeypatch, isolated_home):
    monkeypatch.setenv("IETF_LLM_EMBED_BASE_URL", "https://host/v1")
    _, detail = mcp.http_app._readiness()
    assert detail["embed_endpoint_configured"] is True


def test_health_route_ok(isolated_home):
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_health_route_unavailable(monkeypatch):
    monkeypatch.setattr(mcp.http_app, "get_index_dir", lambda: "/no/such/dir/xyzzy")
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"


def test_readiness_reports_version(isolated_home):
    _, detail = mcp.http_app._readiness()
    assert detail["version"] == __version__


def test_corpora_freshness_empty(isolated_home):
    summary = mcp.http_app._corpora_freshness()
    assert summary == {"count": 0, "tracked": 0, "oldest": None, "newest": None}


def test_corpora_freshness_summary(isolated_home):
    # Two tracked corpora at different ages, plus one with no sentinel:
    # it counts but is not tracked, and never becomes oldest/newest.
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    _seed_corpus(isolated_home, "httpbis", "2026-01-01T00:00:00Z")
    _seed_corpus(isolated_home, "quic", None)

    summary = mcp.http_app._corpora_freshness()
    assert summary["count"] == 3
    assert summary["tracked"] == 2
    assert summary["oldest"]["corpus"] == "tls"
    assert summary["newest"]["corpus"] == "httpbis"
    # Earlier gather => larger age; both are real, positive second counts.
    assert summary["oldest"]["age_seconds"] > summary["newest"]["age_seconds"] > 0
    assert summary["oldest"]["last_gathered"] == "2025-01-01T00:00:00Z"


def test_readiness_reports_gathers_inflight(isolated_home):
    serve_metrics.reset()
    _, detail = mcp.http_app._readiness()
    assert detail["gathers_inflight"] == 0
    serve_metrics.record_gather_started()
    try:
        _, detail = mcp.http_app._readiness()
        assert detail["gathers_inflight"] == 1
    finally:
        serve_metrics.reset()


def test_health_route_includes_gathers_inflight(isolated_home):
    serve_metrics.reset()
    serve_metrics.record_gather_started()
    try:
        body = TestClient(mcp.http_app._http_app(_FakeServer())).get("/health").json()
        assert body["gathers_inflight"] == 1
    finally:
        serve_metrics.reset()


def test_health_route_includes_freshness(isolated_home):
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    body = client.get("/health").json()
    assert body["version"] == __version__
    assert body["corpora"]["count"] == 1
    assert body["corpora"]["oldest"]["corpus"] == "tls"


# --- R18 on the cloud backend: freshness must never trigger a blob fetch ---


def test_corpora_freshness_never_materialises_on_cloud_backend(
    tmp_path, monkeypatch
):
    """`/health` and `/metrics` read `last-gathered` for every cached corpus
    (R18: no upstream call). On the cloud backend, resolving that sentinel
    through the wrong accessor (`local_corpus_dir`, which materialises a
    version's full blob set onto scratch on a miss) would turn a readiness
    probe into a per-corpus S3 download. This locks the fix: a published-but-
    unstaged corpus is still tracked (its time comes from the pointer's
    version token), and — the actual regression guard — nothing lands on
    local scratch as a side effect of asking."""
    from ietf_llm.store.blobs import FileBlobStore
    from ietf_llm.store.cloud import CloudCorpusStore
    from ietf_llm.store.control import KvControlPlane
    from ietf_llm.store.kv import InMemoryKvStore

    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    scratch = tmp_path / "scratch"
    store = CloudCorpusStore(control, blobs, str(scratch))

    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "charter.txt").write_text("hi")
    (ws / "last-gathered").write_text("2026-06-04T00:00:00Z")
    store.publish("tls", str(ws), version="20260604T000000Z-aaaaaaaa")
    assert not scratch.exists()  # publish uploads; it never stages locally

    monkeypatch.setattr(mcp.guards, "get_corpus_store", lambda: store)
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: store)

    summary = mcp.http_app._corpora_freshness()
    assert summary["count"] == 1
    assert summary["tracked"] == 1  # read from the pointer, not a staged sentinel
    # The regression this guards against: no fetch happened just to answer.
    assert not scratch.exists()


# --- the probes block on store reads (S3 on the cloud backend): off the loop ---


def _runs_on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_health_runs_readiness_off_the_event_loop(isolated_home, monkeypatch):
    seen: list[bool] = []
    real = mcp.http_app._readiness

    def _spy() -> Any:
        seen.append(_runs_on_loop())
        return real()

    monkeypatch.setattr(mcp.http_app, "_readiness", _spy)
    TestClient(mcp.http_app._http_app(_FakeServer())).get("/health")
    assert seen == [False]


def test_metrics_reads_corpus_ages_off_the_event_loop(isolated_home, monkeypatch):
    seen: list[bool] = []
    real = mcp.http_app._corpus_ages

    def _spy() -> Any:
        seen.append(_runs_on_loop())
        return real()

    monkeypatch.setattr(mcp.http_app, "_corpus_ages", _spy)
    resp = TestClient(mcp.http_app._http_app(_FakeServer())).get("/metrics")
    assert resp.status_code == 200
    assert seen == [False]


def test_health_body_does_not_disclose_the_index_path(isolated_home):
    body = TestClient(mcp.http_app._http_app(_FakeServer())).get("/health").json()
    assert "index_dir" not in body
    assert body["index_dir_usable"] is True


def test_freshness_sweep_is_shared_between_probes(isolated_home, monkeypatch):
    """/health and /metrics both sweep; one sweep serves them for a few
    seconds rather than listing the store on every probe."""
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    calls: list[int] = []
    real = mcp.http_app._list_wgs

    def _counting() -> Any:
        calls.append(1)
        return real()

    monkeypatch.setattr(mcp.http_app, "_list_wgs", _counting)
    mcp.http_app._corpora_freshness()
    mcp.http_app._corpora_freshness()
    assert [name for name, _ in mcp.http_app._corpus_ages()] == ["tls"]
    assert len(calls) == 1


def test_freshness_sweep_refreshes_after_the_ttl(isolated_home, monkeypatch):
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    assert mcp.http_app._corpora_freshness()["count"] == 1
    _seed_corpus(isolated_home, "quic", "2025-01-01T00:00:00Z")
    assert mcp.http_app._corpora_freshness()["count"] == 1  # still cached
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)
    assert mcp.http_app._corpora_freshness()["count"] == 2


# --- a stalled or failing store must not queue probes behind it ---


def test_probe_serves_the_stale_sweep_while_a_refresh_is_in_flight(
    isolated_home, monkeypatch
):
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    assert mcp.http_app._corpora_freshness()["count"] == 1
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)  # force a refresh
    entered, release = threading.Event(), threading.Event()
    real = mcp.http_app._list_wgs

    def _blocked() -> Any:
        entered.set()
        release.wait(5)
        return real()

    monkeypatch.setattr(mcp.http_app, "_list_wgs", _blocked)
    refresher = threading.Thread(target=mcp.http_app._corpus_ages)
    refresher.start()
    try:
        assert entered.wait(5)
        started = time.monotonic()
        assert [name for name, _ in mcp.http_app._corpus_ages()] == ["tls"]
        assert time.monotonic() - started < 1.0  # did not wait for the refresh
    finally:
        release.set()
        refresher.join(5)


def test_a_failed_sweep_is_remembered_not_rerun_by_each_probe(
    isolated_home, monkeypatch
):
    calls: list[int] = []

    def _failing() -> Any:
        calls.append(1)
        raise RuntimeError("store down")

    monkeypatch.setattr(mcp.http_app, "_list_wgs", _failing)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="store down"):
            mcp.http_app._corpus_ages()
    assert len(calls) == 1
    # Once the failure is forgotten the store is asked again.
    monkeypatch.setattr(mcp.http_app, "_SWEEP_FAILURE_TTL", 0.0)
    with pytest.raises(RuntimeError):
        mcp.http_app._corpus_ages()
    assert len(calls) == 2


def test_a_failed_refresh_serves_the_previous_sweep(isolated_home, monkeypatch):
    _seed_corpus(isolated_home, "tls", "2025-01-01T00:00:00Z")
    assert mcp.http_app._corpora_freshness()["count"] == 1
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)

    def _failing() -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(mcp.http_app, "_list_wgs", _failing)
    assert mcp.http_app._corpora_freshness()["count"] == 1


def test_probes_use_their_own_limiter(isolated_home, monkeypatch):
    seen: list[Any] = []
    real = mcp.http_app.anyio.to_thread.run_sync

    async def _spy(fn: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("limiter"))
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(mcp.http_app.anyio.to_thread, "run_sync", _spy)
    client = TestClient(mcp.http_app._http_app(_FakeServer()))
    client.get("/health")
    client.get("/metrics")
    assert len(seen) == 2
    assert all(
        limiter is not None and limiter.total_tokens == mcp.http_app._PROBE_SLOTS
        for limiter in seen
    )


# --- cloud: freshness from the pointer, readiness from the store (#413) ---


class _FailingKv(InMemoryKvStore):
    """An `InMemoryKvStore` whose reads can be switched to raise, as a revoked
    credential or an unreachable bucket would."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.gets: list[str] = []

    def get(self, key: str) -> Any:
        if self.down:
            raise RuntimeError("endpoint unreachable")
        self.gets.append(key)
        return super().get(key)

    def list_children(self, prefix: str) -> Any:
        if self.down:
            raise RuntimeError("endpoint unreachable")
        return super().list_children(prefix)


_V_OLD = "20250101T000000Z-aaaaaaaa"
_V_NEW = "20260101T000000Z-bbbbbbbb"


def _cloud_replica(
    tmp_path: Any, monkeypatch: Any, published: "dict[str, str]"
) -> _FailingKv:
    """A cold replica (empty scratch, empty resolve cache) of a bucket holding
    `published` corpora, installed as the process's store."""
    kv = _FailingKv()
    blobs = FileBlobStore(str(tmp_path / "bucket"))
    publisher = CloudCorpusStore(KvControlPlane(kv), blobs, str(tmp_path / "pub"))
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True, exist_ok=True)
    (ws / "files" / "charter.txt").write_text("hi")
    for name, version in published.items():
        publisher.publish(name, str(ws), version=version)
    store = CloudCorpusStore(KvControlPlane(kv), blobs, str(tmp_path / "scratch"))
    monkeypatch.setattr(mcp.guards, "get_corpus_store", lambda: store)
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: store)
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(tmp_path / "scratch"))
    mcp.http_app._reset_sweep_cache()
    kv.gets.clear()
    return kv


def test_cloud_freshness_is_reported_on_a_cold_replica(
    isolated_home, tmp_path, monkeypatch
):
    _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW, "quic": _V_OLD})
    summary = mcp.http_app._corpora_freshness()
    assert summary["count"] == 2
    assert summary["tracked"] == 2
    assert summary["oldest"]["corpus"] == "quic"
    assert summary["oldest"]["last_gathered"] == "2025-01-01T00:00:00Z"
    assert summary["newest"]["corpus"] == "tls"
    assert sorted(name for name, _ in mcp.http_app._corpus_ages()) == ["quic", "tls"]
    assert not (tmp_path / "scratch").exists()


def test_cloud_sweep_costs_no_gets_once_the_pointers_are_known(
    isolated_home, tmp_path, monkeypatch
):
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW, "quic": _V_OLD})
    mcp.http_app._corpora_freshness()
    assert len(kv.gets) == 2  # the first sweep reads each pointer once
    kv.gets.clear()
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)
    assert mcp.http_app._corpora_freshness()["tracked"] == 2
    assert kv.gets == []


def test_health_reports_an_unreachable_store_without_failing_readiness(
    isolated_home, tmp_path, monkeypatch
):
    """/health is also the container health check: a bucket outage must not
    recycle replicas that can still serve what they have staged."""
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    kv.down = True
    resp = TestClient(mcp.http_app._http_app(_FakeServer())).get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["store"] == "unreachable"
    assert body["index_probe"] == "skipped"
    assert "RuntimeError" not in resp.text  # the error text stays in the log


def test_a_store_outage_is_logged_once(isolated_home, tmp_path, monkeypatch):
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    kv.down = True
    logged: list[str] = []
    # The sweep record read logs its own failure, with its own once-only state.
    monkeypatch.setattr(
        mcp.http_app, "log",
        lambda msg, **_kw: None if msg.startswith("sweep record") else logged.append(msg),
    )
    monkeypatch.setattr(mcp.http_app, "_SWEEP_FAILURE_TTL", 0.0)
    for _ in range(3):
        mcp.http_app._readiness()
    assert len(logged) == 1
    kv.down = False
    mcp.http_app._readiness()
    kv.down = True
    mcp.http_app._readiness()
    assert len(logged) == 2


def test_metrics_survives_an_unreachable_store(isolated_home, tmp_path, monkeypatch):
    serve_metrics.reset()
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    kv.down = True
    resp = TestClient(mcp.http_app._http_app(_FakeServer())).get("/metrics")
    assert resp.status_code == 200
    assert "ietf_llm_corpus_last_gathered_age_seconds{" not in resp.text
    assert 'ietf_llm_store_errors_total{op="list_corpora"} 1' in resp.text
    serve_metrics.reset()


def test_cloud_readiness_reads_a_pointer(isolated_home, tmp_path, monkeypatch):
    _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    ready, detail = mcp.http_app._readiness()
    assert ready is True
    assert detail["index_probe"] == "ok"
    assert detail["index_dir_usable"] is True


def test_cloud_readiness_with_no_corpora_is_ready(isolated_home, tmp_path, monkeypatch):
    _cloud_replica(tmp_path, monkeypatch, {})
    ready, detail = mcp.http_app._readiness()
    assert ready is True
    assert detail["index_probe"] == "no-corpora"


def test_cloud_readiness_goes_red_when_the_pointer_read_fails(
    isolated_home, tmp_path, monkeypatch
):
    """A credential revoked after the first sweep: the failed refresh is served
    from the previous sweep, so the pointer read is what has to notice."""
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    assert mcp.http_app._readiness()[0] is True
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)
    kv.down = True
    ready, detail = mcp.http_app._readiness()
    assert ready is False
    assert detail["index_probe"] == "failed"


def test_cloud_readiness_reports_free_scratch_space_without_judging_it(
    isolated_home, tmp_path, monkeypatch
):
    _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    monkeypatch.setattr(
        mcp.http_app.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10, used=9, free=1),
    )
    ready, detail = mcp.http_app._readiness()
    assert ready is True
    assert detail["scratch_free_bytes"] == 1


def test_cloud_readiness_probes_the_store_when_no_version_token_parses(
    isolated_home, tmp_path, monkeypatch
):
    kv = _cloud_replica(tmp_path, monkeypatch, {"tls": "v1"})
    ready, detail = mcp.http_app._readiness()
    assert ready is True
    assert detail["corpora"]["tracked"] == 0
    assert detail["index_probe"] == "ok"
    monkeypatch.setattr(mcp.http_app, "_SWEEP_TTL", 0.0)
    kv.down = True
    ready, detail = mcp.http_app._readiness()
    assert ready is False
    assert detail["index_probe"] == "failed"


def test_cloud_readiness_goes_red_when_scratch_is_not_writable(
    isolated_home, tmp_path, monkeypatch
):
    _cloud_replica(tmp_path, monkeypatch, {"tls": _V_NEW})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    scratch.chmod(0o500)
    try:
        ready, detail = mcp.http_app._readiness()
    finally:
        scratch.chmod(0o700)
    assert ready is False
    assert detail["index_dir_usable"] is False

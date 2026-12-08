"""The control plane's calls end within a bounded time on a bucket that accepts
connections and never answers (issue #498). The stores are built the way a
cloud process builds them, against a local socket that holds every connection
open; the control client's timeouts are shortened and botocore's retry backoff
removed, so each path should fail in well under a second, and the test's own
bound catches one that hangs."""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, List

import pytest

from botocore.retries.standard import ExponentialBackoff

from ietf_llm.gather import lifecycle
from ietf_llm.store import s3
from ietf_llm.store.cloud import CloudCorpusStore, build_cloud_stores

#: Three attempts at 0.1s each; a heartbeat beat makes two such calls. Room for
#: a loaded runner, but short of the 9s the production timeouts would take.
_BOUND_S = 5.0


@pytest.fixture
def silent_endpoint() -> Iterator[str]:
    held: List[socket.socket] = []
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(64)

    def accept() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            held.append(conn)

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()
    for conn in held:
        conn.close()


@pytest.fixture
def store(silent_endpoint: str, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> CloudCorpusStore:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://silent/p")
    monkeypatch.setenv("IETF_LLM_STORE_ENDPOINT_URL", silent_endpoint)
    monkeypatch.setattr(s3, "CONTROL_CONNECT_TIMEOUT_S", 0.1, raising=False)
    monkeypatch.setattr(s3, "CONTROL_READ_TIMEOUT_S", 0.1, raising=False)
    # The backoff is a random sleep of up to 1s, then 2s, between attempts
    # (botocore's default base), which would be most of each test's time.
    monkeypatch.setattr(ExponentialBackoff, "delay_amount", lambda self, context: 0.0)
    corpus = build_cloud_stores().corpus
    assert isinstance(corpus, CloudCorpusStore)
    return corpus


def _ends_in_time(fn: Callable[[], Any]) -> Any:
    """Run `fn` on a daemon thread and return what it returned or raised, failing
    if it is still running after `_BOUND_S`."""
    outcome: List[Any] = []

    def run() -> None:
        try:
            outcome.append(fn())
        except Exception as err:  # noqa: BLE001
            outcome.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_BOUND_S)
    assert not thread.is_alive(), f"still waiting on the store after {_BOUND_S}s"
    return outcome[0]


_PATHS = {
    "acquire_lease": lambda st: st.acquire_lease("tls", "A", 3600.0),
    "renew_lease": lambda st: st.renew_lease("tls", "A", 3600.0),
    "confirm_lease": lambda st: st._control.confirm_lease("tls", "A"),
    "release_lease": lambda st: st.release_lease("tls", "A"),
    "resolve_current": lambda st: st.resolve_current("tls"),
    "acquire_gather_slot": lambda st: st.acquire_gather_slot("A:tls", "tls", 3600.0, 4),
    "renew_gather_slot": lambda st: st.renew_gather_slot("A:tls", 3600.0),
    "release_gather_slot": lambda st: st.release_gather_slot("A:tls"),
}


@pytest.mark.parametrize("path", sorted(_PATHS))
def test_a_control_call_on_a_silent_bucket_fails_in_bounded_time(store: CloudCorpusStore, path: str) -> None:
    # An error, never a False/None: a silent store must not read as a lost lease
    # or a lost compare-and-swap.
    assert isinstance(_ends_in_time(lambda: _PATHS[path](store)), Exception)


def test_a_heartbeat_on_a_silent_bucket_counts_a_failure_in_bounded_time(store: CloudCorpusStore) -> None:
    watch = lifecycle.LeaseWatch("tls")

    def beat() -> None:
        watch.renew(store, "A")
        lifecycle.renew_slot(store, "A:tls")

    _ends_in_time(beat)
    assert not watch.lost.is_set()


def test_readiness_reports_a_silent_bucket_in_bounded_time(store: CloudCorpusStore) -> None:
    from ietf_llm.mcp import http_app

    assert _ends_in_time(lambda: http_app._cloud_probe("tls")) == "failed"


def test_the_blob_plane_and_bulk_keys_keep_the_long_timeouts(store: CloudCorpusStore) -> None:
    blob_client = store._blobs._s3  # type: ignore[attr-defined]
    assert blob_client.meta.config.read_timeout == 60
    assert store._kv._client() is blob_client  # type: ignore[union-attr]

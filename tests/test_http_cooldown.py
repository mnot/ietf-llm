"""Per-host cool-down: a host that asks us to stop is sent nothing further.

Real loopback servers, as in `test_transport_retry_after`; urllib3's sleep is
stubbed and the governor's clock is patched, so nothing waits.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import requests

from ietf_llm import net
from ietf_llm.gather import stages
from ietf_llm.gather.sources import meetings
from ietf_llm.log import Verbosity
from ietf_llm.net import http_governor, http_metrics, transport

Script = List[Tuple[int, Dict[str, str], bytes]]


class _Server:
    def __init__(self, script: Script) -> None:
        self.script = list(script)
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                status, headers, body = outer.script[
                    min(outer.hits, len(outer.script) - 1)
                ]
                outer.hits += 1
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.httpd.server_port}"
        self.url = f"http://{self.host}/x"
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve() -> Iterator[Any]:
    servers: List[_Server] = []

    def make(script: Script) -> _Server:
        srv = _Server(script)
        servers.append(srv)
        return srv

    yield make
    for srv in servers:
        srv.close()


@pytest.fixture(autouse=True)
def slept(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    calls: List[float] = []
    monkeypatch.setattr("urllib3.util.retry.time.sleep", calls.append)
    return calls


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    now = [1000.0]
    monkeypatch.setattr(http_governor, "_now", lambda: now[0])
    return now


LONG = (429, {"Retry-After": "3600"}, b"")


def test_long_retry_after_stops_the_host(serve: Any, clock: List[float]) -> None:
    srv = serve([LONG])
    m = http_metrics.reset()
    assert net.governed_get(srv.url, timeout=5).status_code == 429
    for _ in range(19):
        with pytest.raises(transport.HostCoolingDown):
            net.governed_get(srv.url, timeout=5)
    assert srv.hits == 1
    assert (m.cooldowns[srv.host], m.skipped[srv.host]) == (1, 19)
    assert m.total == 1  # refused calls are not egress


def test_cooling_down_is_a_connection_error(serve: Any, clock: List[float]) -> None:
    srv = serve([LONG])
    net.governed_get(srv.url, timeout=5)
    with pytest.raises(requests.ConnectionError):
        net.governed_get(srv.url, timeout=5)
    assert net.fetch_resource(srv.url) is None
    assert srv.hits == 1


def test_other_hosts_are_unaffected(serve: Any, clock: List[float]) -> None:
    blocked, other = serve([LONG]), serve([(200, {}, b"ok")])
    net.governed_get(blocked.url, timeout=5)
    assert net.governed_get(other.url, timeout=5).status_code == 200
    assert (blocked.hits, other.hits) == (1, 1)


def test_host_is_tried_again_after_the_block(serve: Any, clock: List[float]) -> None:
    srv = serve([LONG, (200, {}, b"ok")])
    net.governed_get(srv.url, timeout=5)
    clock[0] += http_governor.COOLDOWN_MAX - 1
    with pytest.raises(transport.HostCoolingDown):
        net.governed_get(srv.url, timeout=5)
    clock[0] += 2
    assert net.governed_get(srv.url, timeout=5).status_code == 200
    assert srv.hits == 2


def test_block_is_capped(serve: Any, clock: List[float]) -> None:
    srv = serve([(429, {"Retry-After": "999999"}, b"")])
    net.governed_get(srv.url, timeout=5)
    assert http_governor.remaining(srv.host) == http_governor.COOLDOWN_MAX


def test_non_retrying_session_blocks_too(serve: Any, clock: List[float]) -> None:
    srv = serve([LONG])
    assert net.governed_get(srv.url, retrying=False, timeout=5).status_code == 429
    with pytest.raises(transport.HostCoolingDown):
        net.governed_get(srv.url, retrying=False, timeout=5)
    assert srv.hits == 1


def test_retry_after_within_limit_sets_no_block(
    serve: Any, clock: List[float]
) -> None:
    srv = serve([(429, {"Retry-After": "2"}, b""), (200, {}, b"ok")])
    assert net.governed_get(srv.url, timeout=5).status_code == 200
    assert http_governor.remaining(srv.host) == 0
    assert net.governed_get(srv.url, timeout=5).status_code == 200


def _advancing_sleep(
    monkeypatch: pytest.MonkeyPatch, clock: List[float]
) -> List[float]:
    """Make `time.sleep` move the patched governor clock, as real time would."""
    naps: List[float] = []

    def nap(seconds: float) -> None:
        naps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("time.sleep", nap)
    return naps


def test_repeated_429s_pause_the_host_rather_than_refuse_it(
    serve: Any, clock: List[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two 429 calls of four wire requests each, then success.
    srv = serve([(429, {}, b"")] * 8 + [(200, {}, b"ok")])
    naps = _advancing_sleep(monkeypatch, clock)
    assert net.governed_get(srv.url, timeout=5).status_code == 429
    assert http_governor.pause_remaining(srv.host) == 0
    assert net.governed_get(srv.url, timeout=5).status_code == 429
    assert http_governor.pause_remaining(srv.host) == transport.COOLDOWN_SHORT
    assert http_governor.remaining(srv.host) == 0  # not a block
    naps.clear()
    # The next call waits out the pause (not the retry backoff), then is sent.
    assert net.governed_get(srv.url, timeout=5).status_code == 200
    assert transport.COOLDOWN_SHORT in naps
    assert max(naps) <= transport.COOLDOWN_SHORT
    assert http_governor.pause_remaining(srv.host) == 0


def test_a_pause_does_not_count_as_a_cooldown(
    serve: Any, clock: List[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = serve([(429, {}, b"")])
    _advancing_sleep(monkeypatch, clock)
    m = http_metrics.reset()
    tracker = _tracker()
    tracker.begin("one")
    net.governed_get(srv.url, timeout=5)
    net.governed_get(srv.url, timeout=5)
    net.governed_get(srv.url, timeout=5)
    tracker.begin("two")  # no HostCoolingDownError
    assert m.cooldown_events == 0


def test_a_success_between_429s_ends_the_run(serve: Any, clock: List[float]) -> None:
    ok, bad = (200, {}, b"ok"), (429, {}, b"")
    # A 429 call makes four wire requests: the adapter retries it thrice.
    srv = serve([bad] * 4 + [ok] + [bad] * 4 + [ok])
    codes = [net.governed_get(srv.url, timeout=5).status_code for _ in range(4)]
    assert codes == [429, 200, 429, 200]
    assert http_governor.pause_remaining(srv.host) == 0


def test_a_stale_429_does_not_make_a_run(clock: List[float]) -> None:
    assert http_governor.count_429s("h", True) == 1
    clock[0] += http_governor.RUN_WINDOW + 1
    assert http_governor.count_429s("h", True) == 1
    assert http_governor.count_429s("h", True) == 2


def test_403_and_500_with_retry_after_set_nothing(
    serve: Any, clock: List[float]
) -> None:
    for status in (403, 500):
        srv = serve([(status, {"Retry-After": "3600"}, b"")])
        net.governed_get(srv.url, retrying=False, timeout=5)
        assert http_governor.remaining(srv.host) == 0


def test_host_keys_are_normalised() -> None:
    key = http_governor.host_of
    assert key("https://Datatracker.IETF.org/x") == "datatracker.ietf.org"
    assert key("https://datatracker.ietf.org:443/x") == "datatracker.ietf.org"
    assert key("http://example.org:80/") == "example.org"
    assert key("http://example.org:8080/") == "example.org:8080"
    assert key("http://[::1]:9/") == "[::1]:9"
    assert key("http://user@Example.org/") == "example.org"


def test_pdf_download_respects_the_block(
    serve: Any, clock: List[float], tmp_path: Path
) -> None:
    srv = serve([LONG])
    net.governed_get(srv.url, timeout=5)
    dest = tmp_path / "s.pdf"
    assert (
        meetings._download_if_pdf(srv.url, str(dest), Verbosity.QUIET)
        is meetings._Fetch.FAILED
    )
    assert srv.hits == 1


def test_pdf_download_429_starts_a_block(
    serve: Any, clock: List[float], tmp_path: Path
) -> None:
    srv = serve([LONG])
    dest = tmp_path / "s.pdf"
    assert (
        meetings._download_if_pdf(srv.url, str(dest), Verbosity.QUIET)
        is meetings._Fetch.FAILED
    )
    assert http_governor.remaining(srv.host) > 0


# --- the stage fails, rather than silently coming up short -----------------


def _tracker() -> stages.StageTracker:
    return stages.StageTracker(2, None)


def test_stage_with_skipped_requests_fails_the_gather(
    serve: Any, clock: List[float]
) -> None:
    srv = serve([LONG])
    http_metrics.reset()
    tracker = _tracker()
    tracker.begin("one")
    net.governed_get(srv.url, timeout=5)
    with pytest.raises(requests.ConnectionError):
        net.governed_get(srv.url, timeout=5)
    with pytest.raises(stages.HostCoolingDownError, match="'one'.*" + srv.host):
        tracker.begin("two")


def test_stage_that_met_the_429_fails_even_if_nothing_was_skipped(
    serve: Any, clock: List[float]
) -> None:
    srv = serve([LONG])
    http_metrics.reset()
    tracker = _tracker()
    tracker.begin("one")
    net.governed_get(srv.url, timeout=5)
    with pytest.raises(stages.HostCoolingDownError):
        tracker.finish_stage()


def test_clean_stages_do_not_fail(serve: Any, clock: List[float]) -> None:
    srv = serve([(200, {}, b"ok")])
    http_metrics.reset()
    tracker = _tracker()
    tracker.begin("one")
    net.governed_get(srv.url, timeout=5)
    tracker.begin("two")
    tracker.finish_stage()


def test_cooldown_is_in_the_metrics(serve: Any, clock: List[float]) -> None:
    srv = serve([LONG])
    m = http_metrics.reset()
    net.governed_get(srv.url, timeout=5)
    with pytest.raises(transport.HostCoolingDown):
        net.governed_get(srv.url, timeout=5)
    assert m.to_dict()["cooled_down"] == {
        srv.host: {"cooldowns": 1, "requests_skipped": 1}
    }
    assert "1 requests skipped" in m.summary_line()
    assert "cooled_down" not in http_metrics.HttpMetrics().to_dict()


def test_sweep_clears_cooldowns_between_corpora(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.cli import main as cli_main

    for name in (
        "ensure_rfc_index",
        "ensure_rfc_corpus",
        "ensure_catalog_index",
        "ensure_groups_index", "ensure_attendance_index",
        "sync_if_pristine",
    ):
        monkeypatch.setattr(cli_main, name, lambda *a, **k: None)
    monkeypatch.setattr(cli_main.cli_list, "all_corpora", lambda: ["a", "b"])
    seen: List[Tuple[str, float]] = []

    def fake_gather(args: Any, verbosity: Any) -> None:
        seen.append((args.wg, http_governor.remaining("h")))
        http_governor.block("h", 100)

    monkeypatch.setattr(cli_main, "_gather", fake_gather)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all"])
    cli_main.main()
    assert seen == [("a", 0.0), ("b", 0.0)]


def test_governor_block_only_extends(clock: List[float]) -> None:
    http_governor.block("h", 100)
    http_governor.block("h", 10)
    assert http_governor.remaining("h") == 100
    assert http_governor.remaining("other") == 0

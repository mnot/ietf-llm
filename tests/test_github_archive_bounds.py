"""The gh-pages `archive.json` request follows only GitHub's own redirect to a
Pages custom domain, and reads a bounded body. A refused redirect or an
oversized body is "unavailable", never "missing".
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import urljoin

import pytest

from ietf_llm.gather.sources import github
from ietf_llm.log import Verbosity

Q = Verbosity.QUIET
ARCHIVE_URL = "https://o.github.io/r/archive.json"
CUSTOM_URL = "https://o.example/r/archive.json"
ARCHIVE = {"repo": "o/r", "issues": [{"number": 1, "title": "an issue", "state": "open"}]}
_REDIRECTS = (301, 302, 303, 307, 308)


class _Resp:
    def __init__(
        self, status: int, body: bytes = b"", location: Optional[str] = None, chunk: int = 0
    ) -> None:
        self.status_code = status
        self.headers: Dict[str, str] = {"Location": location} if location else {}
        self.body = body
        self.chunk = chunk or len(body) or 1
        self.read = 0
        self.closed = 0

    def iter_content(self, chunk_size: int = 1) -> Iterator[bytes]:
        for start in range(0, len(self.body), self.chunk):
            self.read += self.chunk
            yield self.body[start : start + self.chunk]

    def close(self) -> None:
        self.closed += 1


class _Net:
    """Stands in for `governed_get`. Like requests, it follows redirects unless
    told not to; an unscripted URL answers with the archive."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, replies: Dict[str, _Resp]) -> None:
        self.replies = replies
        self.seen: List[str] = []
        self.kw: List[Dict[str, Any]] = []
        self.served: List[_Resp] = []
        monkeypatch.setattr(github, "governed_get", self.get)

    def _answer(self, url: str) -> _Resp:
        self.seen.append(url)
        reply = self.replies.get(url) or _ok()
        self.served.append(reply)
        return reply

    def get(self, url: str, **kw: Any) -> _Resp:
        self.kw.append(kw)
        reply = self._answer(url)
        while kw.get("allow_redirects", True) and reply.status_code in _REDIRECTS:
            reply = self._answer(urljoin(url, reply.headers["Location"]))
        return reply

    def all_closed(self) -> bool:
        return all(reply.closed for reply in self.served)


def _fetch() -> Any:
    return github._fetch_archive(ARCHIVE_URL, Q)  # noqa: SLF001


def _ok() -> _Resp:
    return _Resp(200, json.dumps(ARCHIVE).encode())


def test_githubs_redirect_to_a_custom_domain_is_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(301, location=CUSTOM_URL), CUSTOM_URL: _ok()})
    assert _fetch() == ("ok", ARCHIVE)
    assert net.seen == [ARCHIVE_URL, CUSTOM_URL]
    assert all(kw.get("allow_redirects") is False for kw in net.kw)
    assert net.all_closed()


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://o.example/r/archive.json",
        "https://127.0.0.1/r/archive.json",
        "https://127.1/r/archive.json",
        "https://0x7f.1/r/archive.json",
        "https://0x7f.0x1/r/archive.json",
        "https://0177.0.0.1/r/archive.json",
        "https://2130706433/r/archive.json",
        "https://[::1]/r/archive.json",
        "https://[::ffff:127.0.0.1]/r/archive.json",
        "https://localhost/r/archive.json",
        "https://localhost./r/archive.json",
        "https://a.localhost/r/archive.json",
        "https://o.example:6379/r/archive.json",
        "https://o.example:bad/r/archive.json",
        "//127.1/r/archive.json",
    ],
)
def test_a_redirect_to_a_disallowed_target_is_not_requested(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(302, location=target)})
    assert _fetch() == ("unavailable", None)
    assert net.seen == [ARCHIVE_URL]
    assert net.all_closed()


@pytest.mark.parametrize(
    "target", ["https://o.example:443/r/archive.json", "https://O.Example./r/archive.json"]
)
def test_an_equivalent_spelling_of_a_custom_domain_is_followed(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(301, location=target)})
    assert _fetch() == ("ok", ARCHIVE)
    assert len(net.seen) == 2


def test_a_redirect_from_the_custom_domain_is_not_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    net = _Net(
        monkeypatch,
        {
            ARCHIVE_URL: _Resp(301, location=CUSTOM_URL),
            CUSTOM_URL: _Resp(302, location="https://elsewhere.example/a.json"),
        },
    )
    assert _fetch() == ("unavailable", None)
    assert net.seen == [ARCHIVE_URL, CUSTOM_URL]
    assert net.all_closed()


def test_a_404_on_the_custom_domain_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(301, location=CUSTOM_URL), CUSTOM_URL: _Resp(404)})
    assert _fetch() == ("missing", None)
    assert net.all_closed()


def test_an_oversized_body_is_abandoned_and_the_cached_copy_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _ok()})
    dest = tmp_path / "o-r.json"
    assert github.download_github_issues("o/r", str(dest), verbose=Q)
    before = dest.read_text()
    monkeypatch.setattr(github, "_ARCHIVE_MAX_BYTES", 1000, raising=False)
    huge = _Resp(200, b"[" + b"0," * 100_000 + b"0]", chunk=100)
    net.replies[ARCHIVE_URL] = huge
    notes: List[str] = []
    assert github.download_github_issues("o/r", str(dest), verbose=Q, note_fn=notes.append)
    assert huge.read <= 1100
    assert huge.closed
    assert dest.read_text() == before
    assert len(notes) == 1 and "kept the cached copy" in notes[0]
    assert net.seen == [ARCHIVE_URL, ARCHIVE_URL]


# --- through the real transport, against loopback servers ----------------------


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits: List[str] = []
    ports: List[int] = []
    location = ""

    def do_GET(self) -> None:  # noqa: N802
        _Handler.hits.append(self.path)
        _Handler.ports.append(self.client_address[1])
        if self.path == "/redirect":
            body = b"<html>moved</html>"
            self.send_response(302)
            self.send_header("Location", _Handler.location)
        else:
            body = b"[" + b"0," * 100_000 + b"0]" if self.path == "/big" else b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    _Handler.hits = []
    _Handler.ports = []
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_transport_does_not_follow_a_redirect_to_an_internal_address(
    server: str,
) -> None:
    _Handler.location = f"{server}/latest/meta-data/"
    assert github._fetch_archive(f"{server}/redirect", Q) == ("unavailable", None)  # noqa: SLF001
    assert _Handler.hits == ["/redirect"]


def test_the_redirect_connection_is_reused(server: str) -> None:
    """requests reads GitHub's redirect body itself, so the connection goes back
    to the pool."""
    _Handler.location = "https://127.1/"
    for _ in range(2):
        assert github._fetch_archive(f"{server}/redirect", Q) == ("unavailable", None)  # noqa: SLF001
    assert len(_Handler.ports) == 2 and len(set(_Handler.ports)) == 1


class _HugeRedirect(BaseHTTPRequestHandler):
    """A 302 with a 100 MB body, counting what it manages to send."""

    sent = 0

    def do_GET(self) -> None:  # noqa: N802
        size = 100 * 1024 * 1024
        self.send_response(302)
        self.send_header("Location", "https://elsewhere.example/")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        chunk = b"x" * 65536
        try:
            for _ in range(size // len(chunk)):
                self.wfile.write(chunk)
                _HugeRedirect.sent += len(chunk)
        except OSError:
            pass

    def log_message(self, *_args: Any) -> None:
        pass


def test_a_second_redirect_body_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """requests reads a redirect's whole body even when not following it; the
    custom domain's redirect is refused unread."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HugeRedirect)
    threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    custom = f"http://127.0.0.1:{httpd.server_address[1]}/r/archive.json"
    _HugeRedirect.sent = 0
    real = github.governed_get
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(301, location=custom)})
    monkeypatch.setattr(github, "_pages_redirect_target", lambda *_a: custom)
    monkeypatch.setattr(
        github, "governed_get", lambda url, **kw: (net.get if url == ARCHIVE_URL else real)(url, **kw)
    )
    try:
        assert _fetch() == ("unavailable", None)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert _HugeRedirect.sent < 32 * 1024 * 1024


def test_the_transport_stops_reading_past_the_cap(
    monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    monkeypatch.setattr(github, "_ARCHIVE_MAX_BYTES", 1000, raising=False)
    assert github._fetch_archive(f"{server}/big", Q) == ("unavailable", None)  # noqa: SLF001

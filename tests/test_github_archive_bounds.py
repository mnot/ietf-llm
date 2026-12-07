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

import pytest

from ietf_llm.gather.sources import github
from ietf_llm.log import Verbosity

Q = Verbosity.QUIET
ARCHIVE_URL = "https://o.github.io/r/archive.json"
CUSTOM_URL = "https://o.example/r/archive.json"
ARCHIVE = {"repo": "o/r", "issues": [{"number": 1, "title": "an issue", "state": "open"}]}


class _Resp:
    def __init__(
        self, status: int, body: bytes = b"", location: Optional[str] = None, chunk: int = 0
    ) -> None:
        self.status_code = status
        self.headers: Dict[str, str] = {"Location": location} if location else {}
        self.body = body
        self.chunk = chunk or len(body) or 1
        self.read = 0

    def iter_content(self, chunk_size: int = 1) -> Iterator[bytes]:
        for start in range(0, len(self.body), self.chunk):
            self.read += self.chunk
            yield self.body[start : start + self.chunk]

    def close(self) -> None:
        pass


class _Net:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, replies: Dict[str, _Resp]) -> None:
        self.replies = replies
        self.seen: List[str] = []
        self.kw: List[Dict[str, Any]] = []
        monkeypatch.setattr(github, "governed_get", self.get)

    def get(self, url: str, **kw: Any) -> _Resp:
        self.seen.append(url)
        self.kw.append(kw)
        return self.replies[url]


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


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/r/archive.json",
        "https://[::1]/r/archive.json",
        "https://localhost/r/archive.json",
        "http://o.example/r/archive.json",
    ],
)
def test_a_redirect_to_a_disallowed_target_is_not_requested(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    net = _Net(monkeypatch, {ARCHIVE_URL: _Resp(302, location=target)})
    assert _fetch() == ("unavailable", None)
    assert net.seen == [ARCHIVE_URL]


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


def test_a_404_on_the_custom_domain_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _Net(monkeypatch, {ARCHIVE_URL: _Resp(301, location=CUSTOM_URL), CUSTOM_URL: _Resp(404)})
    assert _fetch() == ("missing", None)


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
    assert dest.read_text() == before
    assert len(notes) == 1 and "kept the cached copy" in notes[0]
    assert net.seen == [ARCHIVE_URL, ARCHIVE_URL]


# --- through the real transport, against loopback servers ----------------------


class _Handler(BaseHTTPRequestHandler):
    hits: List[str] = []
    location = ""

    def do_GET(self) -> None:  # noqa: N802
        _Handler.hits.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", _Handler.location)
            self.end_headers()
            return
        body = b"[" + b"0," * 100_000 + b"0]" if self.path == "/big" else b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    _Handler.hits = []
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


def test_the_transport_stops_reading_past_the_cap(
    monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    monkeypatch.setattr(github, "_ARCHIVE_MAX_BYTES", 1000, raising=False)
    assert github._fetch_archive(f"{server}/big", Q) == ("unavailable", None)  # noqa: SLF001

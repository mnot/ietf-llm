"""The gh-pages `archive.json` is revalidated by ETag, and only a 404/410 means
the repo has no archive: any other failure keeps the cached copy rather than
starting a full API crawl.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

from ietf_llm.gather.sources import datatracker, github
from ietf_llm.log import Verbosity

Q = Verbosity.QUIET
ARCHIVE_URL = "https://o.github.io/r/archive.json"
ETAG = '"abc123"'


class _Resp:
    def __init__(self, status: int, data: Any = None, etag: Optional[str] = None) -> None:
        self.status_code = status
        self.headers: Dict[str, str] = {"ETag": etag} if etag else {}
        self._data = data
        self.text = data if isinstance(data, str) else json.dumps(data)

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        if isinstance(self._data, str):
            return json.loads(self._data)
        return self._data


def _archive(title: str = "an issue") -> Dict[str, Any]:
    return {
        "repo": "o/r",
        "issues": [{"number": 1, "title": title, "state": "open"}],
        "pulls": [],
    }


class _Net:
    """Stands in for `governed_get`: `script` is the queue of archive replies (an
    exception instance is raised); anything else is a GitHub API request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *script: Any) -> None:
        self.script = list(script)
        self.archive_headers: List[Dict[str, str]] = []
        self.api: List[str] = []
        monkeypatch.setattr(github, "governed_get", self.get)

    def get(self, url: str, **kw: Any) -> _Resp:
        if url != ARCHIVE_URL:
            self.api.append(url)
            return _Resp(200, [])
        self.archive_headers.append(dict(kw.get("headers") or {}))
        reply = self.script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _run(tmp_path: Path, notes: Optional[List[str]] = None) -> bool:
    return github.download_github_issues(
        "o/r",
        str(tmp_path / "o-r.json"),
        verbose=Q,
        note_fn=notes.append if notes is not None else None,
    )


def _saved(tmp_path: Path) -> Dict[str, Any]:
    return json.loads((tmp_path / "o-r.json").read_text())


def test_a_second_gather_revalidates_and_a_304_leaves_the_file_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(304))
    assert _run(tmp_path)
    first = (tmp_path / "o-r.json").read_bytes()
    assert _run(tmp_path)
    assert "If-None-Match" not in net.archive_headers[0]
    assert net.archive_headers[1]["If-None-Match"] == ETAG
    assert (tmp_path / "o-r.json").read_bytes() == first
    assert net.api == []


def test_a_200_after_revalidation_replaces_the_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _Net(monkeypatch, _Resp(200, _archive("old"), ETAG), _Resp(200, _archive("new"), '"def"'))
    assert _run(tmp_path) and _run(tmp_path)
    assert [i["title"] for i in _saved(tmp_path)["issues"]] == ["new"]


def test_a_304_whose_stored_body_is_unreadable_is_requested_again_unconditionally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(
        monkeypatch,
        _Resp(200, _archive("old"), ETAG),
        _Resp(304),
        _Resp(200, _archive("new"), ETAG),
    )
    assert _run(tmp_path)
    store = datatracker._active_http_cache()  # noqa: SLF001
    cached = store.get(ARCHIVE_URL)
    assert cached is not None
    (Path(store._dest) / cached["file"]).write_bytes(b"not gzip")  # noqa: SLF001
    assert _run(tmp_path)
    assert [i["title"] for i in _saved(tmp_path)["issues"]] == ["new"]
    assert "If-None-Match" not in net.archive_headers[-1]


@pytest.mark.parametrize(
    "reply",
    [
        _Resp(503),
        _Resp(429),
        _Resp(500),
        _Resp(403),
        requests.Timeout("slow"),
        requests.ConnectionError("down"),
        _Resp(200, ""),
        _Resp(200, "<html>maintenance</html>"),
    ],
    ids=["503", "429", "500", "403", "timeout", "connection", "empty", "not-json"],
)
def test_a_failed_archive_request_keeps_the_cached_copy_and_skips_the_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: Any
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive("good"), ETAG), reply)
    assert _run(tmp_path)
    notes: List[str] = []
    assert _run(tmp_path, notes)
    assert [i["title"] for i in _saved(tmp_path)["issues"]] == ["good"]
    assert net.api == []
    assert len(notes) == 1 and "kept the cached copy" in notes[0]


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_archive_goes_to_the_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    net = _Net(monkeypatch, _Resp(status))
    assert _run(tmp_path)
    assert net.api and _saved(tmp_path)["issues"] == []


def test_an_unavailable_archive_with_nothing_cached_goes_to_the_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(503))
    assert _run(tmp_path)
    assert net.api and _saved(tmp_path)["issues"] == []

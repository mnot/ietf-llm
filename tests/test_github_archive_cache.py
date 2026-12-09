"""The gh-pages `archive.json` is revalidated by ETag, and only a 404/410 means
the repo has no archive: any other failure keeps the cached copy rather than
starting a full API crawl.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

from ietf_llm import coverage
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

    def iter_content(self, chunk_size: int = 1) -> "list[bytes]":
        return [self.text.encode()]

    def close(self) -> None:
        pass

    def json(self) -> Any:
        if isinstance(self._data, str):
            return json.loads(self._data)
        return self._data


def _archive(title: str = "an issue") -> Dict[str, Any]:
    return {
        "repo": "o/r",
        "issues": [{"number": 1, "title": title, "state": "open"}],
        "pulls": [{"number": 2, "title": "a pr", "state": "open"}],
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


def _run(
    tmp_path: Path, notes: Optional[List[str]] = None, token: Optional[str] = None
) -> bool:
    return github.download_github_issues(
        "o/r",
        str(tmp_path / "o-r.json"),
        token=token,
        verbose=Q,
        note_fn=notes.append if notes is not None else None,
    )


def _age(tmp_path: Path, days: float) -> None:
    """Back-date the copy's confirmation stamp, leaving its mtime at now, as a
    cloud gather's freshly downloaded workspace has it."""
    path = tmp_path / "o-r.json"
    data = json.loads(path.read_text())
    then = datetime.now(timezone.utc) - timedelta(days=days)
    data["archiveConfirmedAt"] = then.isoformat()
    path.write_text(json.dumps(data))


def _saved(tmp_path: Path) -> Dict[str, Any]:
    return json.loads((tmp_path / "o-r.json").read_text())


def test_a_second_gather_revalidates_and_a_304_reconfirms_the_same_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(304))
    assert _run(tmp_path)
    _age(tmp_path, 3)
    first = _saved(tmp_path)
    assert _run(tmp_path)
    assert "If-None-Match" not in net.archive_headers[0]
    assert net.archive_headers[1]["If-None-Match"] == ETAG
    second = _saved(tmp_path)
    assert second["archiveConfirmedAt"] > first.pop("archiveConfirmedAt")
    second.pop("archiveConfirmedAt")
    assert second == first
    assert net.api == []


@pytest.mark.parametrize(
    "payload",
    [
        [{"number": 1, "title": "an issue", "state": "open"}],
        {"number": 1, "title": "an issue", "state": "open"},
    ],
)
def test_a_wrapped_archive_claims_no_build_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: Any
) -> None:
    # An archive that is not the documented object says nothing about when it
    # was built; stamping the download time would pass a days-old archive off
    # as fresh, both in coverage's "archive built" and in the staleness check.
    _Net(monkeypatch, _Resp(200, payload, ETAG))
    assert _run(tmp_path)
    saved = _saved(tmp_path)
    assert [i["number"] for i in saved["issues"]] == [1]
    assert "timestamp" not in saved
    # Read back as coverage does: the ceiling stays, with no build time.
    files = tmp_path / "files"
    (files / "github").mkdir(parents=True)
    (files / "github" / "o-r.json").write_text(json.dumps(saved))
    records = coverage.github_records(str(files))
    assert coverage.record_edge_line(records) == "o/r through #1"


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
    store = datatracker.active_http_cache()  # noqa: SLF001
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


@pytest.mark.parametrize(
    "reply",
    [requests.ConnectionError("down"), _Resp(200, "<html>catch-all</html>"), _Resp(503)],
    ids=["connection", "html", "503"],
)
def test_a_copy_written_by_the_api_is_refreshed_through_it_when_pages_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: Any
) -> None:
    net = _Net(monkeypatch, _Resp(404), reply)
    assert _run(tmp_path)
    assert len(net.api) == 1
    notes: List[str] = []
    assert _run(tmp_path, notes)
    assert len(net.api) == 2
    assert notes == []


def test_an_archive_copy_older_than_a_week_is_refreshed_through_the_api_keeping_prs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(503))
    assert _run(tmp_path, token="tok")
    _age(tmp_path, 8)
    notes: List[str] = []
    assert _run(tmp_path, notes, token="tok")
    assert len(net.api) == 1
    saved = _saved(tmp_path)
    assert saved["issues"] == [] and [p["number"] for p in saved["pulls"]] == [2]
    assert len(notes) == 1 and "over 7 days" in notes[0]
    stamp = datetime.fromisoformat(saved["archiveConfirmedAt"])
    assert datetime.now(timezone.utc) - stamp < timedelta(minutes=1)


def test_an_archive_copy_under_a_week_old_is_kept_even_with_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(503))
    assert _run(tmp_path, token="tok")
    _age(tmp_path, 6)
    assert _run(tmp_path, token="tok")
    assert net.api == [] and [i["title"] for i in _saved(tmp_path)["issues"]] == ["an issue"]


def test_a_failed_api_refresh_of_an_old_archive_copy_keeps_the_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(503))
    assert _run(tmp_path)
    _age(tmp_path, 8)
    monkeypatch.setattr(github, "_fetch_via_api", lambda *a, **k: False)
    notes: List[str] = []
    assert _run(tmp_path, notes)
    assert [i["title"] for i in _saved(tmp_path)["issues"]] == ["an issue"]
    assert "API failed" in notes[0] and net.api == []


def test_a_stored_body_that_is_not_json_is_dropped_so_the_next_gather_asks_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = datatracker.active_http_cache()  # noqa: SLF001
    store.store(ARCHIVE_URL, ETAG, "<html>junk</html>")
    net = _Net(monkeypatch, _Resp(304), _Resp(200, _archive()), _Resp(200, _archive()))
    assert _run(tmp_path)
    assert len(net.archive_headers) == 2
    assert store.get(ARCHIVE_URL) is None
    assert _run(tmp_path)
    assert len(net.archive_headers) == 3


def test_an_archive_copy_without_a_confirmation_stamp_goes_to_the_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A copy written before the stamp existed is treated as expired."""
    net = _Net(monkeypatch, _Resp(200, _archive(), ETAG), _Resp(503))
    assert _run(tmp_path)
    path = tmp_path / "o-r.json"
    data = json.loads(path.read_text())
    del data["archiveConfirmedAt"]
    path.write_text(json.dumps(data))
    assert _run(tmp_path)
    assert len(net.api) == 1

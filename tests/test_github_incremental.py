"""An API gather asks only for issues updated since the cached fetch.

Without `since`, every gather paged the whole issue list and every issue's
comments, changed or not. With a complete cache that an API fetch wrote, only
issues the API reports as updated are fetched again; the rest are carried over.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm.gather.sources import github
from ietf_llm.log import Verbosity

BASE = "https://api.github.com/repos/o/r"
NOW = datetime.now(timezone.utc)


class _Resp:
    def __init__(self, status: int, data: Any = None) -> None:
        self.status_code = status
        self._data = data
        self.headers: Dict[str, str] = {}

    def json(self) -> Any:
        return self._data

    def raise_for_status(self) -> None:
        pass


def _api_issue(number: int, state: str = "open", comments: int = 1) -> Dict[str, Any]:
    return {
        "number": number,
        "title": f"fresh {number}",
        "state": state,
        "user": {"login": "alice"},
        "created_at": "2026-01-01T00:00:00Z",
        "labels": [],
        "body": "b",
        "comments": comments,
        "comments_url": f"{BASE}/issues/{number}/comments",
    }


def _cached(number: int) -> Dict[str, Any]:
    return {
        "number": number,
        "title": f"cached {number}",
        "state": "open",
        "author": "alice",
        "createdAt": "2025-01-01T00:00:00Z",
        "labels": [],
        "body": "old",
        "comments": [{"author": "bob", "createdAt": "t", "body": "cached comment"}],
    }


class _Api:
    """A fake GitHub whose `/issues` listing is `changed`, whatever `since` says."""

    def __init__(self, changed: List[Dict[str, Any]]) -> None:
        self.changed = changed
        self.listings: List[str] = []
        self.comment_urls: List[str] = []

    def __call__(self, url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/archive.json"):
            return _Resp(404)
        if url.endswith("/comments"):
            self.comment_urls.append(url)
            body = [{"user": {"login": "bob"}, "created_at": "t", "body": "new"}]
            return _Resp(200, body if kwargs["params"]["page"] == 1 else [])
        self.listings.append(url)
        return _Resp(200, self.changed if "page=1&" in url else [])

    def since(self) -> Optional[str]:
        found = re.search(r"since=([^&]+)", self.listings[0])
        return found.group(1) if found else None


def _gather(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api: _Api,
    cache: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    dest = tmp_path / "r.json"
    if cache is not None:
        dest.write_text(json.dumps({"repo": "o/r", **cache}))
    monkeypatch.setattr(github, "governed_get", api)
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    return json.loads(dest.read_text())


def _api_cache(**extra: Any) -> Dict[str, Any]:
    stamp = (NOW - timedelta(days=2)).isoformat()
    return {
        "timestamp": stamp,
        "apiFullFetchAt": stamp,
        "issues": [_cached(1), _cached(2), _cached(3)],
        **extra,
    }


def test_a_complete_api_cache_is_refreshed_incrementally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    api = _Api([_api_issue(2, state="closed"), _api_issue(4)])
    cache = _api_cache()
    out = _gather(monkeypatch, tmp_path, api, cache)

    # Asked from a day before the cached fetch, and only for the updated issues' comments.
    expected = (datetime.fromisoformat(cache["timestamp"]) - timedelta(days=1))
    assert api.since() == expected.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert api.comment_urls == [f"{BASE}/issues/2/comments", f"{BASE}/issues/4/comments"]

    by_number = {i["number"]: i for i in out["issues"]}
    assert sorted(by_number) == [1, 2, 3, 4]
    assert by_number[2]["state"] == "closed"
    assert by_number[2]["comments"][0]["body"] == "new"
    assert by_number[1] == _cached(1) and by_number[3] == _cached(3)
    # Complete, and still dated from the last full fetch.
    assert "partial" not in out
    assert out["apiFullFetchAt"] == cache["apiFullFetchAt"]
    assert datetime.fromisoformat(out["timestamp"]) > datetime.fromisoformat(cache["timestamp"])


def test_a_partial_cache_forces_a_full_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    api = _Api([_api_issue(1)])
    out = _gather(monkeypatch, tmp_path, api, _api_cache(partial=True))
    assert api.since() is None
    # A full fetch drops what the API no longer lists.
    assert [i["number"] for i in out["issues"]] == [1]
    assert "partial" not in out


def test_a_cache_without_the_api_marker_forces_a_full_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = _api_cache()
    del cache["apiFullFetchAt"]  # an archive, or a copy from before this field
    api = _Api([_api_issue(1)])
    out = _gather(monkeypatch, tmp_path, api, cache)
    assert api.since() is None
    assert [i["number"] for i in out["issues"]] == [1]
    assert "apiFullFetchAt" in out


def test_an_old_full_fetch_is_repeated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = (NOW - timedelta(days=31)).isoformat()
    api = _Api([_api_issue(1)])
    out = _gather(monkeypatch, tmp_path, api, _api_cache(apiFullFetchAt=old))
    assert api.since() is None
    assert out["apiFullFetchAt"] > old


def test_a_throttle_during_an_incremental_fetch_keeps_unchanged_issues_current(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    api = _Api([_api_issue(2)])
    real = api.__call__

    def throttled(url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/comments"):
            res = _Resp(429)
            res.headers["Retry-After"] = "120"
            return res
        return real(url, **kwargs)

    monkeypatch.setattr(github, "governed_get", throttled)
    dest = tmp_path / "r.json"
    dest.write_text(json.dumps({"repo": "o/r", **_api_cache()}))
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    out = json.loads(dest.read_text())
    # Issue 2 could not be refreshed, so the copy is flagged for a full fetch;
    # the others are untouched.
    assert out["partial"] is True
    assert out["issues"] and {i["number"] for i in out["issues"]} == {1, 2, 3}
    assert all(i == _cached(i["number"]) for i in out["issues"])

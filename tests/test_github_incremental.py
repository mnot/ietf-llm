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

    def iter_content(self, chunk_size: int = 1) -> "list[bytes]":
        return [json.dumps(self._data).encode()]

    def close(self) -> None:
        pass


def _api_issue(number: int, state: str = "open", comments: int = 1) -> Dict[str, Any]:
    return {
        "number": number,
        "title": f"fresh {number}",
        "state": state,
        "user": {"login": "alice"},
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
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

    def __init__(
        self, changed: List[Dict[str, Any]], comment_budget: Optional[int] = None
    ) -> None:
        self.changed = changed
        self.comment_budget = comment_budget  # None: unlimited
        self.listings: List[str] = []
        self.comment_urls: List[str] = []

    def __call__(self, url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/archive.json"):
            return _Resp(404)
        if url.endswith("/comments"):
            if self.comment_budget is not None:
                if self.comment_budget <= 0:
                    res = _Resp(429)
                    res.headers["Retry-After"] = "120"
                    return res
                self.comment_budget -= 1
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
    # Newest first, the order of a full fetch.
    assert [i["number"] for i in out["issues"]] == [4, 3, 2, 1]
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
    api = _Api([_api_issue(2)], comment_budget=0)
    cache = _api_cache()
    out = _gather(monkeypatch, tmp_path, api, cache)
    assert api.since() is not None
    # Issue 2 could not be refreshed. The file is still a consistent
    # incremental base: not partial, and stamped as before so the next gather
    # asks for the same window.
    assert "partial" not in out and "staleIssues" not in out
    assert out["timestamp"] == cache["timestamp"]
    assert [i["number"] for i in out["issues"]] == [3, 2, 1]
    assert all(i == _cached(i["number"]) for i in out["issues"])

    # With the throttle lifted the next gather is incremental again: one
    # listing page and issue 2's comments, from the same `since`, not a full fetch.
    first = api.since()
    retry = _Api([_api_issue(2, state="closed")])
    monkeypatch.setattr(github, "governed_get", retry)
    assert github.download_github_issues(
        "o/r", str(tmp_path / "r.json"), verbose=Verbosity.QUIET
    )
    assert retry.since() == first
    assert len(retry.listings) + len(retry.comment_urls) == 2
    again = json.loads((tmp_path / "r.json").read_text())
    assert {i["number"]: i for i in again["issues"]}[2]["state"] == "closed"
    assert again["timestamp"] > cache["timestamp"]


def test_a_future_or_non_utc_timestamp_gives_a_correct_since() -> None:
    stamp = datetime(2026, 12, 7, 10, 0, tzinfo=timezone(timedelta(hours=10)))
    since = github._incremental_since(
        {"timestamp": stamp.isoformat(), "apiFullFetchAt": NOW.isoformat()}
    )
    assert since == "2026-12-06T00:00:00Z"
    future = {
        "timestamp": (NOW + timedelta(days=5)).isoformat(),
        "apiFullFetchAt": NOW.isoformat(),
    }
    clamped = github._incremental_since(future)
    assert clamped is not None
    assert datetime.fromisoformat(clamped.replace("Z", "+00:00")) <= NOW


def test_a_throttled_full_fetch_resumes_where_it_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    listing = [_api_issue(n) for n in (6, 5, 4, 3, 2, 1)]
    dest = tmp_path / "r.json"
    monkeypatch.setattr(github, "governed_get", _Api(listing, comment_budget=2))
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    first = json.loads(dest.read_text())
    assert first["partial"] is True and len(first["staleIssues"]) == 4

    # The next gather lists everything but fetches comments only for the four
    # issues that were not reached, so it finishes within the same budget.
    api = _Api(listing, comment_budget=4)
    monkeypatch.setattr(github, "governed_get", api)
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    second = json.loads(dest.read_text())
    assert len(api.comment_urls) == 4
    assert not {f"{BASE}/issues/{n}/comments" for n in (6, 5)} & set(api.comment_urls)
    assert "partial" not in second and "staleIssues" not in second
    assert second["apiFullFetchAt"] == first["apiFullFetchAt"]
    assert [i["number"] for i in second["issues"]] == [6, 5, 4, 3, 2, 1]
    assert all(i["comments"][0]["body"] == "new" for i in second["issues"])

    # And now it is complete, so the next gather is incremental.
    later = _Api([])
    monkeypatch.setattr(github, "governed_get", later)
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    assert later.since() is not None


def test_a_resumed_fetch_refreshes_an_issue_updated_since_the_cutoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    listing = [_api_issue(n) for n in (3, 2, 1)]
    dest = tmp_path / "r.json"
    monkeypatch.setattr(github, "governed_get", _Api(listing, comment_budget=1))
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    assert json.loads(dest.read_text())["staleIssues"] == [2, 1]

    listing[0] = {**_api_issue(3, state="closed"), "updated_at": NOW.isoformat()}
    api = _Api(listing)
    monkeypatch.setattr(github, "governed_get", api)
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    assert len(api.comment_urls) == 3
    out = {i["number"]: i for i in json.loads(dest.read_text())["issues"]}
    assert out[3]["state"] == "closed"


def test_a_published_archive_cannot_claim_api_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    archive = {
        "repo": "o/r",
        "timestamp": (NOW - timedelta(days=1)).isoformat(),
        "apiFullFetchAt": NOW.isoformat(),
        "staleIssues": [1],
        "issues": [_cached(1)],
    }

    def serve(url: str, **kwargs: Any) -> _Resp:
        return _Resp(200, archive) if url.endswith("/archive.json") else _Resp(404)

    monkeypatch.setattr(github, "governed_get", serve)
    dest = tmp_path / "r.json"
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    out = json.loads(dest.read_text())
    assert out["issues"] and "apiFullFetchAt" not in out and "staleIssues" not in out


@pytest.mark.parametrize("bad", [[[1]], [{"a": 1}], ["1"], "1", 1])
def test_a_corrupt_stale_list_falls_back_to_a_full_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: Any
) -> None:
    api = _Api([_api_issue(1)])
    out = _gather(monkeypatch, tmp_path, api, _api_cache(partial=True, staleIssues=bad))
    assert api.since() is None
    assert [i["number"] for i in out["issues"]] == [1]


def test_an_issue_recovered_on_the_since_path_keeps_its_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = _api_cache(issues=[_cached(n) for n in (8, 7, 6)])
    _gather(monkeypatch, tmp_path, _Api([_api_issue(7)], comment_budget=0), cache)
    retry = _Api([_api_issue(9), _api_issue(7)])
    monkeypatch.setattr(github, "governed_get", retry)
    dest = tmp_path / "r.json"
    assert github.download_github_issues("o/r", str(dest), verbose=Verbosity.QUIET)
    out = json.loads(dest.read_text())
    assert [i["number"] for i in out["issues"]] == [9, 8, 7, 6]


def test_unrefreshed_issues_reach_the_gather_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes: List[str] = []
    dest = tmp_path / "r.json"
    dest.write_text(json.dumps({"repo": "o/r", **_api_cache()}))
    monkeypatch.setattr(github, "governed_get", _Api([_api_issue(2)], comment_budget=0))
    assert github.download_github_issues(
        "o/r", str(dest), verbose=Verbosity.QUIET, note_fn=notes.append
    )
    assert len(notes) == 1 and "not refreshed" in notes[0]

"""A null (or missing) `user` on an API issue or comment must not abort a gather.

GitHub returns `"user": null` for some records (the REST schema marks it
nullable), so reading `.get("user", {}).get("login")` raised AttributeError out
of the gather stage and left the repo ungatherable.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ietf_llm.gather.sources import github
from ietf_llm.gather.sources.issue_files import write_issue_files
from ietf_llm.log import Verbosity

Q = Verbosity.QUIET
BASE = "https://api.github.com/repos/o/r"


class _Resp:
    def __init__(self, status: int, data: Any = None) -> None:
        self.status_code = status
        self._data = data
        self.headers: Dict[str, str] = {}

    def json(self) -> Any:
        return self._data

    def raise_for_status(self) -> None:
        assert self.status_code < 400

    def close(self) -> None:
        pass


def _issue(number: int, **overrides: Any) -> Dict[str, Any]:
    issue: Dict[str, Any] = {
        "number": number,
        "title": f"issue {number}",
        "state": "open",
        "user": {"login": "alice"},
        "created_at": "2026-01-01T00:00:00Z",
        "labels": [],
        "body": "body",
        "comments": 1,
        "comments_url": f"{BASE}/issues/{number}/comments",
    }
    issue.update(overrides)
    return issue


def _without_user(record: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in record.items() if k != "user"}


def _gather(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    listing: List[Dict[str, Any]],
    comments: Dict[int, List[Dict[str, Any]]],
) -> Dict[int, Dict[str, Any]]:
    def fake_get(url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/archive.json"):
            return _Resp(404)
        match = re.search(r"/issues/(\d+)/comments$", url)
        if match:
            page = kwargs["params"]["page"]
            return _Resp(200, comments[int(match.group(1))] if page == 1 else [])
        assert "/issues?state=all" in url
        return _Resp(200, listing if "page=1&" in url else [])

    monkeypatch.setattr(github, "governed_get", fake_get)
    dest = tmp_path / "r.json"
    assert github.download_github_issues("o/r", str(dest), verbose=Q)
    return {i["number"]: i for i in json.loads(dest.read_text())["issues"]}


@pytest.mark.parametrize("shape", [lambda r: {**r, "user": None}, _without_user])
def test_null_or_missing_user_gathers_with_no_author(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shape: Any
) -> None:
    ghost_comment = {"created_at": "2026-01-02T00:00:00Z", "body": "from a ghost"}
    out = _gather(
        monkeypatch,
        tmp_path,
        [shape(_issue(1)), _issue(2)],
        {
            1: [shape(ghost_comment)],
            2: [{"user": {"login": "bob"}, **ghost_comment}],
        },
    )
    assert out[1]["author"] is None
    assert out[1]["comments"][0]["author"] is None
    assert out[1]["comments"][0]["body"] == "from a ghost"
    # Neighbouring records keep their authors.
    assert out[2]["author"] == "alice"
    assert out[2]["comments"][0]["author"] == "bob"


def _ghost_archive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Gather a real-shape ghost issue/comment, as `ietf-llm` would, into a cache."""
    cache = tmp_path / "cache"
    (cache / "github").mkdir(parents=True)
    ghost = {"created_at": "2026-01-02T00:00:00Z", "body": "from a ghost"}
    out = _gather(
        monkeypatch,
        tmp_path,
        [_issue(1, user=None)],
        {1: [{**ghost, "user": None}]},
    )
    (cache / "github" / "o-r.json").write_text(
        json.dumps({"repo": "o/r", "issues": list(out.values())})
    )
    return cache


def test_ghost_records_render_without_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = _ghost_archive(monkeypatch, tmp_path)

    # The flat text export.
    text_out = tmp_path / "issues.txt"
    github.process_github_issues(str(cache / "github" / "o-r.json"), str(text_out), verbose=Q)
    text = text_out.read_text()
    assert "Author: None" not in text
    assert "Comment by None" not in text
    assert "Author: (Unknown Author)" in text
    assert "Comment by (Unknown)" in text

    # The per-issue markdown files.
    write_issue_files("wg", str(cache), verbose=Q)
    rendered = next((cache / "issues").rglob("1.md")).read_text()
    assert "None" not in rendered
    assert "from a ghost" in rendered

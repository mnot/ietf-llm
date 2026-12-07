"""Tests for the new-drafts subscription's rolling-window prune.

(`fetch_new_draft_names` hits the live submission API and is exercised
manually; here we cover the offline prune logic.)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm.gather import sequencer
from ietf_llm.gather.sources import author, recent_drafts
from ietf_llm.gather.sources.recent_drafts import prune_drafts
from ietf_llm.log import Verbosity
from ietf_llm.paths import drafts_dir


def _seed(cache: str, *names: str) -> None:
    d = drafts_dir(cache)
    os.makedirs(d, exist_ok=True)
    for name in names:
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write("draft body\n")


def test_prune_removes_drafts_outside_the_window(tmp_path: Path) -> None:
    cache = str(tmp_path)
    _seed(
        cache,
        "draft-foo-bar-00.txt",
        "draft-foo-bar-01.txt",   # two revs of a kept draft
        "draft-stale-thing-00.txt",
        "rfc9999.txt",            # RFCs are never pruned
    )
    removed = prune_drafts(cache, ["draft-foo-bar"])
    assert removed == 1
    remaining = set(os.listdir(drafts_dir(cache)))
    assert remaining == {
        "draft-foo-bar-00.txt",
        "draft-foo-bar-01.txt",
        "rfc9999.txt",
    }


def test_prune_keeps_explicit_drafts(tmp_path: Path) -> None:
    cache = str(tmp_path)
    _seed(cache, "draft-window-thing-00.txt", "draft-pinned-00.txt")
    # keep includes the explicit --draft addition, so it survives even
    # though it's not in the (empty) window set.
    removed = prune_drafts(cache, ["draft-pinned"])
    assert removed == 1
    assert os.path.exists(os.path.join(drafts_dir(cache), "draft-pinned-00.txt"))


def test_prune_no_drafts_dir_is_noop(tmp_path: Path) -> None:
    assert prune_drafts(str(tmp_path / "nope"), ["draft-x"]) == 0


# --- a failed discovery lookup must not prune the corpus -------------------

_NEXT = "https://datatracker.ietf.org/api/v1/submit/submission/?offset=200&limit=200"
_SEEDED = ("draft-foo-bar-00.txt", "draft-foo-baz-00.txt", "draft-foo-qux-00.txt")


def _args(**over: Any) -> argparse.Namespace:
    ns: Dict[str, Any] = dict(
        wg="x-new", author=None, new_drafts=True, months=3, draft=None
    )
    ns.update(over)
    return argparse.Namespace(**ns)


def _discover(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    submissions: Any,
    authored: Any = None,
    resolved: Any = (7, "A Person"),
    notes: Optional[List[str]] = None,
    **over: Any,
) -> "List[List[str]]":
    """Run `_gather_dynamic_drafts` over a seeded corpus. `submissions` and
    `authored` answer the two Datatracker lookups (url -> body or None);
    `resolved` is what resolving the author gives. Returns the name lists
    handed to the downloader. Without `notes` it makes the same call the
    caller made before notes existed."""
    _seed(str(tmp_path), *_SEEDED)
    monkeypatch.setattr(
        recent_drafts, "_get_json", lambda url, timeout=10.0: submissions(url)
    )
    monkeypatch.setattr(
        author,
        "_get_json",
        lambda url, timeout=10.0: (authored or (lambda u: None))(url),
    )
    monkeypatch.setattr(sequencer, "resolve_person", lambda *a, **k: resolved)
    monkeypatch.setattr(sequencer, "_persist_author_name", lambda *a, **k: None)
    fetched: List[List[str]] = []
    monkeypatch.setattr(
        sequencer,
        "process_extra_drafts",
        lambda names, *a, **k: fetched.append(list(names)),
    )
    extra: Dict[str, Any] = {} if notes is None else {"note_fn": notes.append}
    sequencer._gather_dynamic_drafts(
        _args(**over), str(tmp_path), {}, Verbosity.QUIET, **extra
    )
    return fetched


def _remaining(tmp_path: Path) -> "set[str]":
    return set(os.listdir(drafts_dir(str(tmp_path))))


def _later_page_fails(url: str) -> Optional[Dict[str, Any]]:
    if "offset=200" in url:
        return None
    return {"objects": [{"name": "draft-foo-bar"}], "meta": {"next": _NEXT}}


def test_failed_first_page_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fetched = _discover(monkeypatch, tmp_path, lambda url: None)
    assert _remaining(tmp_path) == set(_SEEDED)
    assert fetched == []


def test_failed_later_page_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fetched = _discover(monkeypatch, tmp_path, _later_page_fails)
    assert _remaining(tmp_path) == set(_SEEDED)
    assert fetched == []


@pytest.mark.parametrize(
    "body",
    [{"detail": "throttled"}, {"meta": {}}, {"objects": None, "meta": {}}, {"objects": []}],
)
def test_listing_without_objects_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: Dict[str, Any]
) -> None:
    fetched = _discover(monkeypatch, tmp_path, lambda url: body)
    assert _remaining(tmp_path) == set(_SEEDED)
    assert fetched == []


def test_malformed_later_page_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(url: str) -> Dict[str, Any]:
        if "offset=200" in url:
            return {"detail": "throttled"}
        return {"objects": [{"name": "draft-foo-bar"}], "meta": {"next": _NEXT}}

    fetched = _discover(monkeypatch, tmp_path, answer)
    assert _remaining(tmp_path) == set(_SEEDED)
    assert fetched == []


def test_author_listing_without_objects_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    window = {"objects": [{"name": "draft-foo-bar"}], "meta": {}}
    notes: List[str] = []
    fetched = _discover(
        monkeypatch,
        tmp_path,
        lambda url: window,
        authored=lambda url: {"detail": "throttled"},
        author="A Person",
        notes=notes,
    )
    assert fetched == [["draft-foo-bar"]]
    assert _remaining(tmp_path) == set(_SEEDED)
    assert len(notes) == 1 and "author draft lookup failed" in notes[0]


def test_failed_new_draft_lookup_is_noted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes: List[str] = []
    _discover(monkeypatch, tmp_path, lambda url: None, notes=notes)
    assert len(notes) == 1 and "new-draft discovery failed" in notes[0]


def test_a_successful_empty_window_still_prunes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes: List[str] = []
    _discover(
        monkeypatch,
        tmp_path,
        lambda url: {"objects": [], "meta": {}},
        notes=notes,
    )
    assert _remaining(tmp_path) == set()
    assert notes == []


def test_failed_author_lookup_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    window = {"objects": [{"name": "draft-foo-bar"}], "meta": {}}
    notes: List[str] = []
    fetched = _discover(
        monkeypatch, tmp_path, lambda url: window, author="A Person", notes=notes
    )
    # The window is fetched, but the unknown author set must not shrink `keep`.
    assert fetched == [["draft-foo-bar"]]
    assert _remaining(tmp_path) == set(_SEEDED)
    assert len(notes) == 1 and "author draft lookup failed" in notes[0]


def test_unresolved_author_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`resolve_person` returns None for a failed request as well as for no
    match; the author's drafts are unknown either way."""
    window = {"objects": [{"name": "draft-foo-bar"}], "meta": {}}
    notes: List[str] = []
    fetched = _discover(
        monkeypatch,
        tmp_path,
        lambda url: window,
        author="A Person",
        resolved=None,
        notes=notes,
    )
    assert fetched == [["draft-foo-bar"]]
    assert _remaining(tmp_path) == set(_SEEDED)
    assert len(notes) == 1 and "author resolution failed" in notes[0]

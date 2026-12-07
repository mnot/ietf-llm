"""A failed Datatracker document listing must not rewrite what the last good
gather recorded: the documents manifest, the downloaded drafts, the RFC list.

`_get_json` is stubbed at the Datatracker boundary (None is its "could not read"
answer), so these drive the real paging in `iter_group_documents`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

from ietf_llm.gather.sources import datatracker, drafts as drafts_mod
from ietf_llm.net.datatracker import DatatrackerUnavailable
from ietf_llm.gather.sources import meetings, session_polls
from ietf_llm.gather.sources.documents_manifest import (
    load_workspace_manifest,
    save_documents_manifest,
)
from ietf_llm.log import Verbosity

_PREVIOUS = {
    "draft-ietf-wg1-a": {"expires": "2027-01-01T00:00:00Z", "state": "active"},
    "draft-ietf-wg1-b": {"expires": "2027-02-01T00:00:00Z", "state": "rfc"},
    "rfc9999": {"expires": "", "state": "rfc"},
}
_NEXT = "https://datatracker.ietf.org/api/v1/doc/document/?offset=1&limit=1"


def _draft(name: str, state_uri: str = "/api/v1/doc/state/1/") -> Dict[str, Any]:
    return {
        "name": name,
        "rev": "02",
        "expires": "2027-03-01T00:00:00Z",
        "states": [state_uri],
    }


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    pages: Callable[[str], Optional[Dict[str, Any]]],
    group: Optional[Dict[str, Any]] = {"id": 1},  # noqa: B006
) -> None:
    """Answer every Datatracker JSON request through `pages(url)`; `group` is
    what the group-record lookup returns (None: it failed)."""
    monkeypatch.setattr(
        datatracker,
        "_get_json",
        lambda path_or_url, timeout=10.0: pages(path_or_url),  # noqa: ARG005
    )
    monkeypatch.setattr(drafts_mod, "get_group_type", lambda wg: "ietf")
    monkeypatch.setattr(drafts_mod, "fetch_group_object", lambda wg: group)


def _forbid_downloads(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    asked: List[str] = []

    def spy(tasks: Any, verbose: Any) -> List[str]:  # noqa: ARG001
        asked.extend(url for url, _ in tasks)
        return []

    monkeypatch.setattr(drafts_mod, "_download_files_parallel", spy)
    return asked


def _seed(dest: Path) -> str:
    save_documents_manifest("wg1", _PREVIOUS)
    draft_file = dest / "drafts" / "draft-ietf-wg1-a-02.txt"
    draft_file.parent.mkdir(parents=True)
    draft_file.write_text("kept")
    return str(draft_file)


def test_total_outage_keeps_manifest_and_drafts(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, lambda url: None)
    asked = _forbid_downloads(monkeypatch)
    kept = _seed(tmp_path)
    notes: List[str] = []

    result = drafts_mod.process_documents(
        "wg1", str(tmp_path), Verbosity.QUIET, note_fn=notes.append
    )

    assert result == []
    assert asked == []
    assert load_workspace_manifest("wg1") == _PREVIOUS
    assert os.path.exists(kept)
    assert notes and "keeping the existing documents manifest" in notes[0]


def test_unreadable_group_record_keeps_manifest(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the group record the type defaults to ietf, so an IRTF group's
    drafts would all miss the `draft-ietf-` prefix and the listing would look
    empty even though every page was read."""

    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "/doc/state/" in url:
            return {"objects": [{"resource_uri": "/api/v1/doc/state/1/", "slug": "active"}]}
        return {"objects": [_draft("draft-irtf-wg1-a")], "meta": {}}

    _serve(monkeypatch, pages, group=None)
    asked = _forbid_downloads(monkeypatch)
    _seed(tmp_path)

    assert drafts_mod.process_documents("wg1", str(tmp_path), Verbosity.QUIET) == []

    assert asked == []
    assert load_workspace_manifest("wg1") == _PREVIOUS


def test_second_page_failure_keeps_manifest(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "/doc/state/" in url:
            return {"objects": [{"resource_uri": "/api/v1/doc/state/1/", "slug": "active"}]}
        if "offset=1" in url:
            return None
        return {
            "objects": [_draft("draft-ietf-wg1-a")],
            "meta": {"next": _NEXT},
        }

    _serve(monkeypatch, pages)
    asked = _forbid_downloads(monkeypatch)
    _seed(tmp_path)

    assert drafts_mod.process_documents("wg1", str(tmp_path), Verbosity.QUIET) == []

    assert asked == []
    assert load_workspace_manifest("wg1") == _PREVIOUS


def test_state_lookup_failure_keeps_previous_states(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "/doc/state/" in url:
            return None
        if "type=rfc" in url:
            return {"objects": [{"name": "rfc9999"}], "meta": {}}
        return {
            "objects": [_draft("draft-ietf-wg1-a"), _draft("draft-ietf-wg1-b")],
            "meta": {},
        }

    _serve(monkeypatch, pages)
    _forbid_downloads(monkeypatch)
    _seed(tmp_path)

    drafts_mod.process_documents("wg1", str(tmp_path), Verbosity.QUIET)

    saved = load_workspace_manifest("wg1")
    assert saved["draft-ietf-wg1-a"]["state"] == "active"
    assert saved["draft-ietf-wg1-b"]["state"] == "rfc"
    assert saved["rfc9999"]["state"] == "rfc"


def test_a_group_with_no_documents_is_not_a_failure(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful empty listing still rewrites the manifest: only an
    unreadable one is treated as unknown."""
    _serve(monkeypatch, lambda url: {"objects": [], "meta": {}})
    _forbid_downloads(monkeypatch)
    _seed(tmp_path)

    drafts_mod.process_documents("wg1", str(tmp_path), Verbosity.QUIET)

    assert load_workspace_manifest("wg1") == {}


def test_iter_group_documents_raises_on_an_unreadable_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "offset=1" in url:
            return None
        return {"objects": [{"name": "x"}], "meta": {"next": _NEXT}}

    _serve(monkeypatch, pages)
    got: List[str] = []
    with pytest.raises(DatatrackerUnavailable):
        for obj in datatracker.iter_group_documents("wg1", "draft"):
            got.append(obj["name"])
    assert got == ["x"]


def test_material_revs_degrades_to_what_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "type=minutes" in url:
            return {"objects": [{"name": "minutes-1-wg1", "rev": "01"}], "meta": {}}
        return None

    _serve(monkeypatch, pages)
    assert meetings._material_revs("wg1") == {"minutes-1-wg1": "01"}


def test_material_revs_reads_later_kinds_after_a_failed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pages(url: str) -> Optional[Dict[str, Any]]:
        if "type=agenda" in url:
            return {"objects": [{"name": "agenda-1-wg1", "rev": "02"}], "meta": {}}
        return None

    _serve(monkeypatch, pages)
    assert meetings._material_revs("wg1") == {"agenda-1-wg1": "02"}


def test_session_polls_degrade_to_nothing_written(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, lambda url: None)
    assert session_polls.process_session_polls("wg1", str(tmp_path)) == []

"""`fetch_wg_roles` follows Tastypie paging."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm.digest.overview import _digest_path, _leadership_summary, _section_lines
from ietf_llm.gather.sources import datatracker
from ietf_llm.log import Verbosity
from ietf_llm.mcp.corpus import tool_list_files
from ietf_llm.mcp.grep import tool_grep_corpus
from ietf_llm.paths import get_cache_dir, get_wg_file_cache_dir
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import InMemoryKvStore
from ietf_llm.people import build as people_build
from ietf_llm.people.build import build_registry
from ietf_llm.people.digest import write_people_digest

#: conftest stubs this out for every test; these tests drive the real one.
_REAL_INGEST_ROLES = people_build._ingest_datatracker_roles


def _row(n: int) -> Dict[str, Any]:
    return {
        "name": "/api/v1/name/rolename/chair/",
        "email": f"/api/v1/person/email/p{n}@example.com/",
        "person": f"/api/v1/person/person/{n}/",
    }


def _stub(monkeypatch: pytest.MonkeyPatch, pages: List[Optional[Dict[str, Any]]]) -> List[str]:
    """Serve `pages` in order for the role query; record the paths asked."""
    asked: List[str] = []

    def fake_get(path: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:  # noqa: ARG001
        asked.append(path)
        return pages[len(asked) - 1]

    monkeypatch.setattr(datatracker, "_get_json", fake_get)
    monkeypatch.setattr(
        datatracker,
        "fetch_person_names",
        lambda urls: {u: f"Person {u.rstrip('/').rsplit('/', 1)[-1]}" for u in urls},
    )
    return asked


def test_roles_beyond_the_first_page_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    nxt = "/api/v1/group/role/?group__acronym=big&limit=200&offset=200"
    asked = _stub(
        monkeypatch,
        [
            {"objects": [_row(n) for n in range(1, 4)], "meta": {"next": nxt}},
            {"objects": [_row(n) for n in range(4, 6)], "meta": {"next": None}},
        ],
    )
    roles = datatracker.fetch_wg_roles("big", Verbosity.QUIET)
    assert [r.name for r in roles] == [f"Person {n}" for n in range(1, 6)]
    assert "limit=200" in asked[0] and asked[1] == nxt


def test_a_failed_later_page_is_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    nxt = "/api/v1/group/role/?group__acronym=big&limit=200&offset=200"
    _stub(
        monkeypatch,
        [{"objects": [_row(1)], "meta": {"next": nxt}}, None],
    )
    assert datatracker.fetch_wg_roles("big", Verbosity.QUIET) is None


def test_a_null_objects_page_is_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, [{"objects": None, "meta": {"next": None}}])
    assert datatracker.fetch_wg_roles("big", Verbosity.QUIET) is None


# --- an outage keeps the saved leadership ------------------------------------


def _gather_people(monkeypatch: pytest.MonkeyPatch, pages: List[Optional[Dict[str, Any]]]) -> str:
    """Build the registry and people digest as a gather does; return the
    cache dir."""
    _stub(monkeypatch, pages)
    monkeypatch.setattr(people_build, "_ingest_datatracker_roles", _REAL_INGEST_ROLES)
    cache = get_wg_file_cache_dir("wg")
    registry = build_registry("wg", verbose=Verbosity.QUIET)
    write_people_digest("wg", cache, registry, verbose=Verbosity.QUIET)
    return cache


def _leadership(cache: str) -> "tuple[str, str]":
    people = _digest_path(cache, "wg", "people")
    section = "\n".join(_section_lines(people, "Working Group leadership"))
    return section, _leadership_summary(cache, "wg")


@pytest.mark.parametrize("failed", [None, {"detail": "throttled"}], ids=["outage", "malformed"])
def test_a_failed_roles_fetch_keeps_the_saved_leadership(
    isolated_home: Any, monkeypatch: pytest.MonkeyPatch, failed: Optional[Dict[str, Any]]
) -> None:
    assert isolated_home
    good = {"objects": [_row(1), _row(2)], "meta": {"next": None}}
    before = _leadership(_gather_people(monkeypatch, [good]))
    assert "**Chairs:** Person 1, Person 2" in before[1]
    assert _leadership(_gather_people(monkeypatch, [failed])) == before


def test_saved_roles_stay_out_of_the_read_tools_but_travel_with_the_corpus(
    isolated_home: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The file holds chair emails as raw JSON; the read tools serve `files/`,
    # while a cloud version carries the whole corpus root.
    assert isolated_home
    _gather_people(monkeypatch, [{"objects": [_row(1)], "meta": {"next": None}}])
    root = Path(get_cache_dir()) / "wg"
    assert (root / "roles.json").is_file()
    assert "roles.json" not in tool_list_files("wg")
    hits = tool_grep_corpus("wg", "p1@example.com")
    assert "people.md" in hits and "roles.json" not in hits

    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()), FileBlobStore(str(tmp_path / "bucket")), str(tmp_path / "scratch")
    )
    store.publish("wg", str(root), "v1")
    manifest = json.loads((tmp_path / "bucket" / "corpora" / "wg" / "versions" / "v1" / "manifest.json").read_text())
    assert "roles.json" in manifest["files"]
    fresh = tmp_path / "fresh" / "wg"
    assert store.seed_workspace("wg", str(fresh)) == "v1"
    assert (fresh / "roles.json").read_text() == (root / "roles.json").read_text()


def test_an_empty_roles_reply_clears_the_leadership(
    isolated_home: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isolated_home
    _gather_people(monkeypatch, [{"objects": [_row(1)], "meta": {"next": None}}])
    cache = _gather_people(monkeypatch, [{"objects": [], "meta": {"next": None}}])
    assert _leadership(cache)[1] == "_(no leadership recorded)_"

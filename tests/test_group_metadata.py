"""Tests for the Datatracker group-metadata helpers in `net.datatracker`.

`get_mailing_list_name` / `get_group_resources` read the group record
and its Additional Resources from the API. We stub `_fetch_object`
(and clear the lru_caches) so no HTTP is hit. The load-bearing case is
the httpbis-style off-IETF list: the primary `list_email` is at w3.org,
so the IMAP archive name must come from the `mailing_list_archive`
Additional Resource (`httpbisa`), not the list_email local part.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import pytest
import requests

from ietf_llm import log
from ietf_llm.net import datatracker as datatracker_api


def _stub_api(
    monkeypatch: pytest.MonkeyPatch,
    group: Optional[Dict[str, Any]],
    resources: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Stub datatracker_api._fetch_object: group record by acronym, extresources
    by group id. Clears the per-process caches first."""
    datatracker_api.clear_group_caches()

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        if "/group/group/" in url:
            return {"objects": [group] if group else [], "meta": {}}
        if "/group/groupextresource/" in url:
            return {"objects": resources or [], "meta": {}}
        return None

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)


def test_mailing_list_name_primary_for_ietf_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(monkeypatch, {"id": 1, "list_email": "tls@ietf.org"})
    # An ietf.org list uses its local part directly; no resource lookup.
    assert datatracker_api.get_mailing_list_name("tls") == "tls"


def test_mailing_list_name_falls_back_to_alternate_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # httpbis: list hosted at w3.org, IETF mirror named `httpbisa`.
    _stub_api(
        monkeypatch,
        {"id": 1718, "list_email": "ietf-http-wg@w3.org"},
        [
            {
                "name": "/api/v1/name/extresourcename/mailing_list_archive/",
                "value": "https://mailarchive.ietf.org/arch/browse/httpbisa/",
            },
            {
                "name": "/api/v1/name/extresourcename/github_org/",
                "value": "https://github.com/httpwg/",
            },
        ],
    )
    assert datatracker_api.get_mailing_list_name("httpbis") == "httpbisa"


def test_mailing_list_name_external_without_alternate_keeps_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Off-IETF list but no mailing_list_archive resource → best-effort
    # primary local part (mail sync will just find nothing, gracefully).
    _stub_api(monkeypatch, {"id": 2, "list_email": "some-list@example.com"}, [])
    assert datatracker_api.get_mailing_list_name("foo") == "some-list"


def test_mailing_list_name_no_record_uses_shortname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(monkeypatch, None)
    assert datatracker_api.get_mailing_list_name("ghostwg") == "ghostwg"


def test_group_resources_parses_slug_label_and_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(
        monkeypatch,
        {"id": 1718, "list_email": "ietf-http-wg@w3.org"},
        [
            {
                "name": "/api/v1/name/extresourcename/webpage/",
                "display_name": "home page",
                "value": "https://httpwg.org/",
            },
            {
                "name": "/api/v1/name/extresourcename/zulip/",
                # No display_name → falls back to slug.
                "value": "https://zulip.ietf.org/#narrow/stream/225-httpbis",
            },
        ],
    )
    by_slug = {slug: (label, value) for slug, label, value in
               datatracker_api.get_group_resources("httpbis")}
    assert by_slug["webpage"] == ("home page", "https://httpwg.org/")
    assert by_slug["zulip"][0] == "zulip"  # slug fallback
    assert by_slug["zulip"][1].endswith("225-httpbis")


def _stub_failing_resources(
    monkeypatch: pytest.MonkeyPatch, group: Dict[str, Any]
) -> List[str]:
    """Group lookup succeeds; the extresource request fails. Returns the URLs asked."""
    datatracker_api.clear_group_caches()
    asked: List[str] = []

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        asked.append(url)
        if "/group/group/" in url:
            return {"objects": [group], "meta": {}}
        return None

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)
    return asked


def test_failed_resources_request_is_not_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_failing_resources(monkeypatch, {"id": 1718})
    assert datatracker_api.get_group_resources("httpbis") is None


def test_failed_resources_request_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_failing_resources(monkeypatch, {"id": 1718})
    assert datatracker_api.get_group_resources("httpbis") is None
    resources = [
        {
            "name": "/api/v1/name/extresourcename/webpage/",
            "value": "https://httpwg.org/",
        }
    ]

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        if "/group/groupextresource/" in url:
            return {"objects": resources, "meta": {}}
        return None

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)
    assert datatracker_api.get_group_resources("httpbis") == (
        ("webpage", "webpage", "https://httpwg.org/"),
    )


def _stub_bodies(
    monkeypatch: pytest.MonkeyPatch, group_body: Dict[str, Any], resources_body: Dict[str, Any]
) -> None:
    datatracker_api.clear_group_caches()

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        if "/group/group/" in url:
            return group_body
        return resources_body

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)


@pytest.mark.parametrize(
    "body", [{"detail": "throttled"}, {"meta": {}}, {"objects": None, "meta": {}}, {"objects": []}]
)
def test_resources_body_without_objects_is_not_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch, body: Dict[str, Any]
) -> None:
    _stub_bodies(monkeypatch, {"objects": [{"id": 1718}], "meta": {}}, body)
    assert datatracker_api.get_group_resources("httpbis") is None
    assert "httpbis" not in datatracker_api._resources_cache


@pytest.mark.parametrize(
    "body", [{"detail": "throttled"}, {"meta": {}}, {"objects": None, "meta": {}}, {"objects": []}]
)
def test_group_body_without_objects_is_unavailable_not_absent(
    monkeypatch: pytest.MonkeyPatch, body: Dict[str, Any]
) -> None:
    _stub_bodies(monkeypatch, body, {"objects": [], "meta": {}})
    assert datatracker_api.lookup_group("httpbis").unavailable
    assert "httpbis" not in datatracker_api._group_cache
    assert datatracker_api.get_group_resources("httpbis") is None


def test_group_with_no_resources_is_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(monkeypatch, {"id": 1718}, [])
    assert datatracker_api.get_group_resources("httpbis") == ()


def test_failed_group_lookup_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(datatracker_api, "_fetch_object", lambda *a, **k: None)
    assert datatracker_api.fetch_group_object("httpbis") is None
    assert datatracker_api.get_group_resources("httpbis") is None
    # Datatracker comes back: a later call must not keep answering from the failure.
    _stub_api(monkeypatch, {"id": 1718, "name": "HTTP"}, [])
    assert datatracker_api.fetch_group_object("httpbis") == {"id": 1718, "name": "HTTP"}
    assert datatracker_api.get_group_resources("httpbis") == ()


def test_a_missing_group_has_no_resources_rather_than_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(monkeypatch, None)  # Datatracker answers: no such group
    assert datatracker_api.get_group_resources("ghostwg") == ()


def test_group_caches_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_api(monkeypatch, {"id": 1})
    for i in range(datatracker_api._CACHE_MAX + 5):
        datatracker_api.get_group_resources(f"wg{i}")
    assert len(datatracker_api._resources_cache) <= datatracker_api._CACHE_MAX
    assert len(datatracker_api._group_cache) <= datatracker_api._CACHE_MAX


def test_mailing_list_name_unknown_when_off_ietf_resources_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # httpbis's list is at w3.org; guessing the local part syncs a folder the
    # IMAP server does not have.
    _stub_failing_resources(
        monkeypatch, {"id": 1718, "list_email": "ietf-http-wg@w3.org"}
    )
    assert datatracker_api.get_mailing_list_name("httpbis") is None


def test_mailing_list_name_ietf_list_needs_no_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_failing_resources(monkeypatch, {"id": 1, "list_email": "tls@ietf.org"})
    assert datatracker_api.get_mailing_list_name("tls") == "tls"


def test_group_state_and_area(monkeypatch: pytest.MonkeyPatch) -> None:
    # State comes off the group record; area resolves the parent link.
    datatracker_api.clear_group_caches()

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        if "/group/group/?acronym=" in url:
            return {"objects": [{
                "id": 1718,
                "state": "/api/v1/name/groupstatename/active/",
                "parent": "/api/v1/group/group/2412/",
            }], "meta": {}}
        if "/group/group/2412/" in url:
            return {"acronym": "wit", "name": "Web and Internet Transport"}
        return None

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)
    assert datatracker_api.get_group_state("httpbis") == "active"
    assert datatracker_api.get_group_area("httpbis") == ("wit", "Web and Internet Transport")


def test_group_name(monkeypatch: pytest.MonkeyPatch) -> None:
    datatracker_api.clear_group_caches()

    def fake_fetch(
        url: str, headers: Optional[Dict[str, str]] = None,  # noqa: ARG001
    ) -> Optional[Dict[str, Any]]:
        if "/group/group/?acronym=" in url:
            return {"objects": [{"id": 1718, "name": "HTTP"}], "meta": {}}
        return None

    monkeypatch.setattr(datatracker_api, "_fetch_object", fake_fetch)
    assert datatracker_api.get_group_name("httpbis") == "HTTP"
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(datatracker_api, "_fetch_object", lambda *a, **k: None)
    assert datatracker_api.get_group_name("nope") is None


# --- group.md writer + overview surfacing --------------------------------


def test_write_group_info_renders_file(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.gather.sources import group_info
    from ietf_llm.paths import group_path

    monkeypatch.setattr(group_info, "get_group_name", lambda wg: "HTTP")
    monkeypatch.setattr(group_info, "get_group_state", lambda wg: "active")
    monkeypatch.setattr(
        group_info, "get_group_area", lambda wg: ("wit", "Web and Internet Transport")
    )
    monkeypatch.setattr(
        group_info, "get_group_resources",
        lambda wg: (("github_org", "repositories", "https://github.com/httpwg/"),),
    )
    written = group_info.write_group_info("httpbis", str(tmp_path), log.Verbosity.QUIET)
    assert written
    text = open(group_path(str(tmp_path)), encoding="utf-8").read()
    assert "**Name:** HTTP" in text
    assert "**Status:** active" in text
    assert "**Area:** Web and Internet Transport (wit)" in text
    assert "- repositories: https://github.com/httpwg/" in text


def test_write_group_info_keeps_file_when_resources_unreadable(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.gather.sources import group_info
    from ietf_llm.paths import group_path

    path = group_path(str(tmp_path))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# httpbis\n\n## Resources\n- repositories: https://github.com/httpwg/\n")
    monkeypatch.setattr(group_info, "get_group_name", lambda wg: "HTTP")
    monkeypatch.setattr(group_info, "get_group_state", lambda wg: "active")
    monkeypatch.setattr(group_info, "get_group_area", lambda wg: None)
    monkeypatch.setattr(group_info, "get_group_resources", lambda wg: None)
    assert group_info.write_group_info("httpbis", str(tmp_path), log.Verbosity.QUIET) == []
    assert "https://github.com/httpwg/" in open(path, encoding="utf-8").read()


class _Reply:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.headers: Dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)  # type: ignore[arg-type]

    def json(self) -> Any:
        return self._body


_HTTPBIS = {
    "id": 1718,
    "name": "HTTP",
    "state": "/api/v1/name/groupstatename/active/",
    "parent": "/api/v1/group/group/2412/",
}


def _datatracker_with_parent(parent: _Reply) -> Any:
    def get(url: str, **_kw: Any) -> _Reply:
        if "acronym=" in url:
            return _Reply(200, {"objects": [_HTTPBIS], "meta": {}})
        if "/group/groupextresource/" in url:
            return _Reply(200, {"objects": [], "meta": {}})
        return parent

    return get


@pytest.mark.parametrize("parent", [_Reply(503, None), _Reply(200, ["not", "a", "group"])])
def test_write_group_info_keeps_the_area_when_the_parent_is_unreadable(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, parent: _Reply,
) -> None:
    from ietf_llm.gather.sources import group_info
    from ietf_llm.paths import group_path

    good = _Reply(200, {"acronym": "wit", "name": "Web and Internet Transport"})
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(datatracker_api, "governed_get", _datatracker_with_parent(good))
    assert group_info.write_group_info("httpbis", str(tmp_path), log.Verbosity.QUIET)
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(datatracker_api, "governed_get", _datatracker_with_parent(parent))
    group_info.write_group_info("httpbis", str(tmp_path), log.Verbosity.QUIET)
    text = open(group_path(str(tmp_path)), encoding="utf-8").read()
    assert "**Area:** Web and Internet Transport (wit)" in text
    datatracker_api.clear_group_caches()


def test_write_group_info_first_file_without_resources_when_unreadable(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.gather.sources import group_info
    from ietf_llm.paths import group_path

    monkeypatch.setattr(group_info, "get_group_name", lambda wg: "HTTP")
    monkeypatch.setattr(group_info, "get_group_state", lambda wg: "active")
    monkeypatch.setattr(group_info, "get_group_area", lambda wg: None)
    monkeypatch.setattr(group_info, "get_group_resources", lambda wg: None)
    assert group_info.write_group_info("httpbis", str(tmp_path), log.Verbosity.QUIET)
    text = open(group_path(str(tmp_path)), encoding="utf-8").read()
    assert "**Status:** active" in text
    assert "## Resources" not in text


def test_write_group_info_noop_when_empty(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.gather.sources import group_info
    from ietf_llm.paths import group_path

    monkeypatch.setattr(group_info, "get_group_name", lambda wg: None)
    monkeypatch.setattr(group_info, "get_group_state", lambda wg: None)
    monkeypatch.setattr(group_info, "get_group_area", lambda wg: None)
    monkeypatch.setattr(group_info, "get_group_resources", lambda wg: ())
    assert group_info.write_group_info("x-foo", str(tmp_path), log.Verbosity.QUIET) == []
    assert not os.path.exists(group_path(str(tmp_path)))


def test_overview_surfaces_group_facts(tmp_path: Any) -> None:
    from ietf_llm.digest.overview import build_overview
    from ietf_llm.paths import group_path

    # A cache with just group.md still surfaces status / area / resources.
    gpath = group_path(str(tmp_path))
    with open(gpath, "w", encoding="utf-8") as fh:
        fh.write(
            "# httpbis — working group metadata\n\n"
            "**Status:** active\n"
            "**Area:** Web and Internet Transport (wit)\n\n"
            "## Resources\n"
            "- home page: https://httpwg.org/\n"
        )
    out = build_overview("httpbis", str(tmp_path))
    assert "**Status:** active" in out
    assert "**Area:** Web and Internet Transport (wit)" in out
    assert "## Resources" in out
    assert "- home page: https://httpwg.org/" in out


def test_lookup_group_tells_absent_from_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_api(monkeypatch, {"id": 1, "acronym": "tls"})
    assert datatracker_api.lookup_group("tls").group == {"id": 1, "acronym": "tls"}
    _stub_api(monkeypatch, None)  # 200 with no objects: Datatracker says no such group
    absent = datatracker_api.lookup_group("ghostwg")
    assert absent.group is None and not absent.unavailable
    monkeypatch.setattr(datatracker_api, "_fetch_object", lambda *a, **k: None)
    datatracker_api.clear_group_caches()
    down = datatracker_api.lookup_group("tls")
    assert down.group is None and down.unavailable
    assert datatracker_api.fetch_group_object("tls") is None  # unchanged signature


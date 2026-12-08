"""The Datatracker client (`net.datatracker`) and the listing rule its callers
now share: a page that is not a listing (`objects` list plus `meta` block) is
no answer, never the end of the listing or an empty one.

The caller tests feed each moved caller a malformed page and check it takes
the same path it takes for an outage."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import pytest
import requests

from ietf_llm import live_lookup
from ietf_llm.gather.sources import datatracker, datatracker_history, document_authors, meetings
from ietf_llm.live_lookup import drafts as live_drafts
from ietf_llm.live_lookup import meetings as live_meetings
from ietf_llm.live_lookup import reviews as live_reviews
from ietf_llm.live_lookup.cache import LiveUnavailable
from ietf_llm.log import Verbosity
from ietf_llm.net import datatracker as dt_client
from ietf_llm.net.datatracker import DatatrackerUnavailable, iter_objects


def _page(objects: List[Any], nxt: Optional[str] = None) -> Dict[str, Any]:
    return {"meta": {"next": nxt}, "objects": objects}


#: 200 replies that are not a listing: no `meta`, an error body, no `objects`.
_MALFORMED = [{"objects": [{"id": 1}]}, {"detail": "throttled"}, {"objects": None, "meta": {}}]


# --- iter_objects -----------------------------------------------------------


def test_iter_objects_follows_next_verbatim() -> None:
    pages = {"/a": _page([1, 2], "/a?offset=2"), "/a?offset=2": _page([3])}
    asked: List[str] = []

    def fetch(url: str) -> Optional[Dict[str, Any]]:
        asked.append(url)
        return pages[url]

    assert list(iter_objects("/a", fetch)) == [1, 2, 3]
    assert asked == ["/a", "/a?offset=2"]


@pytest.mark.parametrize("bad", [None, *_MALFORMED, _page([], nxt=5)])  # type: ignore[arg-type]
def test_a_bad_page_fails_the_walk_after_the_pages_before_it(bad: Any) -> None:
    pages = {"/a": _page([1], "/b"), "/b": bad}
    got: List[Any] = []
    with pytest.raises(DatatrackerUnavailable):
        for obj in iter_objects("/a", pages.get):
            got.append(obj)
    assert got == [1]


def test_max_pages_bounds_the_walk() -> None:
    asked: List[str] = []

    def fetch(url: str) -> Dict[str, Any]:
        asked.append(url)
        return _page([url], url + "+")

    assert list(iter_objects("/a", fetch, max_pages=2)) == ["/a", "/a+"]
    assert len(asked) == 2


def test_an_empty_listing_is_an_answer() -> None:
    assert list(iter_objects("/a", lambda url: _page([]))) == []


# --- get_json ---------------------------------------------------------------


class _Resp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self._body = body
        self.headers: Dict[str, str] = {}
        self.text = ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)  # type: ignore[arg-type]

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _answer(monkeypatch: pytest.MonkeyPatch, resp: Any) -> None:
    def get(url: str, **_kw: Any) -> Any:
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(dt_client, "governed_get", get)


def test_get_json_reads_a_404_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, _Resp(404))
    assert dt_client.get_json("https://datatracker.ietf.org/api/v1/x/") is None


_REAL_GET_JSON = datatracker._get_json


def test_a_gather_404_warns_and_a_live_one_does_not(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_home: Any
) -> None:
    # Gather's charter, person and email lookups are diagnosed from this line;
    # a live lookup reports "no such thing" itself.
    assert isolated_home
    monkeypatch.delenv("IETF_LLM_LOG_FORMAT", raising=False)
    monkeypatch.setattr(datatracker, "_get_json", _REAL_GET_JSON)
    _answer(monkeypatch, _Resp(404))
    assert datatracker._get_json("/api/v1/doc/document/charter-ietf-nope/") is None
    assert "[WARN]" in capsys.readouterr().err
    assert live_lookup.cache._fetch_json("https://datatracker.ietf.org/api/v1/x/") is None
    assert "[WARN]" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "resp",
    [_Resp(503), _Resp(200, ValueError("not json")), _Resp(200, [1]), requests.ConnectionError("down")],
)
def test_get_json_raises_when_there_is_no_answer(monkeypatch: pytest.MonkeyPatch, resp: Any) -> None:
    _answer(monkeypatch, resp)
    with pytest.raises(DatatrackerUnavailable):
        dt_client.get_json("https://datatracker.ietf.org/api/v1/x/")


def test_unavailable_is_a_request_exception() -> None:
    # So the live path's outage handling (and any other) covers it unchanged.
    assert issubclass(DatatrackerUnavailable, requests.RequestException)


def test_quiet_leaves_the_report_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_home: Any
) -> None:
    # The groups singleton reports at PROGRESS, not as a warning.
    assert isolated_home
    monkeypatch.delenv("IETF_LLM_LOG_FORMAT", raising=False)
    _answer(monkeypatch, _Resp(414))
    with pytest.raises(DatatrackerUnavailable) as err:
        dt_client.get_json("https://datatracker.ietf.org/api/v1/x/", quiet=True)
    assert err.value.status == 414
    assert capsys.readouterr().err == ""


# --- group records ----------------------------------------------------------


@pytest.mark.parametrize("resp", [_Resp(404), _Resp(503), _Resp(200, [1])])
def test_a_group_lookup_with_no_answer_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, resp: Any
) -> None:
    dt_client.clear_group_caches()
    _answer(monkeypatch, resp)
    assert dt_client.lookup_group("httpbis").unavailable
    assert "httpbis" not in dt_client._group_cache


def test_an_unreadable_parent_is_unavailable_not_no_area(monkeypatch: pytest.MonkeyPatch) -> None:
    dt_client.clear_group_caches()

    def get(url: str, **_kw: Any) -> _Resp:
        if "acronym=" in url:
            return _Resp(200, _page([{"id": 1, "parent": "/api/v1/group/group/2/"}]))
        return _Resp(200, ["not", "a", "group"])

    monkeypatch.setattr(dt_client, "governed_get", get)
    assert dt_client.get_group_area("httpbis") is None
    dt_client.clear_group_caches()
    _answer(monkeypatch, _Resp(200, _page([{"id": 1}])))
    assert dt_client.get_group_area("httpbis") == ()
    dt_client.clear_group_caches()
    _answer(monkeypatch, _Resp(503))
    assert dt_client.get_group_area("httpbis") is None


# --- gather callers: a malformed page is a failed read ----------------------
#
# These callers already read an error body as a failure; a page with rows but
# no `meta` was the case they took as an answer.


def _serve(module: Any, monkeypatch: pytest.MonkeyPatch, route: Callable[[str], Any]) -> None:
    monkeypatch.setattr(module, "_get_json", lambda path, timeout=10.0, **_kw: route(path))


def test_roles_from_a_malformed_page_are_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"name": "/api/v1/name/rolename/chair/", "email": "/api/v1/person/email/a@x.example/",
           "person": "/api/v1/person/person/1/"}
    _serve(datatracker, monkeypatch, lambda path: {"objects": [row]} if "/group/role/" in path else None)
    assert datatracker.fetch_wg_roles("x", Verbosity.QUIET) is None


def test_state_slugs_from_a_malformed_page_are_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(datatracker, monkeypatch, lambda path: {"objects": [{"resource_uri": "/s/1/", "slug": "active"}]})
    assert datatracker.draft_state_slugs() == {}


def test_person_names_from_a_malformed_page_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(datatracker, monkeypatch, lambda path: {"objects": [{"resource_uri": "/api/v1/person/person/1/", "name": "A"}]})
    assert datatracker.fetch_person_names(["/api/v1/person/person/1/"]) == {}


def test_history_is_incomplete_after_a_malformed_page(monkeypatch: pytest.MonkeyPatch) -> None:
    event = {"time": "2020-01-01T00:00:00", "type": "changed_state", "desc": "Concluded"}
    _serve(datatracker_history, monkeypatch, lambda path: {"objects": [event]})
    with pytest.raises(datatracker_history.IncompleteWalk):
        datatracker_history.fetch_group_events("x", 0, Verbosity.QUIET)


def test_document_authors_from_a_malformed_page_fall_back_to_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"document": "/api/v1/doc/document/draft-a/", "person": "/api/v1/person/person/1/",
           "email": "/api/v1/person/email/a@x.example/", "affiliation": "X", "order": 1}
    _serve(document_authors, monkeypatch, lambda path: {"objects": [row]})
    assert document_authors.fetch_document_authors(["draft-a"], Verbosity.QUIET) == {}


def _meeting_route(bad_on: str) -> Callable[[str], Any]:
    bodies = {
        "/meeting/session/": [{"meeting": "/api/v1/meeting/meeting/5/", "resource_uri": "/api/v1/meeting/session/9/",
                               "materials": ["/api/v1/doc/document/minutes-125-x/"]}],
        "/meeting/meeting/": [{"number": "125", "type": "/api/v1/name/meetingtypename/ietf/",
                               "resource_uri": "/api/v1/meeting/meeting/5/", "date": "2026-03-14"}],
        "/meeting/attended/": [{"session": "/api/v1/meeting/session/9/", "person": "/api/v1/person/person/1/"}],
        "/person/person/": [{"resource_uri": "/api/v1/person/person/1", "name": "A"}],
    }

    def route(path: str) -> Any:
        for key, objects in bodies.items():
            if key in path:
                return {"objects": objects} if key == bad_on else _page(objects)
        return None

    return route


@pytest.mark.parametrize(
    "bad_on,call",
    [
        ("/meeting/session/", lambda: meetings.get_meeting_links("x", Verbosity.QUIET)),
        ("/meeting/meeting/", lambda: meetings.get_meeting_links("x", Verbosity.QUIET)),
        ("/meeting/session/", lambda: meetings._session_meeting_ids("x")),
        ("/meeting/attended/", lambda: meetings._fetch_attendance(["9"])),
        ("/person/person/", lambda: meetings._resolve_person_names({"/api/v1/person/person/1"})),
    ],
)
def test_meetings_read_nothing_from_a_malformed_page(
    monkeypatch: pytest.MonkeyPatch, bad_on: str, call: Callable[[], Any]
) -> None:
    _serve(meetings, monkeypatch, _meeting_route(bad_on))
    assert not call()


def _two_session_upstream(page2: Optional[_Resp]) -> Callable[..., Any]:
    """IETF 125 with two sessions, each with its own minutes and agenda, the
    second session on page 2 of the session listing (`page2` replaces it)."""

    def session(sid: str, slot: str) -> Dict[str, Any]:
        return {"meeting": "/api/v1/meeting/meeting/5/", "resource_uri": f"/api/v1/meeting/session/{sid}/",
                "materials": [f"/api/v1/doc/document/minutes-125-wg-{slot}/",
                              f"/api/v1/doc/document/agenda-125-wg-{slot}/"]}

    def get(url: str, **_kw: Any) -> Any:
        if "offset=1" in url:
            return page2 or _Resp(200, _page([session("2", "b")]))
        if "/meeting/session/" in url:
            return _Resp(200, _page([session("1", "a")], "/api/v1/meeting/session/?group__acronym=wg&offset=1"))
        if "/meeting/meeting/" in url:
            return _Resp(200, _page([{"number": "125", "type": "/api/v1/name/meetingtypename/ietf/",
                                      "resource_uri": "/api/v1/meeting/meeting/5/", "date": "2026-03-14"}]))
        raise AssertionError(url)

    return get


def _meeting_files(root: Any) -> Dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("page2", [_Resp(200, {"detail": "throttled"}), _Resp(503)], ids=["malformed", "503"])
def test_a_failed_session_page_leaves_the_saved_meetings_untouched(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Any, page2: _Resp
) -> None:
    # Session b's page fails while minutes a has a new revision. Reading the
    # walk as complete would rebuild minutes.md (and agenda.md) from session a
    # alone. The upstream sends no ETags, so the store stays cold.
    from pathlib import Path

    from ietf_llm.paths import get_wg_file_cache_dir

    monkeypatch.setattr(meetings, "_get_json", _REAL_GET_JSON)
    monkeypatch.setattr(datatracker, "_DEFAULT_CACHE", None)
    monkeypatch.setattr(meetings, "process_session_polls", lambda *a, **k: [])
    revs = {"minutes-125-wg-a": "00", "minutes-125-wg-b": "00", "agenda-125-wg-a": "00", "agenda-125-wg-b": "00"}
    monkeypatch.setattr(meetings, "_material_revs", lambda wg: dict(revs))
    monkeypatch.setattr(
        meetings, "_fetch_text",
        lambda url, verbose: f"{url.rsplit('/', 1)[-1]} rev {revs[url.rsplit('/', 1)[-1]]}\n" + "text " * 40,
    )
    dest = get_wg_file_cache_dir("wg")
    root = Path(dest) / "meetings"

    monkeypatch.setattr(dt_client, "governed_get", _two_session_upstream(None))
    assert meetings.process_meetings("wg", dest, Verbosity.QUIET, months=0)
    saved = _meeting_files(root)
    assert saved["ietf125/minutes.md"].count(b"rev 00") == 2

    revs["minutes-125-wg-a"] = "01"
    monkeypatch.setattr(dt_client, "governed_get", _two_session_upstream(page2))
    clusters = meetings.process_meetings("wg", dest, Verbosity.QUIET, months=0)
    assert _meeting_files(root) == saved
    assert clusters == []


# --- live callers: a malformed page is "could not ask", not "none" ----------


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch, isolated_home: Any) -> Callable[[Dict[str, Any]], None]:
    assert isolated_home

    def serve(routes: Dict[str, Any]) -> None:
        def fetch(url: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
            for key, body in routes.items():
                if key in url:
                    return body
            return None

        monkeypatch.setattr(live_lookup.cache, "_fetch_json", fetch)

    live_lookup._reset_cache()
    yield serve
    live_lookup._reset_cache()


@pytest.mark.parametrize("bad", _MALFORMED)
def test_live_reviews_from_a_malformed_page_are_unavailable(live: Any, bad: Any) -> None:
    live({"/doc/document/draft-x/": {"name": "draft-x", "rev": "01"},
          "/review/reviewassignment/": bad, "/doc/ballotpositiondocevent/": _page([]),
          "/doc/newrevisiondocevent/": _page([])})
    record, _ = live_reviews.fetch_review_record("draft-x")
    assert record is not None and record.unavailable == ["reviews"]


def test_live_review_names_from_a_malformed_page_are_skipped(live: Any) -> None:
    live({"/person/person/": {"objects": [{"id": 1, "name": "A"}]}})
    assert live_reviews._fetch_map("person/person", "id", ["1"]) == {}


@pytest.mark.parametrize("bad", _MALFORMED)
def test_live_adopted_drafts_from_a_malformed_page_are_unavailable(live: Any, bad: Any) -> None:
    live({"/doc/document/?group__acronym=httpbis": bad})
    with pytest.raises(LiveUnavailable):
        live_drafts._iter_group_adopted_drafts("httpbis")


@pytest.mark.parametrize("bad_on", ["/meeting/session/", "/meeting/meeting/?id__in="])
def test_live_upcoming_meetings_from_a_malformed_page_are_unavailable(live: Any, bad_on: str) -> None:
    routes = {"/meeting/session/": _page([{"meeting": "/api/v1/meeting/meeting/5/"}]),
              "/meeting/meeting/?id__in=": _page([{"number": "999", "type": "/api/v1/name/meetingtypename/ietf/",
                                                   "date": "2099-01-01"}])}
    routes[bad_on] = {"detail": "throttled"}
    live(routes)
    upcoming, _, error = live_meetings.fetch_upcoming_meetings("x")
    assert upcoming == [] and error is not None and "Could not reach" in error


def test_live_meeting_timezone_from_a_malformed_page_is_unknown(live: Any) -> None:
    live({"/meeting/meeting/?number=126": {"objects": [{"time_zone": "Europe/Vienna"}]}})
    assert live_meetings._meeting_timezone("126") is None

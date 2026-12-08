"""Tests for the `recent_drafts` MCP tool — draft revisions posted in a date range.

The canned bodies are trimmed from what Datatracker served for
`submit/submission/?state=posted` on 2026-11-30: a WG draft, an individual
draft with a null group, and one filed under the `none` group. Network is
stubbed at the one seam (`live_lookup.cache._fetch_json`).
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from ietf_llm import live_lookup
from ietf_llm.mcp.drafts import _recent_range, tool_recent_drafts


def _sub(
    id_: int, name: str, rev: str, date: str, group: Optional[int], **kw: Any
) -> Dict[str, Any]:
    return {
        "id": id_, "name": name, "rev": rev, "submission_date": date,
        "group": f"/api/v1/group/group/{group}/" if group else None,
        "title": kw.get("title", f"Title of {name}"),
        "abstract": kw.get("abstract", "   An abstract\n   over two lines.\n"),
    }


_PAGE_1 = {
    "meta": {
        "next": "/api/v1/submit/submission/?state=posted&offset=2&page=2",
        "total_count": 3,
    },
    "objects": [
        _sub(1, "draft-ietf-oauth-sd-jwt-vc", "28", "2026-11-30", 1748,
             title="SD-JWT-based Verifiable Digital Credentials"),
        _sub(2, "draft-bormann-cbor-configuration", "01", "2026-11-30", None,
             abstract="See https://datatracker.ietf.org/doc/x/ for CBOR in a domain."),
    ],
}
_PAGE_2 = {
    "meta": {"next": None},
    "objects": [
        _sub(3, "draft-someone-httpbis-foo", "00", "2026-12-02", 1027,
             title="A Header  Field\n for HTTP"),
    ],
}
_GROUPS = {
    "meta": {"next": None},
    "objects": [{"id": 1748, "acronym": "oauth"}, {"id": 1027, "acronym": "none"}],
}


@pytest.fixture(name="urls")
def _stub_fetch(monkeypatch, isolated_home):
    seen: List[str] = []

    def _fetch(url: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        seen.append(url)
        if "/submit/submission/" in url:
            return _PAGE_2 if "page=2" in url else _PAGE_1
        if "/group/group/" in url:
            return _GROUPS
        return None

    live_lookup._reset_cache()
    monkeypatch.setattr(live_lookup.cache, "_fetch_json", _fetch)
    yield seen
    live_lookup._reset_cache()


def _call(**kw: Any) -> str:
    return tool_recent_drafts(since="2026-11-30", until="2026-12-07", **kw)


def test_query_carries_the_range_state_and_a_stable_order(urls) -> None:
    _call(group="oauth")
    query = parse_qs(urlsplit(urls[0]).query)
    assert query["state"] == ["posted"]
    assert query["submission_date__gte"] == ["2026-11-30"]
    assert query["submission_date__lt"] == ["2026-12-07"]
    assert query["group__acronym"] == ["oauth"]
    # Datatracker refuses `-submission_date` (400) and its default order is
    # not stable, so offset paging must pin one.
    assert query["order_by"] == ["id"]


def test_follows_pagination_and_resolves_groups_in_one_request(urls) -> None:
    out = _call()
    assert "**3 revisions**" in out
    assert "incomplete" not in out
    assert sum("/group/group/" in url for url in urls) == 1
    assert "`draft-ietf-oauth-sd-jwt-vc-28` (oauth)" in out


def test_null_and_none_groups_are_individual(urls) -> None:
    out = _call()
    assert "`draft-bormann-cbor-configuration-01` (individual)" in out
    assert "`draft-someone-httpbis-foo-00` (individual)" in out


def test_newest_first_with_links_and_tidy_titles(urls) -> None:
    out = _call()
    rows = [line for line in out.splitlines() if line.startswith("- ")]
    assert rows[0] == (
        "- 2026-12-02 `draft-someone-httpbis-foo-00` (individual): A Header Field "
        "for HTTP <https://datatracker.ietf.org/doc/draft-someone-httpbis-foo/00/>"
    )
    assert "from 2026-11-30 to 2026-12-06" in out


def test_abstracts_only_on_request(urls) -> None:
    assert "An abstract" not in _call()
    assert "  > An abstract over two lines." in _call(abstracts=True)


def test_query_needs_every_word_and_ignores_links(urls) -> None:
    out = _call(query="HTTP header")
    assert "**1 revision** matching `http header` (of 3 posted)" in out
    # The only `datatracker` is inside a URL in an abstract.
    assert "**0 revisions**" in _call(query="datatracker")
    assert "draft-bormann" in _call(query="cbor")


def test_query_matches_word_starts_only(urls) -> None:
    # `ai` is inside `domain` in one abstract; a substring match would list it.
    assert "**0 revisions**" in _call(query="ai")
    assert "draft-bormann" in _call(query="dom")


def test_a_day_is_ordered_by_arrival(urls) -> None:
    rows = [line for line in _call().splitlines() if line.startswith("- ")]
    # Same day: submission 2 arrived after 1, though `bormann` sorts first.
    assert "draft-bormann" in rows[1] and "draft-ietf-oauth" in rows[2]


def test_unresolved_group_is_not_called_individual(monkeypatch, urls) -> None:
    real = live_lookup.cache._fetch_json

    def _no_groups(url: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        if "/group/group/" in url:
            raise requests.ConnectionError("down")
        return real(url, timeout)

    monkeypatch.setattr(live_lookup.cache, "_fetch_json", _no_groups)
    out = _call()
    assert "`draft-ietf-oauth-sd-jwt-vc-28` (group unknown)" in out
    assert "`draft-bormann-cbor-configuration-01` (individual)" in out


def test_short_read_is_flagged(monkeypatch, urls) -> None:
    monkeypatch.setitem(_PAGE_1["meta"], "total_count", 9000)
    assert "this list is incomplete" in _call()


@pytest.mark.parametrize("group", ["none", "NIL"])
def test_null_group_values_are_refused(urls, group: str) -> None:
    assert "real group acronym" in _call(group=group)
    assert not urls


def test_today_is_datatrackers_pacific_date(monkeypatch) -> None:
    # 05:00 UTC on 9 December is still 8 December in Los Angeles.
    class _Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime.datetime(2026, 12, 9, 5, tzinfo=datetime.timezone.utc).astimezone(tz)

    monkeypatch.setattr(live_lookup.submissions.datetime, "datetime", _Clock)
    assert live_lookup.datatracker_today() == datetime.date(2026, 12, 8)


def test_paging(urls) -> None:
    out = _call(limit=2)
    assert "showing 1–2" in out
    assert "re-call with `offset=2`" in out
    last = _call(limit=2, offset=2)
    assert "showing 3–3" in last
    assert "offset=4" not in last


def test_bad_group_is_refused_without_a_fetch(urls) -> None:
    assert "group acronym" in _call(group="http bis&x=1")
    assert not urls


def test_outage_is_not_an_empty_week(monkeypatch, isolated_home) -> None:
    def _down(url: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        raise requests.ConnectionError("down")

    live_lookup._reset_cache()
    monkeypatch.setattr(live_lookup.cache, "_fetch_json", _down)
    out = _call()
    assert "Could not reach Datatracker" in out
    assert "0 revisions" not in out


_TODAY = datetime.date(2026, 12, 8)


@pytest.mark.parametrize(
    ("since", "until", "want"),
    [
        ("", "", ("2026-12-02", "2026-12-09")),
        ("2026-11-30", "", ("2026-11-30", "2026-12-07")),
        ("2026-12-05", "", ("2026-12-05", "2026-12-09")),
        ("", "2026-11-07", ("2026-10-31", "2026-11-07")),
        ("2026-11-30", "2026-12-01", ("2026-11-30", "2026-12-01")),
    ],
)
def test_range_defaults(since: str, until: str, want: tuple) -> None:
    start, end = _recent_range(since, until, _TODAY)  # type: ignore[misc]
    assert (start.isoformat(), end.isoformat()) == want


@pytest.mark.parametrize(
    ("since", "until", "fragment"),
    [
        ("2026-10-01", "2026-11-07", "at most 7"),
        ("2026-12-01", "2026-12-01", "must be before"),
        ("2026-12-09", "", "after today"),
        ("2026-12-20", "", "after today"),
        ("30/11/2026", "", "must be a date"),
    ],
)
def test_range_refusals(since: str, until: str, fragment: str) -> None:
    result = _recent_range(since, until, _TODAY)
    assert isinstance(result, str) and fragment in result


def test_in_process_cache_drops_entries_past_the_stale_horizon(monkeypatch, urls) -> None:
    cache = live_lookup.cache
    old = cache._CacheEntry(body={}, fetched_at=cache._now_utc(), monotonic=0.0)
    recent = cache._CacheEntry(body={}, fetched_at=cache._now_utc(), monotonic=0.0)
    monkeypatch.setattr(cache.time, "monotonic", lambda: cache._STALE_HORIZON + 10.0)
    recent.monotonic = cache._STALE_HORIZON  # expired, but inside the horizon
    cache._cache.update({"old": old, "recent": recent})
    _call()
    assert "old" not in cache._cache
    assert "recent" in cache._cache

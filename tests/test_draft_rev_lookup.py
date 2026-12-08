"""Resolving many drafts' current revisions costs one request per chunk of
names, not one per draft. Small sets revalidate by ETag; large ones bypass
the store."""

from __future__ import annotations

import atexit
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import requests

from ietf_llm.gather.sources import datatracker, drafts
from ietf_llm.net import datatracker as dt_client
from ietf_llm.log import Verbosity
from ietf_llm.paths import drafts_dir

# The real function, captured before conftest's autouse fixture stubs it.
real_get_json = datatracker._get_json


def _names(n: int) -> List[str]:
    return [f"draft-x-thing{i:03d}" for i in range(n)]


class _Resp:
    def __init__(self, status: int, text: str = "", etag: str = "") -> None:
        self.status_code = status
        self.text = text
        self.headers = {"ETag": etag} if etag else {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self) -> Any:
        return json.loads(self.text)


def _asked(url: str) -> List[str]:
    query = parse_qs(urlparse(url).query)
    assert "name__in" in query, f"per-draft request: {url}"
    return [unquote(n) for n in query["name__in"][0].split(",")]


def _answer(url: str, unknown: set[str], rev: str = "01") -> Dict[str, Any]:
    return {
        "meta": {"next": None},
        "objects": [{"name": n, "rev": rev} for n in _asked(url) if n not in unknown],
    }


class _Net:
    """Stub both lookup paths; record the URL each one is asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cached: List[str] = []
        self.plain: List[str] = []
        self.unknown: set[str] = set()
        self.rev = "01"
        self.max_url = 10**9  # a longer plain URL gets a 414

        def fake_json(url: str, timeout: float = 10.0, **_kw: object) -> Any:
            self.cached.append(url)
            return _answer(url, self.unknown, self.rev)

        def fake_get(url: str, **_kw: object) -> _Resp:
            self.plain.append(url)
            if len(url) > self.max_url:
                return _Resp(414)
            return _Resp(200, json.dumps(_answer(url, self.unknown, self.rev)))

        monkeypatch.setattr(drafts, "_get_json", fake_json, raising=False)
        monkeypatch.setattr(dt_client, "governed_get", fake_get)

        def boom(*_a: object, **_k: object) -> object:
            raise AssertionError("per-draft request")

        monkeypatch.setattr(drafts, "fetch_resource", boom)


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> _Net:
    return _Net(monkeypatch)


def test_process_extra_drafts_batches_lookups_when_all_cached(
    isolated_home: Path, net: _Net
) -> None:
    names = _names(250)
    out = drafts_dir(str(isolated_home))
    os.makedirs(out)
    for n in names:
        for rev in ("00", "01"):
            Path(out, f"{n}-{rev}.txt").write_text("body\n")

    written = drafts.process_extra_drafts(
        names, str(isolated_home), verbose=Verbosity.QUIET
    )

    assert written == []
    assert len(net.plain) + len(net.cached) == math.ceil(250 / 100)


def test_small_sets_use_the_etag_store_and_large_sets_do_not(net: _Net) -> None:
    drafts.fetch_current_revs(_names(150))
    assert (len(net.cached), len(net.plain)) == (2, 0)

    drafts.fetch_current_revs(_names(250))
    assert (len(net.cached), len(net.plain)) == (2, 3)


def test_chunks_are_stable_whatever_the_input_order(net: _Net) -> None:
    names = _names(250)
    drafts.fetch_current_revs(names)
    first = list(net.plain)
    net.plain.clear()
    drafts.fetch_current_revs(list(reversed(names)) + names[:5])
    assert net.plain == first


def test_chunks_stay_within_the_url_budget(net: _Net) -> None:
    names = [f"draft-ietf-longwgname-{'x' * 30}-{i:03d}" for i in range(250)]
    revs = drafts.fetch_current_revs(names)
    assert len(net.plain) > math.ceil(250 / 100)
    assert max(len(u) for u in net.plain) <= 3500
    assert set(revs) == set(names)


def test_a_414_splits_the_chunk_instead_of_failing_it(net: _Net) -> None:
    net.max_url = 1200
    names = _names(250)
    revs = drafts.fetch_current_revs(names)
    assert revs == {n: 1 for n in names}


def test_validate_draft_names_batches_and_keeps_the_callers_form(net: _Net) -> None:
    net.unknown = {"draft-x-typo"}
    raw = ["draft-x-real-03", "draft-x-typo", "not-a-draft", "draft-x-other.txt"]

    valid = drafts.validate_draft_names(raw, verbose=Verbosity.QUIET)

    assert valid == ["draft-x-real-03", "draft-x-other.txt"]
    assert len(net.cached) == 1


def test_fetch_current_revs_tells_unknown_from_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = _names(150)
    replies: List[Optional[Dict[str, Any]]] = [
        None,  # first chunk unreadable
        {"meta": {"next": None}, "objects": [{"name": names[100], "rev": "07"}]},
    ]
    monkeypatch.setattr(
        drafts, "_get_json", lambda _u, _t=10.0, **_k: replies.pop(0), raising=False
    )

    revs = drafts.fetch_current_revs(names)

    assert names[0] not in revs
    assert drafts._rev_outcome(revs, names[0]) == "unavailable"
    assert revs[names[100]] == 7
    assert drafts._rev_outcome(revs, names[100]) == "found"
    assert drafts._rev_outcome(revs, names[101]) == "missing"


def test_names_are_quoted_and_a_comma_is_never_sent(net: _Net) -> None:
    revs = drafts.fetch_current_revs(["draft-a+b", "draft-a+b", "draft-a,b"])
    assert len(net.cached) == 1
    assert "name__in=draft-a%2Bb&" in net.cached[0]
    assert revs == {"draft-a+b": 1, "draft-a,b": None}


def test_a_non_ascii_digit_rev_is_not_a_revision(net: _Net) -> None:
    net.rev = "²"
    assert drafts.fetch_current_revs(["draft-x-a"]) == {"draft-x-a": None}


def _store_net(
    monkeypatch: pytest.MonkeyPatch, replies: List[Any]
) -> List[Dict[str, str]]:
    seen: List[Dict[str, str]] = []

    def fake_get(url: str, headers: Dict[str, str], timeout: float, **_kw: Any) -> _Resp:
        seen.append(headers)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    datatracker.bind_gather_corpus(None)
    monkeypatch.setattr(datatracker, "_DEFAULT_CACHE", None)
    monkeypatch.setattr(dt_client, "governed_get", fake_get)
    monkeypatch.setattr(drafts, "_get_json", real_get_json, raising=False)
    return seen


def _drop_store() -> None:
    store = datatracker._default_http_cache()
    atexit.unregister(store.flush)
    datatracker._DEFAULT_CACHE = None


def _body(chunk: List[str]) -> str:
    return json.dumps({"meta": {"next": None}, "objects": [{"name": n, "rev": "02"} for n in chunk]})


def test_unchanged_chunks_revalidate_with_etag(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = _names(150)
    seen = _store_net(
        monkeypatch,
        [
            _Resp(200, _body(names[:100]), '"a"'),
            _Resp(200, _body(names[100:]), '"b"'),
            _Resp(304),
            _Resp(304),
        ],
    )
    try:
        first = drafts.fetch_current_revs(names)
        second = drafts.fetch_current_revs(names)
    finally:
        _drop_store()

    assert second == first == {n: 2 for n in names}
    assert [h.get("If-None-Match") for h in seen] == [None, None, '"a"', '"b"']


def test_an_error_does_not_serve_the_stored_body_as_current(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["draft-x-a"]
    _store_net(
        monkeypatch,
        [_Resp(200, _body(names), '"a"'), requests.ConnectionError("down")],
    )
    try:
        assert drafts.fetch_current_revs(names) == {"draft-x-a": 2}
        assert drafts.fetch_current_revs(names) == {}
    finally:
        _drop_store()


def test_a_plain_lookup_404_is_logged(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert isolated_home
    monkeypatch.delenv("IETF_LLM_LOG_FORMAT", raising=False)
    monkeypatch.setattr(dt_client, "governed_get", lambda url, **_kw: _Resp(404))
    assert drafts._fetch_rev_chunk_plain(["draft-x-a"]) is None
    assert "404" in capsys.readouterr().err

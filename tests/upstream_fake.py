"""A fake upstream for the gather source entry points.

Replaces the HTTP session beneath `net.governed_get`, so the real layers above
it run: `fetch_resource`, `_get_json`, the paging loops, the ETag-store
fallback. A test states what each upstream URL answers and what the entry point
did with it. The mail and transcript sources do not go through HTTP; their
tests stub the IMAP attempt and dulwich's `clone` / `pull` instead.

A URL no route matches raises `requests.ConnectionError`: the upstream is down.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List, Optional, Union

import pytest
import requests

from ietf_llm import datatracker_api
from ietf_llm.gather.sources import datatracker
from ietf_llm.gather.sources.datatracker import _get_json as real_get_json
from ietf_llm.gather.sources.http_cache import HttpCache
from ietf_llm.net import transport
from ietf_llm.paths import get_cache_dir

#: What a route answers with. A dict or list is a 200 JSON body, a str a 200
#: text body, an int a bare HTTP status, an exception is raised, and a callable
#: gets the URL and returns any of those.
Answer = Union[Dict[str, Any], List[Any], str, int, Exception, Callable[[str], Any]]


def _response(url: str, status: int, body: bytes) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp.url = url
    resp.reason = "OK" if status < 400 else "Error"
    resp.encoding = "utf-8"
    resp._content = body  # noqa: SLF001
    return resp


class Upstream:
    """Routes URLs (by substring, first match wins) to canned answers."""

    def __init__(self) -> None:
        self._routes: List[tuple[str, Answer]] = []
        self.requests: List[str] = []

    def route(self, needle: str, answer: Answer) -> None:
        self._routes.append((needle, answer))

    def down(self, needle: str, how: str = "connection") -> None:
        """Make `needle` fail the way an outage does: a refused connection, an
        HTTP 503, or a 200 whose body is not JSON."""
        failures: Dict[str, Answer] = {
            "connection": requests.ConnectionError("upstream down"),
            "http_503": 503,
            "garbage": "<html>maintenance</html>",
        }
        self.route(needle, failures[how])

    def requested(self, needle: str) -> List[str]:
        return [u for u in self.requests if needle in u]

    def get(self, url: str, **_kwargs: Any) -> requests.Response:
        self.requests.append(url)
        for needle, answer in self._routes:
            if needle in url:
                return self._answer(url, answer)
        raise requests.ConnectionError(f"no route for {url}")

    def _answer(self, url: str, answer: Answer) -> requests.Response:
        if callable(answer) and not isinstance(answer, Exception):
            answer = answer(url)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return _response(url, answer, b"")
        if isinstance(answer, str):
            return _response(url, 200, answer.encode("utf-8"))
        return _response(url, 200, json.dumps(answer).encode("utf-8"))


def install(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    """Point the gather transport at a fresh `Upstream`, with the Datatracker
    client live (the autouse `_no_datatracker` fixture stubs it) and a private
    ETag store, so no state leaks between tests."""
    upstream = Upstream()
    monkeypatch.setattr(transport, "http_session", lambda retrying=True: upstream)
    monkeypatch.setattr(datatracker, "_get_json", real_get_json)
    monkeypatch.setattr(
        datatracker,
        "_DEFAULT_CACHE",
        HttpCache(
            datatracker.http_cache_path("upstream-fake"), persist_at_exit=False
        ),
    )
    forget_groups()
    return upstream


def forget_groups() -> None:
    """Drop the per-process group lookups, which would carry one test's answers
    into the next."""
    datatracker_api.fetch_group_object.cache_clear()
    datatracker_api.get_group_resources.cache_clear()


def files_dir(wg: str) -> str:
    """The corpus `files/` directory a gather source writes into."""
    return os.path.join(get_cache_dir(), wg, "files")


def page(
    objects: List[Dict[str, Any]], next_url: Optional[str] = None
) -> Dict[str, Any]:
    """A Tastypie list response."""
    return {"meta": {"next": next_url}, "objects": objects}

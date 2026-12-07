"""The Datatracker JSON API client: one request (`get_json`), one pager
(`iter_objects`), and the rule for what counts as a listing (`listing_page`).

A caller picks its request policy by what it passes: `get_json(store=…)` takes
an ETag store to revalidate against (the gather path) or None to bypass one
(the live lookups, which keep their own TTL cache), and `iter_objects` takes
whichever single-page fetch the caller already uses, so paging and the listing
rule are the same for all of them. Depends only on `transport` and `log`, so
the live-lookup read path can use it without reaching gather code.
"""

from __future__ import annotations

import json
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Protocol,
    Tuple,
    Union,
)

import requests

from ..log import LogLevel, log
from .transport import DEFAULT_HEADERS, governed_get, http_error_detail

SITE = "https://datatracker.ietf.org"
API_PATH = "/api/v1"
API_BASE = f"{SITE}{API_PATH}"

#: One page's decoded body, or None when the request got no answer.
PageFetch = Callable[[str], Optional[Dict[str, Any]]]


class DatatrackerUnavailable(requests.RequestException):
    """Datatracker gave no usable answer: the request failed, or the reply was
    not what was asked for (an undecodable body, or a page that is not a
    listing). Distinct from an empty answer, which is a result.

    A `RequestException`, so a caller's existing outage handling covers it."""


class EtagStore(Protocol):
    """The conditional-request store `get_json` revalidates against
    (`gather.sources.http_cache.HttpCache`)."""

    def get(self, url: str) -> Optional[Dict[str, Any]]: ...

    def body(self, url: str) -> Optional[str]: ...

    def store(self, url: str, etag: str, body: str) -> None: ...


def json_url(path_or_url: str) -> str:
    """Absolute URL for an API path, a `meta.next` link or a full URL, asking
    for JSON."""
    url = path_or_url if path_or_url.startswith("http") else f"{SITE}{path_or_url}"
    return url + ("&format=json" if "?" in url else "?format=json")


def _uri_id(uri: str) -> str:
    """Trailing numeric id of an API resource URI (`/…/meeting/4278/` → `4278`)."""
    return uri.rstrip("/").rsplit("/", maxsplit=1)[-1]


def get_json(
    url: str,
    *,
    store: Optional[EtagStore] = None,
    serve_stale: bool = True,
    retrying: bool = True,
    timeout: Union[float, Tuple[float, float]] = 10.0,
    warn_absent: bool = False,
) -> Optional[Dict[str, Any]]:
    """GET one Datatracker JSON object.

    Returns the decoded object, or None for a 404 (Datatracker answered that
    there is no such resource). Raises `DatatrackerUnavailable` for anything
    else that is not a JSON object.

    With a `store`, the request is conditional on the stored ETag: a 304 reuses
    the stored body, and a fresh 200 is stored. When the request fails, the
    stored body is returned instead if `serve_stale` (pass False when an
    out-of-date answer would be read as current). `retrying` and `timeout` are
    `governed_get`'s. A 404 is logged as a warning only if `warn_absent`: gather
    wants the line for diagnosis, a live lookup answers "no such thing".
    """
    return _get(
        url,
        store,
        serve_stale,
        retrying,
        timeout,
        warn_absent=warn_absent,
        again=store is not None,
    )


def _get(
    url: str,
    store: Optional[EtagStore],
    serve_stale: bool,
    retrying: bool,
    timeout: Union[float, Tuple[float, float]],
    *,
    warn_absent: bool,
    again: bool,
) -> Optional[Dict[str, Any]]:
    entry = store.get(url) if store is not None else None

    def failed(err: Exception) -> Optional[Dict[str, Any]]:
        absent = isinstance(err, requests.HTTPError) and _status(err) == 404
        body = _decode_cached(store.body(url)) if store is not None and entry else None
        if not absent or warn_absent or (serve_stale and body is not None):
            log(
                f"Datatracker: fetch {url} failed: {http_error_detail(err)}",
                level=LogLevel.WARN,
            )
        if serve_stale and body is not None:
            return body
        if absent:
            return None
        raise DatatrackerUnavailable(str(err)) from err

    headers = dict(DEFAULT_HEADERS)
    if entry and entry.get("etag"):
        headers["If-None-Match"] = entry["etag"]
    try:
        response = governed_get(
            url, retrying=retrying, headers=headers, timeout=timeout
        )
    except requests.RequestException as err:
        return failed(err)

    if store is not None and response.status_code == 304:
        body = _decode_cached(store.body(url)) if entry else None
        if body is None and entry and again:
            # The stored body is gone or unreadable (and now dropped): ask again
            # unconditionally, rather than read the 304 as no answer.
            return _get(
                url,
                store,
                serve_stale,
                retrying,
                timeout,
                warn_absent=warn_absent,
                again=False,
            )
        if body is None:
            raise DatatrackerUnavailable(f"{url}: 304 with no stored body")
        return body
    try:
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError) as err:
        return failed(err)
    if not isinstance(result, dict):
        log(f"Datatracker: {url} is not a JSON object", level=LogLevel.WARN)
        raise DatatrackerUnavailable(f"{url}: not a JSON object")
    if store is not None:
        etag = response.headers.get("ETag")
        if etag:
            store.store(url, etag, response.text)
    return result


def _status(err: requests.HTTPError) -> Optional[int]:
    return err.response.status_code if err.response is not None else None


def _decode_cached(body: Optional[str]) -> Optional[Dict[str, Any]]:
    """Decode a stored response body to an object, or None."""
    try:
        decoded = json.loads(body or "")
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def listing_page(body: Any) -> Optional[Tuple[List[Any], Dict[str, Any]]]:
    """`(objects, meta)` from a Tastypie list response, or None unless `body`
    has an `objects` list and a `meta` block. An error body, a proxy page that
    parses as JSON, or a changed API must not read as an empty listing."""
    if not isinstance(body, dict):
        return None
    objects = body.get("objects")
    meta = body.get("meta")
    if not isinstance(objects, list) or not isinstance(meta, dict):
        return None
    return objects, meta


def iter_objects(
    url: str, fetch: PageFetch, *, max_pages: Optional[int] = None
) -> Iterator[Any]:
    """Yield every object of a paged listing, following `meta.next`.

    `fetch` gets one page under the caller's own policy (ETag store, TTL cache
    or plain GET) and returns its body, or None for no answer; it is handed
    `url`, then each `meta.next` as Datatracker gave it. A page with no answer
    or that is not a listing (`listing_page`) raises `DatatrackerUnavailable`
    after the pages before it have been yielded, so a short or empty walk
    cannot pass for a complete one. `max_pages` stops a walk after that many
    pages.
    """
    pages = 0
    next_url: Optional[str] = url
    while next_url and (max_pages is None or pages < max_pages):
        page = listing_page(fetch(next_url))
        if page is None:
            raise DatatrackerUnavailable(f"could not read {next_url}")
        objects, meta = page
        yield from objects
        pages += 1
        nxt = meta.get("next")
        if nxt is not None and not isinstance(nxt, str):
            raise DatatrackerUnavailable(f"{next_url}: next is not a link")
        next_url = nxt or None

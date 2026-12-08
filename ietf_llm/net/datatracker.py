"""The Datatracker JSON API client: one request (`get_json`), one pager
(`iter_objects`), the rule for what counts as a listing (`listing_page`), and a
group's record by acronym with what derives from it (`fetch_group_object`,
`get_group_type`, `get_group_resources`, …).

A caller picks its request policy by what it passes: `get_json(store=…)` takes
an ETag store to revalidate against (the gather path) or None to bypass one
(the live lookups, which keep their own TTL cache), and `iter_objects` takes
whichever single-page fetch the caller already uses, so paging and the listing
rule are the same for all of them. Depends only on `transport`, `log` and
`paths`, so the live-lookup read path can use it without reaching gather code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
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
from ..paths import is_synthetic_wg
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

    A `RequestException`, so a caller's existing outage handling covers it.
    `status` is the HTTP status when Datatracker answered with an error."""

    def __init__(self, message: str, *, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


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
    quiet: bool = False,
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
    `quiet` logs nothing, for a caller that reports the failure itself.
    """
    return _get(
        url,
        store,
        serve_stale,
        retrying,
        timeout,
        warn_absent=warn_absent,
        quiet=quiet,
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
    quiet: bool,
    again: bool,
) -> Optional[Dict[str, Any]]:
    entry = store.get(url) if store is not None else None

    def failed(err: Exception, status: Optional[int]) -> Optional[Dict[str, Any]]:
        absent = status == 404
        body = _decode_cached(store.body(url)) if store is not None and entry else None
        if not quiet and (
            not absent or warn_absent or (serve_stale and body is not None)
        ):
            log(
                f"Datatracker: fetch {url} failed: {http_error_detail(err)}",
                level=LogLevel.WARN,
            )
        if serve_stale and body is not None:
            return body
        if absent:
            return None
        raise DatatrackerUnavailable(http_error_detail(err), status=status) from err

    headers = dict(DEFAULT_HEADERS)
    if entry and entry.get("etag"):
        headers["If-None-Match"] = entry["etag"]
    try:
        response = governed_get(
            url, retrying=retrying, headers=headers, timeout=timeout
        )
    except requests.RequestException as err:
        return failed(
            err, _status(err) if isinstance(err, requests.HTTPError) else None
        )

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
                quiet=quiet,
                again=False,
            )
        if body is None:
            raise DatatrackerUnavailable(f"{url}: 304 with no stored body")
        return body
    try:
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError) as err:
        return failed(
            err, response.status_code if response.status_code >= 400 else None
        )
    if not isinstance(result, dict):
        if not quiet:
            log(f"Datatracker: {url} is not a JSON object", level=LogLevel.WARN)
        raise DatatrackerUnavailable("not a JSON object")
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


# --- Group records ------------------------------------------------------------


def _fetch_object(url: str) -> Optional[Dict[str, Any]]:
    """One group-metadata request: the decoded object, or None when there was
    no answer to use (a 404 included)."""
    try:
        return get_json(url, timeout=30.0, warn_absent=True)
    except DatatrackerUnavailable:
        return None


#: Per-process answers worth keeping: a group's record, or None for a group
#: Datatracker does not have. A failed request is never stored, so a later call
#: retries (a long-lived MCP server would otherwise answer "unavailable" until
#: restart). Bounded by clearing when full.
_group_cache: Dict[str, Optional[Dict[str, Any]]] = {}
_resources_cache: Dict[str, Tuple[Tuple[str, str, str], ...]] = {}
_CACHE_MAX = 128


def clear_group_caches() -> None:
    """Forget every cached group answer (tests, and a long-lived server)."""
    _group_cache.clear()
    _resources_cache.clear()


def _remember(cache: Dict[str, Any], key: str, value: Any) -> None:
    if len(cache) >= _CACHE_MAX:
        cache.clear()
    cache[key] = value


def _lookup_group(wg_name: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """`(record, failed)`: the group's Datatracker record, or None with
    `failed` False for a group Datatracker does not have (and for synthetic
    corpora), or None with `failed` True when the request itself failed."""
    if is_synthetic_wg(wg_name):
        return None, False
    if wg_name in _group_cache:
        return _group_cache[wg_name], False
    page = listing_page(
        _fetch_object(f"{API_BASE}/group/group/?acronym={wg_name}&format=json")
    )
    if page is None:
        return None, True
    objects = page[0]
    group = objects[0] if objects else None
    _remember(_group_cache, wg_name, group)
    return group, False


@dataclass(frozen=True)
class GroupLookup:
    """The answer to a group lookup: found (`group` set), absent (`group` None,
    Datatracker answered that no such group exists), or `unavailable` (it could
    not be asked, so nothing is known about the group)."""

    group: Optional[Dict[str, Any]]
    unavailable: bool = False


def lookup_group(wg_name: str) -> GroupLookup:
    """Look a group up by acronym, telling "no such group" from "could not ask".
    Cached as `fetch_group_object` is: an unavailable answer is not kept."""
    group, failed = _lookup_group(wg_name)
    return GroupLookup(group, unavailable=failed)


def fetch_group_object(wg_name: str) -> Optional[Dict[str, Any]]:
    """Fetch a group's Datatracker record by acronym, or None.

    One JSON call to `/api/v1/group/group/?acronym=<wg>` backs all the
    group-metadata helpers (type, title, mailing list) so we read
    structured fields instead of scraping the group's About page.
    A record (or a definitive "no such group") is cached per process, so a
    single gather resolves each group once across charter / drafts / mbox /
    index; a failed request is not, and reads as None here.

    Synthetic (`x-`) corpora have no Datatracker record, so the lookup
    is skipped entirely (returns None; callers fall back to defaults).
    """
    return _lookup_group(wg_name)[0]


def get_group_resources(wg_name: str) -> Optional[Tuple[Tuple[str, str, str], ...]]:
    """A group's "Additional Resources" as `((slug, label, value), …)`.

    `slug` is the resource type from the extresourcename URI
    (`github_org`, `webpage`, `zulip`, `mailing_list_archive`, …);
    `label` is the human display name ("repositories", "alternate
    list archives", …), falling back to the slug; `value` is its
    URL / string. `()` means the group records none (or Datatracker has no
    such group); None means they could not be read because a request
    failed, which is not the same answer. Read from
    `/api/v1/group/groupextresource/`; a definitive answer is cached per
    process, a failure is not. Returns a tuple so the value is immutable.
    """
    cached = _resources_cache.get(wg_name)
    if cached is not None:
        return cached
    group, failed = _lookup_group(wg_name)
    if failed:
        return None
    if not group or group.get("id") is None:
        return ()
    url = (
        f"{API_BASE}/group/groupextresource/"
        f"?group={group['id']}&format=json&limit=200"
    )
    page = listing_page(_fetch_object(url))
    if page is None:
        return None
    out: List[Tuple[str, str, str]] = []
    for obj in page[0]:
        slug = (obj.get("name") or "").rstrip("/").rsplit("/", 1)[-1]
        value = obj.get("value") or ""
        if slug and value:
            out.append((slug, obj.get("display_name") or slug, value))
    # Sort for deterministic output: group.md is write-if-changed, so a
    # non-deterministic API ordering would churn the file (and re-embed)
    # on every gather.
    result = tuple(sorted(out))
    _remember(_resources_cache, wg_name, result)
    return result


#: List name embedded in a mailarchive.ietf.org browse URL.
_MAILARCHIVE_BROWSE_RE = re.compile(
    r"mailarchive\.ietf\.org/arch/browse/([^/?#]+)", re.IGNORECASE
)


def get_mailing_list_name(wg_name: str) -> Optional[str]:
    """Return the WG's mailing list name for the IMAP archive.

    Normally the local part of the Datatracker `list_email` (e.g.
    `tls` for tls@ietf.org). When the list is hosted off the IETF
    infrastructure — httpbis runs at w3.org — the IETF keeps a mirror
    under a different name; the "alternate list archives" Additional
    Resource points at `mailarchive.ietf.org/arch/browse/<name>/`,
    which is what the IMAP server exposes, so we prefer that `<name>`
    (httpbis → `httpbisa`). Falls back to the WG shortname when no
    record / address is found. None when an off-IETF list's resources
    cannot be read: the local part would name a folder the IMAP server
    does not have.
    """
    group = fetch_group_object(wg_name)
    if not group:
        return wg_name
    list_email = group.get("list_email") or ""
    if "@" not in list_email:
        return wg_name
    primary, domain = list_email.split("@", 1)
    if domain.lower() not in ("ietf.org", "irtf.org"):
        resources = get_group_resources(wg_name)
        if resources is None:
            return None
        for slug, _label, value in resources:
            if slug == "mailing_list_archive":
                match = _MAILARCHIVE_BROWSE_RE.search(value)
                if match:
                    return match.group(1)
    return primary or wg_name


def get_group_type(wg_name: str) -> str:
    """'ietf' for a Working Group, 'irtf' for a Research Group.

    Read from the group's `type` field on Datatracker
    (`.../grouptypename/wg|rg/`). Defaults to 'ietf'.
    """
    group = fetch_group_object(wg_name)
    if group:
        type_uri = (group.get("type") or "").rstrip("/")
        if type_uri.endswith("/rg"):
            return "irtf"
    return "ietf"


def get_group_state(wg_name: str) -> Optional[str]:
    """Group state slug — `active`, `concluded`, `replaced`, … — from
    the Datatracker `state` field, or None when there's no record.

    Worth surfacing because it changes how a consumer reads the
    corpus: a concluded WG won't see new activity, so 'latest thread'
    being old is expected rather than a staleness signal.
    """
    group = fetch_group_object(wg_name)
    if not group:
        return None
    state_uri = (group.get("state") or "").rstrip("/")
    return state_uri.rsplit("/", 1)[-1] or None if state_uri else None


def get_group_name(wg_name: str) -> Optional[str]:
    """The group's human-readable name (e.g. httpbis -> 'HTTP'), or None.

    Persisted into `group.md` so the corpus listing can name a group by
    its title rather than just its shortname, without a network call.
    """
    group = fetch_group_object(wg_name)
    if not group:
        return None
    return (group.get("name") or "").strip() or None


def get_group_area(wg_name: str) -> Optional[Union[Tuple[str, str], Tuple[()]]]:
    """The group's parent area as `(acronym, name)`.

    Resolves the `parent` link on the group record (e.g. httpbis →
    `('wit', 'Web and Internet Transport')`). `()` means the group has no
    parent area (or Datatracker has no such group); None means the group or
    its parent could not be read, which is not the same answer.
    """
    group, failed = _lookup_group(wg_name)
    if failed:
        return None
    if not group:
        return ()
    parent_uri = group.get("parent")
    if not parent_uri:
        return ()
    parent = _fetch_object(f"{SITE}{parent_uri}?format=json")
    if parent is None:
        return None
    acronym = parent.get("acronym") or ""
    name = parent.get("name") or ""
    return (acronym, name) if (acronym or name) else ()


def get_wg_title(wg_name: str) -> str:
    """Full group name from the IETF Datatracker (e.g. 'Transport Layer
    Security'), or a generic fallback when no record is found."""
    group = fetch_group_object(wg_name)
    if group and group.get("name"):
        return str(group["name"])
    return f"{wg_name.upper()} Working Group"

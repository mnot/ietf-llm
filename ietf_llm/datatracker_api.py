"""IETF group metadata from the Datatracker API.

A thin read layer over `/api/v1/group/…`: fetch a group's record by acronym
(`fetch_group_object`, cached per process) and derive its type / state / name /
parent area / mailing-list name / title / Additional Resources. Used by the
gather sources, the corpus-shape resolver, and the live-lookup read path — so it
sits below all of them, depending only on `net` (the HTTP transport) and
`paths.is_synthetic_wg`.

(Distinct from `gather/sources/datatracker.py`, which is the gather stage that
writes roles + the paginated document listing; this is the shared group-object
read layer.)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .net import fetch_resource
from .paths import is_synthetic_wg

#: Per-process answers worth keeping: a group's record, or None for a group
#: Datatracker does not have. A failed request is never stored, so a later call
#: retries (a long-lived MCP server would otherwise answer "unavailable" until
#: restart). Bounded by clearing when full.
_group_cache: Dict[str, Optional[Dict[str, Any]]] = {}
_resources_cache: Dict[str, Tuple[Tuple[str, str, str], ...]] = {}
_CACHE_MAX = 128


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
    url = (
        "https://datatracker.ietf.org/api/v1/group/group/"
        f"?acronym={wg_name}&format=json"
    )
    res = fetch_resource(url)
    if not res:
        return None, True
    try:
        page = listing_page(res.json())
    except ValueError:
        page = None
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
        "https://datatracker.ietf.org/api/v1/group/groupextresource/"
        f"?group={group['id']}&format=json&limit=200"
    )
    res = fetch_resource(url)
    if not res:
        return None
    try:
        page = listing_page(res.json())
    except ValueError:
        page = None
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


def get_group_area(wg_name: str) -> Optional[Tuple[str, str]]:
    """The group's parent area as `(acronym, name)`, or None.

    Resolves the `parent` link on the group record (e.g. httpbis →
    `('wit', 'Web and Internet Transport')`). Returns None for groups
    with no parent or when the lookup fails.
    """
    group = fetch_group_object(wg_name)
    if not group:
        return None
    parent_uri = group.get("parent")
    if not parent_uri:
        return None
    res = fetch_resource(f"https://datatracker.ietf.org{parent_uri}?format=json")
    if not res:
        return None
    try:
        parent = res.json()
    except ValueError:
        return None
    acronym = parent.get("acronym") or ""
    name = parent.get("name") or ""
    return (acronym, name) if (acronym or name) else None


def get_wg_title(wg_name: str) -> str:
    """Full group name from the IETF Datatracker (e.g. 'Transport Layer
    Security'), or a generic fallback when no record is found."""
    group = fetch_group_object(wg_name)
    if group and group.get("name"):
        return str(group["name"])
    return f"{wg_name.upper()} Working Group"

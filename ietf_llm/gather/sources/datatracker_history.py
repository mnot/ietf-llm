"""Fetch governance / lifecycle events for a WG from Datatracker.

Two event sources, both best-effort against the public JSON API:

  - **Group events** (`/api/v1/group/groupevent/`) — charter approvals,
    state changes, chair appointments and departures. Charter and chair events ALWAYS
    appear in the timeline regardless of the `--months` window
    (foundational context); other group events respect the window.
    The event log records changes only, so a group's founding chairs
    (those already in place when it began) have no appointment event.
  - **Document events** (`/api/v1/doc/docevent/`) — adoption, WG Last
    Call, IETF Last Call, IESG submission, RFC publication. These are
    per-document and high-volume; they respect the `--months` cutoff.

The output type is the shared `Event` dataclass from
`digest.events`, so the events feed straight into the timeline
digest's existing render path.

A source that cannot be read in full raises `IncompleteWalk` with the rows
it did read (the newest, as the listings are newest first), so the timeline
can add its previous events from before them rather than drop them.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..digest.events import Event
from ...log import LogLevel, Verbosity, log
from ...months import window_start
from ...net.datatracker import (
    API_BASE,
    API_PATH,
    DatatrackerUnavailable,
    iter_objects,
)
from .datatracker import _get_json

#: Datatracker timestamps look like "2024-09-12T14:21:33". They lack
#: tz suffix; the database stores UTC, so we attach it on parse.
_DT_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")

#: The event kinds `fetch_group_events` and `fetch_doc_events` produce.
GROUP_EVENT_KINDS = frozenset(
    {"charter-approved", "group-state", "chair-appointed", "chair-departed"}
)
DOC_EVENT_KINDS = frozenset(
    {"doc-rfc", "doc-iesg", "doc-adopted", "doc-lc", "doc-wglc"}
)
#: The kinds `months` bounds; charter and chair events are shown whatever it is.
WINDOWED_KINDS = DOC_EVENT_KINDS | {"group-state"}


class IncompleteWalk(Exception):
    """An event listing could not be read to its end.

    `events` come from the pages that were read, which hold the newest rows;
    `read_back_to` is the time of the oldest row on them, or None when no page
    was read.
    """

    def __init__(self, events: List[Event], read_back_to: Optional[datetime]) -> None:
        super().__init__(f"{len(events)} events read before the listing failed")
        self.events = events
        self.read_back_to = read_back_to


def fetch_group_events(
    wg: str,
    months: int,
    verbose: Verbosity = Verbosity.STATUS,
    canonical_name: Optional[Callable[[str], str]] = None,
) -> List[Event]:
    """Group-level events: charter approvals, state changes, chair changes.
    Raises `IncompleteWalk` if the event log could not be read in full.

    Charter and chair events are returned regardless of `months`
    (foundational); other event kinds are filtered to the last `months`
    months. `canonical_name` maps a chair's logged name to the spelling
    used elsewhere in the corpus.
    """
    # Only these two types are classified below; the rest of a busy group's
    # log (milestone changes, meeting notifications) is most of its rows.
    objects, complete = _paged_objects(
        f"{API_BASE}/group/groupevent/?group__acronym={wg}"
        "&type__in=info_changed,changed_state&limit=500"
    )
    if not objects and complete:
        log(
            f"No groupevent data for {wg} from Datatracker.",
            verbose,
            level=LogLevel.PROGRESS,
        )
        return []

    cutoff = _cutoff(months)
    out: List[Event] = []
    for obj in objects:
        when = _parse_dt_time(obj.get("time"))
        if when is None:
            continue
        changes = chair_changes(obj)
        if changes:
            for kind, name in changes:
                shown = canonical_name(name) if canonical_name else name
                out.append(
                    Event(
                        when=when,
                        kind=kind,
                        title=chair_event_title(kind, shown),
                        detail=None,
                        link=None,
                    )
                )
            continue
        event_kind, title = _classify_group_event(obj)
        if event_kind is None:
            continue
        # Policy (2): charter events skip the cutoff; others respect it.
        always_include = event_kind == "charter-approved"
        if not always_include and cutoff is not None and when < cutoff:
            continue
        out.append(
            Event(
                when=when,
                kind=event_kind,
                title=title,
                detail=None,
                link=None,
            )
        )
    if not complete:
        raise IncompleteWalk(out, _oldest_time(objects))
    return out


def fetch_doc_events(
    wg: str, months: int, verbose: Verbosity = Verbosity.STATUS
) -> List[Event]:
    """Document lifecycle events for every doc in the WG. Raises
    `IncompleteWalk` if they could not be read in full.

    Respects the `months` cutoff — long-running WGs accumulate hundreds
    of document events and we'd flood the digest without it.
    """
    cutoff = _cutoff(months)
    # `time__gte` filters server-side so we don't drag down a full
    # group's history just to discard most of it. All history has no bound.
    since = f"&time__gte={cutoff.strftime('%Y-%m-%dT%H:%M:%S')}" if cutoff else ""
    objects, complete = _paged_objects(
        f"{API_BASE}/doc/docevent/"
        f"?doc__group__acronym={wg}"
        # The group's charter document is in the group too; its events would
        # render as document events beside the group's own charter event.
        "&doc__type__in=draft,rfc"
        f"{since}"
        "&limit=500"
    )
    if not objects and complete:
        log(
            f"No docevent data for {wg} from Datatracker.",
            verbose,
            level=LogLevel.PROGRESS,
        )
        return []

    out: List[Event] = []
    for obj in objects:
        when = _parse_dt_time(obj.get("time"))
        if when is None or (cutoff is not None and when < cutoff):
            continue
        event_kind, title = _classify_doc_event(obj)
        if event_kind is None:
            continue
        out.append(
            Event(
                when=when,
                kind=event_kind,
                title=title,
                detail=None,
                link=None,
            )
        )
    if not complete:
        raise IncompleteWalk(out, _oldest_time(objects))
    return out


# --- Classification helpers -----------------------------------------------


def _classify_group_event(obj: Dict[str, Any]) -> tuple[Optional[str], str]:
    """Map a GroupEvent JSON object to (kind, title) or (None, '').

    Three signals to read:
      - `type` slug ("changed_state", "added_comment", ...)
      - `desc` (free-text description, e.g. "Charter approved by IESG")
      - referenced state (when type == changed_state)
    """
    type_slug = (obj.get("type") or "").strip()
    if type_slug == "changed_milestone":
        # Milestone titles can quote a charter ("NTP WG Charter Approved").
        return (None, "")
    desc = _plain(obj.get("desc"))
    # Charter events: Datatracker emits a few different forms over its
    # history. Recognise by description rather than relying on a single
    # type slug.
    desc_lower = desc.lower()
    if "charter approved" in desc_lower or "charter changed" in desc_lower:
        return ("charter-approved", desc or "Charter event")
    if type_slug == "changed_state":
        return (
            "group-state",
            f"Group state: {desc}" if desc else "Group state: changed",
        )
    return (None, "")


#: "IETF WG state changed to <b>In WG Last Call</b> from WG Document"
_STREAM_LAST_CALL_RE = re.compile(
    r"state changed to <b>\s*In (WG|RG) Last Call\s*</b>", re.IGNORECASE
)


def _classify_doc_event(obj: Dict[str, Any]) -> tuple[Optional[str], str]:
    """Map a DocEvent JSON object to (kind, title) or (None, '')."""
    type_slug = (obj.get("type") or "").strip()
    desc = (obj.get("desc") or "").strip()
    doc_url = obj.get("doc") or ""
    doc_name = _slug_from_url(doc_url, "document") or "(document)"
    if type_slug == "published_rfc":
        return ("doc-rfc", f"`{doc_name}` published as RFC")
    if type_slug in ("started_iesg_process", "iesg_approved"):
        action = (
            "submitted to IESG"
            if type_slug == "started_iesg_process"
            else "approved by IESG"
        )
        return ("doc-iesg", f"`{doc_name}` {action}")
    # Adoption by WG is recorded as a state change with a recognisable
    # description; pattern-match defensively.
    # Only the state moved *to* matters: "In WG Last Call from Adopted by a WG"
    # is a Last Call, not an adoption.
    desc_lower = desc.lower()
    moved_to = re.split(r"\s+from\s+", desc_lower, maxsplit=1)[0]
    if "adopted by" in moved_to or "adopted as a working group" in moved_to:
        return ("doc-adopted", f"`{doc_name}` adopted by WG")
    # `sent_last_call` is the IESG's IETF Last Call announcement; a WG (or RG)
    # Last Call is only visible as the stream state moving to "In WG Last
    # Call" ("In RG Last Call"), reported under the same doc-wglc kind.
    if type_slug == "sent_last_call":
        return ("doc-lc", f"`{doc_name}`: IETF Last Call announced")
    match = _STREAM_LAST_CALL_RE.search(desc)
    if match:
        return ("doc-wglc", f"`{doc_name}`: entered {match.group(1).upper()} Last Call")
    return (None, "")


# --- Helpers --------------------------------------------------------------


def _paged_objects(path: str) -> Tuple[List[Dict[str, Any]], bool]:
    """The `objects` rows of a Datatracker list endpoint, following `meta.next`,
    and whether every page was read.

    A long-running WG's history can exceed one 500-row page; a single capped
    request would silently drop the overflow (the oldest events, given the
    default newest-first ordering).
    """
    objects: List[Dict[str, Any]] = []
    try:
        for obj in iter_objects(path, _get_json):
            objects.append(obj)
    except DatatrackerUnavailable:
        return objects, False
    return objects, True


def _oldest_time(objects: List[Dict[str, Any]]) -> Optional[datetime]:
    times = [t for t in (_parse_dt_time(o.get("time")) for o in objects) if t]
    return min(times, default=None)


#: A chair change is recorded as an `info_changed` group event, e.g.
#: "Chairs changed to <b>A, B</b> from A" ("Chair changed" when the
#: group had one chair at the time).
_CHAIRS_CHANGED_RE = re.compile(
    r"^Chairs? changed to <b>(.*?)</b>(?:\s*from\s*(.*))?$",
    re.IGNORECASE | re.DOTALL,
)


def chair_changes(obj: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(kind, name) for each chair added or removed by a chair-change event.

    Additions come first, then departures. The event carries an exact
    timestamp and both name lists inline. Names are HTML-escaped in the
    description and can be encoded differently on the two sides, so both
    are unescaped before comparing.
    """
    if (obj.get("type") or "").strip() != "info_changed":
        return []
    match = _CHAIRS_CHANGED_RE.match((obj.get("desc") or "").strip())
    if not match:
        return []
    after = _name_list(match.group(1))
    before = _name_list(match.group(2) or "")
    return [("chair-appointed", n) for n in after if n not in before] + [
        ("chair-departed", n) for n in before if n not in after
    ]


def chair_event_title(kind: str, name: str) -> str:
    """The timeline row for one chair change."""
    label = "appointed" if kind == "chair-appointed" else "stepped down"
    return f"Chair {label}: {name}"


def _name_list(text: str) -> List[str]:
    """Distinct unescaped names from a comma-separated list, in order."""
    out: List[str] = []
    for name in text.split(","):
        name = html.unescape(name).strip()
        if name and name not in out:
            out.append(name)
    return out


def _plain(value: Any) -> str:
    """A Datatracker description with its markup stripped and entities decoded."""
    return html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def _cutoff(months: int) -> Optional[datetime]:
    """tz-aware cutoff `months` months before now, at midnight UTC, or None for
    all history (`months=0`). 30-day approximation is fine for digest purposes
    (events near the boundary are not semantically different from events just
    inside). Rounded to the day because the document-event URL carries it: one
    that changed every second could never revalidate against the ETag store, or
    fall back to its stored body when a page fails."""
    now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return window_start(months, now)


def _parse_dt_time(value: Any) -> Optional[datetime]:
    """Parse a Datatracker `time` field to a tz-aware UTC datetime."""
    if not isinstance(value, str):
        return None
    match = _DT_TIMESTAMP_RE.match(value)
    if not match:
        return None
    try:
        parsed = datetime.fromisoformat(match.group(1))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc)


_URL_SLUG_RE = re.compile(API_PATH + r"/(?:[^/]+/)?([^/]+)/([^/]+)/?$")


def _slug_from_url(url: str, expected_section: Optional[str] = None) -> Optional[str]:
    """Extract the final path segment from a Datatracker reference URL.

    e.g. `/api/v1/doc/document/draft-ietf-aipref-vocab/` → `draft-ietf-aipref-vocab`.
    Optional `expected_section` lets the caller assert the URL really
    is the kind they think it is.
    """
    if not isinstance(url, str):
        return None
    match = _URL_SLUG_RE.search(url)
    if not match:
        return None
    if expected_section and match.group(1) != expected_section:
        return None
    return match.group(2)

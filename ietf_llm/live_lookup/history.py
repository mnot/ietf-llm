"""A draft's dated state changes, from Datatracker's document event log.

Backs the history section of `draft_status`, through the write-free
`cache.listing`. A publication is recorded on the RFC's document, not the
draft's, so a published draft takes two further lookups.
"""

from __future__ import annotations

import datetime
import html
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..net.datatracker import API_BASE
from .cache import listing

_EVENT_TYPES = "changed_state,sent_last_call,expired_document,completed_resurrect"

#: "IESG state changed to <b>AD Evaluation</b> from …". Old IESG rows name no
#: track ("State changed to …"), and RFC Editor rows can link the state name.
_STATE_RE = re.compile(
    r"^(?:(?P<track>.+?) )?state changed to\s*(?:<a\b[^>]*>)?<b>(?P<state>.*?)</b>",
    re.IGNORECASE,
)
_LAST_CALL_END_RE = re.compile(r"\(ends (\d{4}-\d{2}-\d{2})\)")
#: Events whose label doesn't come from the description.
_EVENT_LABELS = {
    "expired_document": "Expired",
    "completed_resurrect": "Revived after expiry",
}


@dataclass
class StateChange:
    """One dated entry. `track` is whose state moved (`IESG`, `IETF WG`, `RFC
    Editor`, …), or None for an event that is not a state."""

    date: str
    track: Optional[str]
    state: str


@dataclass
class StateHistory:
    changes: List[StateChange]  # oldest first
    fetched: datetime.datetime
    complete: bool  # False: a lookup failed, so entries may be missing
    rfc_number: Optional[str] = None


def _change(event: Dict[str, Any]) -> Optional[StateChange]:
    """The entry for one event, or None if it says nothing about where the
    document is."""
    date = str(event.get("time") or "")[:10]
    desc = str(event.get("desc") or "")
    kind = str(event.get("type") or "")
    track: Optional[str] = None
    state = _EVENT_LABELS.get(kind)
    if kind == "changed_state":
        match = _STATE_RE.match(desc)
        if match:
            track = match.group("track") or "IESG"
            state = html.unescape(match.group("state")).strip()
        # IANA's state tracks follow its actions, not the document.
        if track and track.startswith("IANA"):
            state = None
    elif kind == "sent_last_call":
        end = _LAST_CALL_END_RE.search(desc)
        state = "IETF Last Call announced" + (f", ends {end.group(1)}" if end else "")
    return StateChange(date, track, state) if date and state else None


def _entries(events: List[Dict[str, Any]]) -> List[StateChange]:
    """Events as dated entries, oldest first. A change of sub-state alone
    (`IESG Evaluation::AD Followup`) does not re-enter the state."""
    out: List[StateChange] = []
    current: Dict[str, str] = {}
    for event in sorted(
        events, key=lambda e: (str(e.get("time") or ""), e.get("id") or 0)
    ):
        change = _change(event)
        if change is None:
            continue
        if change.track is not None:
            change.state = change.state.split("::", 1)[0]
            if current.get(change.track) == change.state:
                continue
            current[change.track] = change.state
        out.append(change)
    return out


def _events(
    name: str, types: str
) -> Tuple[List[Dict[str, Any]], datetime.datetime, bool]:
    return listing(
        f"{API_BASE}/doc/docevent/?doc__name={quote(name, safe='')}"
        f"&type__in={types}&limit=200&format=json",
        max_pages=5,
    )


def _publication(
    name: str,
) -> Tuple[Optional[str], List[StateChange], datetime.datetime, bool]:
    """`(rfc_number, entry, fetched_at, answered)` for a published draft."""
    rows, fetched, answered = listing(
        f"{API_BASE}/doc/relateddocument/?source__name={quote(name, safe='')}"
        "&relationship__slug=became_rfc&format=json",
        max_pages=1,
    )
    target = str(rows[0].get("target") or "") if rows else ""
    rfc = target.rstrip("/").rsplit("/", 1)[-1]
    if not rfc.startswith("rfc"):
        return None, [], fetched, answered
    number = rfc[len("rfc") :]
    events, event_fetched, answered = _events(rfc, "published_rfc")
    entry = [
        StateChange(str(e.get("time"))[:10], None, f"Published as RFC {number}")
        for e in events[:1]
        if e.get("time")
    ]
    return number, entry, min(fetched, event_fetched), answered


def fetch_state_history(name: str, published: bool) -> StateHistory:
    """The dated state changes of draft `name` (canonical, no version).

    Never raises for an unreachable Datatracker: `complete` is False and the
    entries are those that could be read.
    """
    events, fetched, complete = _events(name, _EVENT_TYPES)
    history = StateHistory(_entries(events), fetched, complete)
    if published:
        number, entry, pub_fetched, answered = _publication(name)
        history.rfc_number = number
        history.changes = sorted(history.changes + entry, key=lambda c: c.date)
        history.fetched = min(fetched, pub_fetched)
        history.complete = complete and answered
    return history

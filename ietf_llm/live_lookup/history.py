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

_EVENT_TYPES = "changed_state,sent_last_call,changed_rpc_assignments"

#: "IESG state changed to <b>AD Evaluation</b> from Publication Requested".
#: Rows before about 2011 name no track, read "State Changes to" or "State has
#: been changed to", and name a person after the old state. RFC Editor rows can
#: link the state name.
_STATE_RE = re.compile(
    r"^(?:(?P<track>.+?) )?state (?:has been )?change[ds] to\s*"
    r"(?:<a\b[^>]*>)?<b>(?P<state>.*?)</b>(?:</a>)?"
    r"(?:\s*from\s*(?:<b>(?P<bold_from>.*?)</b>|(?P<plain_from>.+)))?",
    re.IGNORECASE,
)
#: Why the RFC Editor is holding a document, from its assignment log.
_BLOCKED_RE = re.compile(r"^RPC status changed to blocked: (.+?)(?: from .*)?$")
_LAST_CALL_END_RE = re.compile(r"\(ends (\d{4}-\d{2}-\d{2})\)")


@dataclass
class StateChange:
    """One dated entry. `track` is whose state moved (`IESG`, `IETF WG`, `RFC
    Editor`, …), or None for an event that is not a state."""

    when: str  # ISO timestamp
    track: Optional[str]
    state: str
    previous: Optional[str] = None  # None: the row names no earlier state
    reason: Optional[str] = None  # why the RFC Editor is holding it

    @property
    def date(self) -> str:
        return self.when[:10]


@dataclass
class StateHistory:
    changes: List[StateChange]  # oldest first
    fetched: datetime.datetime
    complete: bool  # False: a lookup failed, so entries may be missing
    rfc_number: Optional[str] = None


def _base(state: str) -> str:
    """The state without its sub-state (`IESG Evaluation::AD Followup`)."""
    return html.unescape(state).split("::", 1)[0].strip()


def _state_change(when: str, desc: str) -> Optional[StateChange]:
    match = _STATE_RE.match(desc)
    if not match:
        return None
    track = match.group("track") or "IESG"
    # IANA's state tracks follow its actions, not the document.
    if track.startswith("IANA"):
        return None
    state = _base(match.group("state"))
    old = match.group("bold_from") or match.group("plain_from")
    previous = _base(old) if old else None
    # A cleared state is logged without its track, so only the old name says
    # what was cleared.
    if state == "None":
        return StateChange(when, None, f"State cleared (was {previous or 'unknown'})")
    return StateChange(when, track, state, previous)


def _change(event: Dict[str, Any]) -> Optional[StateChange]:
    """The entry for one event, or None if it says nothing about where the
    document is."""
    when = str(event.get("time") or "")
    desc = str(event.get("desc") or "")
    kind = event.get("type")
    if not when:
        return None
    if kind == "changed_state":
        return _state_change(when, desc)
    if kind == "sent_last_call":
        end = _LAST_CALL_END_RE.search(desc)
        suffix = f", ends {end.group(1)}" if end else ""
        return StateChange(when, None, f"IETF Last Call announced{suffix}")
    return None


def _entries(events: List[Dict[str, Any]]) -> List[StateChange]:
    """Events as dated entries, oldest first.

    A change of sub-state alone does not re-enter the state. A hold's reason is
    logged beside the state change to `Blocked`, and on its own when the reason
    changes while the document stays blocked.
    """
    ordered = sorted(events, key=lambda e: (str(e.get("time") or ""), e.get("id") or 0))
    # Keyed to the minute, which pairs a reason with its state row.
    reasons: Dict[str, Tuple[str, str]] = {}
    for event in ordered:
        match = _BLOCKED_RE.match(str(event.get("desc") or ""))
        if match and event.get("type") == "changed_rpc_assignments":
            when = str(event.get("time") or "")
            reasons[when[:16]] = (when, match.group(1))
    out: List[StateChange] = []
    for event in ordered:
        change = _change(event)
        if change is None or (change.track and change.previous == change.state):
            continue
        if change.track == "RFC Editor" and change.state == "Blocked":
            paired = reasons.pop(change.when[:16], None)
            change.reason = paired[1] if paired else None
        out.append(change)
    out += [
        StateChange(when, "RFC Editor", "Blocked", "Blocked", reason)
        for when, reason in reasons.values()
    ]
    out.sort(key=lambda c: c.when)
    return _drop_unchanged_reasons(out)


def _drop_unchanged_reasons(changes: List[StateChange]) -> List[StateChange]:
    """Keep a reason-only entry only if it changes the reason of a block."""
    out: List[StateChange] = []
    editor: Optional[StateChange] = None  # the latest RFC Editor entry kept
    for change in changes:
        if change.track == "RFC Editor":
            reason_only = change.previous == change.state
            if reason_only and (
                editor is None
                or editor.state != change.state
                or editor.reason == change.reason
            ):
                continue
            editor = change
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
        StateChange(str(e.get("time")), None, f"Published as RFC {number}")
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
        history.changes = sorted(history.changes + entry, key=lambda c: c.when)
        history.fetched = min(fetched, pub_fetched)
        history.complete = complete and answered
    return history

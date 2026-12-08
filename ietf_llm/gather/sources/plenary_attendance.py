"""Refresh the IETF plenary attendance record in the `_attendance` singleton.

Plenaries are sessions of the Datatracker group `ietf`. The `attended` API
records who was present at each session by person id; this writes them, with
the sessions kept apart, to `plenary.json` (format:
`ietf_llm.formats.plenary_attendance`). It covers all history: the whole record
is a few thousand rows. `gather.sources.attendance` runs it.

Incremental and best-effort. A session is final once a complete fetch made
more than a month after it was held found attendees (two years, if it found
none; `formats.plenary_attendance.settled`), and is never refetched; every
other session is refetched each refresh.

Nothing a failed request leaves out can erase or truncate the record: stored
sessions are carried forward when a listing or lookup comes back short, and a
chunk of attendees is accepted only if every one of its pages arrived. The
refresh reports whether it got everything it asked for, so the caller does not
take a partial one as current.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Dict, List, Optional, Set, Tuple

from ...atomicio import write_if_changed
from ...log import LogLevel, Verbosity, log
from ...paths import plenary_attendance_path
from ...formats.plenary_attendance import (
    PLENARY_GROUP,
    PlenaryAttendance,
    PlenarySession,
    dump,
    load,
    settled,
)
from ...net.datatracker import DatatrackerUnavailable, _uri_id, iter_objects
from .datatracker import _get_json
from .meetings import _ATTENDED_CHUNK, _batch_fetch_meetings, _resolve_person_names

_SESSION_API = (
    "https://datatracker.ietf.org/api/v1/meeting/session/"
    f"?group__acronym={PLENARY_GROUP}&type=plenary&limit=100"
)


def _list_plenary_sessions() -> Tuple[Dict[str, Dict[str, str]], bool]:
    """`({session_id: {"meeting_id", "name"}}, complete)` for every plenary
    session; `complete` is False when the listing stopped short."""
    out: Dict[str, Dict[str, str]] = {}
    try:
        for sess in iter_objects(_SESSION_API, _get_json):
            sess_uri = sess.get("resource_uri")
            meeting_uri = sess.get("meeting")
            if sess_uri and meeting_uri:
                out[_uri_id(str(sess_uri))] = {
                    "meeting_id": _uri_id(str(meeting_uri)),
                    "name": str(sess.get("name") or "Plenary"),
                }
    except DatatrackerUnavailable:
        return out, False  # stored sessions are carried forward
    return out, True


def _fetch_attended(session_ids: List[str]) -> Dict[str, Set[str]]:
    """`{session_id: {person_uri, ...}}` for the sessions whose rows arrived
    in full, including those with none. Sessions are asked for in chunks; a
    chunk with any failed page is dropped whole (its sessions keep what they
    had and are retried), since a partial page set would store a truncated
    list."""
    out: Dict[str, Set[str]] = {}
    ordered = sorted(session_ids)
    for start in range(0, len(ordered), _ATTENDED_CHUNK):
        chunk = ",".join(ordered[start : start + _ATTENDED_CHUNK])
        found: Dict[str, Set[str]] = {
            sid: set() for sid in ordered[start : start + _ATTENDED_CHUNK]
        }
        url = (
            "https://datatracker.ietf.org/api/v1/meeting/attended/"
            f"?session__in={chunk}&limit=500"
        )
        try:
            for att in iter_objects(url, _get_json):
                sess, person = att.get("session"), att.get("person")
                if sess and person:
                    found.setdefault(_uri_id(str(sess)), set()).add(
                        str(person).rstrip("/")
                    )
        except DatatrackerUnavailable:
            continue
        out.update(found)
    return out


def _is_final(session: PlenarySession) -> bool:
    return settled(session.date, session.fetched, bool(session.attendees))


def refresh_plenary_attendance(
    files_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
    today: Optional[date] = None,
) -> bool:
    """Write `plenary.json` in `files_dir`. Returns whether the refresh was
    complete: the listing, every meeting lookup, every unsettled session's
    attendees and every name arrived. A partial refresh still writes what it
    got."""
    path = plenary_attendance_path(files_dir)
    previous = load(path) or PlenaryAttendance(sessions=[], people={})
    prior = {s.id: s for s in previous.sessions}
    stamp = (today or date.today()).isoformat()

    listed, complete = _list_plenary_sessions()
    if not listed:
        return False  # outage or empty answer: leave what we have
    fetched_meta = _batch_fetch_meetings({v["meeting_id"] for v in listed.values()})
    meta: Dict[str, Tuple[str, str, str]] = fetched_meta or {}
    if fetched_meta is None:
        complete = False

    # Start from what we hold, so a short listing or a failed meeting lookup
    # leaves the rest of the record alone; refresh only what resolved.
    by_id: Dict[str, PlenarySession] = dict(prior)
    for sess_id, info in listed.items():
        found = meta.get(info["meeting_id"])
        if not found:
            continue
        _display, number, when = found
        old = prior.get(sess_id)
        by_id[sess_id] = PlenarySession(
            id=sess_id,
            meeting=number,
            date=when,
            name=info["name"],
            attendees=list(old.attendees) if old else [],
            fetched=old.fetched if old and old.date == when else "",
        )
    sessions = list(by_id.values())

    stale = [s for s in sessions if not _is_final(s)]
    fetched = _fetch_attended([s.id for s in stale])
    for sess in stale:
        if sess.id not in fetched:
            complete = False
            continue
        sess.attendees = sorted(
            set(sess.attendees) | {_uri_id(uri) for uri in fetched[sess.id]}, key=int
        )
        # Record the fetch only when it settles the session, so an unsettled
        # one does not rewrite the file every day.
        if settled(sess.date, stamp, bool(sess.attendees)):
            sess.fetched = stamp

    people = dict(previous.people)
    wanted: Set[str] = {a for s in sessions for a in s.attendees}
    missing = {f"/api/v1/person/person/{pid}" for pid in wanted - set(people)}
    names = _resolve_person_names(missing) if missing else {}
    if names is None:
        complete = False  # those names are asked for again next time
    for uri, name in (names or {}).items():
        people[_uri_id(uri)] = name

    record = PlenaryAttendance(
        sessions=sessions, people={p: n for p, n in people.items() if p in wanted}
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    changed = write_if_changed(path, dump(record))
    recorded = sum(1 for s in sessions if s.attendees)
    log(
        f"Plenary attendance: {recorded}/{len(sessions)} plenary sessions have "
        f"records, {len(wanted)} distinct attendees"
        f"{'' if changed else ' (unchanged)'}"
        f"{'' if complete else '; incomplete, will retry'}.",
        verbose,
        level=LogLevel.STATUS,
    )
    return complete

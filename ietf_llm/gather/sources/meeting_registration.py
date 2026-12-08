"""Refresh the IETF meeting registration record in the `_attendance` singleton.

The Datatracker registration API lists who registered for each numbered
meeting and how (onsite, remote, hackathon). This writes the per-person rows to
`registration.json` (format: `ietf_llm.formats.meeting_registration`), keeping
only person id, attendance type and checked-in flag, plus a display name for
lookup. `gather.sources.attendance` runs it.

Incremental and best-effort. A meeting is final once a complete fetch made more
than a month after it was held found rows (two years, if it found none;
`formats.plenary_attendance.settled`), and is never refetched. Every other
meeting is fetched in full and replaces its stored rows only if every page
arrived. Stored meetings are carried forward when the meeting listing comes
back short, so neither a failed page nor a failed fetch can shrink the record,
and the refresh reports whether it got everything it asked for.

The registration pages carry registrants' email, which this record doesn't
keep, so they are fetched without the ETag store: that store is persisted to
the cloud bucket, and the pages should not be.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from ...atomicio import write_if_changed
from ...log import LogLevel, Verbosity, log
from ...net.datatracker import DatatrackerUnavailable, get_json, iter_objects, json_url
from ...formats.meeting_registration import (
    MeetingRegistration,
    Registrant,
    RegistrationRecord,
    dump,
    load,
    registrants_from_api,
)
from ...formats.plenary_attendance import settled
from ...paths import registration_path
from .datatracker import _get_json

_DT = "https://datatracker.ietf.org"
_MEETING_API = f"{_DT}/api/v1/meeting/meeting/?type=ietf&limit=100"
_REG_API = f"{_DT}/api/v1/meeting/registration/?limit=1000&meeting__number="


def _list_meetings() -> Tuple[Dict[str, str], bool]:
    """`({number: date}, complete)` for every numbered IETF meeting; `complete`
    is False when the listing stopped short."""
    out: Dict[str, str] = {}
    try:
        for mtg in iter_objects(_MEETING_API, _get_json):
            if mtg.get("number") is not None and mtg.get("date"):
                out[str(mtg["number"])] = str(mtg["date"])
    except DatatrackerUnavailable:
        return out, False  # stored meetings are carried forward
    return out, True


def _get_page(url: str) -> Optional[Dict[str, Any]]:
    """GET one registration page straight from the Datatracker, bypassing the
    ETag store (see the module docstring). None on any failure."""
    try:
        return get_json(json_url(url), store=None, timeout=30.0)
    except DatatrackerUnavailable:
        return None


def _fetch_meeting(number: str) -> Optional[Tuple[List[Registrant], Dict[str, str]]]:
    """All of a meeting's registrants and their names, or None if any page
    failed (a partial list must not replace a stored one)."""
    try:
        regs = list(iter_objects(f"{_REG_API}{number}", _get_page))
    except DatatrackerUnavailable:
        return None
    return registrants_from_api(regs)


def refresh_meeting_registration(
    files_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
    today: Optional[date] = None,
) -> bool:
    """Write `registration.json` in `files_dir`. Returns whether the refresh was
    complete: the listing and every unsettled meeting arrived. A partial
    refresh still writes what it got."""
    path = registration_path(files_dir)
    previous = load(path) or RegistrationRecord(meetings=[], people={})
    prior = {m.number: m for m in previous.meetings}
    stamp = (today or date.today()).isoformat()

    listed, complete = _list_meetings()
    if not listed:
        return False  # outage or empty answer: leave what we have

    # Start from the stored meetings: a short listing must not drop the rest.
    by_number: Dict[str, MeetingRegistration] = dict(prior)
    people = dict(previous.people)
    for number, when in listed.items():
        old = prior.get(number)
        mtg = MeetingRegistration(
            number,
            when,
            list(old.rows) if old else [],
            old.fetched if old and old.date == when else "",
        )
        if not settled(mtg.date, mtg.fetched, bool(mtg.rows)):
            fetched = _fetch_meeting(number)
            if fetched is None:
                complete = False
            else:
                mtg.rows, names = fetched
                people.update(names)
                # Record the fetch only when it settles the meeting, so an
                # unsettled one does not rewrite the file every day.
                if settled(mtg.date, stamp, bool(mtg.rows)):
                    mtg.fetched = stamp
        by_number[number] = mtg
    meetings = list(by_number.values())

    wanted = {r.person for m in meetings for r in m.rows}
    record = RegistrationRecord(
        meetings=meetings, people={p: n for p, n in people.items() if p in wanted}
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    changed = write_if_changed(path, dump(record))
    with_rows = sum(1 for m in meetings if m.rows)
    log(
        f"Meeting registration: {with_rows}/{len(meetings)} meetings have records, "
        f"{len(wanted)} distinct registrants{'' if changed else ' (unchanged)'}"
        f"{'' if complete else '; incomplete, will retry'}.",
        verbose,
        level=LogLevel.STATUS,
    )
    return complete

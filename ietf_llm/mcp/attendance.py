"""`person_attendance`: which IETF plenaries a person was recorded at, and which
meetings they registered for.

Reads the `_attendance` singleton (offline, so it works on a read-only replica).
Where that record is not gathered yet and live lookups are enabled, it answers
from the Datatracker instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from ..config.service import gather_enabled
from ..formats.meeting_registration import (
    MeetingRegistration,
    Registrant,
    RegistrationRecord,
    first_registered_meeting,
    registrations_for,
)
from ..formats.plenary_attendance import (
    FIRST_RECORDED_MEETING,
    PlenaryAttendance,
    PlenarySession,
    find_people,
    recorded_sessions,
    sessions_attended,
)
from ..singletons import attendance as mirror
from ..store.singleton import ATTENDANCE, pins_singletons
from .annotations import gated_read
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

#: Candidates listed when a name is ambiguous.
_MAX_CANDIDATES = 15

Registered = List[Tuple[MeetingRegistration, Registrant]]


def _caveat(registration_from: Optional[str]) -> str:
    reg = (
        f" Registration records start at IETF {registration_from}."
        if registration_from
        else ""
    )
    return (
        f"_The Datatracker records plenary attendance only from IETF "
        f"{FIRST_RECORDED_MEETING} (July 2020); for earlier plenaries there is no "
        f"data, so absence says nothing.{reg} These are the Datatracker's own "
        "records: attendance may miss people, and registering (even `onsite`) is "
        "not the same as attending. Presence, not a position on anything._"
    )


def _stored() -> Tuple[Optional[PlenaryAttendance], Optional[RegistrationRecord]]:
    """`(plenary, registration)` from the `_attendance` singleton; either is
    None when it has not been gathered or published here."""
    return mirror.load_plenary(), mirror.load_registration()


def _age_line() -> str:
    age = mirror.age_seconds()
    if age is None:
        return ""
    days, hours = int(age // 86400), int(age // 3600)
    if days:
        ago = f"{days} day{'s' if days != 1 else ''} ago"
    elif hours:
        ago = f"{hours} hour{'s' if hours != 1 else ''} ago"
    else:
        ago = "less than an hour ago"
    return f"_Attendance records last refreshed {ago}._"


def _session_line(sess: PlenarySession) -> str:
    return f"- IETF {sess.meeting} · {sess.date} · {sess.name}"


def _registration_line(mtg: MeetingRegistration, row: Registrant) -> str:
    kinds = [t.replace("_", " ") for t in row.types if t != "unknown"]
    how = " + ".join(kinds) or "registered (type not recorded)"
    flag = " · checked in" if row.checked_in else ""
    return f"- IETF {mtg.number} · {mtg.date} · {how}{flag}"


def _render_history(
    name: str,
    person_id: str,
    plenaries: Optional[List[PlenarySession]],
    registered: Optional[Registered],
    registration_from: Optional[str],
    span: str = "",
) -> str:
    """One person's history. `None` for a part means that record is not
    available, which is different from an empty list (nothing recorded)."""
    lines = [
        f"# Meeting attendance — {name or 'person ' + person_id}"
        f" (Datatracker person {person_id})",
        "",
    ]
    if plenaries is None:
        lines.extend(["## Plenaries", mirror.not_gathered(), ""])
    else:
        lines.append("## Plenaries")
        if plenaries:
            lines.append(f"Recorded at {len(plenaries)} plenary session(s){span}:\n")
            lines.extend(_session_line(s) for s in plenaries)
        else:
            lines.append(f"No plenary attendance is recorded{span}.")
        lines.append("")
    if registered is None:
        lines.extend(["## Registration", mirror.not_gathered(), ""])
    else:
        lines.append("## Registration")
        if registered:
            lines.append(f"Registered for {len(registered)} meeting(s):\n")
            lines.extend(_registration_line(m, r) for m, r in registered)
        else:
            lines.append("No registration is recorded for this person.")
        lines.append("")
    lines.append(_caveat(registration_from))
    return "\n".join(lines)


def _render_candidates(
    query: str,
    rows: List[Tuple[str, str, Optional[int]]],
    total: int,
    truncated: bool = False,
) -> str:
    count = f"At least {total}" if truncated else str(total)
    lines = [
        f"{count} {'person matches' if total == 1 and not truncated else 'people match'} "
        f"{query!r}. Call `person_attendance` again with the Datatracker person id "
        "of the one you mean:\n"
    ]
    if truncated:
        lines.insert(
            1,
            "_The Datatracker had more matches than were read, so the person you "
            "mean may not be listed; if not, pass more of the name._\n",
        )
    for pid, name, records in rows[:_MAX_CANDIDATES]:
        extra = "" if records is None else f" — {records} record(s)"
        lines.append(f"- {name or '(no name)'} · person {pid}{extra}")
    if total > _MAX_CANDIDATES:
        lines.append(f"- … and {total - _MAX_CANDIDATES} more; narrow the name.")
    return "\n".join(lines)


def _answer_from_records(
    plenary: Optional[PlenaryAttendance],
    registration: Optional[RegistrationRecord],
    query: str,
) -> str:
    # Every id the records hold, named or not, so a bare person id is found
    # even when its name could not be resolved.
    people: Dict[str, str] = {}
    if registration is not None:
        people.update({r.person: "" for m in registration.meetings for r in m.rows})
    if plenary is not None:
        people.update({a: "" for s in plenary.sessions for a in s.attendees})
    if registration is not None:
        people.update(registration.people)
    if plenary is not None:
        people.update(plenary.people)  # the Datatracker's own name wins
    first_reg = first_registered_meeting(registration) if registration else None
    reg_from = first_reg.number if first_reg else None
    ids = find_people(people, query)
    if not ids:
        return (
            f"No one matching {query!r} is recorded at a plenary or in the "
            "registration record. Check the spelling, or pass a Datatracker "
            "person id.\n\n" + _caveat(reg_from)
        )
    if len(ids) > 1:
        rows: List[Tuple[str, str, Optional[int]]] = []
        for pid in ids:
            records = len(sessions_attended(plenary, pid)) if plenary else 0
            records += len(registrations_for(registration, pid)) if registration else 0
            rows.append((pid, people.get(pid, ""), records))
        return _render_candidates(query, rows, len(ids))

    pid = ids[0]
    attended = sessions_attended(plenary, pid) if plenary else None
    registered = registrations_for(registration, pid) if registration else None
    recorded = recorded_sessions(plenary) if plenary else []
    span = ""
    meetings = sorted({int(s.meeting) for s in recorded if s.meeting.isdigit()})
    if meetings:
        span = f" between IETF {meetings[0]} and IETF {meetings[-1]}"
    body = _render_history(
        people.get(pid, ""), pid, attended, registered, reg_from, span
    )
    if plenary is not None:
        body += _missing_note(plenary, bool(recorded))
    stamp = _age_line()
    return f"{stamp}\n\n{body}" if stamp else body


def _missing_note(plenary: PlenaryAttendance, any_recorded: bool) -> str:
    """Name the plenaries from IETF 108 on that hold no attendees: not yet
    fetched, or not yet recorded by the Datatracker. Either way the record says
    nothing about them, which the answer must not hide."""
    first = int(FIRST_RECORDED_MEETING)
    missing = sorted(
        (
            s
            for s in plenary.sessions
            if not s.attendees and s.meeting.isdigit() and int(s.meeting) >= first
        ),
        key=lambda s: s.date,
    )
    if not missing:
        return ""
    if not any_recorded:
        return (
            "\n\n_No plenary attendance has been fetched for any meeting yet, so "
            "this record says nothing about plenaries; retry later._"
        )
    labels = ", ".join(f"IETF {s.meeting}" for s in missing)
    return f"\n\n_No plenary records yet for: {labels}._"


def _live_person(query: str) -> "Tuple[Optional[Tuple[str, str]], str]":
    """`((person id, name), "")` for the one person `query` names on the
    Datatracker, or `(None, reply)` when it names nobody, several people, or the
    lookup failed."""
    from ..live_lookup import attendance as live  # noqa: PLC0415

    candidates, _fetched, error, truncated = live.find_people(query)
    if error:
        return None, error
    if not candidates:
        if truncated:
            return None, (
                f"Too many people on the Datatracker share a name with {query!r} "
                "to search them all here. Pass more of the name, or a Datatracker "
                "person id."
            )
        return None, (
            f"The Datatracker has no one matching {query!r}. Check the spelling, "
            "or pass a Datatracker person id."
        )
    # A truncated search may have missed the right person, so even a single
    # match is offered as a candidate rather than answered.
    if len(candidates) > 1 or truncated:
        rows: List[Tuple[str, str, Optional[int]]] = [
            (pid, name, None) for pid, name in candidates
        ]
        return None, _render_candidates(query, rows, len(candidates), truncated)
    return candidates[0], ""


def _answer_live(query: str) -> str:
    from .. import live_lookup  # noqa: PLC0415
    from ..live_lookup import attendance as live  # noqa: PLC0415

    person, reply = _live_person(query)
    if person is None:
        return reply
    pid, name = person
    sessions, fetched, error = live.fetch_person_plenaries(pid)
    if error:
        return error
    registered, fetched, error = live.fetch_person_registrations(pid)
    if error:
        return error
    note = (
        "_The attendance record is not gathered here, so this was answered live "
        "from the Datatracker._\n\n"
    )
    body = _render_history(name, pid, sessions, registered, None)
    return note + body + "\n\n" + live_lookup.age_stamp(fetched)


@pins_singletons(ATTENDANCE)
def tool_person_attendance(person: str) -> str:
    """Which IETF **plenary** sessions a person was recorded as attending,
    and which IETF meetings they **registered** for (onsite, remote or
    hackathon, and whether they checked in), from the Datatracker's own
    records. Use it for "has X attended IETF plenaries" / "which IETF
    meetings did X go to".

    `person` is a name (case, accents and `Last, First` order are folded;
    every word must match) or a Datatracker person id. If several people
    match you get a candidate list with person ids — call again with the id;
    never guess between them.

    Offline from a mirrored record, refreshed daily by `ietf-llm`
    housekeeping, so it works on a read-only server. Where the record is not
    gathered yet and live lookups are enabled, it answers directly from the
    Datatracker.

    Plenary attendance only starts at **IETF 108 (July 2020)**, and
    registration at the meeting the answer names: for earlier meetings
    there is no data, so absence says nothing. Registering is not
    attending, and neither record is a position; do not state that someone
    did not attend from them.
    """
    person = (person or "").strip()
    if not person:
        return (
            "Provide a person's name (e.g. `Jane Doe`) or Datatracker person id "
            "(e.g. `103881`)."
        )
    plenary, registration = _stored()
    if plenary is not None or registration is not None:
        return _answer_from_records(plenary, registration, person)
    if gather_enabled():
        return _answer_live(person)
    return mirror.not_gathered()


def register(server: "MCPServer") -> None:
    register_tool(
        server,
        "person_attendance",
        tool_person_attendance,
        gated_read("Person attendance"),
    )

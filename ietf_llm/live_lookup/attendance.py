"""Live plenary attendance for one person, straight from the Datatracker.

The fallback behind `person_attendance` when the `_attendance` singleton (the
stored record) is not gathered here. The Datatracker indexes `attended`
rows by person and by session group, so a person's plenary history is one
paged query plus two batched lookups — no gather required. Lookups go through
the TTL-cached `cache._cached_json`, except registration: its rows carry email,
affiliation and country, so they are fetched uncached and reduced in memory
(`formats.meeting_registration.registrants_from_api`) rather than written to the
live cache on disk.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..formats.meeting_registration import (
    MeetingRegistration,
    Registrant,
    registrants_from_api,
)
from ..people.names import name_key
from ..formats.plenary_attendance import PLENARY_GROUP, PlenarySession
from ..formats.plenary_attendance import find_people as match_people
from ..net.datatracker import (
    API_BASE,
    DatatrackerUnavailable,
    _uri_id,
    get_json,
    iter_objects,
    json_url,
)
from .cache import _cached_json, _now_utc, listing, unreachable_note

#: Ids per `id__in` request, and a ceiling on `attended` pages followed.
_CHUNK = 50
_MAX_PAGES = 20
#: Name-search results requested per field; more than this is reported as a
#: truncated search rather than read as the whole answer.
PAGE = 1000


class _Unavailable(Exception):
    """Datatracker could not be asked; `tried_at` is when we tried."""

    def __init__(self, tried_at: datetime.datetime) -> None:
        super().__init__("Datatracker unreachable")
        self.tried_at = tried_at


def _get(url: str) -> Tuple[Optional[Dict[str, Any]], datetime.datetime]:
    body, fetched, answered = _cached_json(url)
    if not answered:
        raise _Unavailable(fetched)
    return body, fetched


def _list(url: str) -> Tuple[List[Dict[str, Any]], datetime.datetime]:
    """Every object of a paged listing, up to `_MAX_PAGES` pages. Raises
    `_Unavailable` unless every page arrived: a partial list would read as a
    shorter history."""
    objects, fetched, answered = listing(url, max_pages=_MAX_PAGES)
    if not answered:
        raise _Unavailable(fetched)
    return objects, fetched


def find_people(
    query: str,
) -> Tuple[List[Tuple[str, str]], datetime.datetime, str, bool]:
    """`(candidates, fetched_at, error, truncated)`: `(person id, name)` pairs
    matching a person id or a name, by the same rules as the stored record
    (case, accents and `Last, First` order folded; every word must match), on
    either the name or its ASCII form. The Datatracker is asked for the longest
    word only and the results are filtered here; `truncated` says it had more
    matches for that word than were read, so the right person may be missing.
    `error` is non-empty on an outage."""
    query = (query or "").strip()
    rows: List[Dict[str, Any]] = []
    truncated = False
    try:
        if query.isdigit():
            body, fetched = _get(f"{API_BASE}/person/person/{query}/?format=json")
            rows = [body] if body else []
        else:
            words = name_key(query).split()
            if not words:
                return [], _now_utc(), "", False
            word = quote(max(words, key=len))
            for field in ("name", "ascii"):
                body, fetched = _get(
                    f"{API_BASE}/person/person/?{field}__icontains={word}"
                    f"&limit={PAGE}&format=json"
                )
                objects = (body or {}).get("objects") or []
                rows.extend(objects)
                total = ((body or {}).get("meta") or {}).get("total_count")
                if isinstance(total, int) and total > len(objects):
                    truncated = True
    except _Unavailable as err:
        return (
            [],
            err.tried_at,
            unreachable_note("the person lookup", err.tried_at),
            False,
        )
    names = {str(r["id"]): str(r.get("name") or "") for r in rows if r.get("id")}
    if query.isdigit():
        return list(names.items()), fetched, "", False
    asciis = {str(r["id"]): str(r.get("ascii") or "") for r in rows if r.get("id")}
    matched = match_people(names, query)
    matched += [pid for pid in match_people(asciis, query) if pid not in matched]
    return [(pid, names[pid]) for pid in matched], fetched, "", truncated


def _batched(urls_for: str, ids: List[str], extra: str = "") -> List[Dict[str, Any]]:
    """All objects from `<urls_for>?id__in=<chunk>` over `ids`, chunked."""
    out: List[Dict[str, Any]] = []
    for start in range(0, len(ids), _CHUNK):
        chunk = ",".join(ids[start : start + _CHUNK])
        body, _ = _get(
            f"{API_BASE}/{urls_for}/?id__in={chunk}&limit=100{extra}&format=json"
        )
        out.extend((body or {}).get("objects") or [])
    return out


def fetch_person_plenaries(
    person_id: str,
) -> Tuple[List[PlenarySession], datetime.datetime, str]:
    """`(sessions, fetched_at, error)`: the plenary sessions `person_id` was
    recorded at, oldest first. `error` is non-empty on an outage."""
    fetched = _now_utc()
    try:
        attended, fetched = _list(
            f"{API_BASE}/meeting/attended/?person={quote(person_id)}"
            f"&session__group__acronym={PLENARY_GROUP}&limit=100&format=json"
        )
        ids = sorted(
            {_uri_id(str(r["session"])) for r in attended if r.get("session")},
            key=int,
        )
        sess_rows = _batched("meeting/session", ids, "&type=plenary")
        meeting_ids = sorted(
            {_uri_id(str(s["meeting"])) for s in sess_rows if s.get("meeting")},
            key=int,
        )
        meetings = {str(m["id"]): m for m in _batched("meeting/meeting", meeting_ids)}
    except _Unavailable as err:
        return [], err.tried_at, unreachable_note("plenary attendance", err.tried_at)

    sessions: List[PlenarySession] = []
    for row in sess_rows:
        meeting = meetings.get(_uri_id(str(row.get("meeting") or "")))
        if meeting is None:
            continue
        sessions.append(
            PlenarySession(
                id=str(row["id"]),
                meeting=str(meeting.get("number") or ""),
                date=str(meeting.get("date") or ""),
                name=str(row.get("name") or "Plenary"),
                attendees=[person_id],
            )
        )
    sessions.sort(key=lambda s: (s.date, int(s.id)))
    return sessions, fetched, ""


def _uncached(url: str) -> Optional[Dict[str, Any]]:
    try:
        return get_json(json_url(url), store=None)
    except DatatrackerUnavailable:
        return None


def fetch_person_registrations(
    person_id: str,
) -> Tuple[List[Tuple[MeetingRegistration, Registrant]], datetime.datetime, str]:
    """`(registrations, fetched_at, error)`: the meetings `person_id` registered
    for, oldest first, one per meeting with how they took part. `error` is
    non-empty on an outage. Fetched uncached (see the module docstring)."""
    fetched = _now_utc()
    by_meeting: Dict[str, List[Dict[str, Any]]] = {}
    try:
        url = (
            f"{API_BASE}/meeting/registration/?person={quote(person_id)}"
            "&limit=100&format=json"
        )
        for row in iter_objects(url, _uncached, max_pages=_MAX_PAGES):
            if row.get("meeting"):
                by_meeting.setdefault(_uri_id(str(row["meeting"])), []).append(row)
        meeting_ids = sorted(by_meeting, key=int)
        meetings = {str(m["id"]): m for m in _batched("meeting/meeting", meeting_ids)}
    except DatatrackerUnavailable:
        return [], fetched, unreachable_note("registration", fetched)
    except _Unavailable as err:
        return [], err.tried_at, unreachable_note("registration", err.tried_at)

    out: List[Tuple[MeetingRegistration, Registrant]] = []
    for meeting_id, regs in by_meeting.items():
        meeting = meetings.get(meeting_id)
        if meeting is None or str(meeting.get("type") or "").rstrip("/").endswith(
            "interim"
        ):
            continue
        registrants, _names = registrants_from_api(regs)
        mtg = MeetingRegistration(
            str(meeting.get("number") or ""), str(meeting.get("date") or "")
        )
        out.extend((mtg, row) for row in registrants if row.person == person_id)
    out.sort(key=lambda pair: (pair[0].date, pair[0].number))
    return out, fetched, ""

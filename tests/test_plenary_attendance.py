"""Plenary attendance: the `_attendance` singleton and the `person_attendance` tool.

The durable guard is a writer→reader round-trip: drive the gather writer with a
stubbed Datatracker, then ask the tool about the bytes it wrote. Plus the
incremental/outage contract of the writers, the housekeeping refresh, name
matching, and the live fallback for a server without the record.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import pytest

from ietf_llm import live_lookup
from ietf_llm.gather.sources import _mirror
from ietf_llm.gather.sources.attendance import ensure_attendance_index
from ietf_llm.gather.sources.meeting_registration import refresh_meeting_registration
from ietf_llm.gather.sources.plenary_attendance import refresh_plenary_attendance
from ietf_llm.log import Verbosity
from ietf_llm.mcp.attendance import tool_person_attendance
from ietf_llm.paths import plenary_attendance_path, registration_path
from ietf_llm.singletons.attendance import attendance_files_dir
from ietf_llm.store.singleton import ATTENDANCE
from ietf_llm.formats.plenary_attendance import (
    PlenaryAttendance,
    PlenarySession,
    dump,
    find_people,
    parse,
    sessions_attended,
)

# session id -> (meeting id, name); meeting id -> (number, date)
_SESSIONS = {
    "100": ("10", "Technical Plenary"),  # IETF 107: before the record starts
    "101": ("11", "IETF Plenary"),  # IETF 108
}
_MEETINGS = {"10": ("107", "2020-03-23"), "11": ("108", "2020-07-27")}
_ATTENDED: Dict[str, List[str]] = {"101": ["1", "2", "3"]}
_NAMES = {"1": "Mark Nottingham", "2": "Jane Doe", "3": "Jane Doe-Smith"}


def _reg(pid: str, first: str, last: str, kind: str, checked_in: bool) -> Dict[str, Any]:
    return {
        "person": f"/api/v1/person/person/{pid}/",
        "first_name": first,
        "last_name": last,
        "email": f"{first.lower()}@example.com",
        "affiliation": "Example Corp",
        "country_code": "NZ",
        "checkedin": checked_in,
        "attended": False,
        "tickets": [
            {
                "attendance_type": f"/api/v1/name/attendancetypename/{kind}/",
                "ticket_type": "/api/v1/name/registrationtickettypename/student/",
            }
        ],
    }


_REGS: Dict[str, List[Dict[str, Any]]] = {
    "107": [],
    "108": [
        _reg("1", "Mark", "Nottingham", "remote", False),
        _reg("5", "Rita", "Registered", "onsite", True),
    ],
}


class _Datatracker:
    """Canned Datatracker; records the `attended` session ids it was asked for."""

    def __init__(self) -> None:
        self.attended_requests: List[Set[str]] = []
        self.registration_requests: List[str] = []
        self.down = False
        self.meeting_lookup_down = False
        self.listed_sessions: Optional[Set[str]] = None
        self.attended_page2_fails = False
        self.attended_down = False
        self.registration_down = False

    def __call__(self, url: str, *_args: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        if self.down:
            return None
        if "/meeting/session/" in url:
            return {
                "objects": [
                    {
                        "resource_uri": f"/api/v1/meeting/session/{sid}/",
                        "meeting": f"/api/v1/meeting/meeting/{mid}/",
                        "name": name,
                    }
                    for sid, (mid, name) in _SESSIONS.items()
                    if self.listed_sessions is None or sid in self.listed_sessions
                ],
                "meta": {"next": None},
            }
        if "/meeting/registration/" in url:
            number = url.rsplit("meeting__number=", 1)[1].split("&")[0]
            self.registration_requests.append(number)
            if self.registration_down:
                return None
            return {"objects": _REGS.get(number, []), "meta": {"next": None}}
        if "/meeting/meeting/" in url:
            if self.meeting_lookup_down and "id__in" in url:
                return None
            return {
                "objects": [
                    {
                        "number": number,
                        "type": "/api/v1/name/meetingtypename/ietf/",
                        "resource_uri": f"/api/v1/meeting/meeting/{mid}/",
                        "date": when,
                    }
                    for mid, (number, when) in _MEETINGS.items()
                ],
                "meta": {"next": None},
            }
        if "/meeting/attended/" in url:
            asked = set(re.search(r"session__in=([\d,]+)", url).group(1).split(","))  # type: ignore[union-attr]
            if self.attended_down or (
                self.attended_page2_fails and "offset=500" in url
            ):
                return None
            self.attended_requests.append(asked)
            more = self.attended_page2_fails
            return {
                "objects": [
                    {
                        "session": f"/api/v1/meeting/session/{sid}/",
                        "person": f"/api/v1/person/person/{pid}/",
                    }
                    for sid in sorted(asked)
                    for pid in _ATTENDED.get(sid, [])
                ],
                "meta": {
                    "next": (
                        f"/api/v1/meeting/attended/?session__in={','.join(sorted(asked))}"
                        "&limit=500&offset=500"
                        if more
                        else None
                    )
                },
            }
        if "/person/person/" in url:
            ids = re.search(r"id__in=([\d,]+)", url).group(1).split(",")  # type: ignore[union-attr]
            return {
                "objects": [
                    {"resource_uri": f"/api/v1/person/person/{i}/", "name": _NAMES[i]}
                    for i in ids
                    if i in _NAMES
                ],
                "meta": {"next": None},
            }
        return None


@pytest.fixture
def dt(monkeypatch: pytest.MonkeyPatch) -> _Datatracker:
    fake = _Datatracker()
    monkeypatch.setattr("ietf_llm.gather.sources.plenary_attendance._get_json", fake)
    monkeypatch.setattr("ietf_llm.gather.sources.meetings._get_json", fake)
    monkeypatch.setattr("ietf_llm.gather.sources.meeting_registration._get_json", fake)
    monkeypatch.setattr("ietf_llm.gather.sources.meeting_registration._get_page", fake)
    return fake


_RECENT = date(2020, 8, 1)  # within a month of IETF 108
_LATER = date(2021, 1, 1)  # IETF 108 is final by now


def _files() -> str:
    files = attendance_files_dir()
    os.makedirs(files, exist_ok=True)
    return files


def _write(today: date = _RECENT) -> str:
    files = _files()
    refresh_plenary_attendance(files, Verbosity.QUIET, today=today)
    return files


def _stored(cache: str) -> Dict[str, Any]:
    with open(plenary_attendance_path(cache), encoding="utf-8") as handle:
        return json.load(handle)  # type: ignore[no-any-return]


# --- writer -----------------------------------------------------------------


def test_writer_records_sessions_attendees_and_names(
    isolated_home: Path, dt: _Datatracker
) -> None:
    body = _stored(_write())
    by_id = {s["id"]: s for s in body["sessions"]}
    assert by_id["101"]["meeting"] == "108"
    assert by_id["101"]["attendees"] == ["1", "2", "3"]
    assert by_id["100"]["attendees"] == []  # listed, but no data before IETF 108
    assert body["people"]["1"] == "Mark Nottingham"


def test_final_sessions_are_not_refetched(
    isolated_home: Path, dt: _Datatracker
) -> None:
    _write(_LATER)
    dt.attended_requests.clear()
    _write(_LATER)
    # IETF 108 is final (old, has attendees); only the empty session is asked for.
    assert dt.attended_requests == [{"100"}]


def test_attendees_only_grow_and_an_outage_keeps_the_file(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _write()
    before = open(plenary_attendance_path(cache), encoding="utf-8").read()
    # A recent session whose refetch comes back empty must not lose attendees.
    monkeypatch.setitem(_ATTENDED, "101", [])
    _write()
    assert open(plenary_attendance_path(cache), encoding="utf-8").read() == before
    # And a whole outage leaves the stored file as it was.
    dt.down = True
    _write()
    assert open(plenary_attendance_path(cache), encoding="utf-8").read() == before


# --- record + matching ------------------------------------------------------


def _record() -> PlenaryAttendance:
    return PlenaryAttendance(
        sessions=[
            PlenarySession("101", "108", "2020-07-27", "IETF Plenary", ["1", "4"]),
            PlenarySession("102", "109", "2020-11-16", "IETF Plenary", ["1"]),
        ],
        people={"1": "Zoë Müller", "4": "Doe, Jane"},
    )


def test_dump_parse_round_trip_is_stable() -> None:
    text = dump(_record())
    again = parse(text)
    assert again is not None and dump(again) == text
    assert parse("{not json") is None
    assert parse(json.dumps({"version": 99})) is None


def test_find_people_folds_case_accents_and_order() -> None:
    data = _record()
    assert find_people(data.people, "zoe muller") == ["1"]
    assert find_people(data.people, "Jane Doe") == ["4"]  # `Last, First` stored form
    assert find_people(data.people, "4") == ["4"]
    assert find_people(data.people, "999") == []
    assert [s.id for s in sessions_attended(data, "1")] == ["101", "102"]


# --- the tool, over real writer output --------------------------------------


def test_tool_lists_a_persons_plenaries(isolated_home: Path, dt: _Datatracker) -> None:
    _write()
    out = tool_person_attendance("Mark Nottingham")
    assert "person 1" in out
    assert "IETF 108 · 2020-07-27 · IETF Plenary" in out
    assert "IETF 107" not in out  # no attendee rows, so not listed as attended
    assert "from IETF 108" in out  # the coverage caveat


def test_tool_exact_name_beats_substring_but_ambiguity_lists_candidates(
    isolated_home: Path, dt: _Datatracker
) -> None:
    _write()
    exact = tool_person_attendance("Jane Doe")
    assert "Jane Doe-Smith" not in exact and "person 2" in exact
    loose = tool_person_attendance("jane")
    assert "2 people match" in loose
    assert "person 2" in loose and "person 3" in loose
    assert "IETF 108" not in loose  # never guesses between them


def test_tool_unknown_person_does_not_claim_non_attendance(
    isolated_home: Path, dt: _Datatracker
) -> None:
    _write()
    out = tool_person_attendance("Nobody Atall")
    assert "No one matching" in out
    assert "absence says nothing" in out


# --- no record: the replica message and the live fallback -------------------


def test_tool_without_record_and_without_gate_points_at_housekeeping(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    out = tool_person_attendance("Mark Nottingham")
    assert "has not been gathered" in out and "`ietf-llm --init`" in out


def test_tool_live_fallback_answers_without_a_gather(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    now = datetime.datetime.now(datetime.timezone.utc)

    def fake(url: str) -> Any:
        if "/person/person/?name__icontains" in url:
            return {"objects": [{"id": 1, "name": "Mark Nottingham"}]}, now, True
        if "/meeting/attended/" in url:
            return (
                {
                    "objects": [{"session": "/api/v1/meeting/session/101/"}],
                    "meta": {"next": None},
                },
                now,
                True,
            )
        if "/meeting/session/" in url:
            return (
                {
                    "objects": [
                        {
                            "id": 101,
                            "name": "IETF Plenary",
                            "meeting": "/api/v1/meeting/meeting/11/",
                        }
                    ]
                },
                now,
                True,
            )
        if "/meeting/meeting/" in url:
            return (
                {"objects": [{"id": 11, "number": "108", "date": "2020-07-27"}]},
                now,
                True,
            )
        return None, now, True

    def ticket(kind: str) -> Dict[str, str]:
        return {"attendance_type": f"/api/v1/name/attendancetypename/{kind}/"}

    def registrations(url: str) -> Dict[str, Any]:
        assert "/meeting/registration/" in url
        # Two rows for one meeting, as the Datatracker returns for a person with
        # an onsite and a hackathon ticket: one line, both types.
        row = {
            "meeting": "/api/v1/meeting/meeting/11/",
            "person": "/api/v1/person/person/1/",
            "email": "m@example.com",
        }
        return {
            "objects": [
                {**row, "checkedin": True, "tickets": [ticket("onsite")]},
                {**row, "checkedin": False, "tickets": [ticket("hackathon_onsite")]},
            ],
            "meta": {"next": None},
        }

    monkeypatch.setattr("ietf_llm.live_lookup.attendance._cached_json", fake)
    monkeypatch.setattr("ietf_llm.live_lookup.cache._cached_json", fake)
    monkeypatch.setattr("ietf_llm.live_lookup.attendance._uncached", registrations)
    out = tool_person_attendance("Nottingham")
    assert "answered live" in out
    assert "IETF 108 · 2020-07-27 · IETF Plenary" in out
    assert "IETF 108 · 2020-07-27 · hackathon onsite + onsite · checked in" in out
    assert "Registered for 1 meeting(s)" in out
    assert live_lookup.age_stamp(now).split("(")[0] in out


def test_tool_live_fallback_reports_an_outage_as_one(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    now = datetime.datetime.now(datetime.timezone.utc)
    monkeypatch.setattr(
        "ietf_llm.live_lookup.attendance._cached_json",
        lambda url: (None, now, False),
    )
    out = tool_person_attendance("Nottingham")
    assert "could not reach" in out.lower()
    assert "No one matching" not in out


# --- registration -----------------------------------------------------------


def _write_registration(today: date = _RECENT) -> str:
    files = _files()
    refresh_meeting_registration(files, Verbosity.QUIET, today=today)
    return files


def _stored_registration(cache: str) -> Dict[str, Any]:
    with open(registration_path(cache), encoding="utf-8") as handle:
        return json.load(handle)  # type: ignore[no-any-return]


def test_registration_keeps_only_what_the_lookup_needs(
    isolated_home: Path, dt: _Datatracker
) -> None:
    cache = _write_registration()
    raw = open(registration_path(cache), encoding="utf-8").read()
    for dropped in ("example.com", "Example Corp", "NZ", "student"):
        assert dropped not in raw
    body = json.loads(raw)
    by_num = {m["number"]: m for m in body["meetings"]}
    assert by_num["108"]["rows"] == [["1", ["remote"], 0], ["5", ["onsite"], 1]]
    assert by_num["107"]["rows"] == []
    assert body["people"]["5"] == "Rita Registered"


def test_old_meetings_are_final_but_a_first_run_still_fetches_them(
    isolated_home: Path, dt: _Datatracker
) -> None:
    far = date(2023, 1, 1)
    _write_registration(far)
    assert sorted(dt.registration_requests) == ["107", "108"]  # nothing assumed final
    dt.registration_requests.clear()
    _write_registration(far)
    assert dt.registration_requests == []  # 108 has rows, 107 was seen and is ancient


def test_registration_outage_keeps_the_file(
    isolated_home: Path, dt: _Datatracker
) -> None:
    cache = _write_registration()
    before = open(registration_path(cache), encoding="utf-8").read()
    dt.down = True
    _write_registration()
    assert open(registration_path(cache), encoding="utf-8").read() == before


def test_tool_shows_registration_and_finds_registration_only_people(
    isolated_home: Path, dt: _Datatracker
) -> None:
    _write()
    _write_registration()
    out = tool_person_attendance("Mark Nottingham")
    assert "## Plenaries" in out and "## Registration" in out
    assert "IETF 108 · 2020-07-27 · remote" in out
    assert "checked in" not in out  # person 1 did not check in
    only = tool_person_attendance("Rita Registered")
    assert "IETF 108 · 2020-07-27 · onsite · checked in" in only
    assert "No plenary attendance is recorded" in only
    assert "not the same as attending" in only


def test_registration_line_treats_unknown_type_as_not_recorded() -> None:
    from ietf_llm.mcp.attendance import _registration_line
    from ietf_llm.formats.meeting_registration import MeetingRegistration, Registrant

    mtg = MeetingRegistration("80", "2011-03-27")
    assert "registered (type not recorded)" in _registration_line(
        mtg, Registrant("1", ["unknown"], False)
    )
    assert "hackathon onsite + onsite · checked in" in _registration_line(
        mtg, Registrant("1", ["hackathon_onsite", "onsite"], True)
    )


# --- partial failures -------------------------------------------------------


def test_a_failed_meeting_lookup_does_not_wipe_the_plenary_record(
    isolated_home: Path, dt: _Datatracker
) -> None:
    cache = _write()
    before = open(plenary_attendance_path(cache), encoding="utf-8").read()
    dt.meeting_lookup_down = True
    _write()
    assert open(plenary_attendance_path(cache), encoding="utf-8").read() == before


def test_a_short_session_listing_keeps_the_other_sessions(
    isolated_home: Path, dt: _Datatracker
) -> None:
    cache = _write()
    dt.listed_sessions = {"101"}
    _write()
    ids = {s["id"] for s in _stored(cache)["sessions"]}
    assert ids == {"100", "101"}


def test_a_partial_attendee_fetch_is_not_stored_as_final(
    isolated_home: Path, dt: _Datatracker
) -> None:
    dt.attended_page2_fails = True
    cache = _write(_LATER)
    stored = {s["id"]: s for s in _stored(cache)["sessions"]}
    assert stored["101"]["attendees"] == []  # not a truncated first page
    dt.attended_page2_fails = False
    cache = _write(_LATER)
    stored = {s["id"]: s for s in _stored(cache)["sessions"]}
    assert stored["101"]["attendees"] == ["1", "2", "3"]


def test_a_short_meeting_listing_keeps_the_other_registrations(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _write_registration()
    monkeypatch.setattr(
        "ietf_llm.gather.sources.meeting_registration._list_meetings",
        lambda: ({"108": "2020-07-27"}, False),
    )
    _write_registration()
    numbers = {m["number"] for m in _stored_registration(cache)["meetings"]}
    assert numbers == {"107", "108"}


def test_registration_pages_bypass_the_etag_store(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cached client is what gets persisted to the cloud bucket; the pages
    # carry registrants' email, so they must not go through it.
    def cached(url: str, *_a: Any, **_k: Any) -> Optional[Dict[str, Any]]:
        assert "/meeting/registration/" not in url
        return dt(url)

    monkeypatch.setattr(
        "ietf_llm.gather.sources.meeting_registration._get_json", cached
    )
    _write_registration()
    assert dt.registration_requests


# --- live name matching -----------------------------------------------------


def test_live_name_search_folds_order_and_accents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.live_lookup import attendance as live

    now = datetime.datetime.now(datetime.timezone.utc)
    urls: List[str] = []

    def fake(url: str) -> Any:
        urls.append(url)
        if "name__icontains" in url:
            objs = [
                {"id": 1, "name": "Mark Nottingham"},
                {"id": 9, "name": "Nottingham Forest"},
            ]
        elif "ascii__icontains=muller" in url:
            objs = [{"id": 4, "name": "Zoë Müller"}]
        else:
            objs = []
        return {"objects": objs}, now, True

    monkeypatch.setattr("ietf_llm.live_lookup.attendance._cached_json", fake)
    monkeypatch.setattr("ietf_llm.live_lookup.cache._cached_json", fake)
    found, _fetched, error, truncated = live.find_people("Nottingham, Mark")
    assert error == "" and found == [("1", "Mark Nottingham")] and not truncated
    assert any("name__icontains=nottingham" in u for u in urls)  # longest word only
    found, _fetched, _error, _truncated = live.find_people("Zoe Muller")
    assert found == [("4", "Zoë Müller")]


# --- the tool around the edges ----------------------------------------------


def test_housekeeping_writes_both_records_then_waits_for_the_ttl(
    isolated_home: Path, dt: _Datatracker
) -> None:
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    files = attendance_files_dir()
    assert os.path.exists(plenary_attendance_path(files))
    assert os.path.exists(registration_path(files))
    dt.attended_requests.clear()
    dt.registration_requests.clear()
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    assert dt.attended_requests == [] and dt.registration_requests == []
    ensure_attendance_index(Verbosity.QUIET, force=True, seed=False)
    # Everything settled on the first fetch (the fake meetings are years old),
    # so even a forced refresh has nothing to ask for.
    assert dt.attended_requests == [] and dt.registration_requests == []


def test_housekeeping_does_not_restart_the_ttl_after_an_outage(
    isolated_home: Path, dt: _Datatracker
) -> None:
    dt.down = True
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    assert not os.path.exists(plenary_attendance_path(attendance_files_dir()))
    dt.down = False
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    assert os.path.exists(plenary_attendance_path(attendance_files_dir()))


def test_housekeeping_seeds_a_cold_start_only(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded: List[str] = []
    monkeypatch.setattr(
        _mirror, "install_seed", lambda name, *_a: seeded.append(name) or False
    )
    ensure_attendance_index(Verbosity.QUIET)
    assert seeded == [ATTENDANCE]
    ensure_attendance_index(Verbosity.QUIET, force=True)
    assert seeded == [ATTENDANCE]  # a record exists now: refresh, don't reseed


def test_tool_says_when_one_of_the_records_is_missing(
    isolated_home: Path, dt: _Datatracker
) -> None:
    _write()  # plenary record only
    out = tool_person_attendance("Mark Nottingham")
    assert "IETF 108 · 2020-07-27 · IETF Plenary" in out
    assert "## Registration\nThe attendance record has not been gathered" in out


# --- regressions from review ------------------------------------------------


def test_rows_fetched_during_a_meeting_are_refetched_after_it(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Finality is judged from when the rows were fetched, not from today: a
    # fetch during the meeting must not freeze its partial list.
    monkeypatch.setitem(_ATTENDED, "101", ["1"])
    monkeypatch.setitem(_REGS, "108", _REGS["108"][:1])
    cache = _write(_RECENT)
    _write_registration(_RECENT)
    assert {s["id"]: s for s in _stored(cache)["sessions"]}["101"]["fetched"] == ""
    monkeypatch.setitem(_ATTENDED, "101", ["1", "2", "3"])
    monkeypatch.setitem(_REGS, "108", _REGS["108"] + [_reg("6", "Late", "Comer", "remote", False)])
    _write(_LATER)
    _write_registration(_LATER)
    sess = {s["id"]: s for s in _stored(cache)["sessions"]}["101"]
    assert sess["attendees"] == ["1", "2", "3"] and sess["fetched"] == "2021-01-01"
    rows = {m["number"]: m for m in _stored_registration(cache)["meetings"]}["108"]["rows"]
    assert [r[0] for r in rows] == ["1", "6"]
    # Settled now: a later change is not asked for.
    dt.attended_requests.clear()
    dt.registration_requests.clear()
    monkeypatch.setitem(_ATTENDED, "101", ["9"])
    _write(date(2021, 6, 1))
    _write_registration(date(2021, 6, 1))
    assert all("101" not in asked for asked in dt.attended_requests)
    assert "108" not in dt.registration_requests


def test_a_registration_failure_is_retried_on_the_next_run(
    isolated_home: Path, dt: _Datatracker
) -> None:
    confirmed = os.path.join(os.path.dirname(attendance_files_dir()), "confirmed")
    dt.registration_down = True
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    assert os.path.exists(plenary_attendance_path(attendance_files_dir()))
    assert not os.path.exists(confirmed)  # half a refresh does not start the TTL
    dt.registration_down = False
    dt.registration_requests.clear()
    ensure_attendance_index(Verbosity.QUIET, seed=False)
    assert dt.registration_requests
    assert os.path.exists(confirmed)


def test_tool_finds_a_person_id_with_no_stored_name(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(_ATTENDED, "101", ["1", "777"])
    _write()
    assert "777" not in _stored(attendance_files_dir())["people"]
    out = tool_person_attendance("777")
    assert "IETF 108 · 2020-07-27 · IETF Plenary" in out


def test_tool_offers_a_truncated_live_search_as_candidates(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    now = datetime.datetime.now(datetime.timezone.utc)

    def fake(url: str) -> Any:
        if "name__icontains" in url:
            body = {
                "objects": [{"id": 1, "name": "Mark Nottingham"}],
                "meta": {"total_count": 5000},
            }
            return body, now, True
        return {"objects": [], "meta": {"total_count": 0}}, now, True

    monkeypatch.setattr("ietf_llm.live_lookup.attendance._cached_json", fake)
    monkeypatch.setattr("ietf_llm.live_lookup.cache._cached_json", fake)
    out = tool_person_attendance("Mark Nottingham")
    assert "At least 1 people match" in out and "more matches than were read" in out
    assert "IETF 108" not in out  # never answers for a possibly wrong person


def test_live_registration_bypasses_the_etag_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.live_lookup import attendance as live

    seen: List[Any] = []

    def get_json(url: str, store: Any = "unset", **_kw: Any) -> Dict[str, Any]:
        seen.append(store)
        return {"objects": [], "meta": {"next": None}}

    monkeypatch.setattr(live, "get_json", get_json)
    live._uncached(f"{live.API_BASE}/meeting/registration/?person=1")
    assert seen == [None]


def test_tool_says_when_no_plenary_attendance_was_fetched(
    isolated_home: Path, dt: _Datatracker
) -> None:
    dt.attended_down = True
    _write()
    _write_registration()
    out = tool_person_attendance("Mark Nottingham")
    assert "No plenary attendance has been fetched for any meeting yet" in out


def test_a_seed_install_is_refreshed_and_not_confirmed_by_itself(
    isolated_home: Path, dt: _Datatracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirmed = os.path.join(os.path.dirname(attendance_files_dir()), "confirmed")

    def install(*_a: Any) -> bool:
        _files()
        with open(confirmed, "w", encoding="utf-8"):
            pass  # the snapshot carried a stamp of unknown age
        return True

    monkeypatch.setattr(_mirror, "install_seed", install)
    dt.down = True
    ensure_attendance_index(Verbosity.QUIET)
    assert not os.path.exists(confirmed)
    dt.down = False
    ensure_attendance_index(Verbosity.QUIET)
    assert dt.registration_requests and os.path.exists(confirmed)

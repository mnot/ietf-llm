"""`draft_status`'s RFC Editor queue line and dated state history.

The event descriptions are copied from real Datatracker docevent rows.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
import requests

from ietf_llm import live_lookup
from ietf_llm.mcp.drafts import tool_draft_status

_NAME = "draft-ietf-i2nsf-applicability"

_STATES = {
    "1": ("draft", "active", "Active"),
    "3": ("draft", "rfc", "RFC"),
    "10": ("draft-iesg", "idexists", "I-D Exists"),
    "17": ("draft-iesg", "rfcqueue", "RFC Ed Queue"),
    "31": ("draft-rfceditor", "ref", "REF"),
    "217": ("draft-rfceditor", "blocked", "Blocked"),
    "216": ("draft-rfceditor", "in_progress", "In Progress"),
    "90": ("draft-stream-irtf", "rfc-edit", "Sent to the RFC Editor"),
}


def _event(ident: int, time: str, desc: str, kind: str = "changed_state") -> Dict:
    return {"id": ident, "time": f"{time}T12:00:00Z", "type": kind, "desc": desc}


#: Newest first, as Datatracker returns them.
_EVENTS = [
    _event(9, "2026-09-10", "RFC Editor state changed to <b>Blocked</b> from In Progress"),
    _event(8, "2026-07-20", "RFC Editor state changed to <b>In Progress</b> from Blocked"),
    _event(7, "2019-12-17", "RFC Editor state changed to <b>MISSREF</b>"),
    _event(6, "2019-12-17", "IESG state changed to <b>RFC Ed Queue</b> from X"),
    _event(5, "2019-08-08", "IESG state changed to <b>IESG Evaluation::AD Followup</b> from X"),
    _event(4, "2019-07-21", "IESG state changed to <b>IESG Evaluation</b> from X"),
    _event(3, "2019-07-08", "IANA Review state changed to <b>IANA OK</b> from X"),
    _event(
        2,
        "2019-06-24",
        "The following Last Call announcement was sent out (ends 2019-07-08):<br>",
        "sent_last_call",
    ),
    _event(1, "2013-10-19", "State changed to <b>AD Evaluation</b> from Publication Requested"),
]


def _page(objects: List[Dict]) -> Dict[str, Any]:
    return {"meta": {"next": None}, "objects": objects}


def _serve(
    monkeypatch,
    states: List[str],
    events: Optional[List[Dict]] = None,
    related: Optional[List[Dict]] = None,
) -> None:
    """Stub the network seam. `events=None` makes the event log unreachable."""

    def fetch(url: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        if "/doc/docevent/?doc__name=rfc9000&" in url:
            return _page([_event(20, "2021-05-27", "RFC published", "published_rfc")])
        if "/doc/docevent/" in url:
            if events is None:
                raise requests.ConnectionError("simulated outage")
            return _page(events)
        if "/doc/relateddocument/" in url:
            return _page(related or [])
        if "/doc/document/" in url:
            return {
                "name": _NAME,
                "rev": "19",
                "states": [f"/api/v1/doc/state/{s}/" for s in states],
                "stream": None,
            }
        for ident, (kind, slug, name) in _STATES.items():
            if f"/doc/state/{ident}/" in url:
                return {
                    "type": f"/api/v1/doc/statetype/{kind}/",
                    "slug": slug,
                    "name": name,
                }
        if "/doc/statetype/" in url:
            return {"slug": url.split("/doc/statetype/")[1].split("/")[0]}
        return None

    monkeypatch.setattr(live_lookup.cache, "_fetch_json", fetch)


@pytest.fixture(autouse=True)
def _fresh_cache(isolated_home):
    live_lookup._reset_cache()
    yield
    live_lookup._reset_cache()


def test_queued_draft_shows_the_hold_and_when_it_began(monkeypatch):
    _serve(monkeypatch, ["1", "17", "217"], _EVENTS)
    out = tool_draft_status(_NAME)
    assert (
        "- **RFC Editor state:** Blocked (on hold: Datatracker gives no reason), "
        "since 2026-09-10; first entered the queue 2019-12-17" in out
    )
    assert "- 2026-07-20 — RFC Editor: In Progress" in out


def test_a_state_without_a_hold_is_not_called_one(monkeypatch):
    _serve(monkeypatch, ["1", "17", "216"], _EVENTS)
    out = tool_draft_status(_NAME)
    assert "RFC Editor state:** In Progress" in out
    assert "on hold" not in out
    # The newest RFC Editor row names another state, so it dates nothing.
    assert "In Progress, since" not in out


def test_history_is_dated_oldest_first(monkeypatch):
    _serve(monkeypatch, ["1", "17", "217"], _EVENTS)
    history = tool_draft_status(_NAME).split("## History")[1]
    lines = [line for line in history.splitlines() if line.startswith("- ")]
    assert lines == [
        "- 2013-10-19 — IESG: AD Evaluation",
        "- 2019-06-24 — IETF Last Call announced, ends 2019-07-08",
        "- 2019-07-21 — IESG: IESG Evaluation",
        "- 2019-12-17 — IESG: RFC Ed Queue; RFC Editor: MISSREF",
        "- 2026-07-20 — RFC Editor: In Progress",
        "- 2026-09-10 — RFC Editor: Blocked",
    ]


def test_linked_state_name_and_same_day_changes(monkeypatch):
    link = '<a href="https://www.rfc-editor.org/auth48/rfc9000"><b>AUTH48</b></a>'
    _serve(
        monkeypatch,
        ["1"],
        [
            _event(2, "2021-04-27", f"RFC Editor state changed to {link}"),
            _event(1, "2021-04-27", "RFC Editor state changed to <b>EDIT</b>"),
        ],
    )
    assert "- 2021-04-27 — RFC Editor: EDIT → AUTH48" in tool_draft_status(_NAME)


def test_unreachable_history_is_reported_not_left_out(monkeypatch):
    _serve(monkeypatch, ["1", "17", "31"], events=None)
    out = tool_draft_status(_NAME)
    assert "REF (on hold: holding for a normative reference)" in out
    assert "could not return the full history" in out
    assert "first entered" not in out
    assert "records no state changes" not in out


def test_queued_without_a_queue_state_says_so(monkeypatch):
    _serve(monkeypatch, ["1", "17"], [])
    out = tool_draft_status(_NAME)
    assert "RFC Editor state:** not reported by Datatracker" in out
    assert "records no state changes" in out


def test_other_stream_in_the_queue_is_not_agenda_eligible(monkeypatch):
    _serve(monkeypatch, ["1", "10", "90", "216"], [])
    out = tool_draft_status(_NAME)
    assert "past the group (with the RFC Editor)" in out
    assert "agenda-eligible" not in out


def test_published_draft_gets_its_rfc_number_and_date(monkeypatch):
    _serve(
        monkeypatch,
        ["3"],
        [],
        related=[{"target": "/api/v1/doc/document/rfc9000/"}],
    )
    out = tool_draft_status(_NAME)
    assert "- **RFC:** 9000" in out
    assert "- 2021-05-27 — Published as RFC 9000" in out
    assert "RFC Editor state" not in out

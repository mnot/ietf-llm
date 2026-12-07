"""A rescheduled interim is keyed by a new start date; its old dir must go.

Drives `process_meetings` twice with stubbed Datatracker I/O and real
writers, so the headings the cleanup reads are the ones `_process_cluster`
writes. Removal is conservative: anything short of a complete replacement
keeps the old dir.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import ietf_llm.gather.sources.meetings as meetings
from ietf_llm.log import Verbosity

NUMBER = "interim-2026-aipref-05"
OTHER = "interim-2026-aipref-06"
AGENDA = "An agenda item.\n" * 20


def _slide(number: str) -> str:
    return f"slides-{number}-deck"


def _row(number: str, date: str, minutes: bool = False) -> Dict[str, Any]:
    links = [
        {"type": "agenda", "url": f"https://x/agenda-{number}", "docname": "a"},
        {
            "type": "slides",
            "url": f"https://x/{_slide(number)}",
            "docname": _slide(number),
        },
    ]
    if minutes:
        links.append(
            {"type": "minutes", "url": f"https://x/minutes-{number}", "docname": "m"}
        )
    return {"number": number, "date": date, "links": links}


def _gather(
    monkeypatch: Any,
    dest: Path,
    rows: List[Dict[str, Any]],
    text: Optional[str] = AGENDA,
    failing: str = "\0",
) -> List[str]:
    """One gather; returns the slide URLs actually downloaded."""
    downloads: List[str] = []

    def fake_download(url: str, dest_path: str, verbose: Verbosity) -> bool:
        downloads.append(url)
        Path(dest_path).write_bytes(b"%PDF deck " + url.encode())
        return True

    monkeypatch.setattr(meetings, "get_meeting_links", lambda wg, verbose: rows)
    monkeypatch.setattr(meetings, "_material_revs", lambda wg: {})
    monkeypatch.setattr(meetings, "load_manifest", lambda wg: {})
    monkeypatch.setattr(meetings, "save_manifest", lambda wg, manifest: None)
    monkeypatch.setattr(meetings, "process_session_polls", lambda *a, **k: None)
    monkeypatch.setattr(meetings, "_download_if_pdf", fake_download)
    monkeypatch.setattr(meetings, "_fetch_text", lambda url, verbose: None if failing in url else text
    )
    meetings.process_meetings("aipref", str(dest), Verbosity.QUIET, months=0)
    return downloads


def _dirs(dest: Path) -> List[str]:
    return sorted(p.name for p in (dest / "meetings").iterdir())


def _files(path: Path) -> List[str]:
    return sorted(p.name for p in path.iterdir())


def test_rescheduled_interim_replaces_its_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    assert _dirs(tmp_path) == ["interim20260414"]
    old = tmp_path / "meetings" / "interim20260414"
    (old / "polls").mkdir()
    (old / "polls" / "202604141300.md").write_text("poll")
    (old / "attendance.md").write_text("roster")

    downloads = _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260421"]
    new = tmp_path / "meetings" / "interim20260421"
    assert (new / "agenda.md").is_file()
    # Moved, not fetched again, and not duplicated under a `-2` name.
    assert downloads == []
    assert _files(new / "slides") == [f"{_slide(NUMBER)}.pdf"]
    assert (new / "polls" / "202604141300.md").read_text() == "poll"
    assert (new / "attendance.md").read_text() == "roster"


def test_flapping_dates_leave_no_duplicate_slides(
    monkeypatch: Any, tmp_path: Path
) -> None:
    both = [_row(NUMBER, "2026-04-14"), _row(OTHER, "2026-04-20")]
    _gather(monkeypatch, tmp_path, both)
    # Moved, then moved back: the decks must never pick up `-2` / `-3` copies.
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-15"), both[1]])
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14"), both[1]])
    for name in _dirs(tmp_path):
        for slide in _files(tmp_path / "meetings" / name / "slides"):
            assert slide.endswith("-deck.pdf"), slide


def test_failed_fetch_on_the_new_date_keeps_the_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    old = tmp_path / "meetings" / "interim20260414"
    (old / "attendance.json").write_text("[]")
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")], text=None)
    assert _dirs(tmp_path) == ["interim20260414", "interim20260421"]
    new = tmp_path / "meetings" / "interim20260421"
    assert not (new / "agenda.md").exists()
    # The old agenda stays; the roster and decks moved across, none lost.
    assert _files(old) == ["agenda.md", "slides"]
    assert (new / "attendance.json").read_text() == "[]"
    assert _files(new / "slides") == [f"{_slide(NUMBER)}.pdf"]


def test_partial_new_agenda_keeps_the_complete_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(
        monkeypatch,
        tmp_path,
        [_row(NUMBER, "2026-04-14"), _row(OTHER, "2026-04-15")],
    )
    old = tmp_path / "meetings" / "interim20260414"
    assert "aipref-06" in (old / "agenda.md").read_text()
    # Session 06's agenda cannot be fetched on the new dates.
    _gather(
        monkeypatch,
        tmp_path,
        [_row(NUMBER, "2026-04-21"), _row(OTHER, "2026-04-22")],
        failing="aipref-06",
    )
    new = tmp_path / "meetings" / "interim20260421"
    assert "aipref-06" not in (new / "agenda.md").read_text()
    assert "aipref-06" in (old / "agenda.md").read_text()


def test_partial_new_minutes_keeps_the_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # The new agenda names both sessions, so pooling agenda and minutes
    # headings would hide that the new minutes lack session 06.
    _gather(
        monkeypatch,
        tmp_path,
        [
            _row(NUMBER, "2026-04-14", minutes=True),
            _row(OTHER, "2026-04-15", minutes=True),
        ],
    )
    old = tmp_path / "meetings" / "interim20260414"
    _gather(
        monkeypatch,
        tmp_path,
        [
            _row(NUMBER, "2026-04-21", minutes=True),
            _row(OTHER, "2026-04-22", minutes=True),
        ],
        failing="minutes-interim-2026-aipref-06",
    )
    new = tmp_path / "meetings" / "interim20260421"
    assert "aipref-06" in (new / "agenda.md").read_text()
    assert "aipref-06" not in (new / "minutes.md").read_text()
    assert "aipref-06" in (old / "minutes.md").read_text()


def test_differing_attendance_keeps_the_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    old = tmp_path / "meetings" / "interim20260414"
    (old / "attendance.md").write_text("old roster")
    new = tmp_path / "meetings" / "interim20260421"
    new.mkdir()
    (new / "attendance.md").write_text("new roster")
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260414", "interim20260421"]


def test_next_good_gather_then_removes_the_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")], text=None)
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260421"]


def test_unknown_file_or_subdir_keeps_the_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    old = tmp_path / "meetings" / "interim20260414"
    (old / "chat").mkdir()
    (old / "chat" / "log.txt").write_text("hello")
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260414", "interim20260421"]
    assert (old / "chat" / "log.txt").read_text() == "hello"
    assert (old / "slides").is_dir()  # nothing was moved either


def test_split_across_clusters_leaves_the_dir_alone(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(
        monkeypatch,
        tmp_path,
        [_row(NUMBER, "2026-04-14"), _row(OTHER, "2026-04-15")],
    )
    assert _dirs(tmp_path) == ["interim20260414"]
    _gather(
        monkeypatch,
        tmp_path,
        [_row(NUMBER, "2026-04-21"), _row(OTHER, "2026-04-15")],
    )
    old = tmp_path / "meetings" / "interim20260414"
    assert old.is_dir()
    assert _files(old / "slides") == [f"{_slide(NUMBER)}.pdf", f"{_slide(OTHER)}.pdf"]


def test_body_text_headings_neither_pin_nor_misroute_a_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    body = AGENDA + "## Session 1 (Intro)\n## Session 2026-01-01 (interim-2026-x-99)\n"
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")], text=body)
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")], text=body)
    assert _dirs(tmp_path) == ["interim20260421"]


def test_session_missing_from_the_listing_keeps_its_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    # A different interim is listed; the first session is simply absent, as it
    # would be after a failed or short listing.
    _gather(monkeypatch, tmp_path, [_row("interim-2026-aipref-09", "2026-05-05")])
    assert _dirs(tmp_path) == ["interim20260414", "interim20260505"]


def test_one_unlisted_session_keeps_the_whole_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(
        monkeypatch,
        tmp_path,
        [_row(NUMBER, "2026-04-14"), _row(OTHER, "2026-04-15")],
    )
    # Only one of the two sessions is listed again, on a new date.
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260414", "interim20260421"]


def test_unreadable_agenda_keeps_its_dir(monkeypatch: Any, tmp_path: Path) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    (tmp_path / "meetings" / "interim20260414" / "agenda.md").write_bytes(b"\xff\xfe")
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260414", "interim20260421"]


def test_numbered_and_orphan_dirs_are_left_alone(
    monkeypatch: Any, tmp_path: Path
) -> None:
    for code in ("ietf125", "_orphans"):
        (tmp_path / "meetings" / code).mkdir(parents=True)
        (tmp_path / "meetings" / code / "agenda.md").write_text(
            f"Sessions: 1\n\n## Session 2026-04-14 ({NUMBER})\nURL: u\n"
        )
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["_orphans", "ietf125", "interim20260421"]


def test_empty_listing_prunes_nothing(monkeypatch: Any, tmp_path: Path) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    _gather(monkeypatch, tmp_path, [])
    assert _dirs(tmp_path) == ["interim20260414"]

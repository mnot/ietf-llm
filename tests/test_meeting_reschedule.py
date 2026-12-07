"""A rescheduled interim is keyed by a new start date; its old dir must go.

Drives `process_meetings` twice with stubbed Datatracker I/O and real
writers, so the headings the cleanup reads are the ones `_process_cluster`
writes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

import ietf_llm.gather.sources.meetings as meetings
from ietf_llm.log import Verbosity

NUMBER = "interim-2026-aipref-05"
SLIDE = "slides-interim-2026-aipref-05-deck"


def _row(number: str, date: str) -> Dict[str, Any]:
    return {
        "number": number,
        "date": date,
        "links": [
            {"type": "agenda", "url": f"https://x/agenda-{number}", "docname": "a"},
            {"type": "slides", "url": f"https://x/{SLIDE}", "docname": SLIDE},
        ],
    }


def _gather(monkeypatch: Any, dest: Path, rows: List[Dict[str, Any]]) -> None:
    def fake_slide(url: str, out_dir: str, verbose: Verbosity) -> bool:
        os.makedirs(out_dir, exist_ok=True)
        (Path(out_dir) / (url.rsplit("/", 1)[-1] + ".pdf.txt")).write_text("deck")
        return True

    monkeypatch.setattr(meetings, "get_meeting_links", lambda wg, verbose: rows)
    monkeypatch.setattr(meetings, "_material_revs", lambda wg: {})
    monkeypatch.setattr(meetings, "load_manifest", lambda wg: {})
    monkeypatch.setattr(meetings, "save_manifest", lambda wg, manifest: None)
    monkeypatch.setattr(meetings, "process_session_polls", lambda *a, **k: None)
    monkeypatch.setattr(meetings, "_download_slide", fake_slide)
    monkeypatch.setattr(
        meetings, "_fetch_text", lambda url, verbose: "An agenda item.\n" * 20
    )
    meetings.process_meetings("aipref", str(dest), Verbosity.QUIET, months=0)


def _dirs(dest: Path) -> List[str]:
    return sorted(p.name for p in (dest / "meetings").iterdir())


def test_rescheduled_interim_replaces_its_old_dir(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    assert _dirs(tmp_path) == ["interim20260414"]
    poll = tmp_path / "meetings" / "interim20260414" / "polls"
    poll.mkdir()
    (poll / "p.md").write_text("poll")

    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["interim20260421"]
    new = tmp_path / "meetings" / "interim20260421"
    assert (new / "agenda.md").is_file()
    assert (new / "slides" / f"{SLIDE}.pdf.txt").read_text() == "deck"
    assert (new / "polls" / "p.md").read_text() == "poll"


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
        [_row(NUMBER, "2026-04-14"), _row("interim-2026-aipref-06", "2026-04-15")],
    )
    assert _dirs(tmp_path) == ["interim20260414"]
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
            f"## Session 2026-04-14 ({NUMBER})\n"
        )
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-21")])
    assert _dirs(tmp_path) == ["_orphans", "ietf125", "interim20260421"]


def test_empty_listing_prunes_nothing(monkeypatch: Any, tmp_path: Path) -> None:
    _gather(monkeypatch, tmp_path, [_row(NUMBER, "2026-04-14")])
    _gather(monkeypatch, tmp_path, [])
    assert _dirs(tmp_path) == ["interim20260414"]

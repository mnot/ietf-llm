"""Tests for interim-meeting clustering and transcript date-matching.

Datatracker lists each interim session as its own row; a multi-day
interim (or several sessions in one day) is one logical meeting.
`cluster_meetings` groups contiguous-date interim rows under one
canonical code, and `process_transcripts` uses the resulting date
spans to file interim transcripts under the right meeting instead of
orphaning them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import pytest
import requests

import ietf_llm.gather.sources.meetings as meetings
from ietf_llm.gather.sources.meetings import (
    MeetingCluster,
    cluster_meetings,
    _absorb_meeting_dir,
    _collision_free_path,
    _download_slide,
)
from ietf_llm.gather.sources.transcripts import _match_interim_cluster
from ietf_llm.log import Verbosity
from ietf_llm.net import transport


def _row(number: str, date: str) -> Dict[str, Any]:
    # date is "YYYY-MM-DD"; get_meeting_links rows also carry links,
    # but clustering only reads number + date.
    return {"number": number, "date": f"{date} 13:00-15:00 UTC", "links": []}


# --- cluster_meetings -----------------------------------------------------


def test_numbered_meetings_are_singletons() -> None:
    rows = [_row("IETF 125", "2026-03-16"), _row("IETF 124", "2025-11-03")]
    clusters = cluster_meetings(rows)
    codes = {c.code for c in clusters}
    assert codes == {"ietf125", "ietf124"}
    assert all(len(c.sessions) == 1 for c in clusters)


def test_contiguous_interims_merge_into_one() -> None:
    # Three consecutive days → one cluster, keyed by the START DATE.
    rows = [
        _row("interim-2026-aipref-05", "2026-04-14"),
        _row("interim-2026-aipref-06", "2026-04-15"),
        _row("interim-2026-aipref-07", "2026-04-16"),
    ]
    clusters = cluster_meetings(rows)
    assert len(clusters) == 1
    c = clusters[0]
    assert c.code == "interim20260414"
    assert c.start.date() == datetime(2026, 4, 14).date()
    assert c.end.date() == datetime(2026, 4, 16).date()
    assert len(c.sessions) == 3


def test_single_session_interim_is_date_coded() -> None:
    # Even a one-session interim is keyed by its date, not the
    # Datatracker sequence number.
    rows = [_row("interim-2026-webbotauth-02", "2026-02-10")]
    clusters = cluster_meetings(rows)
    assert len(clusters) == 1
    assert clusters[0].code == "interim20260210"


def test_same_day_sessions_merge() -> None:
    # Two sessions on the SAME day (gap 0) are one meeting.
    rows = [
        _row("interim-2026-aipref-05", "2026-04-14"),
        _row("interim-2026-aipref-06", "2026-04-14"),
    ]
    clusters = cluster_meetings(rows)
    assert len(clusters) == 1
    assert len(clusters[0].sessions) == 2
    assert clusters[0].code == "interim20260414"


def test_gap_over_one_day_splits() -> None:
    # 14th and 16th (gap of 2) are separate meetings.
    rows = [
        _row("interim-2026-aipref-05", "2026-04-14"),
        _row("interim-2026-aipref-06", "2026-04-16"),
    ]
    clusters = cluster_meetings(rows)
    assert len(clusters) == 2
    assert {c.code for c in clusters} == {
        "interim20260414", "interim20260416",
    }


def test_distant_interims_stay_separate() -> None:
    rows = [
        _row("interim-2025-aipref-08", "2025-09-01"),
        _row("interim-2026-aipref-05", "2026-04-14"),
        _row("interim-2026-aipref-06", "2026-04-15"),
    ]
    clusters = cluster_meetings(rows)
    by_code = {c.code: c for c in clusters}
    assert "interim20250901" in by_code
    assert len(by_code["interim20250901"].sessions) == 1
    assert "interim20260414" in by_code
    assert len(by_code["interim20260414"].sessions) == 2


def test_numbered_and_interim_dont_cross_cluster() -> None:
    # A numbered IETF meeting adjacent in date to an interim must not
    # be folded in.
    rows = [
        _row("IETF 125", "2026-04-14"),
        _row("interim-2026-aipref-05", "2026-04-15"),
    ]
    clusters = cluster_meetings(rows)
    assert {c.code for c in clusters} == {"ietf125", "interim20260415"}


def test_cluster_covers_span() -> None:
    c = MeetingCluster(
        code="x", start=datetime(2026, 4, 14), end=datetime(2026, 4, 16),
        sessions=[],
    )
    assert c.covers(datetime(2026, 4, 14, 16, 45))
    assert c.covers(datetime(2026, 4, 15))
    assert c.covers(datetime(2026, 4, 16, 23, 0))
    assert not c.covers(datetime(2026, 4, 13))
    assert not c.covers(datetime(2026, 4, 17))


# --- meeting_label --------------------------------------------------------


def test_meeting_label_numbered() -> None:
    from ietf_llm.paths import meeting_label
    assert meeting_label("ietf125") == "IETF 125 meeting"


def test_meeting_label_date_coded_interim() -> None:
    from ietf_llm.paths import meeting_label
    # WG is implicit in the cache path, so the code is just the date.
    assert meeting_label("interim20260414") == "Interim 2026-04-14"


def test_meeting_label_legacy_sequence_interim() -> None:
    from ietf_llm.paths import meeting_label
    # Old per-session codes still in a pre-clustering cache.
    assert meeting_label("interim2026aipref05") == "Interim 2026 #05"


def test_meeting_label_unknown_passthrough() -> None:
    from ietf_llm.paths import meeting_label
    assert meeting_label("_orphans") == "_orphans"


# --- transcript matching --------------------------------------------------


def test_match_interim_cluster_by_date() -> None:
    clusters: List[MeetingCluster] = [
        MeetingCluster(
            code="interim20260414",
            start=datetime(2026, 4, 14), end=datetime(2026, 4, 16),
            sessions=[],
        ),
    ]
    # All three days resolve to the one cluster.
    assert _match_interim_cluster("20260414", clusters) == "interim20260414"
    assert _match_interim_cluster("20260415", clusters) == "interim20260414"
    assert _match_interim_cluster("20260416", clusters) == "interim20260414"


def test_match_returns_none_when_no_cluster_covers() -> None:
    clusters = [
        MeetingCluster(
            code="interim20260414",
            start=datetime(2026, 4, 14), end=datetime(2026, 4, 16),
            sessions=[],
        ),
    ]
    assert _match_interim_cluster("20260101", clusters) is None


def test_match_returns_none_without_clusters() -> None:
    assert _match_interim_cluster("20260414", None) is None
    assert _match_interim_cluster("20260414", []) is None


# --- absorb / collision helpers -------------------------------------------


def test_collision_free_path_increments(tmp_path: Path) -> None:
    p = tmp_path / "slide.pdf"
    assert _collision_free_path(str(p)) == str(p)  # no collision
    p.write_text("x")
    assert _collision_free_path(str(p)) == str(tmp_path / "slide-2.pdf")
    (tmp_path / "slide-2.pdf").write_text("y")
    assert _collision_free_path(str(p)) == str(tmp_path / "slide-3.pdf")


def test_absorb_meeting_dir_moves_and_removes(tmp_path: Path) -> None:
    src = tmp_path / "interim06"
    dst = tmp_path / "interim05"
    (src / "slides").mkdir(parents=True)
    (src / "slides" / "deck.pdf").write_text("deck6")
    (dst / "slides").mkdir(parents=True)
    (dst / "slides" / "deck.pdf").write_text("deck5")  # name collision
    _absorb_meeting_dir(str(src), str(dst))
    # Source gone; both decks preserved under dst (one renamed).
    assert not src.exists()
    decks = sorted(p.name for p in (dst / "slides").iterdir())
    assert decks == ["deck-2.pdf", "deck.pdf"]


def test_absorb_no_op_when_src_is_dst(tmp_path: Path) -> None:
    d = tmp_path / "interim05"
    (d / "slides").mkdir(parents=True)
    (d / "slides" / "deck.pdf").write_text("x")
    _absorb_meeting_dir(str(d), str(d))
    # Must NOT delete itself.
    assert (d / "slides" / "deck.pdf").exists()


# --- _download_slide skip-check -------------------------------------------


def test_download_slide_skips_when_pdf_exists(tmp_path: Path, monkeypatch) -> None:
    # Local mode: an existing .pdf means skip the download (unchanged).
    out = tmp_path / "slides"
    out.mkdir()
    (out / "deck.pdf").write_bytes(b"%PDF-1.4 stub")
    called = {"n": 0}

    def fake_dl(url: str, dest: str, verbose: Verbosity) -> meetings._Fetch:
        called["n"] += 1
        return meetings._Fetch.WRITTEN

    monkeypatch.setattr(meetings, "_download_if_pdf", fake_dl)
    assert _download_slide("https://x/deck.pdf", str(out), Verbosity.QUIET) is False
    assert called["n"] == 0


def test_download_slide_skips_when_txt_exists(tmp_path: Path, monkeypatch) -> None:
    # Suppressed mode dropped the .pdf but kept .pdf.txt — the .txt is the
    # idempotency token, so a re-gather must not re-download the deck.
    out = tmp_path / "slides"
    out.mkdir()
    (out / "deck.pdf.txt").write_text("extracted")
    called = {"n": 0}

    def fake_dl(url: str, dest: str, verbose: Verbosity) -> meetings._Fetch:
        called["n"] += 1
        return meetings._Fetch.WRITTEN

    monkeypatch.setattr(meetings, "_download_if_pdf", fake_dl)
    assert _download_slide("https://x/deck.pdf", str(out), Verbosity.QUIET) is False
    assert called["n"] == 0


def test_download_slide_downloads_when_neither_exists(
    tmp_path: Path, monkeypatch
) -> None:
    out = tmp_path / "slides"
    called = {"n": 0}

    def fake_dl(url: str, dest: str, verbose: Verbosity) -> meetings._Fetch:
        called["n"] += 1
        return meetings._Fetch.WRITTEN

    monkeypatch.setattr(meetings, "_download_if_pdf", fake_dl)
    assert _download_slide("https://x/deck.pdf", str(out), Verbosity.QUIET) is True
    assert called["n"] == 1


# --- process_meetings --months window ---------------------------------------


def _stub_meeting_io(monkeypatch: Any, rows: List[Dict[str, Any]]) -> None:
    # Only the date filter and clustering run; every fetch and write is stubbed.
    monkeypatch.setattr(meetings, "get_meeting_links", lambda wg, verbose: rows)
    monkeypatch.setattr(meetings, "_material_revs", lambda wg: {})
    monkeypatch.setattr(meetings, "load_manifest", lambda wg: {})
    monkeypatch.setattr(meetings, "save_manifest", lambda wg, manifest: None)
    monkeypatch.setattr(meetings, "_process_cluster", lambda *a, **k: None)
    monkeypatch.setattr(meetings, "process_session_polls", lambda *a, **k: None)
    monkeypatch.setattr(meetings, "_cleanup_absorbed_dirs", lambda *a, **k: None)


def test_months_zero_keeps_past_meetings(monkeypatch: Any, tmp_path: Path) -> None:
    # months=0 is all history; it used to become a cutoff of "now" and drop
    # every past meeting.
    rows = [_row("IETF 113", "2022-03-21"), _row("IETF 125", "2026-03-16")]
    _stub_meeting_io(monkeypatch, rows)
    clusters = meetings.process_meetings("moq", str(tmp_path), Verbosity.QUIET, months=0)
    assert {c.code for c in clusters} == {"ietf113", "ietf125"}


def test_bounded_months_drops_older_meetings(monkeypatch: Any, tmp_path: Path) -> None:
    recent = datetime.now().strftime("%Y-%m-%d")
    rows = [_row("IETF 113", "2022-03-21"), _row("IETF 999", recent)]
    _stub_meeting_io(monkeypatch, rows)
    clusters = meetings.process_meetings("moq", str(tmp_path), Verbosity.QUIET, months=6)
    assert {c.code for c in clusters} == {"ietf999"}


def test_process_cluster_absorbs_the_first_sessions_legacy_dir(
    isolated_home: Path, monkeypatch
) -> None:
    # An un-clustered gather wrote `interim2026httpbis01/` for the first
    # session; the cluster's date-based dir must receive its slides rather
    # than the cleanup deleting them.
    from ietf_llm.paths import get_wg_file_cache_dir

    monkeypatch.setattr(meetings, "_download_slide", lambda *a, **k: False)
    dest = get_wg_file_cache_dir("httpbis")
    legacy = Path(dest) / "meetings" / "interim2026httpbis01" / "slides"
    legacy.mkdir(parents=True)
    (legacy / "slides-interim-2026-httpbis-01-deck.pdf.txt").write_text("deck")
    rows = [_row("interim-2026-httpbis-01", "2026-04-14")]
    clusters = cluster_meetings(rows)
    for cluster in clusters:
        meetings._process_cluster(
            cluster, "httpbis", dest, Verbosity.QUIET, {}, {}
        )
    meetings._cleanup_absorbed_dirs(
        dest, clusters, {c.code for c in clusters}
    )
    moved = Path(dest) / "meetings" / "interim20260414" / "slides"
    assert (moved / "slides-interim-2026-httpbis-01-deck.pdf.txt").read_text() == "deck"
    assert not (Path(dest) / "meetings" / "interim2026httpbis01").exists()


# --- _download_if_pdf bounds ----------------------------------------------


class _FakeStream:
    def __init__(self, chunks: List[bytes], headers: Dict[str, str]) -> None:
        self._chunks = chunks
        self.headers = headers
        self.status_code = 200
        self.closed = False

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int = 8192):  # noqa: ANN201,ARG002
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


def _serve(monkeypatch, stream: _FakeStream) -> None:
    session = type("S", (), {"get": lambda self, url, **kw: stream})()
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)


def _download(dest: Path) -> bool:
    return (
        meetings._download_if_pdf(
            "https://example.test/deck", str(dest), Verbosity.QUIET
        )
        is meetings._Fetch.WRITTEN
    )


def test_download_writes_a_pdf_within_bounds(tmp_path: Path, monkeypatch) -> None:
    stream = _FakeStream([b"%PDF", b"-1.4"], {"Content-Type": "application/pdf"})
    _serve(monkeypatch, stream)
    dest = tmp_path / "deck.pdf"
    assert _download(dest)
    assert dest.read_bytes() == b"%PDF-1.4" and stream.closed


def test_download_is_metered_by_declared_length(tmp_path: Path, monkeypatch) -> None:
    from ietf_llm.net import http_metrics

    stream = _FakeStream(
        [b"%PDF"], {"Content-Type": "application/pdf", "Content-Length": "4"}
    )
    _serve(monkeypatch, stream)
    metrics = http_metrics.reset()
    assert _download(tmp_path / "deck.pdf")
    assert (metrics.ok, metrics.errors, metrics.bytes_received) == (1, 0, 4)


def test_download_refuses_a_declared_oversize(tmp_path: Path, monkeypatch) -> None:
    stream = _FakeStream(
        [b"x"],
        {
            "Content-Type": "application/pdf",
            "Content-Length": str(meetings.MAX_PDF_BYTES + 1),
        },
    )
    _serve(monkeypatch, stream)
    dest = tmp_path / "deck.pdf"
    assert not _download(dest)
    assert not dest.exists() and stream.closed
    # A stub stands in, so the next gather does not ask for it again.
    assert "larger than 50 MB" in (tmp_path / "deck.pdf.txt").read_text()


def test_download_abandons_an_undeclared_oversize(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(meetings, "MAX_PDF_BYTES", 10)
    stream = _FakeStream([b"x" * 6, b"x" * 6], {"Content-Type": "application/pdf"})
    _serve(monkeypatch, stream)
    dest = tmp_path / "deck.pdf"
    assert not _download(dest)
    # No partial file or leftover temp: only the stub.
    assert [p.name for p in tmp_path.iterdir()] == ["deck.pdf.txt"] and stream.closed


def test_download_abandons_a_slow_transfer(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(meetings, "MAX_PDF_SECONDS", -1.0)
    stream = _FakeStream([b"x", b"y"], {"Content-Type": "application/pdf"})
    _serve(monkeypatch, stream)
    assert not _download(tmp_path / "deck.pdf")
    # Transient, so no stub: a later gather retries.
    assert not list(tmp_path.iterdir()) and stream.closed


def test_oversize_deck_is_not_requested_twice(tmp_path: Path, monkeypatch) -> None:
    stream = _FakeStream(
        [b"x"],
        {
            "Content-Type": "application/pdf",
            "Content-Length": str(meetings.MAX_PDF_BYTES + 1),
        },
    )
    asked: List[str] = []
    session = type(
        "S", (), {"get": lambda self, url, **kw: asked.append(url) or stream}
    )()
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)
    for _ in range(2):
        meetings._download_slide(
            "https://example.test/deck", str(tmp_path), Verbosity.QUIET
        )
    assert len(asked) == 1


def test_download_closes_a_non_pdf_response(tmp_path: Path, monkeypatch) -> None:
    stream = _FakeStream([b"<html>"], {"Content-Type": "text/html"})
    _serve(monkeypatch, stream)
    assert not _download(tmp_path / "d.pdf")
    assert stream.closed


# --- negative markers for decks that are not PDFs -------------------------


class _Gets:
    """A session whose `get` serves one canned response, or raises, and
    counts the requests."""

    def __init__(self, status: int = 200, ctype: str = "", exc: Any = None) -> None:
        self.status, self.ctype, self.exc = status, ctype, exc
        self.asked: List[str] = []

    def get(self, url: str, **kw: Any) -> Any:
        self.asked.append(url)
        if self.exc is not None:
            raise self.exc
        stream = _FakeStream([b"x"], {"Content-Type": self.ctype})
        stream.status_code = self.status
        if self.status >= 400:

            def boom() -> None:
                raise requests.HTTPError(response=stream)  # type: ignore[arg-type]

            stream.raise_for_status = boom  # type: ignore[method-assign]
        return stream


def _gathers(
    tmp_path: Path, monkeypatch: Any, session: _Gets, manifest: Dict[str, str]
) -> None:
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)
    for _ in range(3):
        meetings._download_slide(
            "https://example.test/slides-125-wg-deck",
            str(tmp_path),
            Verbosity.QUIET,
            manifest,
        )


_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def test_non_pdf_deck_is_requested_once(tmp_path: Path, monkeypatch) -> None:
    session, manifest = _Gets(200, _PPTX), {}
    _gathers(tmp_path, monkeypatch, session, manifest)
    assert len(session.asked) == 1
    assert list(manifest) == ["skip:slides/slides-125-wg-deck.pdf"]
    # Nothing under slides/ for the chunker to index.
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [404, 410])
def test_gone_deck_is_requested_once(tmp_path: Path, monkeypatch, status: int) -> None:
    session, manifest = _Gets(status, "text/html"), {}
    _gathers(tmp_path, monkeypatch, session, manifest)
    assert len(session.asked) == 1 and len(manifest) == 1


@pytest.mark.parametrize(
    "session",
    [
        _Gets(503, "text/html"),
        _Gets(429, "text/html"),
        _Gets(exc=requests.ConnectionError()),
        _Gets(exc=requests.Timeout()),
        _Gets(200, ""),
    ],
)
def test_transient_failure_is_requested_again(
    tmp_path: Path, monkeypatch, session: _Gets
) -> None:
    # Two 429s in a row pause the host, which the third request would sleep
    # out for real; test_http_cooldown.py covers the pause.
    monkeypatch.setattr(transport, "COOLDOWN_SHORT", 0.0)
    manifest: Dict[str, str] = {}
    _gathers(tmp_path, monkeypatch, session, manifest)
    assert len(session.asked) == 3 and not manifest


def test_negative_marker_expires(tmp_path: Path, monkeypatch) -> None:
    key = "skip:slides/slides-125-wg-deck.pdf"
    old = (date.today() - timedelta(days=meetings.NEGATIVE_TTL_DAYS + 1)).isoformat()
    session, manifest = _Gets(200, _PPTX), {key: old}
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)
    meetings._download_slide(
        "https://example.test/slides-125-wg-deck", str(tmp_path), Verbosity.QUIET, manifest
    )
    assert len(session.asked) == 1
    assert manifest[key] == date.today().isoformat()


def test_marker_is_cleared_when_the_deck_arrives(tmp_path: Path, monkeypatch) -> None:
    key = "skip:slides/slides-125-wg-deck.pdf"
    old = (date.today() - timedelta(days=meetings.NEGATIVE_TTL_DAYS + 1)).isoformat()
    manifest = {key: old}
    _serve(monkeypatch, _FakeStream([b"%PDF"], {"Content-Type": "application/pdf"}))
    assert meetings._download_slide(
        "https://example.test/slides-125-wg-deck", str(tmp_path), Verbosity.QUIET, manifest
    )
    assert key not in manifest


def test_negative_marker_leaves_nothing_to_chunk(
    isolated_home: Path, monkeypatch
) -> None:
    from ietf_llm.embeddings.chunking import _eligible_files
    from ietf_llm.paths import get_wg_file_cache_dir

    session = _Gets(200, _PPTX)
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)
    dest = get_wg_file_cache_dir("httpbis")
    cluster = MeetingCluster(
        code="ietf125",
        start=datetime(2026, 3, 16),
        end=datetime(2026, 3, 16),
        sessions=[
            {
                "number": "IETF 125",
                "date": "2026-03-16",
                "links": [
                    {
                        "type": "slides",
                        "url": "https://x/slides-125-httpbis-deck",
                        "docname": "slides-125-httpbis-deck",
                    }
                ],
            }
        ],
    )
    manifest: Dict[str, str] = {}
    meetings._process_cluster(cluster, "httpbis", dest, Verbosity.QUIET, {}, manifest)
    assert "skip:slides/slides-125-httpbis-deck.pdf" in manifest
    assert _eligible_files(dest, "httpbis") == []


def test_future_dated_marker_counts_as_expired(tmp_path: Path, monkeypatch) -> None:
    key = "skip:slides/slides-125-wg-deck.pdf"
    session, manifest = _Gets(200, _PPTX), {key: "2099-01-01"}
    monkeypatch.setattr(meetings, "http_session", lambda *a, **k: session)
    meetings._download_slide(
        "https://example.test/slides-125-wg-deck", str(tmp_path), Verbosity.QUIET, manifest
    )
    assert len(session.asked) == 1 and manifest[key] == date.today().isoformat()

"""Transcript chunks cite their ietfminutes.org page, anchored at a paragraph
with a `#:~:text=` directive, and `get_by_url` resolves those URLs (#120).

The transcripts are written by the gather's own writers -- `process_transcripts`
copying from a stubbed data-repo clone, then `enrich_transcripts` adding the
context header -- so the chunker reads what a real gather leaves.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import unquote

import pytest

from ietf_llm.embeddings.chunking import Chunk, _chunk_file
from ietf_llm.formats.transcripts import (
    TranscriptPage,
    _parse_directive,
    chunk_urls,
    paragraphs,
    parse_page_url,
)
from ietf_llm.gather.sources import transcripts
from ietf_llm.gather.sources.meetings import MeetingCluster
from ietf_llm.gather.sources.transcript_context import enrich_transcripts
from ietf_llm.mcp.chunks import tool_get_by_url
from ietf_llm.paths import get_cache_dir, get_wg_file_cache_dir

WG = "cfrg"
PAGE = "https://ietfminutes.org/minutes"


def _said(ts: str, who: str, words: str) -> str:
    # Long enough that a session spans several windows.
    return f"[{ts}] **{who}**: {words} " + "and so on. " * 120


def _gather(files: Dict[str, str], clusters: Optional[List[MeetingCluster]] = None) -> str:
    """Write `files` (upstream names) into a stubbed clone and run the
    transcript writers over it; returns the corpus files dir."""
    repo = Path(get_cache_dir()) / "transcripts-repo" / "transcripts"
    repo.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (repo / name).write_text(body, encoding="utf-8")
    dest = get_wg_file_cache_dir(WG)
    transcripts.process_transcripts(WG, dest, meeting_clusters=clusters)
    enrich_transcripts(dest, wg=WG)
    return dest


@pytest.fixture(autouse=True)
def _no_network(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transcripts, "_sync_transcripts_repo", lambda *_a, **_k: True)


def _chunks(dest: str, relpath: str) -> List[Chunk]:
    return _chunk_file(os.path.join(dest, relpath), relpath, WG)


def _anchor(url: Optional[str]) -> str:
    assert url is not None and "#:~:text=" in url
    return unquote(url.split("#:~:text=", 1)[1])


def _expected_line(dest: str, relpath: str, chunk: Chunk) -> int:
    """The paragraph a chunk should be anchored at: the one its text starts in."""
    with open(os.path.join(dest, relpath), encoding="utf-8") as fh:
        paras = paragraphs(fh.read())
    first = (chunk.start_line or 1) + chunk.text[
        : len(chunk.text) - len(chunk.text.lstrip())
    ].count("\n")
    return max([p.line for p in paras if p.line <= first] or [paras[0].line])


def test_single_session_meeting(isolated_home: Path) -> None:
    body = "\n\n".join(
        _said(f"00:0{i}:00", "Alice" if i % 2 else "Bob", f"Point {i}.") for i in range(8)
    )
    dest = _gather({"IETF125-CFRG-20260317-0330.md": body})
    rel = "meetings/ietf125/transcripts/202603170330.md"
    chunks = _chunks(dest, rel)
    assert len(chunks) > 3
    page = f"{PAGE}/ietf125/cfrg-transcript.html#:~:text="
    for c in chunks:
        assert c.url is not None and c.url.startswith(page)
        # Every timestamp is unique, so the timestamp alone anchors.
        line = _expected_line(dest, rel, c)
        with open(os.path.join(dest, rel), encoding="utf-8") as fh:
            ts = fh.read().split("\n")[line - 1][1:9]
        assert c.url == page + f"%5B{ts.replace(':', '%3A')}%5D"
    # The header-led first chunk cites the first utterance.
    assert _anchor(chunks[0].url) == "[00:00:00]"


def test_two_sessions_share_a_page(isolated_home: Path) -> None:
    first = "\n\n".join([_said("00:01:00", "Alice", "Welcome."), _said("00:02:00", "Carol", "Agenda.")])
    second = "\n\n".join([_said("00:01:00", "Bob", "Welcome back."), _said("00:03:00", "Dan", "Next.")])
    dest = _gather(
        # The later session is copied first: page order is by session time.
        {"IETF127-CFRG-20261120-0030.md": second, "IETF127-CFRG-20261118-1930.md": first}
    )
    rel1 = "meetings/ietf127/transcripts/202611181930.md"
    rel2 = "meetings/ietf127/transcripts/202611200030.md"
    c1, c2 = _chunks(dest, rel1), _chunks(dest, rel2)
    # [00:01:00] first appears in the earlier session, so there it is enough;
    # in the later one the speaker makes it unique.
    assert _anchor(c1[0].url) == "[00:01:00]"
    assert _anchor(c2[0].url) == "[00:01:00] Bob:"
    assert c2[0].url == f"{PAGE}/ietf127/cfrg-transcript.html#:~:text=%5B00%3A01%3A00%5D%20Bob%3A"
    assert {_anchor(c.url) for c in c2} >= {"[00:01:00] Bob:", "[00:03:00]"}

    from test_search_filters import _build_with_stub

    _build_with_stub(WG, isolated_home)
    out = tool_get_by_url(WG, c2[0].url or "")
    assert f"`{rel2}`" in out and "Welcome back." in out
    assert "Welcome." not in out.replace("Welcome back.", "")
    # A browser's own link, with a prefix naming the paragraph before.
    made = f"{PAGE}/ietf127/cfrg-transcript.html#:~:text=on.-,%5B00%3A03%3A00%5D,-Dan"
    assert "_line:_" in tool_get_by_url(WG, made) and "Next." in tool_get_by_url(WG, made)

    for url in (f"{PAGE}/ietf127/cfrg-transcript.html", f"http://www.ietfminutes.org/minutes/ietf127/cfrg.html"):
        listing = tool_get_by_url(WG, url)
        assert listing.index(rel1) < listing.index(rel2)
        assert "2 `cfrg` sessions" in listing
    assert "summary" in tool_get_by_url(WG, f"{PAGE}/ietf127/cfrg.html")
    missing = tool_get_by_url(WG, f"{PAGE}/ietf127/cfrg-transcript.html#:~:text=no%20such%20words")
    assert "matches nothing" in missing and rel2 in missing


def test_interim_pages_are_per_date(isolated_home: Path) -> None:
    cluster = MeetingCluster(
        code="interim20260414", start=datetime(2026, 4, 14), end=datetime(2026, 4, 15)
    )
    dest = _gather(
        {
            "IETF-CFRG-20260414-1645.md": _said("00:00:10", "Alice", "Day one."),
            "IETF-CFRG-20260415-1315.md": _said("00:00:10", "Alice", "Day two."),
        },
        [cluster],
    )
    one = _chunks(dest, "meetings/interim20260414/transcripts/202604141645.md")
    two = _chunks(dest, "meetings/interim20260414/transcripts/202604151315.md")
    # Different dates are different pages, so the shared timestamp is unique
    # on each.
    assert one[0].url == f"{PAGE}/2026-04-14/cfrg-transcript.html#:~:text=%5B00%3A00%3A10%5D"
    assert two[0].url == f"{PAGE}/2026-04-15/cfrg-transcript.html#:~:text=%5B00%3A00%3A10%5D"


def test_meeting_without_a_cached_transcript(isolated_home: Path) -> None:
    # The site publishes exactly the transcripts the data repo carries, so a
    # page exists for every one we hold; a meeting with none has no URL to
    # stamp and its page URL is refused rather than guessed at.
    dest = _gather({"IETF125-CFRG-20260317-0330.md": _said("00:00:10", "Alice", "Hi.")})
    out = tool_get_by_url(WG, f"{PAGE}/ietf124/cfrg-transcript.html")
    assert out.startswith("No cached transcript") and "ietf124" in out
    assert "not `cfrg`" in tool_get_by_url(WG, f"{PAGE}/ietf125/tls-transcript.html")
    # Without the corpus name the chunker cannot build the URL.
    rel = "meetings/ietf125/transcripts/202603170330.md"
    assert all(c.url is None for c in _chunk_file(os.path.join(dest, rel), rel))


def test_untimestamped_and_repeated_paragraphs(tmp_path: Path) -> None:
    session = "\n\n".join(
        ["**Sean:** All right. Welcome.", "**Sean:** All right. Next slide.", "Continued, no speaker.", "**Sean:** All right. Welcome."]
    )
    page = TranscriptPage([("s.md", session)])
    paras = paragraphs(session)
    assert [page.directive("s.md", p) for p in paras] == [
        "Sean%3A", "Sean%3A%20All%20right.%20Next", "Continued%2C", None,
    ]
    # A paragraph that repeats an earlier one defers to the one before it.
    rel = "meetings/ietf125/transcripts/202603170330.md"
    base = f"{PAGE}/ietf125/cfrg-transcript.html"
    assert chunk_urls(str(tmp_path), rel, WG, session, [1, 7]) == [
        f"{base}#:~:text=Sean%3A", f"{base}#:~:text=Continued%2C",
    ]
    # Delimiters in a term are encoded.
    two = TranscriptPage([("a.md", "[00:00:01] **Ann**: x"), ("d.md", "[00:00:01] **Jean-Luc**: Hi")])
    jean = paragraphs("[00:00:01] **Jean-Luc**: Hi")[0]
    assert two.directive("d.md", jean) == "%5B00%3A00%3A01%5D%20Jean%2DLuc%3A"


def test_parse_directive_and_page_url() -> None:
    d = _parse_directive(":~:text=pre%2Dfix-,start%2C%20here,end,-suf")
    assert d is not None and (d.prefix, d.start, d.end, d.suffix) == ("pre-fix", "start, here", "end", "suf")
    assert _parse_directive("section-2") is None
    ref = parse_page_url("<http://www.ietfminutes.org/minutes/2026-04-14/CFRG-transcript.html#:~:text=x>")
    assert ref is not None and (ref.key, ref.wg, ref.transcript) == ("2026-04-14", "cfrg", True)
    assert parse_page_url("https://ietfminutes.org/minutes/ietf127/index.html") is None
    assert parse_page_url("https://example.org/minutes/ietf127/cfrg.html") is None

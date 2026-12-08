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
    CONTEXT_HEADER_SENTINEL,
    TranscriptPage,
    _parse_directive,
    chunk_urls,
    load_page,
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
    # [00:01:00] opens both sessions, so it is on the page twice: neither
    # session anchors there, and with no earlier timestamp they cite the page.
    page = f"{PAGE}/ietf127/cfrg-transcript.html"
    assert c1[0].url == page and c2[0].url == page
    assert {c.url for c in c1} == {page, f"{page}#:~:text=%5B00%3A02%3A00%5D"}
    assert {c.url for c in c2} == {page, f"{page}#:~:text=%5B00%3A03%3A00%5D"}
    anchored = next(c for c in c2 if c.url != page)

    from test_search_filters import _build_with_stub

    _build_with_stub(WG, isolated_home)
    out = tool_get_by_url(WG, anchored.url or "")
    assert f"`{rel2}`" in out and "Next." in out and "Welcome" not in out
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
    # One two-day cluster directory holds two date pages of two sessions each.
    cluster = MeetingCluster(
        code="interim20260414", start=datetime(2026, 4, 14), end=datetime(2026, 4, 15)
    )
    dest = _gather(
        {
            "IETF-CFRG-20260414-0830.md": _said("00:00:10", "Alice", "Day one."),
            "IETF-CFRG-20260414-1230.md": _said("00:00:20", "Alice", "Day one, later."),
            "IETF-CFRG-20260415-0800.md": _said("00:00:10", "Alice", "Day two."),
            "IETF-CFRG-20260415-1130.md": _said("00:00:10", "Bob", "Day two, later."),
        },
        [cluster],
    )
    tx = "meetings/interim20260414/transcripts"
    day1a, day1b, day2a, day2b = (
        _chunks(dest, f"{tx}/{name}.md")
        for name in ("202604140830", "202604141230", "202604150800", "202604151130")
    )
    # Each session cites its own date's page. [00:00:10] is on both pages, so
    # it anchors on day one, where it occurs once, but not on day two, where
    # both sessions open with it.
    assert day1a[0].url == f"{PAGE}/2026-04-14/cfrg-transcript.html#:~:text=%5B00%3A00%3A10%5D"
    assert day1b[0].url == f"{PAGE}/2026-04-14/cfrg-transcript.html#:~:text=%5B00%3A00%3A20%5D"
    assert day2a[0].url == day2b[0].url == f"{PAGE}/2026-04-15/cfrg-transcript.html"
    # A date page lists only its own sessions, found in the cluster's dir.
    listing = tool_get_by_url(WG, f"{PAGE}/2026-04-15/cfrg-transcript.html")
    assert "2 `cfrg` sessions" in listing
    assert f"{tx}/202604150800.md" in listing and f"{tx}/202604151130.md" in listing
    assert "202604140830" not in listing


def test_text_anchors_ignore_session_order(isolated_home: Path) -> None:
    # The page may show 11:30 before 08:00, so a text anchor must be unique
    # on the page, not merely first in time.
    early = "**Alan:** Hello there.\n\n**Mo:** Next item."
    late = "**Alan:** Hello world.\n\n**Mo:** Next item."
    dest = _gather({"IETF125-CFRG-20260317-1130.md": late, "IETF125-CFRG-20260317-0800.md": early})
    rel = "meetings/ietf125/transcripts/202603170800.md"
    url = _chunks(dest, rel)[0].url
    assert url == f"{PAGE}/ietf125/cfrg-transcript.html#:~:text=Alan%3A%20Hello%20there."
    assert "_line:_" in tool_get_by_url(WG, url or "") and "matches 2" not in tool_get_by_url(WG, url or "")
    # A link someone else made that matches both resolves to the earlier
    # session, and says so.
    both = tool_get_by_url(WG, f"{PAGE}/ietf125/cfrg-transcript.html#:~:text=Next%20item")
    assert "matches 2 paragraphs" in both and f"`{rel}`" in both
    assert "in time order" in tool_get_by_url(WG, f"{PAGE}/ietf125/cfrg-transcript.html")


def test_a_new_sibling_replans_an_earlier_session(isolated_home: Path) -> None:
    import sqlite3

    from test_search_filters import _build_with_stub

    from ietf_llm.embeddings.storage import _db_path

    rel = "meetings/ietf127/transcripts/202611181930.md"

    def urls() -> set:
        with sqlite3.connect(_db_path(WG)) as conn:
            return {r[0] for r in conn.execute("SELECT url FROM chunks WHERE file=?", (rel,))}

    _gather({"IETF127-CFRG-20261118-1930.md": _said("00:01:00", "Alice", "Welcome.")})
    _build_with_stub(WG, isolated_home)
    assert urls() == {f"{PAGE}/ietf127/cfrg-transcript.html#:~:text=%5B00%3A01%3A00%5D"}
    # A later gather brings a sibling repeating that timestamp; the first
    # session's bytes are unchanged, but its anchor no longer is unique.
    _gather({"IETF127-CFRG-20261120-0030.md": _said("00:01:00", "Bob", "Again.")})
    _build_with_stub(WG, isolated_home)
    assert urls() == {f"{PAGE}/ietf127/cfrg-transcript.html"}


def _correct(name: str, body: str) -> None:
    (Path(get_cache_dir()) / "transcripts-repo" / "transcripts" / name).write_text(body, encoding="utf-8")


def test_an_unchanged_transcript_is_not_rewritten(isolated_home: Path) -> None:
    # CRLF upstream, as a naive text comparison against the LF copy would
    # rewrite it every gather; leading blank lines, which sit next to the
    # context header.
    body = "\r\n\r\n" + "\r\n\r\n".join([_said("00:01:00", "Alice", "Welcome."), _said("00:02:00", "Bob", "Hi.")])
    dest = _gather({"IETF127-CFRG-20261118-1930.md": body})
    path = os.path.join(dest, "meetings/ietf127/transcripts/202611181930.md")
    before = Path(path).read_bytes()
    os.utime(path, (1, 1))
    assert transcripts.process_transcripts(WG, dest) == []
    enrich_transcripts(dest, wg=WG)
    assert os.stat(path).st_mtime == 1 and Path(path).read_bytes() == before


def test_an_upstream_correction_is_refreshed(isolated_home: Path) -> None:
    name = "IETF127-CFRG-20261118-1930.md"
    dest = _gather({name: _said("00:01:00", "Alice", "Welcome.")})
    path = os.path.join(dest, "meetings/ietf127/transcripts/202611181930.md")
    _correct(name, _said("00:01:00", "Alice", "Welcome, all."))
    assert transcripts.process_transcripts(WG, dest) == [path]
    enrich_transcripts(dest, wg=WG)
    text = Path(path).read_text(encoding="utf-8")
    assert "Welcome, all." in text and "Welcome. " not in text
    assert text.count(CONTEXT_HEADER_SENTINEL) == 1
    # The corrected copy is then left alone.
    assert transcripts.process_transcripts(WG, dest) == []


def test_an_undecodable_upstream_file_keeps_the_cached_copy(isolated_home: Path) -> None:
    name = "IETF127-CFRG-20261118-1930.md"
    dest = _gather({name: _said("00:01:00", "Alice", "Welcome.")})
    path = os.path.join(dest, "meetings/ietf127/transcripts/202611181930.md")
    before = Path(path).read_bytes()
    (Path(get_cache_dir()) / "transcripts-repo" / "transcripts" / name).write_bytes(b"Caf\xe9 \xff\n")
    assert transcripts.process_transcripts(WG, dest) == []
    assert Path(path).read_bytes() == before


def test_a_correction_reanchors_the_session_and_its_siblings(isolated_home: Path) -> None:
    import sqlite3

    from test_search_filters import _build_with_stub

    from ietf_llm.embeddings.storage import _db_path

    page = f"{PAGE}/ietf127/cfrg-transcript.html"
    rel1 = "meetings/ietf127/transcripts/202611181930.md"
    rel2 = "meetings/ietf127/transcripts/202611200030.md"

    def urls(rel: str) -> set:
        with sqlite3.connect(_db_path(WG)) as conn:
            return {r[0] for r in conn.execute("SELECT url FROM chunks WHERE file=?", (rel,))}

    _gather(
        {
            "IETF127-CFRG-20261118-1930.md": _said("00:01:00", "Alice", "Welcome."),
            "IETF127-CFRG-20261120-0030.md": _said("00:02:00", "Bob", "Again."),
        }
    )
    _build_with_stub(WG, isolated_home)
    assert urls(rel1) == {f"{page}#:~:text=%5B00%3A01%3A00%5D"}
    assert urls(rel2) == {f"{page}#:~:text=%5B00%3A02%3A00%5D"}
    # Upstream corrects the second session's timestamp to one the first
    # also has: neither is unique on the page any more, though the first
    # session's bytes are unchanged.
    _correct("IETF127-CFRG-20261120-0030.md", _said("00:01:00", "Bob", "Again."))
    _gather({})
    _build_with_stub(WG, isolated_home)
    assert urls(rel1) == urls(rel2) == {page}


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


def test_fallback_to_an_earlier_unique_timestamp(tmp_path: Path) -> None:
    earlier = "[00:00:05] **Ann**: Hello.\n\n[00:00:09] **Ann**: Again."
    session = "\n\n".join(
        ["[00:00:01] **Sean**: Welcome.", "Continued, no speaker.", "[00:00:09] **Sean**: Repeated stamp.", "[00:00:12] **Sean**: Done."]
    )
    page = TranscriptPage([("a.md", earlier), ("s.md", session)])
    assert [page.directive(p) for p in paragraphs(session)] == [
        "%5B00%3A00%3A01%5D", None, None, "%5B00%3A00%3A12%5D",
    ]
    # Untimestamped prose and a timestamp also on the page elsewhere both fall
    # back to the nearest unique one before them, in the same session.
    files = tmp_path / "meetings" / "ietf125" / "transcripts"
    files.mkdir(parents=True)
    (files / "202603170100.md").write_text(earlier, encoding="utf-8")
    rel = "meetings/ietf125/transcripts/202603170330.md"
    base = f"{PAGE}/ietf125/cfrg-transcript.html#:~:text="
    assert chunk_urls(str(tmp_path), rel, WG, session, [1, 3, 5, 7]) == [
        f"{base}%5B00%3A00%3A01%5D", f"{base}%5B00%3A00%3A01%5D",
        f"{base}%5B00%3A00%3A01%5D", f"{base}%5B00%3A00%3A12%5D",
    ]


def test_session_without_timestamps_anchors_on_text(isolated_home: Path) -> None:
    paras = [f"**{who}:** Point {i} is " + "about this. " * 90 for i, who in enumerate("ABABAB")]
    paras.insert(3, "Point 0 & so on " + "with no speaker. " * 60)
    paras.insert(5, "Re-stated, " + "with no speaker. " * 60)
    dest = _gather({"IETF125-CFRG-20260317-0330.md": "\n\n".join(paras)})
    rel = "meetings/ietf125/transcripts/202603170330.md"
    chunks = _chunks(dest, rel)
    assert len(chunks) > 5
    page = load_page(dest, "ietf125")
    for c in chunks:
        directive = _parse_directive(":~:text=" + (c.url or "").split("#:~:text=")[1])
        assert directive is not None
        # Each lands on the paragraph its chunk starts in.
        assert page.locate(directive) == [(rel, _expected_line(dest, rel, c))]
    anchors = {c.url.split("#:~:text=")[1] for c in chunks if c.url}
    # `&`, `-` and `,` are encoded.
    assert {"A%3A%20Point%200", "A%3A%20Point%202", "Point%200%20%26", "Re%2Dstated%2C"} <= anchors


def test_mixed_page_and_repeated_block(tmp_path: Path) -> None:
    files = tmp_path / "meetings" / "ietf125" / "transcripts"
    files.mkdir(parents=True)
    timed = "[00:00:05] **Sean**: All right. Welcome.\n\n[00:00:09] **Ann**: Hi."
    (files / "202603170100.md").write_text(timed, encoding="utf-8")
    base = f"{PAGE}/ietf125/cfrg-transcript.html#:~:text="
    # The timestamped session keeps its timestamps; the other must not stop
    # at a start the earlier session already shows.
    assert chunk_urls(str(tmp_path), "meetings/ietf125/transcripts/202603170100.md", WG, timed, [1, 3]) == [
        f"{base}%5B00%3A00%3A05%5D", f"{base}%5B00%3A00%3A09%5D",
    ]
    rel = "meetings/ietf125/transcripts/202603170330.md"
    plain = "**Sean:** All right. Next.\n\n**Ann:** Hi."
    # "Ann: Hi." first matches in the timestamped session, so the second
    # paragraph falls back to the first.
    assert chunk_urls(str(tmp_path), rel, WG, plain, [1, 3]) == [f"{base}Sean%3A%20All%20right.%20Next."] * 2
    # A repeated block occurs twice, so neither copy anchors: it defers to
    # the last unique paragraph within reach, and past `_MAX_FALLBACK`
    # paragraphs cites the page alone.
    block = [f"Line {n} said." for n in range(4)]
    session = "\n\n".join(["Opening words.", *block, *block, "Closing words."])
    got = chunk_urls(str(tmp_path), rel, WG, session, [2 * k + 1 for k in range(10)])
    assert got[0] == got[1] == got[5] == f"{base}Opening"
    assert got[6] == got[8] == f"{PAGE}/ietf125/cfrg-transcript.html"
    assert got[9] == f"{base}Closing"


def test_parse_directive_and_page_url() -> None:
    d = _parse_directive(":~:text=pre%2Dfix-,start%2C%20here,end,-suf")
    assert d is not None and (d.prefix, d.start, d.end, d.suffix) == ("pre-fix", "start, here", "end", "suf")
    assert _parse_directive("section-2") is None
    ref = parse_page_url("<http://www.ietfminutes.org/minutes/2026-04-14/CFRG-transcript.html#:~:text=x>")
    assert ref is not None and (ref.key, ref.wg, ref.transcript) == ("2026-04-14", "cfrg", True)
    assert parse_page_url("https://ietfminutes.org/minutes/ietf127/index.html") is None
    assert parse_page_url("https://example.org/minutes/ietf127/cfrg.html") is None

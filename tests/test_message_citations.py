"""Tests for the message-citation graph (gather + reader tool).

Covers the writer→reader round-trip: build thread files, scan them into
the resolver/citation graph, render the digest, and read it back through
`find_citations` on a message file.
"""

from __future__ import annotations
from ietf_llm import mcp

import os
from pathlib import Path

from ietf_llm.gather.sources.mail_threads import write_thread_files
from ietf_llm.gather.sources.message_citations import (
    build_message_citations,
    canonical_archive_url,
    scan_message_citations,
    write_message_citations_digest,
)
from ietf_llm import embeddings
from ietf_llm.embeddings.search import build_index
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file
from test_mail_threads import _write_eml

_AURL = "https://mailarchive.ietf.org/arch/msg/tls/TOKENA"
_EXT = "https://mailarchive.ietf.org/arch/msg/uta/EXTERNALTOK"


def _origin(archived: str = _AURL) -> str:
    return (
        "# Origin\n\n## Messages\n\n"
        "### [1] 2026-01-01 10:00 — Alice\n\n"
        f"_Subject:_ Origin subject\n_Archived-At:_ {archived}\n\n"
        "the origin body.\n"
    )


def _fork() -> str:
    # Bob's message footnotes Alice's URL *with a trailing slash* (the
    # body form) plus an external (uta) link; it also carries its own
    # Archived-At, which must not count as a self-citation.
    return (
        "# Fork\n\n## Messages\n\n"
        "### [1] 2026-02-01 09:00 — Bob\n\n"
        "_Subject:_ Fork subject\n"
        "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/tls/TOKENB\n\n"
        f"Forking per [1] {_AURL}/ and see also {_EXT}\n"
        "> quoted: ignore https://mailarchive.ietf.org/arch/msg/tls/QUOTED\n"
    )


def test_canonical_archive_url_within_scheme() -> None:
    base = "https://mailarchive.ietf.org/arch/msg/tls/Tok"
    for variant in (
        base + "/",
        base.replace("https://", "http://"),
        base.replace("mailarchive", "www.mailarchive"),
        f"<{base}>",
        base + "#frag",
        base + ").",  # trailing sentence punctuation
    ):
        assert canonical_archive_url(variant) == base, variant
    # Path case (a w3.org/mid Message-ID) is preserved.
    mid = "https://www.w3.org/mid/AbCd@Example.com"
    assert canonical_archive_url(mid) == "https://w3.org/mid/AbCd@Example.com"


def test_scan_resolves_classifies_and_skips_self_and_quoted(
    isolated_home: Path,
) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-01-01-origin.md", _origin())
    write_cache_file(isolated_home, "wg", "threads/2026-02-01-fork.md", _fork())
    cache = mcp.guards.corpus_files_dir("wg")
    cits = scan_message_citations(cache)

    resolved = [c for c in cits if c.target]
    external = [c for c in cits if not c.target]

    # Bob → Alice resolves despite the trailing slash on the body URL.
    assert any(
        c.src_file == "threads/2026-02-01-fork.md"
        and c.target is not None
        and c.target.file == "threads/2026-01-01-origin.md"
        and c.target.chunk_idx == 1
        for c in resolved
    )
    # The uta link is external (not gathered here).
    assert any(c.url.endswith("EXTERNALTOK") for c in external)
    # Bob's own Archived-At is not a self-citation, and the quoted link
    # is excluded.
    assert not any(c.url.endswith("TOKENB") for c in cits)
    assert not any(c.url.endswith("QUOTED") for c in cits)


def test_digest_and_tool_roundtrip(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-01-01-origin.md", _origin())
    write_cache_file(isolated_home, "wg", "threads/2026-02-01-fork.md", _fork())
    cache = mcp.guards.corpus_files_dir("wg")
    write_message_citations_digest(cache, scan_message_citations(cache))

    # Outbound for Bob's message: the resolved Alice target + the external.
    out = mcp.citations.tool_find_citations(
        "wg", "threads/2026-02-01-fork.md", chunk_idx=1
    )
    assert "Outbound" in out
    assert "threads/2026-01-01-origin.md` [chunk 1]" in out
    assert "Alice" in out  # target sender rendered
    assert "EXTERNALTOK" in out
    assert "gather `uta`?" in out  # external list hint

    # Inbound for Alice's message: Bob cites it.
    inb = mcp.citations.tool_find_citations(
        "wg", "threads/2026-01-01-origin.md", chunk_idx=1
    )
    assert "Inbound" in inb
    assert "threads/2026-02-01-fork.md` [chunk 1]" in inb


def test_context_stays_inside_citing_message(isolated_home: Path) -> None:
    # Writer to reader on gathered mail: a citation at the end of one message
    # and at the start of the next must each get an excerpt from its own
    # message only, never the neighbour's text or its `### [N]` header.
    from ietf_llm.gather.sources.mail_threads import write_thread_files
    from ietf_llm.gather.sources.message_citations import build_message_citations
    from ietf_llm.log import Verbosity
    from ietf_llm.paths import get_wg_file_cache_dir
    from test_mail_threads import _write_eml

    _write_eml(
        isolated_home, "wg", 1, subject="Topic", sender="Alice <a@x>",
        date="Mon, 02 Mar 2026 10:00:00 +0000", message_id="<m1@x>",
        body=f"firsttail see {_MSG}ENDCITE\n", archived_at=f"{_MSG}T1",
    )
    _write_eml(
        isolated_home, "wg", 2, subject="Re: Topic", sender="Bob <b@x>",
        date="Tue, 03 Mar 2026 10:00:00 +0000", message_id="<m2@x>",
        in_reply_to="<m1@x>", references="<m1@x>",
        body=f"{_MSG}STARTCITE secondbody continues for a while here\n",
        archived_at=f"{_MSG}T2",
    )
    cache = get_wg_file_cache_dir("wg")
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    build_message_citations(cache, verbose=Verbosity.QUIET)

    first = _cites("2026-03-02-topic.md", 1)
    assert "ENDCITE" in first and "firsttail" in first
    assert "### [2]" not in first and "Bob" not in first and "secondbody" not in first
    second = _cites("2026-03-02-topic.md", 2)
    assert "STARTCITE" in second and "secondbody" in second
    assert "### [2]" not in second and "firsttail" not in second


def test_tool_missing_digest_message(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "charter.txt", "x")
    out = mcp.citations.tool_find_citations("wg", "threads/x.md")
    assert "No message-citations digest" in out


def test_write_digest_removes_stale_on_empty(isolated_home: Path) -> None:
    # Gather overwrites digests file-by-file (no digests/ wipe), so a
    # re-gather that drops to zero citations must delete the old digest
    # rather than leave it serving stale edges. Build one, then re-run
    # the writer with empty input and assert the file is gone and the
    # tool reports the no-digest message.
    write_cache_file(isolated_home, "wg", "threads/2026-01-01-origin.md", _origin())
    write_cache_file(isolated_home, "wg", "threads/2026-02-01-fork.md", _fork())
    cache = mcp.guards.corpus_files_dir("wg")
    path = write_message_citations_digest(cache, scan_message_citations(cache))
    assert path is not None and Path(path).is_file()
    # Re-gather with nothing cited (narrower window / quotes only).
    assert write_message_citations_digest(cache, []) is None
    assert not Path(path).exists()
    out = mcp.citations.tool_find_citations("wg", "threads/2026-02-01-fork.md", chunk_idx=1)
    assert "No message-citations digest" in out


def test_tool_no_citations_for_file(isolated_home: Path) -> None:
    # Digest exists but the queried file is not in the graph.
    write_cache_file(isolated_home, "wg", "threads/2026-01-01-origin.md", _origin())
    write_cache_file(isolated_home, "wg", "threads/2026-02-01-fork.md", _fork())
    cache = mcp.guards.corpus_files_dir("wg")
    write_message_citations_digest(cache, scan_message_citations(cache))
    out = mcp.citations.tool_find_citations("wg", "threads/nope.md")
    assert "No message citations recorded" in out


def _thread(title: str, msgs: list[tuple[str, str, str]]) -> str:
    """A thread file of (sender, token, body) messages, one per chunk."""
    parts = [f"# {title}\n\n## Messages\n"]
    for i, (sender, token, body) in enumerate(msgs, 1):
        parts.append(
            f"\n### [{i}] 2026-0{i}-01 10:00 — {sender}\n\n"
            f"_Subject:_ {title}\n"
            f"_Archived-At:_ https://mailarchive.ietf.org/arch/msg/tls/{token}\n\n"
            f"{body}\n"
        )
    return "".join(parts)


def _graph(isolated_home: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        write_cache_file(isolated_home, "wg", f"threads/{name}", text)
    cache = mcp.guards.corpus_files_dir("wg")
    write_message_citations_digest(cache, scan_message_citations(cache))


_MSG = "https://mailarchive.ietf.org/arch/msg/tls/"


_OPENS = "## Opens by citing"
_OPENED = "## Threads that open by citing this"


def _section(out: str, heading: str) -> str:
    return out.split(heading, 1)[1].split("##", 1)[0] if heading in out else ""


def _cites(file: str, chunk: int | None = None) -> str:
    return mcp.citations.tool_find_citations("wg", f"threads/{file}", chunk_idx=chunk)


def test_split_thread_links_both_ways(isolated_home: Path) -> None:
    # The opener of `split` cites only a message in `origin`, so each names
    # the other; a later message of `split` citing `origin` does not count.
    _graph(isolated_home, {
        "a-origin.md": _thread("Origin", [("Alice", "O1", "start"), ("Deb", "O2", "take it elsewhere")]),
        "b-split.md": _thread("Split", [
            ("Nadim", "S1", f"Moving [1] to a separate thread.\n\n[1] {_MSG}O2/\n"),
            ("Deb", "S2", f"see also {_MSG}O1"),
        ]),
    })
    opens = _section(_cites("b-split.md"), _OPENS)
    assert "`threads/a-origin.md` [chunk 2] (Deb" in opens
    assert "[chunk 1]" not in opens
    assert _OPENED not in _cites("b-split.md")

    origin = _cites("a-origin.md")
    assert _section(origin, _OPENED).strip().endswith("- `threads/b-split.md` → cites [chunk 2]")
    assert _OPENS not in origin

    # Scoped to the cited message the origin still names the split, without
    # repeating the chunk; scoped to a later message of the split, nothing.
    assert _section(_cites("a-origin.md", 2), _OPENED).strip().endswith("- `threads/b-split.md`")
    assert _OPENED not in _cites("a-origin.md", 1)
    assert _OPENS in _cites("b-split.md", 1)
    assert _OPENS not in _cites("b-split.md", 2)


def test_opener_citing_several_threads_is_not_a_split(isolated_home: Path) -> None:
    # An opener citing two threads is listing evidence: its edges stay in
    # Outbound only. One citing two messages of a single thread still counts.
    _graph(isolated_home, {
        "a-one.md": _thread("One", [("Alice", "A1", "one"), ("Ann", "A2", "two")]),
        "b-two.md": _thread("Two", [("Bob", "B1", "two")]),
        "c-notice.md": _thread("Notice", [("Chair", "C1", f"[1] {_MSG}A1 [2] {_MSG}B1")]),
        "d-follow.md": _thread("Follow", [("Dan", "D1", f"per {_MSG}A1 and {_MSG}A2")]),
    })
    notice = _cites("c-notice.md")
    assert "Outbound" in notice and "threads/b-two.md" in notice
    assert _OPENS not in notice
    opened = _section(_cites("a-one.md"), _OPENED)
    assert "`threads/d-follow.md` → cites [chunk 1], [chunk 2]" in opened
    assert "c-notice" not in opened


def test_opener_citing_an_ungathered_message_is_not_a_split(isolated_home: Path) -> None:
    _graph(isolated_home, {
        "a-one.md": _thread("One", [("Alice", "A1", "one")]),
        "b-complaint.md": _thread("Complaint", [("Eve", "B1", f"{_MSG}A1 and {_EXT}")]),
    })
    assert _OPENS not in _cites("b-complaint.md")
    assert _OPENED not in _cites("a-one.md")


def test_stock_footnote_series_is_not_an_origin(isolated_home: Path) -> None:
    # Three openers cite only a recurring reminder (one file per posting), so
    # the series is a footnote: dropped, it leaves the fourth opener citing
    # its real origin.
    files = {
        f"2026-0{m}-01-reminder.md": _thread("Reminder", [("Chair", f"R{m}", "be nice")])
        for m in (1, 2, 3)
    }
    files["2026-03-05-proposal.md"] = _thread("Proposal", [("Pat", "P1", "adopt?")])
    for n, m in enumerate((1, 2, 3)):
        files[f"2026-04-0{n + 1}-wglc-{n}.md"] = _thread("WGLC", [("Chair", f"W{n}", f"[1] {_MSG}R{m}")])
    files["2026-04-09-adoption.md"] = _thread("Adoption", [("Chair", "AD", f"[1] {_MSG}P1 [2] {_MSG}R3")])
    _graph(isolated_home, files)
    assert _OPENS not in _cites("2026-04-01-wglc-0.md")
    assert _OPENED not in _cites("2026-01-01-reminder.md")
    assert "`threads/2026-03-05-proposal.md` [chunk 1]" in _section(_cites("2026-04-09-adoption.md"), _OPENS)


def test_reply_opener_is_not_a_split(isolated_home: Path) -> None:
    # The first gathered message is a reply (root outside the window): its
    # citation is not where the thread began.
    _graph(isolated_home, {
        "a-one.md": _thread("One", [("Alice", "A1", "one")]),
        "b-reply.md": _thread("[TLS] Re: [Ssh] Something", [("Ken", "B1", f"see {_MSG}A1")]),
    })
    assert _OPENS not in _cites("b-reply.md")
    assert _OPENED not in _cites("a-one.md")


def _mail(home: Path, uid: int, subject: str, day: int, body: str) -> None:
    _write_eml(
        home, "wg", uid, subject=subject, sender=f"P{uid} <p{uid}@x>",
        date=f"Mon, {day:02d} Mar 2026 10:00:00 +0000", message_id=f"<m{uid}@x>",
        body=body, archived_at=f"{_MSG}T{uid}",
    )


class _StubModel:
    def embed(self, _text: str) -> list[float]:
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def test_thread_header_carries_provenance(isolated_home: Path) -> None:
    # Writer to reader: gather writes the link into both thread headers;
    # find_citations, from the digest built from those files, and
    # read_topic, from the headers, name the same thread. An opener that also
    # cites an ungathered message gets neither.
    _mail(isolated_home, 1, "Origin", 2, "start here")
    _mail(isolated_home, 2, "Split", 9, f"Moving [1] to a separate thread.\n\n[1] {_MSG}T1\n")
    _mail(isolated_home, 3, "Complaint", 16, f"see {_MSG}T1 and {_EXT}")
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    build_message_citations(cache, verbose=Verbosity.QUIET)
    origin, split = "threads/2026-03-02-origin.md", "threads/2026-03-09-split.md"
    complaint = "threads/2026-03-16-complaint.md"

    head = mcp.chunks.tool_read_file_section("wg", split, max_lines=8)
    assert f"**Opens by citing:** `{origin}`" in head
    assert "Opened by citing this" not in head
    assert f"**Opened by citing this:** `{split}`" in mcp.chunks.tool_read_file_section("wg", origin)
    assert "citing" not in mcp.chunks.tool_read_file_section("wg", complaint)
    assert f"`{origin}` [chunk 1]" in _section(_cites("2026-03-09-split.md"), _OPENS)
    assert f"`{split}`" in _section(_cites("2026-03-02-origin.md"), _OPENED)
    assert "complaint" not in _section(_cites("2026-03-02-origin.md"), _OPENED)

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    build_index("wg", cache, model_name="stub", verbose=Verbosity.QUIET)
    links = mcp.topic.tool_read_topic("wg", "thread", k=10).split("## Thread links", 1)[1].split("\n---", 1)[0]
    assert f"- `{split}` -- **Opens by citing:** `{origin}`" in links
    assert f"- `{origin}` -- **Opened by citing this:** `{split}`" in links
    assert complaint not in links
    assert "## Thread links" not in mcp.topic.tool_read_topic("wg", "thread", file_pattern=complaint)

    # The header holds no archive URL, so re-gathering finds the same graph
    # and leaves every file as it was.
    before = {p: os.stat(p).st_mtime_ns for p in paths}
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert {p: os.stat(p).st_mtime_ns for p in paths} == before


def test_new_follower_rewrites_only_the_cited_thread(isolated_home: Path) -> None:
    _mail(isolated_home, 1, "Origin", 2, "start here")
    _mail(isolated_home, 2, "Other", 5, "unrelated")
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    before = {p: os.stat(p).st_mtime_ns for p in paths}
    _mail(isolated_home, 3, "Split", 9, f"per {_MSG}T1")
    after = {p: os.stat(p).st_mtime_ns for p in write_thread_files("wg", cache, verbose=Verbosity.QUIET)}
    changed = {os.path.basename(p) for p in before if after[p] != before[p]}
    assert changed == {"2026-03-02-origin.md"}


def test_item_file_target_names_the_item_form(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home,
        "wg",
        "issues/org-repo/7.md",
        "# Issue #7: T\n\n**Repository:** org/repo  \n",
    )
    out = mcp.citations.tool_find_citations("wg", "issues/org-repo/7.md")
    assert 'find_citations("wg", "org/repo#7")' in out

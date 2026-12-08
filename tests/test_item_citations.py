"""Tests for the GitHub issue / PR → citing-messages cross-reference.

The scanner resolves GitHub URLs and bare `#N` references in thread, issue
and PR files to the gathered `issues/` / `pulls/` files, and renders
`digests/item_citations.md`; `find_citations("owner/repo#N")` and
`get_issue` ("Cited in") read it back. Issue and PR files here come from the
real writers (`_render_issue`, `_render_pull`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from ietf_llm import mcp
from ietf_llm.formats.item_refs import parse_item_header, parse_item_ref
from ietf_llm.gather.sources.issue_files import _render_issue
from ietf_llm.gather.sources.item_citations import (
    ItemCitation,
    build_item_citations,
    scan_item_citations,
    write_item_citations_digest,
)
from ietf_llm.gather.sources.pull_files import _render_pull
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


def _issue(home: Path, repo: str, number: int, opened: str, updated: str,
           title: str = "An issue", comments: Optional[List[Dict[str, Any]]] = None) -> None:
    slug = repo.replace("/", "-").lower()
    item = {"number": number, "title": title, "state": "open", "author": "alice",
            "createdAt": f"{opened}T00:00:00Z", "updatedAt": f"{updated}T00:00:00Z",
            "body": "Opening body", "comments": comments or []}
    write_cache_file(home, "wg", f"issues/{slug}/{number}.md", _render_issue(repo, item, None))


def _pull(home: Path, repo: str, number: int, opened: str, updated: str,
          title: str = "A pull") -> None:
    slug = repo.replace("/", "-").lower()
    item = {"number": number, "title": title, "state": "MERGED", "author": "bob",
            "createdAt": f"{opened}T00:00:00Z", "updatedAt": f"{updated}T00:00:00Z",
            "body": "Patch body", "comments": [], "reviews": []}
    write_cache_file(home, "wg", f"pulls/{slug}/{number}.md", _render_pull(repo, item, None))


def _thread(home: Path, slug: str, *messages: str, subject: str = "T",
            date: str = "2026-03-01", senders: tuple[str, ...] = ()) -> None:
    parts = [f"# {subject}\n\n## Outline\n\n- **[1]** {date} 09:00 — Alice\n\n## Messages\n"]
    for n, body in enumerate(messages, 1):
        subj = subject if n == 1 else f"Re: {subject}"
        sender = senders[n - 1] if n <= len(senders) else "Alice"
        parts.append(f"### [{n}] {date} 09:00 — {sender}\n\n_Subject:_ {subj}\n"
                     f"_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/{slug}{n}/\n\n{body}\n")
    write_cache_file(home, "wg", f"threads/{slug}.md", "\n".join(parts))


def _scan() -> List[ItemCitation]:
    return scan_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)


def _edges(cits: List[ItemCitation]) -> List[tuple[str, int, bool, str, Optional[str]]]:
    return [(c.src_file, c.src_chunk_idx, c.subject, c.ref,
             c.target.file if c.target else None) for c in cits]


# --- parsing --------------------------------------------------------------


def test_parse_item_ref_accepts_ref_and_urls() -> None:
    assert parse_item_ref("o/r#12") == ("o/r", 12)
    assert parse_item_ref("https://github.com/O/R/pull/12/files") == ("O/R", 12)
    assert parse_item_ref("<https://github.com/o/r.js/issues/3#issuecomment-9>") == ("o/r.js", 3)
    assert parse_item_ref("draft-ietf-foo-bar") is None
    assert parse_item_ref("#12") is None


def test_header_parses_real_writer_output() -> None:
    item = {"number": 7, "title": "Fix it", "state": "open", "author": "alice",
            "createdAt": "2026-01-02T03:04:05Z", "updatedAt": "2026-01-02T03:04:05Z",
            "comments": []}
    header = parse_item_header(_render_issue("Owner/Repo", item, None).splitlines())
    assert header is not None
    assert (header.repo, header.title, str(header.opened)) == ("Owner/Repo", "Fix it", "2026-01-02")
    # The writer omits "Last updated" when it equals the opening.
    assert header.updated == header.opened


# --- URLs -----------------------------------------------------------------


def test_url_resolves_to_issue_or_pull_whatever_the_path_says(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2020-01-01", "2020-01-02")
    _pull(isolated_home, "o/r", 6, "2020-01-01", "2020-01-02")
    _thread(isolated_home, "a",
            "See https://github.com/o/r/pull/5 and https://github.com/O/R/issues/6/files.")
    assert _edges(_scan()) == [
        ("threads/a.md", 1, False, "o/r#5", "issues/o-r/5.md"),
        ("threads/a.md", 1, False, "o/r#6", "pulls/o-r/6.md"),
    ]


def test_url_to_an_ungathered_item_is_listed_as_not_gathered(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2020-01-01", "2020-01-02")
    _thread(isolated_home, "a", "Core: https://github.com/Other/Core/issues/18, "
            "and https://github.com/o/r/issues/999.")
    assert _edges(_scan()) == [
        ("threads/a.md", 1, False, "o/r#999", None),
        ("threads/a.md", 1, False, "other/core#18", None),
    ]


def test_quoted_lines_and_headers_are_not_scanned(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "> see https://github.com/o/r/issues/5\n> and #5",
            subject="About https://github.com/o/r/issues/77")
    # The subject's URL is the only edge, and it isn't gathered.
    assert _edges(_scan()) == [("threads/a.md", 1, True, "o/r#77", None)]


def test_issue_files_cite_by_url_only_and_never_themselves(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 7, "2026-01-01", "2026-02-01", comments=[
        {"author": "bob", "createdAt": "2026-01-03T00:00:00Z",
         "body": "Dup of https://github.com/o/r/issues/7, see #8 and https://github.com/o/r/pull/8"},
    ])
    _pull(isolated_home, "o/r", 8, "2026-01-02", "2026-01-05")
    assert _edges(_scan()) == [("issues/o-r/7.md", 2, False, "o/r#8", "pulls/o-r/8.md")]


# --- bare #N --------------------------------------------------------------


def test_bare_number_resolves_inside_the_window(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 12, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "Issue #12 is open; also issue#12.", date="2026-03-15")
    assert _edges(_scan()) == [("threads/a.md", 1, False, "o/r#12", "issues/o-r/12.md")]


def test_bare_number_outside_the_window_is_dropped(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 12, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "late", "As #12 said.", date="2026-04-15")  # > 60 days on
    _thread(isolated_home, "early", "As #12 said.", date="2025-12-01")  # before it opened
    assert _scan() == []


def test_numbers_from_20_get_a_longer_window(isolated_home: Path) -> None:
    # A small number is often a list label, so it keeps the short window.
    _issue(isolated_home, "o/r", 12, "2026-01-01", "2026-02-01")
    _issue(isolated_home, "o/r", 34, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "As #12 and #34 said.", date="2026-05-15")  # 103 days on
    _thread(isolated_home, "b", "As #34 said.", date="2026-06-15")  # 134 days on
    assert _edges(_scan()) == [("threads/a.md", 1, False, "o/r#34", "issues/o-r/34.md")]


def test_pr_number_gets_the_same_window(isolated_home: Path) -> None:
    # Saying "PR" doesn't say which repo: other drafts' and labs' PRs collide.
    _pull(isolated_home, "o/r", 30, "2026-01-01", "2026-01-10")
    _thread(isolated_home, "late", "PR #30 raised it.", date="2026-08-19")
    _thread(isolated_home, "in", "PR #30 raised it.", date="2026-02-01")
    assert _edges(_scan()) == [("threads/in.md", 1, False, "o/r#30", "pulls/o-r/30.md")]


def test_bare_number_defers_to_a_link_anywhere_in_its_message(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 104, "2026-01-01", "2026-02-01", title="Address IANA")
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01")
    # Digest mail wraps the entry's URL onto the next line.
    _thread(isolated_home, "a",
            "- #104 Trust Anchor Groups (10 by x)\n  https://github.com/o/other/pull/104",
            "And #104 again, #5 too.", date="2026-01-15")
    assert _edges(_scan()) == [
        ("threads/a.md", 1, False, "o/other#104", None),
        ("threads/a.md", 2, False, "o/r#104", "issues/o-r/104.md"),
        ("threads/a.md", 2, False, "o/r#5", "issues/o-r/5.md"),
    ]


def test_bare_number_in_two_gathered_repos_is_ambiguous(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 12, "2026-01-01", "2026-02-01")
    _issue(isolated_home, "o/s", 12, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "See #12.", date="2026-01-15")
    assert _scan() == []


def test_window_picks_between_repos_that_share_a_number(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 12, "2020-01-01", "2020-02-01")
    _issue(isolated_home, "o/s", 12, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "See #12.", date="2026-01-15")
    assert _edges(_scan()) == [("threads/a.md", 1, False, "o/s#12", "issues/o-s/12.md")]


def test_shorthand_names_a_gathered_repo(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2020-01-01", "2020-01-02")
    _issue(isolated_home, "x/y", 7, "2026-01-01", "2026-02-01")
    # Out of any window, but the repo is named. `a/b#7` isn't gathered, so
    # it may be a path; it still stops `#7` resolving to x/y in the message.
    _thread(isolated_home, "a", "See o/r#5 and O/R#6; also a/b#7, and #7.",
            date="2026-01-15")
    assert _edges(_scan()) == [
        ("threads/a.md", 1, False, "o/r#5", "issues/o-r/5.md"),
        ("threads/a.md", 1, False, "o/r#6", None),
        ("threads/a.md", 1, False, "x/y#7", "issues/x-y/7.md"),
    ]


def test_bare_number_noise_is_skipped(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 4, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a",
            "Point #4 of 5. Section #4. Entity &#4; x#4, page/#4, "
            "https://example.com/doc#4, issue 4, PR 4.", date="2026-01-15")
    _thread(isolated_home, "b",
            "Comment #4: no. Your points #4 and #5. Concern #4, objection #4, "
            "option #4, slide #4, table #4, PKCS #4.", date="2026-01-15")
    assert _scan() == []


def test_link_text_repeating_a_url_number_is_one_citation(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 4, "2026-01-01", "2026-02-01")
    _issue(isolated_home, "x/y", 4, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "[#4](https://github.com/x/y/issues/4)", date="2026-01-15")
    assert _edges(_scan()) == [("threads/a.md", 1, False, "x/y#4", "issues/x-y/4.md")]


def test_messages_from_bots_are_skipped(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "digest",
            "- #5 Fix it (2 by alice)\n  https://github.com/o/r/issues/5",
            "Human reply about #5.",
            subject="Weekly github digest (#5)", date="2026-01-15",
            senders=("Repository Activity Summary Bot", "Mark Nottingham (Chair)"))
    _issue(isolated_home, "o/r", 6, "2026-01-01", "2026-02-01", comments=[
        {"author": "dependabot[bot]", "createdAt": "2026-01-03T00:00:00Z",
         "body": "Bumps https://github.com/o/r/issues/5"},
        {"author": "carol", "createdAt": "2026-01-04T00:00:00Z",
         "body": "See https://github.com/o/r/issues/5"},
    ])
    # The bot's first message gives no subject edge either.
    assert _edges(_scan()) == [
        ("issues/o-r/6.md", 3, False, "o/r#5", "issues/o-r/5.md"),
        ("threads/digest.md", 2, False, "o/r#5", "issues/o-r/5.md"),
    ]


# --- subjects -------------------------------------------------------------


def test_first_subject_gives_one_about_edge(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 781, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "First.", "Second.", "Third.",
            subject="Empty lists (#781)", date="2026-01-15")
    assert _edges(_scan()) == [("threads/a.md", 1, True, "o/r#781", "issues/o-r/781.md")]


def test_subject_and_first_body_naming_one_item_count_once(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 781, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "<https://github.com/o/r/issues/781>",
            "Reply: https://github.com/o/r/issues/781",
            subject="Empty lists (#781)", date="2026-01-15")
    assert _edges(_scan()) == [
        ("threads/a.md", 1, True, "o/r#781", "issues/o-r/781.md"),
        ("threads/a.md", 2, False, "o/r#781", "issues/o-r/781.md"),
    ]


def test_tagged_subject_is_about_its_trailing_item_only(isolated_home: Path) -> None:
    _thread(isolated_home, "a", "Body.", date="2026-01-15",
            subject="Re: [Add] [o/appman] Retitle per PR #39 (Issue #38) (PR #43)")
    assert _edges(_scan()) == [("threads/a.md", 1, True, "o/appman#43", None)]


def test_version_brackets_are_not_repo_tags(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "Body.", subject="[HTTP/2] [HTTP/1.1] Frames (#5)",
            date="2026-01-15")
    assert _edges(_scan()) == [("threads/a.md", 1, True, "o/r#5", "issues/o-r/5.md")]


def test_repo_tag_in_subject_names_the_repo(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 17, "2026-01-01", "2026-02-01")
    _thread(isolated_home, "a", "Body.", subject="Re: [Other/Repo] A thing (Issue #17)",
            date="2030-01-15")
    # Outside any window, and not `o/r#17`: the tag says which repo.
    assert _edges(_scan()) == [("threads/a.md", 1, True, "other/repo#17", None)]


# --- digest round trip ----------------------------------------------------


def _seed_round_trip(home: Path) -> None:
    _issue(home, "o/r", 5, "2026-01-01", "2026-02-01", title="Empty lists")
    _pull(home, "o/r", 6, "2026-01-02", "2026-01-03", title="Fix lists")
    _thread(home, "2026-01-10-a", "As #5 says, https://github.com/o/r/pull/6 fixes it.",
            subject="Lists (#5)", date="2026-01-10")
    _thread(home, "2026-01-20-b", "Me too on https://github.com/Else/Where/issues/1",
            date="2026-01-20")


def test_find_citations_reads_an_item_back(isolated_home: Path) -> None:
    _seed_round_trip(isolated_home)
    build_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)
    out = mcp.citations.tool_find_citations("wg", "O/R#5")
    assert "# Citations for `o/r#5` in wg" in out
    assert "`issues/o-r/5.md` — Empty lists" in out
    # The body's `#5` is the subject's citation, counted once.
    assert out.count("\n- ") == 1 and "[chunk 1]" not in out
    assert "- `threads/2026-01-10-a.md` [subject] — _Lists (#5)_" in out
    assert "pulls/o-r/6.md" not in out.split("\n\n", 3)[-1]

    by_url = mcp.citations.tool_find_citations("wg", "https://github.com/o/r/issues/6")
    assert "`pulls/o-r/6.md` — Fix lists" in by_url

    external = mcp.citations.tool_find_citations("wg", "else/where#1")
    assert "_Not gathered in this corpus._" in external
    assert "threads/2026-01-20-b.md" in external


def test_find_citations_item_misses_and_filters(isolated_home: Path) -> None:
    _seed_round_trip(isolated_home)
    build_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)
    assert "No citations recorded for `o/r#99`" in mcp.citations.tool_find_citations("wg", "o/r#99")
    filtered = mcp.citations.tool_find_citations("wg", "o/r#5", file_pattern="issues/*")
    assert "No citations of `o/r#5` in wg from a file matching `issues/*`" in filtered
    bare = "github.com/o/r/pull/6"
    assert "`pulls/o-r/6.md`" in mcp.citations.tool_find_citations("wg", bare)
    for vague in ("#5", "r#5", "5"):
        out = mcp.citations.tool_find_citations("wg", vague)
        assert "doesn't name a repo" in out and "drafts/" not in out


def test_get_issue_lists_where_the_item_is_cited(isolated_home: Path) -> None:
    _seed_round_trip(isolated_home)
    build_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)
    out = mcp.drafts.tool_get_issue("wg", 5)
    assert "## Cited in" in out
    assert "- `threads/2026-01-10-a.md` [subject]\n" in out
    assert 'find_citations("wg", "o/r#5")' in out
    # Only the first page carries it, and an uncited item has none.
    assert "## Cited in" not in mcp.drafts.tool_get_issue("wg", 5, start_line=3)
    assert "## Cited in" in mcp.drafts.tool_get_issue("wg", 6)
    _issue(isolated_home, "o/r", 9, "2026-01-01", "2026-01-02")
    assert "Cited in" not in mcp.drafts.tool_get_issue("wg", 9)


def test_get_issue_lists_the_newest_ten_citing_files(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01")
    for n in range(12):
        _thread(isolated_home, f"2026-01-{n + 10:02d}-t", "See #5.", date=f"2026-01-{n + 10:02d}")
    build_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)
    out = mcp.drafts.tool_get_issue("wg", 5)
    assert "- `threads/2026-01-21-t.md` [chunk 1]" in out  # newest first
    assert "- `threads/2026-01-10-t.md`" not in out
    assert "- … and 2 more" in out
    # A partial first page keeps its closing banner last.
    partial = mcp.drafts.tool_get_issue("wg", 5, max_lines=3)
    assert partial.index("## Cited in") < partial.rindex("PARTIAL READ")
    assert partial.rstrip().endswith("Continue with `start_line=4`.")


def test_get_issue_keeps_cited_in_within_the_budget(isolated_home: Path) -> None:
    _issue(isolated_home, "o/r", 5, "2026-01-01", "2026-02-01", comments=[
        {"author": "bob", "createdAt": "2026-01-03T00:00:00Z", "body": "x" * 200}
        for _ in range(250)
    ])
    _thread(isolated_home, "2026-01-10-t", "See #5.", date="2026-01-10")
    build_item_citations(get_wg_file_cache_dir("wg"), verbose=Verbosity.QUIET)
    out = mcp.drafts.tool_get_issue("wg", 5)
    window = out[out.index("**PARTIAL READ"):]
    assert "## Cited in" in window
    assert len(window) <= mcp.drafts.MAX_WINDOW_CHARS + 400  # two banners


def test_empty_rescan_removes_the_digest(isolated_home: Path) -> None:
    _seed_round_trip(isolated_home)
    cache = get_wg_file_cache_dir("wg")
    path = build_item_citations(cache, verbose=Verbosity.QUIET)
    assert path is not None and Path(path).is_file()
    assert write_item_citations_digest(cache, [], verbose=Verbosity.QUIET) is None
    assert not Path(path).exists()
    assert "No issue / PR citations digest" in mcp.citations.tool_find_citations("wg", "o/r#5")
    assert "Cited in" not in mcp.drafts.tool_get_issue("wg", 5)

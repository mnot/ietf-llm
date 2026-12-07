"""`list_files`, `find_citations` and `read_digest` cap their replies at the
shared 40,000-character budget and say so (`PARTIAL RESULT`), while a small
corpus's reply is untouched."""

from __future__ import annotations

from pathlib import Path

from ietf_llm import mcp
from ietf_llm.digest import generate_digests
from ietf_llm.digest.query import query_digest
from ietf_llm.gather.sources.citations import (
    Citation,
    scan_citations,
    write_citations_digest,
)
from ietf_llm.log import Verbosity
from ietf_llm.mcp.drafts import _MAX_WINDOW_CHARS
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file, write_eml

BANNER = "PARTIAL RESULT"
# The body bound plus the banner at each end and the freshness footer.
SLACK = 3000


def _seed_many_files(home: Path, n: int = 700) -> None:
    for i in range(n):
        write_cache_file(home, "wg", f"threads/2026-01-01-topic-number-{i:04d}.md")
    for i in range(30):
        write_cache_file(home, "wg", f"issues/org-repo/{i}.md")
    write_cache_file(home, "wg", "charter.txt")


# --- list_files -----------------------------------------------------------


def test_list_files_unfiltered_over_budget_is_a_directory_summary(
    isolated_home: Path,
) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg")
    assert out.count(BANNER) == 2  # both ends
    assert len(out) < _MAX_WINDOW_CHARS
    assert "700 files" in out and "30 files" in out
    assert "threads/2026-01-01-topic-number-0001.md" not in out
    assert '`pattern="threads/*"`' in out  # the biggest directory
    assert "charter.txt" in out


def test_list_files_banner_pattern_returns_the_listing(isolated_home: Path) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg", pattern="issues/*")
    assert BANNER not in out
    assert "issues/org-repo/29.md" in out
    # The call named in the banner works on the big directory too: capped,
    # but with rows rather than a summary.
    big = mcp.corpus.tool_list_files("wg", pattern="threads/*")
    assert "threads/2026-01-01-topic-number-0000.md" in big
    assert len(big) < _MAX_WINDOW_CHARS + SLACK


def test_list_files_pattern_listing_is_cut_on_a_line_boundary(
    isolated_home: Path,
) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg", pattern="threads/*")
    assert out.count(BANNER) == 2
    rows = [ln for ln in out.splitlines() if "threads/" in ln and ln[:1] == " "]
    assert rows and all(ln.endswith(".md") for ln in rows)


def test_list_files_small_corpus_is_unchanged(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/a.md")
    write_cache_file(isolated_home, "wg", "charter.txt")
    out = mcp.corpus.tool_list_files("wg")
    assert BANNER not in out
    assert "threads/a.md" in out and "charter.txt" in out


# --- find_citations -------------------------------------------------------


def _seed_citations(home: Path, n_threads: int = 400) -> str:
    """Write the digest; return the file of its last bullet."""
    cache = get_wg_file_cache_dir("wg")
    write_cache_file(home, "wg", "keep.txt")
    context = "x" * 100
    entries = [Citation(f"issues/org-repo/{i}.md", 1, context) for i in range(100)]
    entries += [
        Citation(f"threads/2026-01-{1 + i % 28:02d}-t{i:04d}.md", 1, context)
        for i in range(n_threads)
    ]
    entries.sort(key=lambda c: (c.file, c.chunk_idx))
    write_citations_digest(cache, {"draft-ietf-foo-bar": entries}, Verbosity.QUIET)
    return entries[-1].file


def test_find_citations_over_budget_keeps_the_newest_end(
    isolated_home: Path,
) -> None:
    last = _seed_citations(isolated_home)
    out = mcp.citations.tool_find_citations("wg", "draft-ietf-foo-bar")
    assert out.count(BANNER) == 2
    assert len(out) < _MAX_WINDOW_CHARS + SLACK
    assert last in out  # the last bullet survives
    assert "issues/org-repo/0.md" not in out  # the earliest are omitted
    assert "`file_pattern=`" in out
    # Every kept line is a whole bullet: the cut is on a line boundary.
    bullets = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert bullets and all(ln.endswith("_") for ln in bullets)


def test_find_citations_file_pattern_reaches_the_omitted_part(
    isolated_home: Path,
) -> None:
    _seed_citations(isolated_home)
    out = mcp.citations.tool_find_citations(
        "wg", "draft-ietf-foo-bar", file_pattern="issues/*"
    )
    assert BANNER not in out
    assert "issues/org-repo/0.md" in out and "issues/org-repo/99.md" in out
    assert "threads/" not in out


def test_find_citations_pattern_matching_nothing_says_so(isolated_home: Path) -> None:
    _seed_citations(isolated_home, n_threads=2)
    out = mcp.citations.tool_find_citations(
        "wg", "draft-ietf-foo-bar", file_pattern="pulls/*"
    )
    assert "matching `pulls/*`" in out


def test_find_citations_small_section_is_unchanged(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home, "wg", "threads/a.md",
        "# T\n\n## Messages\n\n### [1] 2026-04-10 09:00 — Alice\n\n"
        "_Subject:_ T\n\nSee draft-ietf-foo-bar.\n",
    )
    cache = get_wg_file_cache_dir("wg")
    citations = scan_citations(cache, verbose=Verbosity.QUIET)
    write_citations_digest(cache, citations, verbose=Verbosity.QUIET)
    out = mcp.citations.tool_find_citations("wg", "draft-ietf-foo-bar")
    assert BANNER not in out
    assert out.startswith("# Citations for `draft-ietf-foo-bar` in wg\n\n- `threads/a.md`")


# --- read_digest ----------------------------------------------------------


def _seed_threads_digest(home: Path, n: int) -> str:
    for i in range(n):
        write_eml(
            home, "wg", "list", i + 1, f"Topic number {i:04d} on cookies",
            "Alice <a@x>", f"Mon, 01 Jun 2026 {i % 24:02d}:00:00 +0000",
        )
    generate_digests("wg", get_wg_file_cache_dir("wg"), summarize_model=None)
    return str(Path(get_wg_file_cache_dir("wg")) / "digests" / "threads.md")


def test_read_digest_over_budget_is_cut_with_a_banner(isolated_home: Path) -> None:
    path = _seed_threads_digest(isolated_home, 600)
    whole = query_digest(path, "threads")
    assert len(whole) > _MAX_WINDOW_CHARS  # the fixture is big enough
    out = mcp.digest.tool_read_digest("wg", "threads")
    assert out.count(BANNER) == 2
    assert len(out) < _MAX_WINDOW_CHARS + SLACK
    assert "| Subject |" in out  # the header row is kept
    # The cut falls between rows: every shown row is a whole row.
    rows = [ln for ln in out.splitlines() if ln.startswith("| Topic number")]
    assert rows and all(ln.endswith("|") for ln in rows)
    for name in ("`limit`", "`since`", "`subject`", "`full=True`"):
        assert name in out


def test_read_digest_full_returns_everything(isolated_home: Path) -> None:
    path = _seed_threads_digest(isolated_home, 600)
    out = mcp.digest.tool_read_digest("wg", "threads", full=True)
    assert BANNER not in out
    assert out.startswith(query_digest(path, "threads"))


def test_read_digest_banner_limit_fits_under_the_budget(isolated_home: Path) -> None:
    _seed_threads_digest(isolated_home, 600)
    out = mcp.digest.tool_read_digest("wg", "threads", limit=50)
    assert BANNER not in out
    assert out.count("| Topic number") == 50


def test_read_digest_small_digest_is_byte_identical(isolated_home: Path) -> None:
    path = _seed_threads_digest(isolated_home, 5)
    out = mcp.digest.tool_read_digest("wg", "threads")
    assert out.startswith(query_digest(path, "threads"))
    assert BANNER not in out


def test_read_digest_include_bodies_counts_toward_the_budget(
    isolated_home: Path,
) -> None:
    rows = "".join(
        f"| [#{i}](x) | t | open | | a | `issues/r/{i}.md` |\n" for i in range(30)
    )
    write_cache_file(
        isolated_home, "wg", "digests/issues.md",
        "# wg: issues\n\n| # | Title | State | Labels | Author | File |\n"
        "|---|---|---|---|---|---|\n" + rows,
    )
    for i in range(30):
        write_cache_file(
            isolated_home, "wg", f"issues/r/{i}.md",
            f"# issue {i}\n\n" + "body text line\n" * 400 + "\n## Comments\n\nz\n",
        )
    out = mcp.digest.tool_read_digest("wg", "issues", include_bodies=True)
    assert out.count(BANNER) == 2
    assert len(out) < _MAX_WINDOW_CHARS + SLACK
    full = mcp.digest.tool_read_digest("wg", "issues", include_bodies=True, full=True)
    assert BANNER not in full and len(full) > _MAX_WINDOW_CHARS

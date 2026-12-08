"""`list_files`, `find_citations` and `read_digest` cap their replies at the
shared 40,000-character budget and say so (`PARTIAL RESULT`), while a small
corpus's reply is untouched."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

from ietf_llm import mcp
from ietf_llm.gather.digest import generate_digests
from ietf_llm.digest.query import query_digest
from ietf_llm.gather.sources.citations import (
    Citation,
    scan_citations,
    write_citations_digest,
)
from ietf_llm.log import Verbosity
from ietf_llm.mcp.drafts import _MAX_WINDOW_CHARS, _cap_text
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file, write_eml

BANNER = "PARTIAL RESULT"
# The body bound plus the banner at each end and the freshness footer.
SLACK = 3000


# --- _cap_text ------------------------------------------------------------


def test_cap_text_stays_within_the_budget_banners_included() -> None:
    text = "".join(f"row {i:05d} {'x' * 60}\n" for i in range(2000))
    for keep_last in (False, True):
        out = _cap_text(text, "Narrow it.", keep_last=keep_last)
        assert len(out) <= _MAX_WINDOW_CHARS
        assert out.count(BANNER) == 2
        assert "characters" in out.splitlines()[0]


def test_cap_text_cuts_a_single_overlong_line_and_says_so() -> None:
    out = _cap_text("head\n" + "x" * 100_000 + "\ntail\n", "Narrow it.")
    assert len(out) <= _MAX_WINDOW_CHARS
    assert "head" in out  # whole lines before it are kept
    out = _cap_text("x" * 100_000 + "\ntail\n", "Narrow it.")
    assert len(out) <= _MAX_WINDOW_CHARS
    assert "…[line truncated]" in out
    assert out.count(BANNER) == 2


def test_cap_text_only_breaks_on_newline() -> None:
    # U+2028 and form feed split `str.splitlines`; neither may cut a row.
    row = "| a b\x0cc | " + "y" * 50 + " |\n"
    out = _cap_text(row * 2000, "Narrow it.")
    body = out.split("\n\n")[1]
    assert body and set(body.split("\n")) == {row.rstrip("\n")}


# --- list_files -----------------------------------------------------------


def _seed_many_files(home: Path, n: int = 700) -> None:
    for i in range(n):
        write_cache_file(home, "wg", f"threads/2026-01-01-topic-number-{i:04d}.md")
    for i in range(30):
        write_cache_file(home, "wg", f"issues/org-repo/{i}.md")
    write_cache_file(home, "wg", "charter.txt")


def test_list_files_unfiltered_over_budget_is_a_directory_summary(
    isolated_home: Path,
) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg")
    assert out.count(BANNER) == 2  # both ends
    assert len(out) < _MAX_WINDOW_CHARS
    assert "700 files" in out and "30 files" in out
    assert "threads/2026-01-01-topic-number-0001.md" not in out
    assert "charter.txt" in out
    # threads/ alone is over budget, so it is never itself the suggestion.
    assert 'pattern="threads/*"' not in out
    assert 'pattern="issues/*"' in out  # this one fits


def test_list_files_suggested_globs_each_fit_and_cover_everything(
    isolated_home: Path,
) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg")
    globs = re.findall(r'`pattern="([^"]+)"`', out)
    assert len(globs) > 2
    for glob in globs:
        listed = mcp.corpus.tool_list_files("wg", pattern=glob)
        assert BANNER not in listed, glob
        assert "(no files match" not in listed, glob
    names = [f"threads/2026-01-01-topic-number-{i:04d}.md" for i in range(700)]
    assert all(any(fnmatch.fnmatch(n, g) for g in globs) for n in names)


def test_list_files_pattern_hint_globs_fit(isolated_home: Path) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg", pattern="threads/*")
    assert out.count(BANNER) == 2
    globs = re.findall(r'`"([^"]+)"`', out.splitlines()[0])
    assert globs
    for glob in globs:
        assert BANNER not in mcp.corpus.tool_list_files("wg", pattern=glob), glob


def test_list_files_pattern_listing_is_cut_on_a_line_boundary(
    isolated_home: Path,
) -> None:
    _seed_many_files(isolated_home)
    out = mcp.corpus.tool_list_files("wg", pattern="threads/*")
    rows = [ln for ln in out.splitlines() if "threads/" in ln and ln[:1] == " "]
    assert rows and all(ln.endswith(".md") for ln in rows)


def test_list_files_small_corpus_is_unchanged(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/a.md")
    write_cache_file(isolated_home, "wg", "charter.txt")
    out = mcp.corpus.tool_list_files("wg")
    assert BANNER not in out
    assert "threads/a.md" in out and "charter.txt" in out


# --- find_citations -------------------------------------------------------


def _seed_citations(
    home: Path, n_issues: int = 200, n_pulls: int = 200, n_threads: int = 800
) -> None:
    cache = get_wg_file_cache_dir("wg")
    write_cache_file(home, "wg", "keep.txt")
    context = "x" * 100
    entries = [Citation(f"issues/org-repo/{i}.md", 1, context) for i in range(n_issues)]
    entries += [Citation(f"pulls/org-repo/{i}.md", 1, context) for i in range(n_pulls)]
    entries += [
        Citation(f"threads/2026-01-{1 + i % 28:02d}-t{i:04d}.md", 1, context)
        for i in range(n_threads)
    ]
    # The scanner's order: by path string, so 1000 sorts before 159.
    entries.sort(key=lambda c: (c.file, c.chunk_idx))
    write_citations_digest(cache, {"draft-ietf-foo-bar": entries}, Verbosity.QUIET)


def _numbers(out: str, source: str) -> list[int]:
    return [int(n) for n in re.findall(rf"`{source}/org-repo/(\d+)\.md`", out)]


def test_find_citations_over_budget_shares_the_budget_across_sources(
    isolated_home: Path,
) -> None:
    _seed_citations(isolated_home)
    out = mcp.citations.tool_find_citations("wg", "draft-ietf-foo-bar")
    assert out.count(BANNER) == 2
    assert len(out) < _MAX_WINDOW_CHARS + SLACK
    issues, pulls = _numbers(out, "issues"), _numbers(out, "pulls")
    threads = re.findall(r"- `threads/", out)
    # No source is crowded out, and the banner counts what each kept.
    assert issues and pulls and threads
    assert f"issues {len(issues)} of 200" in out
    assert f"pulls {len(pulls)} of 200" in out
    assert f"threads {len(threads)} of 800" in out
    assert len(issues) < 200  # the banner reports a real cut
    # Newest kept, in numeric (not string) order: 199 present, 0 omitted.
    assert issues == sorted(issues) and issues[-1] == 199 and 0 not in issues
    assert pulls == sorted(pulls) and pulls[-1] == 199
    bullets = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert all(ln.endswith("_") for ln in bullets)  # whole lines only


def test_find_citations_small_source_releases_its_share(isolated_home: Path) -> None:
    _seed_citations(isolated_home, n_issues=5, n_pulls=0, n_threads=900)
    out = mcp.citations.tool_find_citations("wg", "draft-ietf-foo-bar")
    assert len(_numbers(out, "issues")) == 5
    assert "issues 5 of 5" in out
    assert BANNER in out


def test_find_citations_banner_globs_fit_and_reach_the_omitted(
    isolated_home: Path,
) -> None:
    _seed_citations(isolated_home)
    out = mcp.citations.tool_find_citations("wg", "draft-ietf-foo-bar")
    globs = re.findall(r'`file_pattern="([^"]+)"`', out.splitlines()[2])
    assert globs
    kept = set(re.findall(r"- `([^`]+)`", out))
    reached: set[str] = set()
    for glob in globs:
        got = mcp.citations.tool_find_citations(
            "wg", "draft-ietf-foo-bar", file_pattern=glob
        )
        assert BANNER not in got, glob
        reached |= set(re.findall(r"- `([^`]+)`", got))
    assert reached - kept  # something the capped reply left out


def test_find_citations_file_pattern_selects_one_source(isolated_home: Path) -> None:
    _seed_citations(isolated_home)
    out = mcp.citations.tool_find_citations(
        "wg", "draft-ietf-foo-bar", file_pattern="issues/*"
    )
    assert BANNER not in out
    assert "issues/org-repo/0.md" in out and "issues/org-repo/199.md" in out
    assert "threads/" not in out


def test_find_citations_pattern_matching_nothing_says_so(isolated_home: Path) -> None:
    _seed_citations(isolated_home, n_threads=2)
    out = mcp.citations.tool_find_citations(
        "wg", "draft-ietf-foo-bar", file_pattern="nothing/*"
    )
    assert "matching `nothing/*`" in out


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


_BIG_DIGESTS = {
    "issues": (
        "| # | Title | State | Labels | Author | File |\n|---|---|---|---|---|---|\n",
        "| [#{i}](x) | {pad} | open | | a | `issues/r/{i}.md` |\n",
        "state",
    ),
    "pulls": (
        "| # | Title | State | Labels | Author | File |\n|---|---|---|---|---|---|\n",
        "| [#{i}](x) | {pad} | open | | a | `pulls/r/{i}.md` |\n",
        "state",
    ),
    "people": (
        "## Participants (1)\n\n| Name | Emails |\n|---|---|\n",
        "| Person {i} {pad} | p{i}@example.org |\n",
        "email_domain",
    ),
    "timeline": (
        "## 2026\n\n",
        "- **2026-05-{d:02d}** — event {i} {pad}\n",
        "event_kind",
    ),
}


@pytest.mark.parametrize("kind", sorted(_BIG_DIGESTS))
def test_read_digest_every_kind_is_capped_and_names_its_own_filters(
    isolated_home: Path, kind: str
) -> None:
    head, row, own_filter = _BIG_DIGESTS[kind]
    rows = "".join(
        row.format(i=i, d=1 + i % 28, pad="p" * 60) for i in range(700)
    )
    write_cache_file(
        isolated_home, "wg", f"digests/{kind}.md", f"# wg: {kind}\n\n{head}{rows}"
    )
    out = mcp.digest.tool_read_digest("wg", kind)
    assert out.count(BANNER) == 2
    assert len(out) < _MAX_WINDOW_CHARS + SLACK
    assert f"`{own_filter}`" in out.splitlines()[0]
    assert BANNER not in mcp.digest.tool_read_digest("wg", kind, full=True)


def test_read_digest_unicode_line_separators_do_not_split_a_row(
    isolated_home: Path,
) -> None:
    rows = "".join(
        f"| [#{i}](x) | a b\x0cc {'p' * 60} | open | | a | `issues/r/{i}.md` |\n"
        for i in range(700)
    )
    write_cache_file(
        isolated_home, "wg", "digests/issues.md",
        "# wg: issues\n\n| # | Title | State | Labels | Author | File |\n"
        "|---|---|---|---|---|---|\n" + rows,
    )
    out = mcp.digest.tool_read_digest("wg", "issues")
    shown = [ln for ln in out.split("\n") if ln.startswith("| [#")]
    assert shown and all(ln.endswith("|") for ln in shown)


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
    assert "bodies follow the table, so they are cut first" in out
    full = mcp.digest.tool_read_digest("wg", "issues", include_bodies=True, full=True)
    assert BANNER not in full and len(full) > _MAX_WINDOW_CHARS

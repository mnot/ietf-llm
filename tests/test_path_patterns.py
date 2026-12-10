"""Every file-path pattern is one glob, matched the same way, and a SQL `LIKE`
pattern is refused: read as a glob it matches nothing, which looks like an
absence."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict

import pytest

from ietf_llm import mcp
from ietf_llm.cli import search as cli_search
from ietf_llm.embeddings.search import search
from ietf_llm.log import Verbosity
from ietf_llm.mcp.drafts import fitting_globs
from ietf_llm.pathglob import like_refusal, path_matcher

from conftest import write_cache_file
from test_search_filters import _build_with_stub

_THREAD = "threads/2026-01-02-widgets.md"
_ISSUE = "issues/org-repo/1.md"


def _seed(home: Path) -> None:
    write_cache_file(
        home,
        "wg",
        _THREAD,
        (
            "# Widgets\n\n## Messages\n\n"
            "### [1] 2026-01-02 10:00 — Alice\n\n"
            "_Subject:_ Widgets\n\n"
            "The widget in draft-ietf-wg-widget needs work.\n\n"
            "### [2] 2026-01-03 10:00 — Bob\n\n"
            "_Subject:_ Re: Widgets\n\n"
            "Agreed about the widget.\n"
        ),
    )
    write_cache_file(
        home,
        "wg",
        _ISSUE,
        (
            "# Issue #1: Widget\n\n"
            "**Repository:** org/repo  \n"
            "**State:** OPEN  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-04 10:00 — Carol _(opened issue)_\n\n"
            "The widget is underspecified.\n"
        ),
    )
    write_cache_file(
        home,
        "wg",
        "digests/citations.md",
        (
            "# Citations\n\n## `draft-ietf-wg-widget` (2 citations)\n\n"
            f"- `{_ISSUE}` [chunk 1] — widget\n"
            f"- `{_THREAD}` [chunk 1] — widget\n"
        ),
    )
    _build_with_stub("wg", home)


#: Each entry runs one tool with a path pattern.
_TOOLS: Dict[str, Callable[[str], str]] = {
    "search_corpus": lambda p: mcp.search.tool_search("wg", "widget", file_pattern=p),
    "read_topic": lambda p: mcp.topic.tool_read_topic("wg", "widget", file_pattern=p),
    "find_related": lambda p: mcp.search.tool_find_related(
        "wg", _ISSUE, 1, file_pattern=p
    ),
    "grep_corpus": lambda p: mcp.grep.tool_grep_corpus(
        "wg", "widget", file_pattern=p
    ),
    "list_files": lambda p: mcp.corpus.tool_list_files("wg", pattern=p),
    "find_citations": lambda p: mcp.citations.tool_find_citations(
        "wg", "draft-ietf-wg-widget", file_pattern=p
    ),
}


@pytest.mark.parametrize("tool", sorted(_TOOLS))
@pytest.mark.parametrize("pattern", ["threads/*", "Threads/*WIDGET*", "threads/?026*"])
def test_every_tool_takes_the_same_glob(
    isolated_home: Path, tool: str, pattern: str
) -> None:
    _seed(isolated_home)
    out = _TOOLS[tool](pattern)
    assert _THREAD in out
    # find_related's seed is the issue, so it never appears as a hit anyway.
    assert _ISSUE not in out


@pytest.mark.parametrize("tool", sorted(_TOOLS))
def test_every_tool_refuses_a_like_pattern(isolated_home: Path, tool: str) -> None:
    _seed(isolated_home)
    out = _TOOLS[tool]("threads/%widgets%")
    assert "pass `threads/*widgets*`" in out
    assert "**not** evidence of absence" in out
    assert _THREAD not in out


def test_rfc_grep_refuses_a_like_pattern() -> None:
    out = mcp.grep.tool_grep_corpus("rfcs", "caching", file_pattern="rfc91%")
    assert "pass `rfc91*`" in out


def test_cli_refuses_a_like_pattern(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    cli_search.add_search_arguments(parser)
    args = parser.parse_args(["wg", "widget", "--file", "%threads/%"])
    assert cli_search.run(args) == 2
    captured = capsys.readouterr()
    assert "`--file` is a glob" in captured.err
    assert "**" not in captured.err
    assert "pass `*threads/*`" in captured.err
    assert captured.out == ""


def test_matcher_covers_the_whole_path_and_crosses_directories() -> None:
    assert path_matcher("issues/*155*")("issues/org-repo/155.md")
    assert path_matcher("Issues/Org-Repo/155.MD")("issues/org-repo/155.md")
    assert not path_matcher("155.md")("issues/org-repo/155.md")
    # `_` is itself, not a one-character wildcard.
    assert not path_matcher("a_c")("abc")


def test_index_search_with_a_pattern_no_file_matches(isolated_home: Path) -> None:
    _seed(isolated_home)
    assert not search(
        "wg", "widget", file_pattern="nothing/*", verbose=Verbosity.QUIET
    )


def test_refusal_translates_the_other_like_wildcard() -> None:
    refusal = like_refusal("threads/2026-0_-%")
    assert refusal is not None
    assert "pass `threads/2026-0?-*`" in refusal


def test_suggested_globs_are_never_refused() -> None:
    paths = ["meetings/a%20b.md", "meetings/a%20c.md"]
    globs = [glob for glob, _n, _size in fitting_globs([(p, 10) for p in paths], 10)]
    assert not any(like_refusal(glob) for glob in globs)
    assert all(any(map(path_matcher(glob), paths)) for glob in globs)
    assert all(any(path_matcher(glob)(p) for glob in globs) for p in paths)

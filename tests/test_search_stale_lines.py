"""A search hit's `lines=a-b` comes from the index. Once its file has been
rewritten (a re-gather writes files before the index is swapped), that range
points at the wrong text, so it is omitted. Nothing here reads the real cache.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Iterable, List

import pytest

from ietf_llm import embeddings, mcp
from ietf_llm.embeddings.search import build_index
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


class _StubModel:
    def embed(self, _text: str) -> Iterable[float]:
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


_THREAD = "threads/topic.md"
_OTHER = "threads/other.md"
_ALICE = "### [1] 2026-04-10 09:00 — Alice\n\nalpha line one\nalpha line two\n\n"
_BOB_URL = "https://mailarchive.ietf.org/arch/msg/wg/bob/"
_BOB = (
    "### [2] 2026-04-11 09:00 — Bob\n\n"
    f"_Archived-At:_ {_BOB_URL}\n\nbeta needle line\nbeta other line\n"
)
_CAROL = "# O\n\n## Messages\n\n### [1] 2026-04-12 09:00 — Carol\n\nneedle here\n"


def _build(home: Path) -> None:
    write_cache_file(home, "wg", _THREAD, "# T\n\n## Messages\n\n" + _ALICE + _BOB)
    write_cache_file(home, "wg", _OTHER, _CAROL)
    embeddings._MODEL_CACHE["stub"] = _StubModel()
    build_index("wg", get_wg_file_cache_dir("wg"), model_name="stub", verbose=Verbosity.QUIET)


def _rewrite(home: Path) -> None:
    # Drop message [1]: Bob's text moves up into Alice's old span.
    write_cache_file(home, "wg", _THREAD, "# T\n\n## Messages\n\n" + _BOB)


def _headers(out: str, file: str) -> List[str]:
    return [line for line in out.splitlines() if re.search(rf"file={re.escape(file)}\b", line)]


def test_unchanged_files_keep_their_line_range(isolated_home: Path) -> None:
    _build(isolated_home)
    out = mcp.search.tool_search("wg", "needle", k=20)
    assert all("lines=" in h for h in _headers(out, _THREAD))
    assert all("lines=" in h for h in _headers(out, _OTHER))


def test_search_corpus_omits_the_range_for_a_changed_file(isolated_home: Path) -> None:
    _build(isolated_home)
    _rewrite(isolated_home)
    out = mcp.search.tool_search("wg", "needle", k=20)
    changed, unchanged = _headers(out, _THREAD), _headers(out, _OTHER)
    assert changed and unchanged
    assert not any("lines=" in h for h in changed)
    assert all("lines=" in h for h in unchanged)


def test_find_related_omits_the_range_for_a_changed_file(isolated_home: Path) -> None:
    _build(isolated_home)
    _rewrite(isolated_home)
    out = mcp.search.tool_find_related("wg", _OTHER, 0, k=20)
    changed = _headers(out, _THREAD)
    assert changed
    assert not any("lines=" in h for h in changed)


def test_search_corpora_omits_the_range_for_a_changed_file(isolated_home: Path) -> None:
    _build(isolated_home)
    _rewrite(isolated_home)
    out = mcp.search.tool_search_corpora(["wg"], "needle", k=20)
    changed, unchanged = _headers(out, _THREAD), _headers(out, _OTHER)
    assert changed and unchanged
    assert not any("lines=" in h for h in changed)
    assert all("lines=" in h for h in unchanged)


def _cli(fmt: str) -> argparse.Namespace:
    return argparse.Namespace(
        wg="wg", query="needle", top=20, file=None, since=None, until=None,
        format=fmt, quiet=True,
    )


def test_cli_search_omits_the_range_for_a_changed_file(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.cli import search as cli_search

    _build(isolated_home)
    _rewrite(isolated_home)
    assert cli_search.run(_cli("text")) == 0
    text = capsys.readouterr().out.splitlines()
    changed = [line for line in text if f"  {_THREAD}  " in line]
    unchanged = [line for line in text if f"  {_OTHER}  " in line]
    assert changed and unchanged
    assert all("file changed since indexing" in line for line in changed)
    assert all(re.search(r"L\d+-\d+", line) for line in unchanged)
    assert cli_search.run(_cli("tsv")) == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    assert {r[3] for r in rows if r[1] == _THREAD} == {"L?"}
    assert all(r[3] != "L?" for r in rows if r[1] == _OTHER)


def _chunk_of(file: str, sender: str) -> int:
    return next(idx for idx, _s, _e, title in embeddings.chunk_spans("wg", [file])[file] if sender in title)


def test_chunk_reads_omit_the_range_for_a_changed_file(isolated_home: Path) -> None:
    _build(isolated_home)
    bob, carol = _chunk_of(_THREAD, "Bob"), _chunk_of(_OTHER, "Carol")
    chunks = mcp.chunks
    assert "(lines " in chunks.tool_get_chunk("wg", _THREAD, bob)  # control
    _rewrite(isolated_home)
    assert "(lines " not in chunks.tool_get_chunk("wg", _THREAD, bob)
    assert "(lines " not in chunks.tool_get_chunk("wg", _THREAD, bob, end_chunk_idx=bob)
    by_url = chunks.tool_get_by_url("wg", _BOB_URL)
    assert "beta needle line" in by_url and "(lines " not in by_url
    batch = chunks.tool_get_chunk(
        "wg", requests=[{"file": _THREAD, "chunk_idx": bob}, {"file": _OTHER, "chunk_idx": carol}]
    )
    changed, unchanged = batch.split(f"## {_OTHER} @ chunk")
    assert "beta needle line" in changed and "(lines " not in changed
    assert "(lines " in unchanged

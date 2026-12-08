"""An empty index-backed read says why it is empty: the index is absent, a
filter excluded everything, or the query matched nothing. Only the first
suggests a re-gather. Nothing here reads the real cache.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path
from typing import Callable, Iterable, List

import pytest

from ietf_llm import embeddings, mcp
from ietf_llm.embeddings import storage
from ietf_llm.embeddings.search import build_index
from ietf_llm.embeddings.storage import _db_path
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


class _StubModel:
    def embed(self, _text: str) -> Iterable[float]:
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


def _build_with_stub(wg: str) -> None:
    cache = get_wg_file_cache_dir(wg)
    embeddings._MODEL_CACHE["stub"] = _StubModel()
    build_index(wg, cache, model_name="stub", verbose=Verbosity.QUIET)


def _seed(home: Path) -> None:
    write_cache_file(
        home, "wg", "threads/2026-04-10-mlkem.md",
        "# MLKEM\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Alice\n\nBody about MLKEM.\n\n"
        "### [2] 2026-04-11 09:00 — Bob (reply to [1])\n\nA reply.\n",
    )


def test_search_empty_without_an_index_blames_the_index(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(isolated_home)  # corpus exists; no index built
    monkeypatch.setattr(mcp.search, "gather_enabled", lambda: True)
    out = mcp.search.tool_search("wg", "mlkem", author="Alice")
    assert "no results" in out
    assert "may have no search index" in out
    assert "start_gather" in out


@pytest.mark.parametrize("immutable", [False, True])
def test_reads_never_create_an_index(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, immutable: bool
) -> None:
    # `probe_index` runs on every empty search; opening the DB used to
    # materialise a zero-byte file, and the next read then raised "no such
    # table". Nothing here stubs the probe.
    if immutable:
        monkeypatch.setenv("IETF_LLM_INDEX_IMMUTABLE", "1")
    _seed(isolated_home)  # corpus exists; no index built
    db = Path(_db_path("wg"))
    for _ in range(2):
        out = mcp.search.tool_search("wg", "mlkem")
        assert "no results" in out and "--embed" in out
        assert not db.exists()
    assert "no related chunks" in mcp.search.tool_find_related("wg", "threads/x.md", 0)
    assert not storage.probe_index("wg")
    assert storage.chunk_counts("wg") == {}
    assert storage.get_chunk("wg", "threads/x.md", 0) is None
    assert storage.read_meta("wg", ["model"]) == {}
    assert embeddings.index_model("wg") is None
    assert mcp.corpus.tool_list_files("wg")
    assert not db.exists()


def test_connect_ro_cannot_create_or_write(isolated_home: Path) -> None:
    _seed(isolated_home)
    db = Path(_db_path("wg"))
    with pytest.raises(sqlite3.OperationalError):
        storage._connect_ro("wg")
    assert not db.exists()
    _build_with_stub("wg")
    conn = storage._connect_ro("wg")
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE intruder (x)")
    finally:
        conn.close()


def test_zero_byte_index_left_by_an_older_version_reads_as_absent(
    isolated_home: Path,
) -> None:
    _seed(isolated_home)
    db = Path(_db_path("wg"))
    db.parent.mkdir(parents=True, exist_ok=True)
    db.touch()
    for _ in range(2):
        assert "--embed" in mcp.search.tool_search("wg", "mlkem")
    assert storage.chunk_counts("wg") == {}
    assert not storage.probe_index("wg")
    assert "threads/2026-04-10-mlkem.md" in mcp.corpus.tool_list_files("wg")


def _offloaded(fn: Callable[..., str], *args: str) -> str:
    return asyncio.run(mcp.offload.offload_tool(fn, *args))


def test_corrupt_index_is_unreadable_not_absent(isolated_home: Path) -> None:
    _seed(isolated_home)
    db = Path(_db_path("wg"))
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"this is not a sqlite database" * 10)
    with pytest.raises(embeddings.IndexUnreadable) as excinfo:
        storage._try_connect_ro("wg")
    assert isinstance(excinfo.value, sqlite3.OperationalError)  # stays typed
    assert isinstance(excinfo.value.__cause__, sqlite3.DatabaseError)
    with pytest.raises(embeddings.IndexUnreadable):
        mcp.search.tool_search("wg", "mlkem")
    assert not storage.probe_index("wg")  # the readiness probe reports failure
    out = _offloaded(mcp.search.tool_search, "wg", "mlkem")
    assert "exists but cannot be read" in out and "--embed" not in out
    assert db.read_bytes().startswith(b"this is not")  # untouched


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_permission_denied_index_is_unreadable_not_absent(
    isolated_home: Path,
) -> None:
    _seed(isolated_home)
    _build_with_stub("wg")
    db = Path(_db_path("wg"))
    db.chmod(0)
    try:
        with pytest.raises(embeddings.IndexUnreadable) as excinfo:
            storage._try_connect_ro("wg")
        assert isinstance(excinfo.value, sqlite3.OperationalError)
        with pytest.raises(embeddings.IndexUnreadable):
            mcp.search.tool_search("wg", "mlkem")
        assert not storage.probe_index("wg")
        out = _offloaded(mcp.search.tool_search, "wg", "mlkem")
        assert "exists but cannot be read" in out and "--embed" not in out
        out = _offloaded(mcp.corpus.tool_list_files, "wg")
        assert "exists but cannot be read" in out
    finally:
        db.chmod(0o644)


def test_search_empty_with_a_filter_names_the_filters(
    isolated_home: Path,
) -> None:
    _seed(isolated_home)
    _build_with_stub("wg")
    out = mcp.search.tool_search(
        "wg", "mlkem", author="Zed", since="2026-01-01", role=None
    )
    assert "index is present" in out
    assert "author='Zed'" in out and "since='2026-01-01'" in out
    assert "role=" not in out  # unset filters are not listed
    assert 'read_digest(corpus="wg", kind="people")' in out
    assert "sender" in out
    assert "re-gather" not in out and "start_gather" not in out


def test_search_empty_filter_without_author_has_no_people_pointer(
    isolated_home: Path,
) -> None:
    _seed(isolated_home)
    _build_with_stub("wg")
    out = mcp.search.tool_search("wg", "mlkem", since="2030-01-01", sort="date")
    assert "since='2030-01-01'" in out and "sort='date'" in out
    assert "read_digest" not in out
    assert "re-gather" not in out


def test_search_empty_without_a_filter_does_not_suggest_a_regather(
    isolated_home: Path,
) -> None:
    # A valid index with no chunks in it: nothing can match, filter or not.
    write_cache_file(isolated_home, "wg", "notes/empty.txt", "")
    _build_with_stub("wg")
    out = mcp.search.tool_search("wg", "mlkem")
    assert "no results" in out
    assert "index is present" in out
    assert "matched no chunks" in out
    assert "Loosen" not in out
    assert "re-gather" not in out and "start_gather" not in out


def test_read_topic_empty_cases(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_cache_file(isolated_home, "wg", "notes/empty.txt", "")
    monkeypatch.setattr(mcp.search, "gather_enabled", lambda: True)
    # Index absent.
    out = mcp.topic.tool_read_topic("wg", "mlkem")
    assert "may have no search index" in out
    # Index present, filter set.
    _build_with_stub("wg")
    out = mcp.topic.tool_read_topic("wg", "mlkem", since="2030-01-01")
    assert "index is present" in out and "since='2030-01-01'" in out
    assert "re-gather" not in out
    # Index present, no filter.
    out = mcp.topic.tool_read_topic("wg", "mlkem")
    assert "index is present" in out and "matched no chunks" in out
    assert "Loosen" not in out and "re-gather" not in out


def test_find_related_empty_cases(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(isolated_home)
    monkeypatch.setattr(mcp.search, "gather_enabled", lambda: True)
    f = "threads/2026-04-10-mlkem.md"
    out = mcp.search.tool_find_related("wg", f, 0)
    assert "no search index" in out and "start_gather" in out
    _build_with_stub("wg")
    out = mcp.search.tool_find_related("wg", f, 99)
    assert "index is present" in out and "no chunk 99" in out
    assert "re-gather" not in out and "start_gather" not in out
    out = mcp.search.tool_find_related("wg", f, 0, since="2030-01-01")
    assert "since='2030-01-01'" in out and "or the index has no chunk 0" in out


class _FailingModel:
    def embed(self, _text: str) -> Iterable[float]:
        raise RuntimeError("embedding backend down")

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        raise RuntimeError("embedding backend down")


def test_embedding_failure_is_not_reported_as_a_clean_miss(
    isolated_home: Path,
) -> None:
    # Same index, same query: with a working model it finds chunks; when the
    # query cannot be embedded `search()` returns [] and the message must not
    # assert that nothing matched, nor that an author is absent.
    _seed(isolated_home)
    _build_with_stub("wg")
    assert "score=" in mcp.search.tool_search("wg", "mlkem")  # control: hits exist
    embeddings._MODEL_CACHE["stub"] = _FailingModel()
    for out in (
        mcp.search.tool_search("wg", "mlkem"),
        mcp.search.tool_search("wg", "mlkem", author="Alice"),
        mcp.topic.tool_read_topic("wg", "mlkem"),
    ):
        assert "score=" not in out
        assert "no search was run" in out and "could not be embedded with `stub`" in out
        assert "matched" not in out and "no results" not in out
        assert "re-gather" not in out and "start_gather" not in out


def test_a_clean_miss_does_not_hedge_about_embedding(isolated_home: Path) -> None:
    _seed(isolated_home)
    _build_with_stub("wg")
    out = mcp.search.tool_search("wg", "mlkem", author="Nobody")
    assert "no chunks matched with author='Nobody'" in out
    assert "embedded" not in out
    out = mcp.topic.tool_read_topic("wg", "mlkem", since="2030-01-01")
    assert "index is present" in out and "embedded" not in out


def test_find_related_does_not_claim_an_embedding_failure(
    isolated_home: Path,
) -> None:
    # find_related reads the seed's stored vector and never embeds a query.
    _seed(isolated_home)
    _build_with_stub("wg")
    out = mcp.search.tool_find_related("wg", "threads/2026-04-10-mlkem.md", 99)
    assert "embedded" not in out


def test_find_related_empty_while_index_rebuilds(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.freshness import record_gather
    from ietf_llm.gather import runner as gather_runner

    _seed(isolated_home)
    record_gather("wg")  # a re-gather: a completed version exists to read
    monkeypatch.setattr(
        gather_runner, "local_inflight",
        lambda wg: {"state": "running", "stage_index": 18, "stage_total": 19},
    )
    out = mcp.search.tool_find_related("wg", "threads/2026-04-10-mlkem.md", 0)
    assert "being rebuilt" in out and "retry" in out
    assert "may have no search index" not in out


def _two_corpora(home: Path) -> None:
    for wg in ("good", "bad"):
        write_cache_file(
            home, wg, "threads/2026-04-10-mlkem.md",
            "# MLKEM\n\n## Messages\n\n"
            "### [1] 2026-04-10 09:00 — Alice\n\nBody about MLKEM.\n",
        )
        _build_with_stub(wg)


def test_search_corpora_skips_an_unreadable_index(isolated_home: Path) -> None:
    _two_corpora(isolated_home)
    Path(_db_path("bad")).write_bytes(b"not a sqlite database" * 10)
    out = mcp.search.tool_search_corpora(["good", "bad"], "mlkem")
    assert "corpus=good" in out and "corpus=bad" not in out
    assert "Skipped (index unreadable): bad: " in out
    assert "file is not a database" in out


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_search_corpora_skips_a_permission_denied_index(
    isolated_home: Path,
) -> None:
    _two_corpora(isolated_home)
    db = Path(_db_path("bad"))
    db.chmod(0)
    try:
        out = mcp.search.tool_search_corpora(["bad", "good"], "mlkem")
    finally:
        db.chmod(0o644)
    assert "corpus=good" in out
    assert "Skipped (index unreadable): bad: " in out


def test_search_corpora_all_unreadable_says_so(isolated_home: Path) -> None:
    _two_corpora(isolated_home)
    for wg in ("good", "bad"):
        Path(_db_path(wg)).write_bytes(b"not a sqlite database" * 10)
    out = mcp.search.tool_search_corpora(["good", "bad"], "mlkem")
    assert "every requested corpus's index exists but cannot be read" in out
    assert "no results" not in out
    assert "Skipped (index unreadable): good: " in out
    assert "Skipped (index unreadable): bad: " in out


def test_cli_search_reports_an_embedding_failure(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from ietf_llm.cli import search as cli_search

    _seed(isolated_home)
    _build_with_stub("wg")
    embeddings._MODEL_CACHE["stub"] = _FailingModel()
    args = argparse.Namespace(
        wg="wg", query="mlkem", top=5, file=None, since=None, until=None,
        format="text", quiet=True,
    )
    assert cli_search.run(args) == 1
    err = capsys.readouterr().err
    assert "could not be embedded with `stub`" in err
    assert "(no results)" not in err

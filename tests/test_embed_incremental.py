"""The incremental embed skip keys on each file's content hash, not its
mtime. Two consequences this guards:

  - identical bytes with a *newer* mtime are still skipped — the cross-host
    case (a cloud replica materialises a published version onto fresh local
    files), where the old mtime rule would re-embed the whole corpus;
  - changed bytes with an *older* mtime are still re-embedded — where the old
    mtime rule (`recorded >= on-disk`) would wrongly skip them.

Also covers the one-time migration that sweeps an older index's stale
`mtime:<relpath>` rows.
"""

from __future__ import annotations

import importlib
import math
import os
import sqlite3
from pathlib import Path
from typing import Iterable, List

import pytest

from ietf_llm import embeddings
from ietf_llm.embeddings.oai_compat import UpstreamRateLimited
from ietf_llm.embeddings.search import EmbeddingIncomplete, build_index, search
from ietf_llm.embeddings.storage import _db_building_path, _db_path
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


class _StubModel:
    """Emits a fixed unit vector regardless of input."""

    def embed(self, _text: str) -> Iterable[float]:
        return [1.0, 0.0, 0.0, 0.0]

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


def _seed() -> None:
    embeddings._MODEL_CACHE["stub"] = _StubModel()  # noqa


def _meta_keys(wg: str, like: str) -> List[str]:
    conn = sqlite3.connect(_db_path(wg))
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT key FROM meta WHERE key LIKE ?", (like,)
            ).fetchall()
        ]
    finally:
        conn.close()


def _build(wg: str) -> int:
    return build_index(
        wg, get_wg_file_cache_dir(wg), model_name="stub", verbose=Verbosity.QUIET
    )


class _CountingStub:
    """Like `_StubModel`, but records every text it is asked to embed, so a test
    can assert *which* chunks were (re-)embedded."""

    def __init__(self) -> None:
        self.embedded: List[str] = []

    def embed(self, text: str) -> Iterable[float]:
        self.embedded.append(text)
        return [1.0, 0.0, 0.0, 0.0]

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


_THREAD_HEAD = (
    "# Topic A\n\n**Span:** 2025-01-01 → 2025-01-03\n**Messages:** 3\n\n"
    "## Messages\n\n"
)
_MSG1 = "### [1] 2025-01-01 10:00 — Alice\n\nfirst message body\n\n"
_MSG2 = "### [2] 2025-01-02 11:00 — Bob\n\nsecond message body\n\n"
_MSG3 = "### [3] 2025-01-03 12:00 — Carol\n\nthird message body\n"


def _chunk_rows(wg: str, relpath: str) -> List[tuple]:
    conn = sqlite3.connect(_db_path(wg))
    try:
        return conn.execute(
            "SELECT chunk_idx, embedding, chunk_hash FROM chunks WHERE file=? "
            "ORDER BY chunk_idx, sub_idx",
            (relpath,),
        ).fetchall()
    finally:
        conn.close()


def test_append_reembeds_only_new_message(isolated_home: Path) -> None:
    # Issue #183: a thread that gains one message embeds only that message; the
    # earlier messages keep their stored vectors.
    stub = _CountingStub()
    embeddings._MODEL_CACHE["stub"] = stub  # noqa
    write_cache_file(isolated_home, "wg", "threads/t.md", _THREAD_HEAD + _MSG1 + _MSG2)
    assert _build("wg") > 0
    assert any("first message body" in t for t in stub.embedded)
    assert any("second message body" in t for t in stub.embedded)
    before = _chunk_rows("wg", "threads/t.md")
    assert all(h is not None for _, _, h in before)

    stub.embedded.clear()
    write_cache_file(
        isolated_home, "wg", "threads/t.md", _THREAD_HEAD + _MSG1 + _MSG2 + _MSG3
    )
    assert _build("wg") > 0
    # The whole point of #183: [1] and [2] were NOT re-embedded (their vectors
    # are reused); only the appended [3] was embedded. (A one-off "dimension
    # probe" embed is unrelated, so assert on the message texts.)
    assert not any(
        "first message body" in t or "second message body" in t
        for t in stub.embedded
    )
    assert sum("third message body" in t for t in stub.embedded) == 1
    # Exactly one new chunk; every prior chunk carried forward its exact stored
    # vector (reused, not re-embedded), and all chunks now carry a hash.
    after = _chunk_rows("wg", "threads/t.md")
    assert len(after) == len(before) + 1
    assert [row[1] for row in after[: len(before)]] == [row[1] for row in before]
    assert all(h is not None for _, _, h in after)


def test_build_index_returns_changed_flag(isolated_home: Path) -> None:
    # Issue #190: build_index reports whether the index changed, so the gather can
    # skip the topic-map recompute on a no-op re-gather.
    _seed()
    p = write_cache_file(isolated_home, "wg", "drafts/draft-x.txt", "body text\n")
    assert _build("wg") is True  # first build embeds → changed
    assert _build("wg") is False  # nothing changed → not changed
    p.write_text("different body\n")
    assert _build("wg") is True  # content changed → changed
    assert _build("wg") is False
    os.remove(p)
    assert _build("wg") is True  # file gone → chunks pruned → changed


def test_has_topics_reflects_sidecar(isolated_home: Path) -> None:
    from ietf_llm.embeddings import has_topics
    from ietf_llm.embeddings.storage import _topics_path

    assert has_topics("wg") is False
    path = _topics_path("wg", write=True)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()
    assert has_topics("wg") is True


def test_unchanged_file_skipped_despite_newer_mtime(isolated_home: Path) -> None:
    path = write_cache_file(isolated_home, "wg", "drafts/draft-x.txt", "body text\n")
    _seed()
    assert _build("wg") > 0  # first build embeds the file

    # Simulate a cross-host materialise: identical bytes, brand-new mtime.
    # The old mtime rule (recorded >= on-disk) would see the future mtime as
    # "advanced" and re-embed; the content hash is unchanged, so it must skip.
    os.utime(path, (1 << 31, 1 << 31))
    assert _build("wg") == 0


def test_changed_content_reembeds_even_with_older_mtime(isolated_home: Path) -> None:
    path = write_cache_file(isolated_home, "wg", "drafts/draft-x.txt", "body text\n")
    _seed()
    assert _build("wg") > 0

    # Change the bytes but backdate the mtime. The old rule (recorded >=
    # on-disk) would wrongly skip; the hash differs, so it must re-embed.
    path.write_text("different body text\n")
    os.utime(path, (1, 1))
    assert _build("wg") > 0


def test_stale_mtime_rows_migrated(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "drafts/draft-x.txt", "body text\n")
    _seed()
    _build("wg")

    # Inject a stale row as an older (mtime-keyed) index would have left it.
    conn = sqlite3.connect(_db_path("wg"))
    conn.execute("INSERT INTO meta(key, value) VALUES('mtime:drafts/draft-x.txt', '1')")
    conn.commit()
    conn.close()

    _build("wg")
    assert _meta_keys("wg", "mtime:%") == []
    assert _meta_keys("wg", "hash:%") == ["hash:drafts/draft-x.txt"]


def test_embed_feeds_percent_to_detail(isolated_home: Path, monkeypatch) -> None:
    # The on-device embed feeds a byte-weighted % into the stage `detail`
    # callback that gather_status surfaces. Force the progress throttle to fire
    # on every file so a fast stub build still emits at least once.
    import importlib

    # `embeddings.search` the attribute is the exported function, not the
    # module, so fetch the module object explicitly to patch its constant.
    search_module = importlib.import_module("ietf_llm.embeddings.search")
    monkeypatch.setattr(search_module, "_PROGRESS_SECS", 0)
    for i in range(3):
        write_cache_file(isolated_home, "wg", f"drafts/draft-{i}.txt", f"body {i}\n")
    _seed()
    seen: List[str] = []
    build_index(
        "wg",
        get_wg_file_cache_dir("wg"),
        model_name="stub",
        verbose=Verbosity.QUIET,
        detail=seen.append,
    )
    assert seen and all("%" in s and "embedded" in s for s in seen)


def test_embed_progress_eta_phrase() -> None:
    # The detail phrase is self-describing and carries a linear byte-ETA: 25%
    # of the bytes done after ~40s implies ~120s (3x) remaining.
    import time as _time

    from ietf_llm.embeddings.search import _embed_progress

    seen: List[str] = []
    _embed_progress(25, 100, _time.time() - 40, Verbosity.QUIET, seen.append)
    assert seen == ["25% embedded, ~2m00s left"]


def test_embed_progress_withholds_early_eta() -> None:
    # Below the threshold the estimate is withheld — an extrapolation from the
    # first few percent is noise. Just the percent, no "~... left".
    import time as _time

    from ietf_llm.embeddings.search import _embed_progress

    seen: List[str] = []
    _embed_progress(5, 100, _time.time() - 10, Verbosity.QUIET, seen.append)
    assert seen == ["5% embedded"]


def test_chunker_version_change_rewrites_rows_without_reembedding(
    isolated_home: Path,
) -> None:
    # A chunker bump that leaves chunk text alone (e.g. corrected line numbers)
    # must refresh the stored rows but embed nothing: the per-chunk hash reuse
    # keeps every vector.
    stub = _CountingStub()
    embeddings._MODEL_CACHE["stub"] = stub  # noqa
    write_cache_file(isolated_home, "wg", "threads/t.md", _THREAD_HEAD + _MSG1 + _MSG2)
    write_cache_file(isolated_home, "wg", "drafts/draft-x.txt", "\n\n\nbody text\n")
    assert _build("wg") is True
    before = _chunk_rows("wg", "threads/t.md")

    # Age the index to an older chunker and give its draft row a stale span.
    conn = sqlite3.connect(_db_path("wg"))
    conn.execute("UPDATE meta SET value='0' WHERE key='chunker_version'")
    conn.execute("UPDATE chunks SET start_line=99 WHERE file='drafts/draft-x.txt'")
    conn.commit()
    conn.close()

    stub.embedded.clear()
    assert _build("wg") is True  # rewritten, so topic maps etc. recompute
    assert not any(
        t != "dimension probe" and ("message body" in t or "body text" in t)
        for t in stub.embedded
    )
    assert _chunk_rows("wg", "threads/t.md") == before

    conn = sqlite3.connect(_db_path("wg"))
    try:
        (start,) = conn.execute(
            "SELECT start_line FROM chunks WHERE file='drafts/draft-x.txt'"
        ).fetchone()
        (version,) = conn.execute(
            "SELECT value FROM meta WHERE key='chunker_version'"
        ).fetchone()
    finally:
        conn.close()
    assert start != 99  # the row was rewritten by the re-chunk
    assert version != "0"
    assert _build("wg") is False  # and the next build is a no-op again


def test_fully_reused_rechunk_flushes_in_bounded_windows(
    isolated_home: Path, monkeypatch
) -> None:
    # A re-chunk that reuses every vector adds nothing to the to-embed count, so
    # the window must also flush on a planned-file cap or the whole corpus is
    # held unwritten until the end.
    import importlib

    search_mod = importlib.import_module("ietf_llm.embeddings.search")

    stub = _CountingStub()
    embeddings._MODEL_CACHE["stub"] = stub  # noqa
    for n in range(11):
        write_cache_file(
            isolated_home, "wg", f"drafts/draft-x-{n:02d}.txt", f"\n\nbody {n} " * 300
        )
    assert _build("wg") is True

    def _rows() -> List[tuple]:
        conn = sqlite3.connect(_db_path("wg"))
        try:
            return conn.execute(
                "SELECT file, chunk_idx, sub_idx, title, text, embedding, "
                "start_line, end_line, chunk_hash FROM chunks "
                "ORDER BY file, chunk_idx, sub_idx"
            ).fetchall()
        finally:
            conn.close()

    before = _rows()
    assert len(before) > 11  # multi-window drafts
    conn = sqlite3.connect(_db_path("wg"))
    conn.execute("UPDATE meta SET value='0' WHERE key='chunker_version'")
    conn.commit()
    conn.close()

    monkeypatch.setattr(search_mod, "_EMBED_BUFFER_FILES", 4)
    sizes: List[int] = []
    real = search_mod._flush_window

    def _spy(model, plans, window, mps_empty, verbose):  # type: ignore[no-untyped-def]
        sizes.append(len(plans))
        return real(model, plans, window, mps_empty, verbose)

    monkeypatch.setattr(search_mod, "_flush_window", _spy)
    stub.embedded.clear()
    assert _build("wg") is True
    assert len(sizes) > 1 and max(sizes) <= 4 and sum(sizes) == 11
    assert not any("body" in t for t in stub.embedded)
    assert _rows() == before


class _FailsOn(_CountingStub):
    """Raises from `embed_multi` when any text in the batch carries `needle`,
    as an out-of-memory or provider error would."""

    def __init__(self, needle: str) -> None:
        super().__init__()
        self.needle = needle

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        if any(self.needle in t for t in texts):
            raise RuntimeError("provider error")
        return super().embed_multi(texts)


def test_failed_window_leaves_its_files_unstamped_and_retried(
    isolated_home: Path, monkeypatch
) -> None:
    # A window whose embed call raises must not abort the build or stamp its
    # files as embedded: the other windows land, and the next run retries.
    search_mod = importlib.import_module("ietf_llm.embeddings.search")
    monkeypatch.setattr(search_mod, "_EMBED_BUFFER_FILES", 1)
    stub = _FailsOn("poison")
    embeddings._MODEL_CACHE["stub"] = stub  # noqa
    write_cache_file(isolated_home, "wg", "threads/a.md", _THREAD_HEAD + _MSG1)
    write_cache_file(
        isolated_home, "wg", "threads/b.md", _THREAD_HEAD + "### [1] x\n\npoison\n"
    )

    assert _build("wg") > 0
    assert _chunk_rows("wg", "threads/a.md")
    assert _chunk_rows("wg", "threads/b.md") == []

    stub.needle = "never-matches"
    assert _build("wg") > 0
    assert _chunk_rows("wg", "threads/b.md")


class _Down:
    """A provider that is down: every embed call fails."""

    def embed(self, _text: str) -> Iterable[float]:
        raise RuntimeError("503 upstream down")

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        raise RuntimeError("503 upstream down")


def _chunk_count(wg: str) -> int:
    conn = sqlite3.connect(_db_path(wg))
    try:
        return conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    finally:
        conn.close()


def _index_model(wg: str) -> str:
    conn = sqlite3.connect(_db_path(wg))
    try:
        return conn.execute("SELECT value FROM meta WHERE key='model'").fetchone()[0]
    finally:
        conn.close()


def _build_with(wg: str, model_name: str, rebuild: bool = False) -> bool:
    return build_index(
        wg,
        get_wg_file_cache_dir(wg),
        model_name=model_name,
        rebuild=rebuild,
        verbose=Verbosity.QUIET,
    )


def _two_threads(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/a.md", _THREAD_HEAD + _MSG1)
    write_cache_file(isolated_home, "wg", "threads/b.md", _THREAD_HEAD + _MSG2)


@pytest.mark.parametrize("rebuild", [False, True])
def test_failed_rebuild_keeps_live_index(isolated_home: Path, rebuild: bool) -> None:
    # A model switch (or --rebuild) clears the scratch index before embedding. If
    # every embed then fails, the live index must survive, and the build must say
    # why instead of finishing clean.
    embeddings._MODEL_CACHE["a"] = _StubModel()  # noqa
    _two_threads(isolated_home)
    assert _build_with("wg", "a")
    before = _chunk_count("wg")
    assert before > 0

    embeddings._MODEL_CACHE["b"] = _Down()  # noqa
    if rebuild:
        embeddings._MODEL_CACHE["a"] = _Down()  # noqa

    with pytest.raises(EmbeddingIncomplete, match="2 file"):
        _build_with("wg", "a" if rebuild else "b", rebuild=rebuild)

    assert _chunk_count("wg") == before
    assert _index_model("wg") == "a"
    assert not os.path.exists(_db_building_path("wg"))


def test_failed_first_build_leaves_no_index(isolated_home: Path) -> None:
    embeddings._MODEL_CACHE["b"] = _Down()  # noqa
    _two_threads(isolated_home)
    with pytest.raises(EmbeddingIncomplete, match="2 file"):
        _build_with("wg", "b")
    assert not os.path.exists(_db_path("wg"))
    assert not os.path.exists(_db_building_path("wg"))


def _poisoned_threads(isolated_home: Path, monkeypatch) -> None:
    """Thread `a` embeds; thread `b` always fails; one file per window."""
    search_mod = importlib.import_module("ietf_llm.embeddings.search")
    monkeypatch.setattr(search_mod, "_EMBED_BUFFER_FILES", 1)
    embeddings._MODEL_CACHE["stub"] = _FailsOn("poison")  # noqa
    write_cache_file(isolated_home, "wg", "threads/a.md", _THREAD_HEAD + _MSG1)
    write_cache_file(
        isolated_home, "wg", "threads/b.md", _THREAD_HEAD + "### [1] x\n\npoison\n"
    )


def test_partial_failure_promotes_the_rest_and_warns(
    isolated_home: Path, monkeypatch, capsys
) -> None:
    # Some usable index beats none: the gather goes on, naming what is retried.
    _poisoned_threads(isolated_home, monkeypatch)

    assert build_index(
        "wg", get_wg_file_cache_dir("wg"), "stub", verbose=Verbosity.STATUS
    )

    assert _chunk_rows("wg", "threads/a.md")
    assert _chunk_rows("wg", "threads/b.md") == []
    assert "hash:threads/b.md" not in _meta_keys("wg", "hash:%")
    assert "1 file(s) not embedded" in capsys.readouterr().err


def test_rebuild_with_a_permanently_bad_file_converges(
    isolated_home: Path, monkeypatch
) -> None:
    # A rebuild that fails the same file every time must not be discarded each
    # run: it embeds as many files as the index it replaces, so it is promoted.
    _poisoned_threads(isolated_home, monkeypatch)
    assert _build("wg")

    for _ in range(2):
        assert _build_with("wg", "stub", rebuild=True)
        assert _chunk_rows("wg", "threads/a.md")
        assert _chunk_rows("wg", "threads/b.md") == []


def test_rebuild_embedding_fewer_files_than_before_is_discarded(
    isolated_home: Path, monkeypatch
) -> None:
    search_mod = importlib.import_module("ietf_llm.embeddings.search")
    monkeypatch.setattr(search_mod, "_EMBED_BUFFER_FILES", 1)
    stub = _FailsOn("never-matches")
    embeddings._MODEL_CACHE["stub"] = stub  # noqa
    _two_threads(isolated_home)
    assert _build("wg")
    before = _chunk_count("wg")

    stub.needle = "second message body"  # thread b now fails
    with pytest.raises(EmbeddingIncomplete, match="1 file"):
        _build_with("wg", "stub", rebuild=True)

    assert _chunk_count("wg") == before
    assert not os.path.exists(_db_building_path("wg"))


class _WideDown(_Down):
    """Emits a different vector width from `_StubModel` for the probe embed,
    then fails every real embed."""

    def embed(self, _text: str) -> Iterable[float]:
        return [1.0, 0.0, 0.0]


def test_failed_dimension_change_keeps_live_index(isolated_home: Path) -> None:
    embeddings._MODEL_CACHE["stub"] = _StubModel()  # noqa
    _two_threads(isolated_home)
    assert _build("wg")
    before = _chunk_count("wg")

    embeddings._MODEL_CACHE["stub"] = _WideDown()  # noqa
    with pytest.raises(EmbeddingIncomplete):
        _build("wg")

    assert _chunk_count("wg") == before
    conn = sqlite3.connect(_db_path("wg"))
    try:
        dim = conn.execute("SELECT value FROM meta WHERE key='embed_dim'").fetchone()
    finally:
        conn.close()
    assert dim == ("4",)


class _Limited(_StubModel):
    """Embeds the probe, then answers every real embed with a long Retry-After."""

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        raise UpstreamRateLimited("429", retry_after=3600)


def test_rate_limited_rebuild_keeps_live_index(isolated_home: Path) -> None:
    embeddings._MODEL_CACHE["openai-embed/a"] = _StubModel()  # noqa
    embeddings._MODEL_CACHE["openai-embed/b"] = _Limited()  # noqa
    _two_threads(isolated_home)
    assert _build_with("wg", "openai-embed/a")
    before = _chunk_count("wg")

    with pytest.raises(UpstreamRateLimited):
        _build_with("wg", "openai-embed/b")

    assert _chunk_count("wg") == before
    assert _index_model("wg") == "openai-embed/a"


def test_rate_limited_first_build_leaves_no_index(isolated_home: Path) -> None:
    embeddings._MODEL_CACHE["openai-embed/b"] = _Limited()  # noqa
    _two_threads(isolated_home)
    with pytest.raises(UpstreamRateLimited):
        _build_with("wg", "openai-embed/b")
    assert not os.path.exists(_db_path("wg"))


def test_rechunk_with_failures_keeps_the_old_rows(isolated_home: Path) -> None:
    # A re-chunk only drops the per-file stamps, so a file whose new text fails
    # to embed keeps its old rows (still searchable) and is retried; the build
    # is not an empty one.
    embeddings._MODEL_CACHE["stub"] = _StubModel()  # noqa
    _two_threads(isolated_home)
    assert _build("wg")
    before = _chunk_count("wg")
    conn = sqlite3.connect(_db_path("wg"))
    conn.execute("UPDATE meta SET value='0' WHERE key='chunker_version'")
    conn.commit()
    conn.close()
    write_cache_file(
        isolated_home, "wg", "threads/b.md", _THREAD_HEAD + _MSG2 + _MSG3
    )

    embeddings._MODEL_CACHE["stub"] = _FailsOn("third message body")  # noqa
    assert _build("wg")

    assert _chunk_count("wg") == before
    assert _meta_keys("wg", "hash:%") == ["hash:threads/a.md"]


def test_failed_remote_embed_keeps_live_index(isolated_home: Path) -> None:
    # The remote path fails per file in a thread pool, not per window.
    embeddings._MODEL_CACHE["openai-embed/a"] = _StubModel()  # noqa
    embeddings._MODEL_CACHE["openai-embed/b"] = _Down()  # noqa
    _two_threads(isolated_home)
    assert _build_with("wg", "openai-embed/a")
    before = _chunk_count("wg")

    with pytest.raises(EmbeddingIncomplete, match="2 file"):
        _build_with("wg", "openai-embed/b")

    assert _chunk_count("wg") == before
    assert _index_model("wg") == "openai-embed/a"


class _OddVector(_CountingStub):
    """Returns `odd` for any text containing `needle`, the normal 4-wide vector
    otherwise: a provider handing back one bad row."""

    def __init__(self, needle: str, odd: List[float]) -> None:
        super().__init__()
        self.needle = needle
        self.odd = odd

    def embed(self, text: str) -> Iterable[float]:
        super().embed(text)
        if text != "dimension probe" and self.needle in text:
            return list(self.odd)
        return [1.0, 0.0, 0.0, 0.0]


_POISON_MSG = "### [2] 2025-01-02 11:00 — Bob\n\npoison body\n"

_BAD_VECTORS = pytest.mark.parametrize(
    "odd",
    [
        [1.0, 0.0, 0.0],
        [],
        [float("nan"), 0.0, 0.0, 0.0],
        [1e39, 0.0, 0.0, 0.0],  # finite as float64, inf once stored as float32
    ],
    ids=["wrong-width", "empty", "nan", "float32-overflow"],
)


@_BAD_VECTORS
def test_bad_vector_drops_only_its_chunk(isolated_home: Path, odd: List[float]) -> None:
    # One bad vector must not be stored: a wrong-width row makes every scan
    # batch holding it raise, and a non-finite row poisons ranking and file
    # pooling. The file's other chunks are kept and the file is stamped, so a
    # deterministically bad row does not leave it unindexed forever.
    embeddings._MODEL_CACHE["stub"] = _OddVector("poison", odd)  # noqa
    write_cache_file(
        isolated_home, "wg", "threads/b.md", _THREAD_HEAD + _MSG1 + _POISON_MSG
    )

    assert _build("wg") > 0
    # Chunk 0 is the thread header, 1 the first message, 2 the poisoned one.
    assert [r[0] for r in _chunk_rows("wg", "threads/b.md")] == [0, 1]
    assert _meta_keys("wg", "hash:threads/b.md") == ["hash:threads/b.md"]
    hits = search("wg", "message", model_name="stub", verbose=Verbosity.QUIET)
    assert hits
    assert all(math.isfinite(h.score) for h in hits)


@_BAD_VECTORS
def test_file_with_no_usable_vector_is_left_unstamped_and_retried(
    isolated_home: Path, odd: List[float]
) -> None:
    # A file that ends up with no chunk at all still counts as failed.
    embeddings._MODEL_CACHE["stub"] = _OddVector("", odd)  # noqa
    write_cache_file(isolated_home, "wg", "threads/a.md", _THREAD_HEAD + _MSG1)
    write_cache_file(isolated_home, "wg", "threads/b.md", _THREAD_HEAD + _MSG2)

    # Nothing usable came out, so the build fails and promotes no index.
    with pytest.raises(EmbeddingIncomplete):
        _build("wg")
    assert not os.path.exists(_db_path("wg"))

    embeddings._MODEL_CACHE["stub"] = _CountingStub()  # noqa
    assert _build("wg") > 0
    assert _chunk_rows("wg", "threads/a.md")
    assert _chunk_rows("wg", "threads/b.md")


class _ProbeFails(_CountingStub):
    """A provider whose single-input probe errors while bulk embeds work, and
    which has drifted to a 3-wide vector."""

    def embed(self, text: str) -> Iterable[float]:
        if text == "dimension probe":
            raise RuntimeError("probe failed")
        return [1.0, 0.0, 0.0]


def test_width_checked_against_stored_dim_when_probe_fails(
    isolated_home: Path,
) -> None:
    # With no probe, the file's own first vector must not set the expected
    # width: a uniformly wrong-width file would be stored and break search.
    embeddings._MODEL_CACHE["stub"] = _CountingStub()  # noqa
    write_cache_file(isolated_home, "wg", "threads/t.md", _THREAD_HEAD + _MSG1)
    assert _build("wg") > 0
    before = _chunk_rows("wg", "threads/t.md")

    embeddings._MODEL_CACHE["stub"] = _ProbeFails()  # noqa
    write_cache_file(
        isolated_home, "wg", "threads/t.md", _THREAD_HEAD + _MSG1 + _MSG2 + _MSG3
    )
    _build("wg")
    rows = _chunk_rows("wg", "threads/t.md")
    # The 3-wide new chunks are dropped; what was stored before is untouched.
    assert [r[1] for r in rows] == [r[1] for r in before]
    embeddings._MODEL_CACHE["stub"] = _CountingStub()  # noqa
    assert search("wg", "message", model_name="stub", verbose=Verbosity.QUIET)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1e39])
def test_pack_refuses_non_finite_vector(bad: float) -> None:
    from ietf_llm.embeddings.storage import _pack

    with pytest.raises(ValueError, match="non-finite"):
        _pack([bad, 1.0])

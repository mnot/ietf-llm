"""Feature 4: the MCP read path resolves and materialises through the corpus
store, so the same read tools serve a cloud backend — not just the local cache.

The backend is selected through the real environment (`cloud_replica`, over
moto), so every module that resolves the store reaches the cloud one. Only the
test that needs two stores sharing one bucket injects its own."""

from __future__ import annotations
from ietf_llm import freshness, mcp

from functools import partial
from pathlib import Path
from typing import Callable

import pytest

from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore, _clear_resolve_cache
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.corpus import CorpusStore, VersionVanished, get_corpus_store, pinned_version
from ietf_llm.store.kv import InMemoryKvStore


def _publish_tls(store: CorpusStore, root: Path) -> None:
    ws = root / "ws"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("# Overview\n")
    (ws / "files" / "threads").mkdir(parents=True)
    (ws / "files" / "threads" / "2026-06-01-hello.md").write_text("hi")
    store.publish("tls", str(ws), version="v1")


def test_read_tools_serve_cloud_backend(cloud_replica: Path, isolated_home: Path) -> None:
    _publish_tls(get_corpus_store(), isolated_home / "cloud")

    # Existence + enumeration resolve through the cloud control plane...
    assert mcp.guards.corpus_exists("tls") is True
    assert mcp.guards.list_wgs() == ["tls"]
    # ...and a read tool materialises the version onto scratch and lists its
    # published files through the existing path helpers.
    out = mcp.corpus.tool_list_files("tls")
    assert "digests/index.md" in out
    assert "threads/2026-06-01-hello.md" in out


def test_freshness_reads_the_published_sentinel(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """`freshness` resolves the store itself, not through `mcp.guards`. A test
    that patched only `mcp.guards` left it on the local store, so the cloud
    freshness path (issue #223) was never exercised."""
    root = isolated_home / "cloud"
    ws = root / "ws"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("# Overview\n")
    (ws / "last-gathered").write_text("2026-06-04T00:00:00Z")
    get_corpus_store().publish("tls", str(ws), version="v1")

    out = mcp.corpus.tool_list_files("tls")
    assert "2026-06-04" in out
    assert freshness.last_gathered("tls") is not None


def test_list_corpora_never_materialises_a_seeded_corpus(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """`list_corpora`'s `_seed_marker` column reads `freshness.seed_source`
    for every corpus in the sweep. Like `_corpus_sources` (its neighbour,
    which deliberately uses the non-fetching `materialised_files_dir`), it
    must never turn a listing into a per-corpus blob download just to show a
    'seeded <date>' tag (issue #223's read-side fix, R18's no-upstream-call
    invariant)."""
    root = isolated_home / "cloud"
    ws = root / "ws"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("# Overview\n")
    (ws / "seed-source").write_text(
        '{"url": "https://seed/", "version": "v1", '
        '"gathered": "2026-07-01T00:00:00Z", "fetched": "2026-07-02T00:00:00Z"}'
    )
    get_corpus_store().publish("tls", str(ws), version="v1")
    scratch = cloud_replica
    assert not scratch.exists()  # publish uploads; it never stages locally

    out = mcp.corpus.tool_list_corpora()
    tls_line = next(line for line in out.splitlines() if line.startswith("tls"))
    # Not yet staged on this replica, so the marker degrades to absent on
    # *this* corpus's row — exactly like an unseeded corpus, not an error
    # (the tool's trailing help text mentions "seeded" generically, so the
    # assertion is scoped to tls's own row).
    assert "seeded" not in tls_line
    # The regression this guards against: no fetch happened just to answer.
    assert not scratch.exists()


def test_list_drafts_reads_the_published_documents_manifest(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """`documents.json` sits in the corpus *root*, so it rides along in a
    published version — but it materialises into per-version scratch, not into
    `<cache>/<corpus>/`. Composing its path from the cache root made every
    lifecycle reader on the cloud backend report "nothing recorded" for a corpus
    that had a perfectly good manifest."""
    ws = isolated_home / "cloud" / "ws"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("# Overview\n")
    (ws / "documents.json").write_text(
        '{"draft-ietf-tls-esni": {"expires": "2099-01-01T00:00:00Z",'
        ' "state": "active"},'
        ' "draft-ietf-tls-rfc8446bis": {"expires": "", "state": "rfc"}}'
    )
    get_corpus_store().publish("tls", str(ws), version="v1")

    out = mcp.drafts.tool_list_drafts("tls")
    assert "No draft lifecycle state recorded" not in out
    assert "draft-ietf-tls-esni" in out and "active I-D" in out
    assert "draft-ietf-tls-rfc8446bis" in out and "published RFC" in out
    # The state filter reads the same manifest.
    filtered = mcp.drafts.tool_list_drafts("tls", state="rfc")
    assert "draft-ietf-tls-rfc8446bis" in filtered
    assert "draft-ietf-tls-esni" not in filtered


def _publish_version(store: CorpusStore, root: Path, version: str, body: str) -> None:
    ws = root / f"ws-{version}"
    (ws / "files" / "digests").mkdir(parents=True)
    (ws / "files" / "digests" / "index.md").write_text("# Overview\n")
    (ws / "files" / "threads").mkdir(parents=True)
    (ws / "files" / "threads" / f"{version}.md").write_text(body)
    store.publish("tls", str(ws), version=version)


def test_tool_call_retries_when_pinned_version_is_reaped(
    isolated_home: Path, inject_cloud_store: Callable[[CloudCorpusStore], None]
) -> None:
    # Two replicas over one control plane + bucket: the reader caches v1 as
    # current (TTL 100s) while the writer publishes v2 and reaps v1's blobs.
    # The tool wrapper pins the stale v1, the read raises VersionVanished, and
    # the wrapper re-runs the whole call once on the now-current v2.
    _clear_resolve_cache()
    root = isolated_home / "cloud"
    control = KvControlPlane(InMemoryKvStore())
    blobs = FileBlobStore(str(root / "bucket"))
    reader = CloudCorpusStore(
        control, blobs, str(root / "scratch-r"), resolve_ttl=100.0, cache_key="r"
    )
    writer = CloudCorpusStore(
        control, blobs, str(root / "scratch-w"), retain_versions=1, cache_key="w"
    )
    _publish_version(reader, root, "v1", "from v1")
    _publish_version(writer, root, "v2", "from v2")
    inject_cloud_store(reader)

    out = mcp.corpus.tool_list_files("tls")
    # The retry served v2: its thread file is listed, v1's is gone.
    assert "threads/v2.md" in out
    assert "threads/v1.md" not in out


def test_chunks_batch_reads_one_version_across_a_publish(
    isolated_home: Path,
    inject_cloud_store: Callable[[CloudCorpusStore], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #632: with resolve caching off, a publish between two requests of
    # one batch must not move the later requests onto the new version.
    _clear_resolve_cache()
    root = isolated_home / "cloud"
    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(root / "bucket")),
        str(root / "scratch"),
        resolve_ttl=0,
        cache_key="batch",
    )
    _publish_version(store, root, "v1", "from v1")
    inject_cloud_store(store)

    def chunk_from_staged_version(
        wg: str, file: str, chunk_idx: int
    ) -> tuple[str, str, None, None]:
        staged = Path(mcp.guards.corpus_files_dir(wg))
        if store.resolve_current(wg) == "v1":
            _publish_version(store, root, "v2", "from v2")
        return (file, staged.parent.name, None, None)

    monkeypatch.setattr(mcp.chunks, "get_chunk", chunk_from_staged_version)
    requests = [{"file": f"threads/{n}.md", "chunk_idx": 0} for n in "ab"]
    out = mcp.chunks.tool_get_chunk("tls", requests=requests)
    assert store.resolve_current("tls") == "v2"
    assert out.count("\n\nv1") == 2, out
    assert "v2" not in out


def _batch_store(root: Path, inject: Callable[[CloudCorpusStore], None]) -> CloudCorpusStore:
    _clear_resolve_cache()
    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()), FileBlobStore(str(root / "bucket")),
        str(root / "scratch"), resolve_ttl=0, cache_key="batch",
    )
    _publish_version(store, root, "v1", "from v1")
    inject(store)
    return store


_BATCH = [{"file": f"threads/{n}.md", "chunk_idx": 0} for n in "ab"]


def test_chunks_batch_retries_whole_batch_when_its_version_vanishes(
    isolated_home: Path,
    inject_cloud_store: Callable[[CloudCorpusStore], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # v1 is reaped after the first request: the whole batch re-runs on v2, so
    # no chunk is served twice and none comes from v1.
    root = isolated_home / "cloud"
    store = _batch_store(root, inject_cloud_store)

    def vanish_on_second(wg: str, file: str, chunk_idx: int) -> tuple[str, str, None, None]:
        version = pinned_version(wg)
        if version == "v1" and file.endswith("b.md"):
            _publish_version(store, root, "v2", "from v2")
            raise VersionVanished(wg, "v1", "v2")
        return (file, str(version), None, None)

    monkeypatch.setattr(mcp.chunks, "get_chunk", vanish_on_second)
    out = mcp.chunks.tool_get_chunk("tls", requests=_BATCH)
    assert out.count("## threads/a.md @ chunk 0") == 1, out
    assert out.count("## threads/b.md @ chunk 0") == 1, out
    assert out.count("\n\nv2") == 2, out
    assert "v1" not in out


def test_chunks_batch_gives_up_after_a_second_vanish(
    isolated_home: Path,
    inject_cloud_store: Callable[[CloudCorpusStore], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = isolated_home / "cloud"
    store = _batch_store(root, inject_cloud_store)
    _publish_version(store, root, "v2", "from v2")

    def always_vanish(wg: str, file: str, chunk_idx: int) -> None:
        raise VersionVanished(wg, str(pinned_version(wg)), "v2")

    monkeypatch.setattr(mcp.chunks, "get_chunk", always_vanish)
    out = mcp.chunks.tool_get_chunk("tls", requests=_BATCH)
    assert "Re-run the request" in out
    assert "## threads/" not in out


def test_files_dir_raises_without_current_version(cloud_replica: Path) -> None:
    # An empty cloud store: no corpus has a current version. corpus_files_dir
    # surfaces the error rather than fabricating a path (the requires_corpus
    # guard normally prevents a tool from ever reaching it for an absent corpus).
    assert mcp.guards.corpus_exists("ghost") is False
    with pytest.raises(FileNotFoundError):
        mcp.guards.corpus_files_dir("ghost")


_DRAFT_TEXT = """\
Internet-Draft                                              Example Draft

1.  Introduction

   Hello.

Authors' Addresses

   Alice Example
   Email: alice@example.com
"""


def _publish_drafts(
    store: CorpusStore, root: Path, corpus: str, drafts: dict[str, str]
) -> None:
    ws = root / f"ws-{corpus}"
    (ws / "files" / "drafts").mkdir(parents=True)
    for name, body in drafts.items():
        (ws / "files" / "drafts" / name).write_text(body)
    store.publish(corpus, str(ws), version="v1")


def _staged(scratch: Path) -> set[str]:
    return {p.name for p in scratch.iterdir()} if scratch.exists() else set()


@pytest.fixture
def cloud_drafts(cloud_replica: Path, isolated_home: Path) -> Path:
    """Four published corpora, none staged on this replica yet. Returns the
    scratch directory versions stage onto."""
    root = isolated_home / "cloud"
    store = get_corpus_store()
    _publish_drafts(
        store,
        root,
        "httpbis",
        {
            "draft-ietf-httpbis-foo-01.txt": "old\n",
            "draft-ietf-httpbis-foo-02.txt": _DRAFT_TEXT,
        },
    )
    _publish_drafts(store, root, "tls", {"draft-ietf-tls-bar-00.txt": _DRAFT_TEXT})
    _publish_drafts(store, root, "quic", {"draft-ietf-httpbis-qux-00.txt": _DRAFT_TEXT})
    _publish_drafts(store, root, "cfrg", {})
    assert not cloud_replica.exists()  # publish uploads; it never stages
    return cloud_replica


def test_get_draft_stages_only_the_owning_corpus(cloud_drafts: Path) -> None:
    """A cold replica answering one `get_draft` must not download the fleet
    (issue #296): the owner is asked first, and only the hit is staged."""
    out = mcp.drafts.tool_get_draft("draft-ietf-httpbis-foo")
    assert "Introduction" in out
    assert _staged(cloud_drafts) == {"httpbis"}


def test_draft_authors_stages_only_the_owning_corpus(cloud_drafts: Path) -> None:
    out = mcp.drafts.tool_get_draft("draft-ietf-httpbis-foo", section="authors")
    assert "alice@example.com" in out and "foo-02.txt" in out  # newest revision
    assert _staged(cloud_drafts) == {"httpbis"}


def test_get_draft_finds_a_draft_cached_under_another_corpus(
    cloud_drafts: Path,
) -> None:
    """The owner (httpbis) misses, so every corpus is asked by manifest -- and
    only the one that holds the draft is staged."""
    out = mcp.drafts.tool_get_draft("draft-ietf-httpbis-qux")
    assert "Introduction" in out
    assert _staged(cloud_drafts) == {"quic"}


def test_get_draft_miss_stages_nothing(cloud_drafts: Path) -> None:
    assert "No cached draft" in mcp.drafts.tool_get_draft("draft-ietf-httpbis-nope")
    assert _staged(cloud_drafts) == set()


@pytest.mark.parametrize(
    "tool",
    [mcp.drafts.tool_get_draft, partial(mcp.drafts.tool_get_draft, section="authors")],
)
def test_a_draft_read_stays_on_the_listed_version_across_a_publish(
    isolated_home: Path,
    inject_cloud_store: Callable[[CloudCorpusStore], None],
    monkeypatch: pytest.MonkeyPatch,
    tool: Callable[[str], str],
) -> None:
    # Issue #633: with resolve caching off, a publish between listing the
    # draft's revisions and staging the corpus must not move the read onto a
    # version that lacks the listed revision.
    _clear_resolve_cache()
    root = isolated_home / "cloud"
    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(root / "bucket")),
        str(root / "scratch"),
        resolve_ttl=0,
        cache_key="drafts",
    )
    ws = root / "ws-v1"
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "draft-ietf-httpbis-foo-02.txt").write_text(_DRAFT_TEXT)
    store.publish("httpbis", str(ws), version="v1")
    inject_cloud_store(store)
    real = mcp.drafts.corpus_files_dir

    def publish_then_stage(wg: str) -> str:
        if store.resolve_current(wg) == "v1":
            ws = root / "ws-v2"
            (ws / "files" / "drafts").mkdir(parents=True)
            (ws / "files" / "drafts" / "draft-ietf-httpbis-foo-03.txt").write_text("new\n")
            store.publish(wg, str(ws), version="v2")
        return real(wg)

    monkeypatch.setattr(mcp.drafts, "corpus_files_dir", publish_then_stage)
    out = tool("draft-ietf-httpbis-foo")
    assert store.resolve_current("httpbis") == "v2"
    assert "Could not read" not in out, out
    assert "draft-ietf-httpbis-foo-02.txt" in out, out


def test_store_list_files_reads_the_manifest_then_the_staged_dir(
    cloud_drafts: Path,
) -> None:
    store = get_corpus_store()
    expected = ["draft-ietf-httpbis-foo-01.txt", "draft-ietf-httpbis-foo-02.txt"]
    assert store.list_files("httpbis", "drafts") == expected
    assert _staged(cloud_drafts) == set()
    assert store.list_files("httpbis", "nonesuch") == []
    assert store.list_files("ghost", "drafts") == []
    assert store.list_files("httpbis", "../x") == []
    assert store.local_cache_dir("httpbis") is not None  # now staged
    assert store.list_files("httpbis", "drafts") == expected

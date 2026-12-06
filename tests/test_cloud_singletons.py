"""The RFC, group and catalog singletons served from the corpus store (#373).

A fake cloud store (in-memory control plane, directory-backed blobs) stands in
for the bucket. The writer side is driven through the real housekeeping entry
points (`ensure_*`) with canned upstream data, so what a replica reads is what
the writers publish. The replica then runs with an empty local cache directory,
which is the property the issue is about: nothing it serves may come from the
cache dir.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pytest

from ietf_llm import embeddings
from ietf_llm.embeddings.storage import _open_db
from ietf_llm.gather.sources import catalog as gather_catalog
from ietf_llm.gather.sources import groups as gather_groups
from ietf_llm.gather.sources import rfcs as gather_rfcs
from ietf_llm.gather.sources import singleton_sync
from ietf_llm.log import Verbosity
from ietf_llm.mcp import rfc_text
from ietf_llm.mcp import groups as mcp_groups
from ietf_llm.mcp import rfcs as mcp_rfcs
from ietf_llm.mcp.grep import tool_grep_corpus
from ietf_llm.singletons import catalog, rfcs
from ietf_llm.singletons import groups as group_reader
from ietf_llm.store import singleton
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane, key_prefix
from ietf_llm.store.corpus import LocalCorpusStore
from ietf_llm.store.kv import InMemoryKvStore

#: Modules that bind `get_corpus_store` by name at import time.
_BINDERS = (
    "ietf_llm.store.corpus",
    "ietf_llm.mcp.common",
    "ietf_llm.mcp.rfcs",
    "ietf_llm.gather.sources.singleton_sync",
    "ietf_llm.access_stamp",
    "ietf_llm.corpus.identity",
    "ietf_llm.cli.list",
    "ietf_llm.cli.main",
)

_RFCS: Dict[str, Any] = {
    "RFC9110": {"title": "HTTP Semantics", "status": "current", "wg": "httpbis"},
    "RFC9111": {"title": "HTTP Caching", "status": "current", "obsoletes": ["RFC7234"]},
    "RFC7234": {"title": "HTTP/1.1 Caching", "status": "obsoleted"},
}

#: (file, chunk_idx, title, text, section)
_ROWS = [
    ("rfc9111.txt", 0, "Introduction", "This document defines\ncaching.", "1"),
    ("rfc9111.txt", 1, "Storing Responses", "A cache MUST NOT store\na response", "3"),
    ("rfc9111.txt", 2, "Storing Responses", "unless the method\nis understood.", "3"),
]

_EFFORTS = [
    {
        "acronym": "httpbis",
        "name": "HTTP",
        "type": "wg",
        "state": "active",
        "area": "wit",
        "area_name": "Web and Internet Transport",
        "description": "HTTP semantics and caching.",
    },
    {
        "acronym": "quic",
        "name": "QUIC",
        "type": "wg",
        "state": "active",
        "area": "wit",
        "area_name": "Web and Internet Transport",
        "description": "A UDP-based multiplexed transport.",
    },
]

_WG = "/api/v1/name/grouptypename/wg/"
_ACTIVE = "/api/v1/name/groupstatename/active/"
_GROUPS = [
    {
        "acronym": "httpbis",
        "name": "HTTP",
        "type": _WG,
        "state": _ACTIVE,
        "parent": "/api/v1/group/group/100/",
        "resource_uri": "/api/v1/group/group/1/",
        "description": "HTTP semantics, caching, and the extensions around them.",
    },
]
_AREAS = [
    {"acronym": "wit", "name": "Web and Internet Transport", "resource_uri": "/api/v1/group/group/100/"},
]


@dataclass
class Cloud:
    store: CloudCorpusStore
    kv: InMemoryKvStore
    home: Path
    monkeypatch: pytest.MonkeyPatch

    def use(self, store: CloudCorpusStore) -> None:
        for module in _BINDERS:
            self.monkeypatch.setattr(f"{module}.get_corpus_store", lambda: store)

    def restart(self) -> CloudCorpusStore:
        """A host whose scratch was wiped: same bucket, new scratch."""
        self.scratch_n += 1
        store = CloudCorpusStore(
            KvControlPlane(self.kv),
            FileBlobStore(str(self.home / "bucket")),
            str(self.home / f"scratch{self.scratch_n}"),
        )
        self.use(store)
        return store

    scratch_n = 0

    def replica(self) -> None:
        """Become a reader with an empty cache directory and empty scratch."""
        empty = self.home / f"replica{self.scratch_n}"
        empty.mkdir(exist_ok=True)
        self.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(empty / "cache"))
        self.monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(empty / "index"))
        self.restart()
        _reset_readers()


def _reset_readers() -> None:
    rfcs._CACHE = None
    catalog._CACHE = None
    group_reader._CACHE.clear()
    gather_rfcs.reset_state()


@pytest.fixture(name="cloud")
def _cloud(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Cloud:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_RESOLVE_TTL", "0")
    kv = InMemoryKvStore()
    store = CloudCorpusStore(
        KvControlPlane(kv),
        FileBlobStore(str(isolated_home / "bucket")),
        str(isolated_home / "scratch"),
    )
    cloud = Cloud(store, kv, isolated_home, monkeypatch)
    cloud.use(store)
    _reset_readers()
    return cloud


# --- writers: the real entry points, with canned upstream data ----------------


def _write_rfc_files(directory: str, name: str, *_a: Any, **_k: Any) -> None:
    os.makedirs(directory, exist_ok=True)
    body: Any = _RFCS if name == "rfcs.json" else {}
    with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
        json.dump(body, handle)


def _gather_rfc_index(monkeypatch: pytest.MonkeyPatch, *, force: bool = True) -> None:
    monkeypatch.setattr(gather_rfcs, "_refresh_one", _write_rfc_files)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=force)


def _gather_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    def refresh(_verbosity: Verbosity, force: bool = False) -> None:
        directory = catalog.catalog_index_dir()
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, catalog.CATALOG_FILE), "w", encoding="utf-8") as handle:
            json.dump(_EFFORTS, handle)

    monkeypatch.setattr(gather_catalog, "_refresh_catalog", refresh)
    gather_catalog.ensure_catalog_index(Verbosity.QUIET, force=True)


def _fetch_groups(url: str, verbosity: Verbosity) -> Optional[List[Dict[str, Any]]]:  # noqa: ARG001
    if "type__in=area" in url:
        return list(_AREAS)
    if "type__in=wg,rg" in url and "/group/group/" in url:
        return list(_GROUPS)
    if "doc/document/?type=charter" in url:
        return [{"name": "charter-ietf-httpbis", "rev": "09", "group": "/api/v1/group/group/1/"}]
    return []


class _Model:
    def embed(self, _text: str) -> Iterable[float]:
        return [1.0, 0.0, 0.0, 0.0]

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


def _gather_groups(*, embed: bool = False) -> None:
    embeddings._MODEL_CACHE["stub"] = _Model()
    gather_groups.ensure_groups_index(
        Verbosity.QUIET,
        fetch=_fetch_groups,
        charter_fetch=lambda _doc, _rev: "The HTTP Working Group maintains HTTP semantics.",
        embed=embed,
        embed_model="stub",
        force=True,
    )


def _seed_rfc_text_index() -> str:
    """Build the RFC full-text index where a publisher keeps it; returns its dir."""
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        vec = np.ones(4, dtype=np.float32).tobytes()
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            [(f, i, t, x, vec, s) for f, i, t, x, s in _ROWS],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
            [("model", "stub"), ("embed_dim", "4")],
        )
        conn.commit()
    finally:
        conn.close()
    from ietf_llm.embeddings.storage import _db_path

    return os.path.dirname(_db_path(rfc_text.RFC_CORPUS))


def _publish_corpus(cloud: Cloud, name: str) -> None:
    ws = cloud.home / f"ws-{name}"
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "x.txt").write_text("text")
    cloud.store.publish(name, str(ws))


def _publish_everything(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    _gather_catalog(cloud.monkeypatch)
    _gather_groups(embed=True)
    published = singleton_sync.publish_index(
        rfc_text.RFC_CORPUS, _seed_rfc_text_index(), Verbosity.QUIET, {"build": "b1"}
    )
    assert published
    _publish_corpus(cloud, "httpbis")


# --- a replica with an empty cache dir serves every tool --------------------


def test_a_replica_serves_the_rfc_tools_from_the_store(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    assert not os.path.exists(os.path.join(os.environ["IETF_LLM_CACHE_DIR"], "_rfc"))

    assert "HTTP Caching" in mcp_rfcs._search_rfc_index("caching", None, None, None, None, 10)
    info = mcp_rfcs._render_rfc_live("9111")
    assert "HTTP Caching" in info
    assert "obsoletes" in info.lower()

    embeddings._MODEL_CACHE["stub"] = _Model()
    text = rfc_text.tool_search_rfc_text("caching", limit=3)
    assert "## RFC 9111" in text
    assert "HTTP Caching" in text  # the title comes from the metadata singleton
    outline = rfc_text.tool_get_rfc_section("9111")
    assert "Storing Responses" in outline
    grep = tool_grep_corpus("rfcs", "MUST NOT store a response")
    assert "9111" in grep and "not available" not in grep


def test_a_replica_serves_the_group_tools_from_the_store(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    embeddings._MODEL_CACHE["stub"] = _Model()

    assert "# httpbis — HTTP" in mcp_groups.tool_get_group_info("httpbis")
    assert "httpbis" in mcp_groups.tool_search_groups("HTTP caching")
    assert mcp_groups.index_installed()
    assert "httpbis" in mcp_groups.tool_find_efforts("http")


def test_find_efforts_marks_a_published_corpus_as_cached(cloud: Cloud) -> None:
    # Catalog only, so the ranking comes from it rather than the group mirror.
    _gather_catalog(cloud.monkeypatch)
    _publish_corpus(cloud, "httpbis")
    cloud.replica()
    assert not cloud.store.materialised_cache_dir("httpbis")  # not even staged here
    out = mcp_groups.tool_find_efforts("http")
    assert "**httpbis**" in out and "✓ cached" in out
    quic = [line for line in mcp_groups.tool_find_efforts("quic").splitlines() if "**quic**" in line]
    assert quic and "✓ cached" not in quic[0]


def test_a_read_never_writes_to_the_bucket(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    embeddings._MODEL_CACHE["stub"] = _Model()
    before = {k: v[1] for k, v in cloud.kv._data.items()}
    blobs = sorted(cloud.store._blobs.list_prefix(""))

    mcp_rfcs._render_rfc_live("9110")
    mcp_rfcs._render_rfc_live("1")  # a miss
    rfc_text.tool_search_rfc_text("caching")
    mcp_groups.tool_get_group_info("httpbis")
    mcp_groups.tool_find_efforts("http")

    after = {k: v[1] for k, v in cloud.kv._data.items()}
    changed = {k for k in after if before.get(k) != after[k]}
    assert all(k.endswith("/access") for k in changed), changed
    assert sorted(cloud.store._blobs.list_prefix("")) == blobs


# --- nothing published: "not available", not "no results" --------------------


def test_unpublished_singletons_say_they_are_not_available(cloud: Cloud) -> None:
    cloud.replica()
    assert "not available" in mcp_rfcs._search_rfc_index("http", None, None, None, None, 10)
    assert "not available" in mcp_rfcs._render_rfc_live("9110")
    assert "not available" in rfc_text.tool_search_rfc_text("caching")
    assert "not available" in rfc_text.tool_get_rfc_section("9111")
    assert "not available" in tool_grep_corpus("rfcs", "caching")
    assert "published" in group_reader.not_gathered()
    assert mcp_groups.tool_get_group_info("httpbis") == group_reader.not_gathered()
    assert mcp_groups.tool_search_groups("http") == group_reader.not_gathered()
    assert mcp_groups.tool_find_efforts("http") == catalog.not_gathered()
    assert "published" in catalog.not_gathered()


def test_a_published_index_with_no_hits_is_not_reported_as_unavailable(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    assert "No RFCs match" in mcp_rfcs._search_rfc_index("zzzzqqqq", None, None, None, None, 10)
    out = tool_grep_corpus("rfcs", "no such phrase anywhere")
    assert "(no matches for" in out and "full-text corpus is not available" not in out


def test_an_empty_text_index_is_unavailable_not_empty(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    cloud.replica()
    assert "not available" in rfc_text.tool_search_rfc_text("caching")
    assert "published" in rfc_text.tool_search_rfc_text("caching")


# --- the stale-miss decision --------------------------------------------------


def test_a_stale_miss_on_cloud_reports_staleness_and_does_not_fetch(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    cloud.store.record_singleton_check(singleton.RFC_META, old)
    cloud.replica()

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a read must not refresh the mirror")

    cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", boom)
    out = mcp_rfcs._render_rfc_live("99999")
    assert "99999" in out
    assert "older" in out or "stale" in out or "ago" in out
    assert rfcs.is_stale_miss("99999")


def test_a_hit_inside_the_mirror_is_unaffected_by_age(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    cloud.store.record_singleton_check(
        singleton.RFC_META, datetime.now(timezone.utc) - timedelta(days=30)
    )
    cloud.replica()
    assert "HTTP Semantics" in mcp_rfcs._render_rfc_live("9110")
    assert not rfcs.is_stale_miss("9110")


# --- what a version carries ---------------------------------------------------


def test_the_rfc_mirror_never_uploads_the_publishers_text_tree(cloud: Cloud) -> None:
    root = Path(rfcs.rfc_index_dir())
    (root / "text").mkdir(parents=True)
    (root / "text" / "rfc1.txt").write_text("x" * 100)
    (root / "upstream").mkdir()
    (root / "upstream" / "all.zip").write_text("z")
    _gather_rfc_index(cloud.monkeypatch)
    keys = list(cloud.store._blobs.list_prefix(""))
    assert any(k.endswith("/rfcs.json") for k in keys)
    assert not any("/text/" in k or "/upstream/" in k for k in keys)


def test_group_state_stamps_stay_on_the_host_that_wrote_them(cloud: Cloud) -> None:
    _gather_groups()
    keys = list(cloud.store._blobs.list_prefix(""))
    assert any(k.endswith("files/groups.json") for k in keys)
    assert not any(k.endswith(("last-charter-batch", "last-failed-refresh", "index-pending")) for k in keys)


def test_publishable_filters_scratch_and_the_publishers_trees() -> None:
    p = singleton.publishable
    assert p("_rfc", "rfcs.json") and p("_rfc", "rfcs.json.etag")
    assert not p("_rfc", "text/rfc1.txt") and not p("_rfc", ".rfcs.json.revalidated")
    assert p("rfcs", "embeddings.db")
    assert not p("rfcs", "embeddings.db-wal") and not p("rfcs", "embeddings.db.building")
    assert p("_groups", "files/groups.json")
    assert not p("_groups", "files/state/last-charter-batch")
    assert p("_catalog", "catalog.json") and not p("_catalog", "catalog.json.tmp")


def test_singletons_are_not_listed_as_corpora(cloud: Cloud) -> None:
    _publish_everything(cloud)
    assert cloud.store.list_corpora() == ["httpbis"]
    assert key_prefix("_rfc") == "fleet/singletons/_rfc"
    assert key_prefix("tls") == "corpora/tls"


# --- the writer's refresh protocol -------------------------------------------


def test_a_second_refresh_inside_the_ttl_does_nothing(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    _gather_rfc_index(monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)
    cloud.restart()

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the fleet checked it moments ago")

    monkeypatch.setattr(gather_rfcs, "_refresh_one", boom)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
    assert cloud.store.resolve_current(singleton.RFC_META) == version


def test_an_unchanged_refresh_publishes_nothing_but_records_the_check(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gather_rfc_index(monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)
    first = cloud.store.singleton_checked(singleton.RFC_META)
    assert first is not None
    cloud.restart()  # a host with wiped scratch, workspace and all

    seen: List[bool] = []

    def revalidate(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        # The restored files are the published ones, so a 304 can keep them.
        seen.append(os.path.isfile(os.path.join(directory, name)))
        os.utime(os.path.join(directory, name))

    monkeypatch.setattr(gather_rfcs, "_refresh_one", revalidate)
    os.remove(os.path.join(rfcs.rfc_index_dir(), "rfcs.json"))
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)

    assert seen and all(seen)
    assert cloud.store.resolve_current(singleton.RFC_META) == version
    second = cloud.store.singleton_checked(singleton.RFC_META)
    assert second is not None and second.at >= first.at


def test_a_changed_refresh_publishes_a_new_version(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    _gather_rfc_index(monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)

    def newer(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
            json.dump({"RFC9999": {"title": "New"}} if name == "rfcs.json" else {}, handle)

    monkeypatch.setattr(gather_rfcs, "_refresh_one", newer)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert cloud.store.resolve_current(singleton.RFC_META) != version
    cloud.replica()
    assert "New" in mcp_rfcs._render_rfc_live("9999")


def test_another_hosts_lease_defers_the_refresh(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cloud.store.acquire_lease(singleton.RFC_META, "someone-else", 600.0)

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("refreshed under another host's lease")

    monkeypatch.setattr(gather_rfcs, "_refresh_one", boom)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert cloud.store.resolve_current(singleton.RFC_META) is None


def test_the_lease_is_released_after_a_refresh(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    _gather_rfc_index(monkeypatch)
    assert cloud.store.acquire_lease(singleton.RFC_META, "next", 60.0)


def test_a_failing_refresh_leaves_the_published_version_alone(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gather_rfc_index(monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)

    def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("upstream down")

    monkeypatch.setattr(gather_rfcs, "_refresh_one", broken)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)  # does not raise
    assert cloud.store.resolve_current(singleton.RFC_META) == version
    assert cloud.store.acquire_lease(singleton.RFC_META, "next", 60.0)


def test_the_local_backend_just_runs_the_refresh(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: LocalCorpusStore())
    monkeypatch.setattr(
        "ietf_llm.gather.sources.singleton_sync.get_corpus_store", lambda: LocalCorpusStore()
    )
    calls: List[int] = []
    singleton_sync.run(
        singleton.RFC_META,
        lambda: calls.append(1),
        workspace=str(isolated_home / "w"),
        ttl=0.0,
        verbosity=Verbosity.QUIET,
    )
    assert calls == [1]
    assert not singleton_sync.publish_index("rfcs", str(isolated_home), Verbosity.QUIET)


# --- the RFC full-text index ---------------------------------------------------


def test_the_published_build_is_what_the_install_check_reports(cloud: Cloud) -> None:
    from ietf_llm.gather.sources import rfc_corpus

    assert rfc_corpus.installed_build() is None
    _publish_everything(cloud)
    cloud.replica()
    assert rfc_corpus.installed_build() == "b1"


def test_a_failed_text_publish_is_reported_not_raised(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _seed_rfc_text_index()
    assert cloud.store.acquire_lease("rfcs", "someone-else", 600.0)
    assert not singleton_sync.publish_index("rfcs", directory, Verbosity.QUIET, {"build": "b2"})
    assert cloud.store.resolve_current("rfcs") is None


# --- pins and the scratch reaper ---------------------------------------------


def test_a_pinned_singleton_version_survives_the_reaper(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    _gather_rfc_index(monkeypatch)
    cloud.replica()
    seen: List[Optional[str]] = []

    @singleton.pins_singletons(singleton.RFC_META)
    def read() -> None:
        first = cloud.store.local_corpus_dir(singleton.RFC_META)
        seen.append(first)
        # A newer version is published and another host's reaper pass runs.
        def newer(directory: str, name: str, *_a: Any, **_k: Any) -> None:
            with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
                json.dump({"RFC1": {"title": "Later"}} if name == "rfcs.json" else {}, handle)

        monkeypatch.setattr(gather_rfcs, "_refresh_one", newer)
        gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
        cloud.store._reap_scratch(
            singleton.RFC_META, cloud.store.resolve_current(singleton.RFC_META) or ""
        )
        assert first is not None and os.path.isdir(first)
        seen.append(cloud.store.local_corpus_dir(singleton.RFC_META))

    read()
    assert seen[0] == seen[1]


# --- the reader side of a corpus name is unchanged ----------------------------


def test_the_local_backend_reads_the_paths_it_always_did(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    store = LocalCorpusStore()
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: store)
    cache = isolated_home / ".cache" / "ietf-llm"
    assert singleton.read_dir("_rfc") == str(cache / "_rfc")
    assert singleton.read_dir("_groups") == str(cache / "_groups")
    assert singleton.checked("_rfc") is None
    assert not singleton.holds_singletons()

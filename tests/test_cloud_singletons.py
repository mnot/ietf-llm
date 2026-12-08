"""The RFC, group, catalog and attendance singletons served from the corpus
store (#373).

A fake cloud store (in-memory control plane, directory-backed blobs) stands in
for the bucket. The writer side is driven through the real housekeeping entry
points (`ensure_*`) with canned upstream data, so what a replica reads is what
the writers publish. The replica then runs with an empty local cache directory,
which is the property the issue is about: nothing it serves may come from the
cache dir.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

import numpy as np
import pytest

from ietf_llm import embeddings
from ietf_llm.embeddings.storage import _open_db
from ietf_llm.formats import meeting_registration, plenary_attendance
from ietf_llm.gather.sources import attendance as gather_attendance
from ietf_llm.gather.sources import catalog as gather_catalog
from ietf_llm.gather.sources import groups as gather_groups
from ietf_llm.gather.sources import rfcs as gather_rfcs
from ietf_llm.gather.sources import singleton_sync
from ietf_llm.log import Verbosity
from ietf_llm.mcp import rfc_text
from ietf_llm.mcp.attendance import tool_person_attendance
from ietf_llm.mcp import groups as mcp_groups
from ietf_llm.mcp import rfcs as mcp_rfcs
from ietf_llm.mcp.grep import tool_grep_corpus
from ietf_llm.singletons import attendance as attendance_reader
from ietf_llm.singletons import catalog, rfcs
from ietf_llm.singletons import groups as group_reader
from ietf_llm.store import singleton
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore, _clear_resolve_cache
from ietf_llm.store.control import KvControlPlane, key_prefix
from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store
from ietf_llm.store.kv import ANY, InMemoryKvStore

#: Modules that bind `get_corpus_store` by name at import time.
_BINDERS = (
    "ietf_llm.store",
    "ietf_llm.store.corpus",
    "ietf_llm.mcp.guards",
    "ietf_llm.mcp.rfcs",
    "ietf_llm.gather.sources.singleton_sync",
    "ietf_llm.formats.documents_manifest",
    "ietf_llm.access_stamp",
    "ietf_llm.corpus.identity",
    "ietf_llm.cli.admin",
    "ietf_llm.cli.list",
    "ietf_llm.cli.main",
    "ietf_llm.cli.doctor",
    "ietf_llm.cli.search",
)

#: Captured at collection, before any fixture has patched anything.
_REAL_GET_CORPUS_STORE = get_corpus_store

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
    ttl: float = 0.0

    def use(self, store: CloudCorpusStore) -> None:
        # Import every binder before the first setattr: a module first imported
        # while `ietf_llm.store.corpus.get_corpus_store` is patched binds the
        # patch as its original, and monkeypatch then restores the patch.
        for module in _BINDERS:
            importlib.import_module(module)
        for module in _BINDERS:
            self.monkeypatch.setattr(f"{module}.get_corpus_store", lambda: store)

    def restart(self, blobs: Optional[FileBlobStore] = None) -> CloudCorpusStore:
        """A host whose scratch was wiped: same bucket, new scratch."""
        self.scratch_n += 1
        store = CloudCorpusStore(
            KvControlPlane(self.kv),
            blobs or FileBlobStore(str(self.home / "bucket")),
            str(self.home / f"scratch{self.scratch_n}"),
            resolve_ttl=self.ttl,
        )
        self.store = store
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


@pytest.fixture(name="cloud", params=[0, 30], ids=["resolve-ttl-0", "resolve-ttl-30"])
def _cloud(
    request: pytest.FixtureRequest, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Cloud]:
    """The whole file runs twice: with the resolve cache off, and with it on, as
    it is on a deployment (a stale cached pointer is what the cache can cost)."""
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_RESOLVE_TTL", str(request.param))
    _clear_resolve_cache()
    kv = InMemoryKvStore()
    store = CloudCorpusStore(
        KvControlPlane(kv),
        FileBlobStore(str(isolated_home / "bucket")),
        str(isolated_home / "scratch"),
        resolve_ttl=float(request.param),
    )
    cloud = Cloud(store, kv, isolated_home, monkeypatch, float(request.param))
    cloud.use(store)
    _reset_readers()
    yield cloud
    monkeypatch.undo()
    _clear_resolve_cache()
    leaked = [
        module
        for module in _BINDERS
        if sys.modules[module].get_corpus_store is not _REAL_GET_CORPUS_STORE
    ]
    assert not leaked, f"get_corpus_store left patched in {leaked}: bound while patched"


def _binds_get_corpus_store(source: str) -> bool:
    """Whether `source` defines, imports or assigns `get_corpus_store` at module
    level, so a later reference resolves to the name held in that module."""
    pending = list(ast.parse(source).body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef) and node.name == "get_corpus_store":
            return True
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "get_corpus_store" for alias in node.names
        ):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "get_corpus_store" for t in targets):
                return True
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            # An import under `if TYPE_CHECKING:`, `try:` or `with` still binds a name.
            pending.extend(ast.iter_child_nodes(node))
    return False


def _module_level_binders(root: Path) -> set[str]:
    """Modules under `root` that bind `get_corpus_store` at module level."""
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        if _binds_get_corpus_store(path.read_text(encoding="utf-8")):
            parts = list(path.relative_to(root.parent).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            found.add(".".join(parts))
    return found


@pytest.mark.parametrize(
    "source",
    [
        "from .store.corpus import get_corpus_store\n",
        "from .store.corpus import get_corpus_store as _g\n",
        "if TYPE_CHECKING:\n    from .store.corpus import get_corpus_store\n",
        "try:\n    from .store.corpus import get_corpus_store\nexcept ImportError:\n    pass\n",
        "with suppress(ImportError):\n    from .store.corpus import get_corpus_store\n",
        "get_corpus_store = store.corpus.get_corpus_store\n",
        "get_corpus_store: Callable[[], object] = store.corpus.get_corpus_store\n",
        "def get_corpus_store():\n    pass\n",
    ],
)
def test_binder_scan_recognises_each_way_of_binding_the_name(source: str) -> None:
    assert _binds_get_corpus_store(source)


def test_binder_scan_ignores_call_time_resolution() -> None:
    source = (
        "def f():\n    from .store.corpus import get_corpus_store\n"
        "    return get_corpus_store()\n"
        "from .store import corpus\n"
    )
    assert not _binds_get_corpus_store(source)


def test_binders_cover_every_module_holding_get_corpus_store() -> None:
    """A module that binds `get_corpus_store` by name is not reached by a test
    that patches the others, and silently reads the local store. A new binder
    must be added to `_BINDERS`, which this fails until it is."""
    root = Path(sys.modules["ietf_llm"].__file__ or "").parent
    assert _module_level_binders(root) == set(_BINDERS)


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


def _gather_attendance(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real housekeeping entry point, with the two writers writing a canned
    record in their own format."""

    def plenary(files: str, *_a: Any, **_k: Any) -> bool:
        record = plenary_attendance.PlenaryAttendance(
            sessions=[
                plenary_attendance.PlenarySession(
                    "28240", "108", "2020-07-27", "IETF Plenary", ["1"]
                )
            ],
            people={"1": "Alice Example"},
        )
        Path(files, "plenary.json").write_text(plenary_attendance.dump(record))
        return True

    def registration(files: str, *_a: Any, **_k: Any) -> bool:
        row = meeting_registration.Registrant("1", ["remote"], False)
        record = meeting_registration.RegistrationRecord(
            meetings=[meeting_registration.MeetingRegistration("108", "2020-07-27", [row])],
            people={"1": "Alice Example"},
        )
        Path(files, "registration.json").write_text(meeting_registration.dump(record))
        return True

    monkeypatch.setattr(gather_attendance, "refresh_plenary_attendance", plenary)
    monkeypatch.setattr(gather_attendance, "refresh_meeting_registration", registration)
    gather_attendance.ensure_attendance_index(Verbosity.QUIET, force=True, seed=False)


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


def _publish_index(
    name: str, directory: str, verbosity: Verbosity, info: Optional[Dict[str, str]] = None
) -> bool:
    """Publish `directory` as singleton `name` the way `ensure_rfc_corpus` does,
    under the lease; False when another host holds it or the backend is local."""
    with singleton_sync.leased(name, verbosity) as held:
        return held is not None and held.publish_index(directory, info)


def _publish_corpus(cloud: Cloud, name: str) -> None:
    ws = cloud.home / f"ws-{name}"
    (ws / "files" / "drafts").mkdir(parents=True)
    (ws / "files" / "drafts" / "x.txt").write_text("text")
    cloud.store.publish(name, str(ws))


def _publish_everything(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    _gather_catalog(cloud.monkeypatch)
    _gather_groups(embed=True)
    _gather_attendance(cloud.monkeypatch)
    published = _publish_index(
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


def test_a_replica_serves_person_attendance_from_the_store(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    cloud.monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    assert not os.path.exists(os.path.join(os.environ["IETF_LLM_CACHE_DIR"], "_attendance"))
    out = tool_person_attendance("Alice Example")
    assert "IETF 108 · 2020-07-27 · IETF Plenary" in out
    assert "IETF 108 · 2020-07-27 · remote" in out
    assert "last refreshed" in out  # the age comes from the store's check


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
    tool_person_attendance("Alice Example")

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
    cloud.monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    assert tool_person_attendance("Alice Example") == attendance_reader.not_gathered()
    assert "published" in attendance_reader.not_gathered()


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

    fetched: List[str] = []
    cloud.monkeypatch.setattr(
        gather_rfcs, "_refresh_one", lambda *_a, **_k: fetched.append("x")
    )
    out = mcp_rfcs._render_rfc_live("99999")
    assert rfcs.is_stale_miss("99999")
    assert fetched == [], "a read must not refresh the mirror"
    # The cloud wording: it is this deployment's index, refreshed by the gather host.
    assert "this deployment's RFC index was last refreshed" in out
    assert "gather host" in out and "local RFC index" not in out


def test_revalidation_is_refused_on_cloud_even_with_the_gate_open(
    cloud: Cloud,
) -> None:
    # The networked-read gate is on, so only the backend check stands between a
    # stale miss and a fetch into a scratch directory nobody reads.
    _gather_rfc_index(cloud.monkeypatch)
    cloud.monkeypatch.setattr("ietf_llm.config.service.gather_enabled", lambda: True)
    os.makedirs(rfcs.rfc_index_dir(), exist_ok=True)
    fetched: List[str] = []
    cloud.monkeypatch.setattr(
        gather_rfcs, "_refresh_one", lambda *_a, **_k: fetched.append("x")
    )
    gather_rfcs.revalidate_index()
    assert fetched == []
    # ... and the same call does fetch on the local backend, so the test can fail.
    cloud.monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    gather_rfcs.reset_state()
    gather_rfcs.revalidate_index()
    assert fetched == ["x"]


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
    hostlocal = ("last-charter-batch", "last-failed-refresh", "last-gathered")
    assert not any(k.endswith(hostlocal) for k in keys)
    # An index pass is owed (embedding was off), and the next host must know.
    assert any(k.endswith("files/state/index-pending") for k in keys)


def test_publishable_filters_scratch_and_the_publishers_trees() -> None:
    p = singleton.publishable
    assert p("_rfc", "rfcs.json") and p("_rfc", "rfcs.json.etag")
    assert not p("_rfc", "text/rfc1.txt") and not p("_rfc", ".rfcs.json.revalidated")
    assert p("rfcs", "embeddings.db")
    assert not p("rfcs", "embeddings.db-wal") and not p("rfcs", "embeddings.db.building")
    assert p("_groups", "files/groups.json") and p("_groups", "files/state/index-pending")
    assert not p("_groups", "files/state/last-charter-batch")
    assert not p("_groups", "last-gathered")
    assert p("_catalog", "catalog.json") and not p("_catalog", "catalog.json.tmp")
    assert p("_attendance", "files/plenary.json") and not p("_attendance", "last-gathered")


def test_singletons_are_not_listed_as_corpora(cloud: Cloud) -> None:
    _publish_everything(cloud)
    assert cloud.store.list_corpora() == ["httpbis"]
    assert key_prefix("_rfc") == "fleet/singletons/_rfc"
    assert key_prefix("tls") == "corpora/tls"


def test_a_singleton_publish_leaves_the_corpus_listing_cache_alone(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_corpus(cloud, "httpbis")
    assert cloud.store.list_corpora() == ["httpbis"]
    lists: List[str] = []
    real = cloud.kv.list_children
    monkeypatch.setattr(
        cloud.kv, "list_children", lambda prefix: (lists.append(prefix), real(prefix))[1]
    )
    _gather_catalog(monkeypatch)
    assert cloud.store.resolve_current(singleton.CATALOG)
    assert cloud.store.list_corpora() == ["httpbis"]
    # With the cache on, the singleton publish did not force another LIST.
    assert len(lists) == (0 if cloud.ttl else 1)


# --- the writer's refresh protocol -------------------------------------------


def test_a_second_refresh_inside_the_ttl_does_nothing(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    _gather_rfc_index(monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)
    cloud.restart()

    ran: List[str] = []
    monkeypatch.setattr(gather_rfcs, "_refresh_one", lambda *_a, **_k: ran.append("x"))
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
    assert ran == [], "the fleet checked it moments ago"
    assert cloud.store.resolve_current(singleton.RFC_META) == version
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert ran, "force skips the freshness check"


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

    ran: List[str] = []
    monkeypatch.setattr(gather_rfcs, "_refresh_one", lambda *_a, **_k: ran.append("x"))
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert ran == [], "refreshed under another host's lease"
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
    assert not _publish_index("rfcs", str(isolated_home), Verbosity.QUIET)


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
    assert not _publish_index("rfcs", directory, Verbosity.QUIET, {"build": "b2"})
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


# --- the check-then-lease race --------------------------------------------------


def _accumulating(label: str) -> Any:
    """A refresh that adds to what the workspace already holds, as the group
    mirror's incremental state does; it exposes a host that skips the restore."""

    def write(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        data: Dict[str, Any] = {}
        if name == "rfcs.json" and os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        if name == "rfcs.json":
            data[label] = {"title": label}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    return write


def test_a_host_that_loses_the_race_builds_on_what_the_winner_published(
    cloud: Cloud,
) -> None:
    host_a, host_b = cloud.home / "host-a", cloud.home / "host-b"
    cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_b))
    store_b = cloud.restart()
    real_acquire = store_b.acquire_lease
    raced: List[str] = []

    def acquire(name: str, owner: str, ttl: float) -> bool:
        if not raced:
            raced.append("a")
            # Host A refreshes and publishes between B's check and B's lease.
            cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_a))
            store_a = cloud.restart()
            cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", _accumulating("A"))
            gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
            cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_b))
            cloud.use(store_b)
            cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", _accumulating("B"))
            # B's process still remembers "nothing published".
            store_b._cache_version(singleton.RFC_META, None)
            assert store_a is not store_b
        return real_acquire(name, owner, ttl)

    cloud.monkeypatch.setattr(store_b, "acquire_lease", acquire)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)  # host B, which read check=None

    assert raced
    published = cloud.store.local_corpus_dir(singleton.RFC_META)
    assert published is not None
    with open(os.path.join(published, "rfcs.json"), encoding="utf-8") as handle:
        assert set(json.load(handle)) == {"A", "B"}


def test_a_host_that_arrives_just_after_a_publish_does_not_refresh_again(
    cloud: Cloud,
) -> None:
    host_a, host_b = cloud.home / "host-a", cloud.home / "host-b"
    cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_b))
    store_b = cloud.restart()
    real_acquire = store_b.acquire_lease
    ran: List[str] = []

    def acquire(name: str, owner: str, ttl: float) -> bool:
        if not ran:
            ran.append("a")
            cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_a))
            cloud.restart()
            cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", _accumulating("A"))
            gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
            cloud.monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(host_b))
            cloud.use(store_b)
            store_b._cache_version(singleton.RFC_META, None)
            cloud.monkeypatch.setattr(
                gather_rfcs, "_refresh_one", lambda *_a, **_k: ran.append("b")
            )
        return real_acquire(name, owner, ttl)

    cloud.monkeypatch.setattr(store_b, "acquire_lease", acquire)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
    assert ran == ["a"], "B refreshed although A had just confirmed it current"


# --- fencing, renewal and the retry -----------------------------------------------


def test_a_refresh_that_lost_its_lease_publishes_nothing(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    version = cloud.store.resolve_current(singleton.RFC_META)

    def changed_then_lease_taken(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
            json.dump({"RFC9999": {"title": "Later"}} if name == "rfcs.json" else {}, handle)
        holder = cloud.store._control.lease_holder(singleton.RFC_META)
        assert holder is not None
        cloud.store.release_lease(singleton.RFC_META, holder)
        assert cloud.store.acquire_lease(singleton.RFC_META, "another-host", 600.0)

    cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", changed_then_lease_taken)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)  # logs, does not raise

    assert cloud.store.fresh_singleton_version(singleton.RFC_META) == version
    assert cloud.store._control.lease_holder(singleton.RFC_META) == "another-host"


def _take_lease(cloud: Cloud, name: str) -> None:
    holder = cloud.store._control.lease_holder(name)
    assert holder is not None
    cloud.store.release_lease(name, holder)
    assert cloud.store.acquire_lease(name, "another-host", 600.0)


def test_a_refresh_that_lost_its_lease_leaves_the_check_alone(cloud: Cloud) -> None:
    """The new holder's check stands. The stale host's later stamp would say the
    published version was confirmed when nobody confirmed it, and hold off the
    fleet's next refresh."""
    _gather_rfc_index(cloud.monkeypatch)
    theirs = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)

    def unchanged_then_lease_taken(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        os.utime(os.path.join(directory, name))
        if cloud.store._control.lease_holder(singleton.RFC_META) != "another-host":
            _take_lease(cloud, singleton.RFC_META)
            cloud.store.record_singleton_check(singleton.RFC_META, theirs)

    cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", unchanged_then_lease_taken)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)  # logs, does not raise

    check = cloud.store.singleton_checked(singleton.RFC_META)
    assert check is not None and check.at == theirs


def test_a_takeover_between_the_lease_proof_and_the_write_leaves_the_check_alone(
    cloud: Cloud,
) -> None:
    """`ietf-llm unlock` can free the lease right after the stale host proves it;
    the new holder's check then stands."""
    from ietf_llm.store.corpus import LeaseLost

    _gather_rfc_index(cloud.monkeypatch)
    control = cloud.store._control
    assert cloud.store.acquire_lease(singleton.RFC_META, "stale-host", 600.0)
    theirs = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    real_confirm = control.confirm_lease

    def confirm_then_unlocked(name: str, owner: str) -> bool:
        held = real_confirm(name, owner)
        seen = cloud.store.lease(name)
        assert seen is not None and cloud.store.break_lease(name, seen)
        assert cloud.store.acquire_lease(name, "another-host", 600.0)
        cloud.store.record_singleton_check(name, theirs)
        return held

    cloud.monkeypatch.setattr(control, "confirm_lease", confirm_then_unlocked)
    with pytest.raises(LeaseLost):
        cloud.store.record_singleton_check(
            singleton.RFC_META, datetime.now(timezone.utc), lease_owner="stale-host"
        )
    check = cloud.store.singleton_checked(singleton.RFC_META)
    assert check is not None and check.at == theirs


def test_a_check_whose_reply_was_lost_counts_as_recorded(cloud: Cloud) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    assert cloud.store.acquire_lease(singleton.RFC_META, "me", 600.0)
    real_put = cloud.kv.put
    lost: List[str] = []

    def landed_but_refused(key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        token = real_put(key, value, expect=expect)
        if key.endswith("/checked") and token is not None and not lost:
            lost.append(key)
            return None
        return token

    cloud.monkeypatch.setattr(cloud.kv, "put", landed_but_refused)
    at = datetime.now(timezone.utc).replace(microsecond=0)
    cloud.store.record_singleton_check(singleton.RFC_META, at, lease_owner="me")
    check = cloud.store.singleton_checked(singleton.RFC_META)
    assert lost and check is not None and check.at == at


def test_an_index_publish_that_lost_its_lease_leaves_the_build_alone(cloud: Cloud) -> None:
    """A host that published, then lost its lease to one that published a later
    build, must not record its own build over the later one: the next run would
    download the later build again."""
    from ietf_llm.gather.sources import rfc_corpus

    directory = _seed_rfc_text_index()
    real_publish = singleton_sync._publish

    def publish_then_lease_taken(store: Any, name: str, *args: Any) -> None:
        real_publish(store, name, *args)
        _take_lease(cloud, name)
        store.publish(name, directory, lease_owner="another-host")
        store.record_singleton_check(name, datetime.now(timezone.utc), {"build": "b2"})

    cloud.monkeypatch.setattr(singleton_sync, "_publish", publish_then_lease_taken)
    assert _publish_index(rfc_text.RFC_CORPUS, directory, Verbosity.QUIET, {"build": "b1"})
    assert rfc_corpus.installed_build() == "b2"


def test_a_long_refresh_keeps_its_lease(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(singleton_sync, "RENEW_INTERVAL", 0.05)
    renewals: List[str] = []
    real = cloud.store.renew_lease

    def counting(name: str, owner: str, ttl: float) -> bool:
        renewals.append(name)
        return real(name, owner, ttl)

    monkeypatch.setattr(cloud.store, "renew_lease", counting)

    def slow(directory: str, name: str, *_a: Any, **_k: Any) -> None:
        time.sleep(0.3)
        _write_rfc_files(directory, name)

    monkeypatch.setattr(gather_rfcs, "_refresh_one", slow)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert len(renewals) >= 2
    assert cloud.store.resolve_current(singleton.RFC_META) is not None


def test_a_version_reaped_mid_call_is_retried_on_the_current_one(cloud: Cloud) -> None:
    from ietf_llm.store.cloud import _content_prefix

    _gather_rfc_index(cloud.monkeypatch)
    v1 = cloud.store.resolve_current(singleton.RFC_META)
    assert v1
    cloud.replica()
    store = cloud.store
    calls: List[str] = []

    @singleton.pins_singletons(singleton.RFC_META)
    def read() -> str:
        calls.append("x")
        if len(calls) == 1:
            # Another publish lands and the old version is reaped before it is read.
            cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", _accumulating("N"))
            cloud.restart()  # (the publisher's own store; this one keeps its pin)
            gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
            cloud.use(store)
            store._blobs.delete_prefix(_content_prefix(singleton.RFC_META, v1))
        root = store.local_corpus_dir(singleton.RFC_META)
        assert root is not None
        return root

    root = read()
    assert len(calls) == 2
    assert v1 not in root


# --- a failing upstream is backed off fleet-wide -----------------------------------


def test_a_refresh_that_confirms_nothing_is_not_retried_by_the_next_host(
    cloud: Cloud,
) -> None:
    ran: List[str] = []
    cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", lambda *_a, **_k: ran.append("x"))
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)  # the upstream gave nothing
    assert ran and cloud.store.singleton_attempted(singleton.RFC_META) is not None
    ran.clear()
    cloud.restart()  # another host, wiped scratch
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
    assert ran == [], "a failing upstream was hit again inside the backoff"
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET, force=True)
    assert ran, "force skips the backoff"


def test_a_confirmed_refresh_clears_the_attempt(cloud: Cloud) -> None:
    cloud.monkeypatch.setattr(gather_rfcs, "_refresh_one", lambda *_a, **_k: None)
    gather_rfcs.ensure_rfc_index(Verbosity.QUIET)
    assert cloud.store.singleton_attempted(singleton.RFC_META) is not None
    _gather_rfc_index(cloud.monkeypatch)
    assert cloud.store.singleton_attempted(singleton.RFC_META) is None
    assert cloud.store.singleton_checked(singleton.RFC_META) is not None


# --- _groups: no churn, and the owed index pass travels ------------------------------


def test_an_unchanged_group_refresh_publishes_no_new_version(cloud: Cloud) -> None:
    _gather_groups()
    version = cloud.store.resolve_current(singleton.GROUPS)
    assert version
    cloud.restart()
    _gather_groups()  # same upstream data, forced
    assert cloud.store.resolve_current(singleton.GROUPS) == version


def test_a_host_restoring_groups_learns_an_index_pass_is_owed(cloud: Cloud) -> None:
    _gather_groups(embed=False)  # charters changed, embedding off: index pending
    cloud.restart()
    state = os.path.join(group_reader.groups_files_dir(), "state", "index-pending")
    os.remove(state)  # this host's workspace has forgotten
    gather_groups.ensure_groups_index(
        Verbosity.QUIET, fetch=_fetch_groups, embed=False, force=True
    )
    assert os.path.exists(state)


def test_init_drains_the_charter_backlog_on_cloud_only(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    seen: List[int] = []
    monkeypatch.setattr(gather_groups, "_ensure", lambda *a: seen.append(a[6]))
    gather_groups.ensure_groups_index(Verbosity.QUIET, force=True)
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: LocalCorpusStore())
    monkeypatch.setattr(
        "ietf_llm.gather.sources.singleton_sync.get_corpus_store", lambda: LocalCorpusStore()
    )
    gather_groups.ensure_groups_index(Verbosity.QUIET, force=True)
    assert seen == [sys.maxsize, gather_groups.CHARTER_BATCH]


def _stub_group_refresh(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    ran: List[str] = []

    def refresh(*_a: Any) -> None:
        ran.append("x")
        os.makedirs(group_reader.groups_files_dir(), exist_ok=True)
        with open(
            os.path.join(group_reader.groups_files_dir(), group_reader.GROUPS_FILE),
            "w",
            encoding="utf-8",
        ) as handle:
            json.dump([], handle)

    monkeypatch.setattr(gather_groups, "_ensure", refresh)
    return ran


def test_the_seed_publisher_refuses_to_run_on_cloud(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The seed publisher bundles the local cache. On cloud its gathers and group
    refresh would publish into the bucket, and a refresh that finds the lease
    held elsewhere would leave a stale scratch workspace to be bundled. (The
    fixture configures no store URL, so this is also the under-configured case.)"""
    from ietf_llm.seed import publish

    ran = _stub_group_refresh(monkeypatch)
    gathered: List[str] = []
    with pytest.raises(publish.PublishError, match="cloud"):
        publish.publish_store(
            str(tmp_path / "store"),
            add=["httpbis", group_reader.GROUPS_CORPUS],
            gather=lambda corpus, _months: gathered.append(corpus),
        )
    assert ran == [] and gathered == []
    assert not (tmp_path / "store").exists()
    assert cloud.store.resolve_current(singleton.GROUPS) is None


def test_the_seed_publisher_refreshes_groups_on_the_local_backend(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.seed import publish

    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: LocalCorpusStore())
    monkeypatch.setattr(
        "ietf_llm.gather.sources.singleton_sync.get_corpus_store", lambda: LocalCorpusStore()
    )
    ran = _stub_group_refresh(monkeypatch)
    publish._default_gather(group_reader.GROUPS_CORPUS, 12)
    assert ran == ["x"]


# --- a replica never downloads what it does not need, and downloads once --------------


def test_get_rfc_info_does_not_download_the_text_index(cloud: Cloud) -> None:
    _publish_everything(cloud)
    cloud.replica()
    out = mcp_rfcs._render_rfc_live("9111")
    assert 'get_rfc_section("9111")' in out  # the note still points at the body
    scratch = cloud.store._scratch
    assert os.path.isdir(os.path.join(scratch, "_rfc"))
    # A pin leaves an empty `.<version>.use` file here; staging would leave a dir.
    rfcs = os.path.join(scratch, "rfcs")
    staged = [n for n in os.listdir(rfcs) if os.path.isdir(os.path.join(rfcs, n))] if os.path.isdir(rfcs) else []
    assert not staged, "staged 650 MB for a note"


def test_get_rfc_info_says_the_body_is_unreachable_without_a_published_index(
    cloud: Cloud,
) -> None:
    _gather_rfc_index(cloud.monkeypatch)
    cloud.replica()
    assert "not reachable from here" in mcp_rfcs._render_rfc_live("9111")


def test_concurrent_first_reads_share_one_download(cloud: Cloud) -> None:
    import threading
    import time

    _publish_everything(cloud)

    class Counting(FileBlobStore):
        downloads = 0

        def materialise_prefix(self, prefix: str, dest_dir: str) -> None:
            Counting.downloads += 1
            time.sleep(0.2)
            super().materialise_prefix(prefix, dest_dir)

    cloud.replica()
    store = cloud.restart(Counting(str(cloud.home / "bucket")))
    results: List[Optional[str]] = []
    threads = [
        threading.Thread(target=lambda: results.append(store.local_index_dir("rfcs")))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert Counting.downloads == 1
    assert len(set(results)) == 1 and results[0]


def test_large_files_are_streamed_not_held_in_memory(cloud: Cloud) -> None:
    """Publishing and staging go file to file: only the manifest is `put`/`get`
    whole, so no object the size of the RFC index is ever a bytes value."""

    class Streaming(FileBlobStore):
        def put(self, key: str, data: bytes) -> None:
            assert key.endswith("manifest.json"), key
            super().put(key, data)

    _gather_rfc_index(cloud.monkeypatch)  # a plain publish first, then the checked one
    store = cloud.restart(Streaming(str(cloud.home / "bucket")))
    directory = _seed_rfc_text_index()
    _publish_index(rfc_text.RFC_CORPUS, directory, Verbosity.QUIET, {"build": "b9"})
    assert store.singleton_has_file("rfcs", "embeddings.db")
    cloud.replica()
    assert os.path.isfile(os.path.join(cloud.store.local_index_dir("rfcs") or "", "embeddings.db"))


# --- an index this server cannot embed for is reported, not read as "no hits" ----------

_ST_MODEL = "sentence-transformers/BAAI/bge-small-en-v1.5"


def _model_cannot_load(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    search_module = importlib.import_module("ietf_llm.embeddings.search")

    real = search_module._get_embed_model
    monkeypatch.setattr(
        search_module,
        "_get_embed_model",
        lambda name, verbose, **kw: None
        if name.startswith("sentence-transformers/") or name == "stub"
        else real(name, verbose, **kw),
    )


def test_search_rfc_text_names_an_unloadable_index_model(cloud: Cloud) -> None:
    directory = _seed_rfc_text_index()
    import sqlite3

    conn = sqlite3.connect(os.path.join(directory, "embeddings.db"))
    conn.execute("UPDATE meta SET value=? WHERE key='model'", (_ST_MODEL,))
    conn.commit()
    conn.close()
    assert _publish_index(rfc_text.RFC_CORPUS, directory, Verbosity.QUIET, {"build": "b1"})
    cloud.replica()
    _model_cannot_load(cloud.monkeypatch)

    out = rfc_text.tool_search_rfc_text("caching")
    assert "No hits" not in out
    assert _ST_MODEL in out and "unavailable" in out
    assert "grep_corpus" in out and "get_rfc_section" in out
    # The tools that never embed are not affected.
    assert "9111" in tool_grep_corpus("rfcs", "MUST NOT store a response")
    assert "Storing Responses" in rfc_text.tool_get_rfc_section("9111")


def test_group_search_says_when_it_fell_back_because_the_model_would_not_load(
    cloud: Cloud,
) -> None:
    _publish_everything(cloud)
    cloud.replica()
    _model_cannot_load(cloud.monkeypatch)
    groups_out = mcp_groups.tool_search_groups("HTTP caching")
    assert "httpbis" in groups_out and "cannot load" in groups_out
    efforts_out = mcp_groups.tool_find_efforts("http")
    assert "httpbis" in efforts_out and "cannot load" in efforts_out


# --- the install check on a host whose publish failed ----------------------------------


def test_a_failed_publish_does_not_cost_another_download(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from ietf_llm.gather.sources import rfc_corpus
    from ietf_llm.paths import get_index_dir
    from ietf_llm.seed import fetch as seed_fetch
    from ietf_llm.seed import format as fmt

    build = "20260811T003915Z+2"
    d = os.path.join(get_index_dir(), rfc_corpus.RFC_CORPUS)
    os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(os.path.join(d, "embeddings.db"))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES(?, ?)", ("rfc_index_build", build))
    conn.commit()
    conn.close()

    index = fmt.Index(
        generated="2026-08-11T20:24:52Z",
        compat=fmt.CompatTuple(11, "m", "rfcfyi-1", 384),
        corpora=[
            fmt.IndexEntry(
                name=rfc_corpus.RFC_CORPUS, kind="custom", subject="", window_months=12,
                gathered="2026-08-11T20:24:52Z", version=build,
                manifest="rfcs/manifest.json", bytes=1,
            )
        ],
    )
    monkeypatch.setenv("IETF_LLM_SEED_ENABLED", "on")
    monkeypatch.setattr(rfc_corpus.service_config, "seed_url", lambda: "https://x/")
    monkeypatch.setattr(seed_fetch, "read_index", lambda _u, **_k: index)
    downloads: List[str] = []
    monkeypatch.setattr(seed_fetch, "install", lambda *_a, **_k: downloads.append("x"))

    real_publish = cloud.store.publish

    def refuse(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("503 from the bucket")  # the publish fails

    monkeypatch.setattr(cloud.store, "publish", refuse)
    reason = rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0)
    assert reason and "could not be published" in reason
    assert downloads == [], "downloaded again instead of publishing the copy it has"

    monkeypatch.setattr(cloud.store, "publish", real_publish)
    assert rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0) is None
    assert downloads == []
    assert rfc_corpus.installed_build() == build


# --- the lease comes before the download ------------------------------------------

_BUILD = "20260811T003915Z+2"


def _write_rfc_db(build: str) -> None:
    import sqlite3

    from ietf_llm.gather.sources import rfc_corpus
    from ietf_llm.paths import get_index_dir

    d = os.path.join(get_index_dir(), rfc_corpus.RFC_CORPUS)
    os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(os.path.join(d, "embeddings.db"))
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", ("rfc_index_build", build))
    conn.commit()
    conn.close()


def _seed_offers(monkeypatch: pytest.MonkeyPatch, install: Any) -> None:
    """The seed store offers `_BUILD`; `install` stands in for the download."""
    from ietf_llm.gather.sources import rfc_corpus
    from ietf_llm.seed import fetch as seed_fetch
    from ietf_llm.seed import format as fmt

    index = fmt.Index(
        generated="2026-08-11T20:24:52Z",
        compat=fmt.CompatTuple(11, "m", "rfcfyi-1", 384),
        corpora=[
            fmt.IndexEntry(
                name=rfc_corpus.RFC_CORPUS, kind="custom", subject="", window_months=12,
                gathered="2026-08-11T20:24:52Z", version=_BUILD,
                manifest="rfcs/manifest.json", bytes=1,
            )
        ],
    )
    monkeypatch.setenv("IETF_LLM_SEED_ENABLED", "on")
    monkeypatch.setattr(rfc_corpus.service_config, "seed_url", lambda: "https://x/")
    monkeypatch.setattr(seed_fetch, "read_index", lambda _u, **_k: index)
    monkeypatch.setattr(seed_fetch, "install", install)


def _as_host(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(singleton_sync, "_owner", lambda: name)


def test_a_second_host_does_not_download_while_the_first_does(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import rfc_corpus

    downloads: List[str] = []
    rival: List[Optional[str]] = []

    def install(*_a: Any, **_k: Any) -> None:
        downloads.append("a")
        # Host B starts while A is mid-download.
        _as_host(monkeypatch, "host-b")
        rival.append(rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0))
        _as_host(monkeypatch, "host-a")
        _write_rfc_db(_BUILD)

    _seed_offers(monkeypatch, install)
    _as_host(monkeypatch, "host-a")
    assert rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0) is None
    assert downloads == ["a"], "the second host downloaded as well"
    assert rival and rival[0] and "another host" in rival[0]
    assert rfc_corpus.installed_build() == _BUILD
    assert cloud.store.acquire_lease("rfcs", "next", 60.0)  # released


def test_a_host_that_arrives_after_the_winner_published_does_not_download(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import rfc_corpus

    downloads: List[str] = []
    _seed_offers(monkeypatch, lambda *_a, **_k: downloads.append("b"))
    real_acquire = cloud.store.acquire_lease
    raced: List[str] = []

    def acquire(name: str, owner: str, ttl: float) -> bool:
        if not raced:
            raced.append("a")
            # Host A installs and publishes between B's check and B's lease.
            _write_rfc_db(_BUILD)
            _as_host(monkeypatch, "host-a")
            assert _publish_index(
                "rfcs", os.path.dirname(rfc_corpus._db_path()), Verbosity.QUIET,
                {"build": _BUILD},
            )
            # B is a different host: it has no local copy, and its process still
            # remembers "nothing published".
            os.remove(rfc_corpus._db_path())
            cloud.store._cache_version("rfcs", None)
            _as_host(monkeypatch, "host-b")
        return real_acquire(name, owner, ttl)

    monkeypatch.setattr(cloud.store, "acquire_lease", acquire)
    _as_host(monkeypatch, "host-b")
    assert rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0) is None
    assert raced and downloads == [], "downloaded a build that had just been published"


def test_a_failed_download_releases_the_lease(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import rfc_corpus
    from ietf_llm.seed import fetch as seed_fetch

    def install(*_a: Any, **_k: Any) -> None:
        raise seed_fetch.SeedFetchError("connection reset")

    _seed_offers(monkeypatch, install)
    reason = rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0)
    assert reason and "seed download failed" in reason
    assert cloud.store.resolve_current("rfcs") is None
    assert cloud.store.acquire_lease("rfcs", "next", 60.0)


def test_an_unreadable_local_copy_is_reinstalled_not_published(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #513, the client side: junk left on the host reads as no build, so
    the lease holder downloads a good copy rather than publishing the junk."""
    from ietf_llm.gather.sources import rfc_corpus

    db = rfc_corpus._db_path()
    os.makedirs(os.path.dirname(db), exist_ok=True)
    with open(db, "wb") as fh:
        fh.write(b"not a sqlite database" * 100)
    downloads: List[str] = []

    def install(*_a: Any, **_k: Any) -> None:
        downloads.append("x")
        os.remove(db)  # the real install swaps the whole directory
        _write_rfc_db(_BUILD)

    _seed_offers(monkeypatch, install)
    assert rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0) is None
    assert downloads == ["x"]
    assert rfc_corpus.installed_build() == _BUILD


def test_a_local_fault_in_the_install_is_logged_and_not_blamed_on_the_store(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.gather.sources import rfc_corpus

    def install(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    _seed_offers(monkeypatch, install)
    reason = rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0)
    assert reason and "disk full" in reason and "store" not in reason
    # The tail housekeeping discards the reason, so the log is what says why.
    assert "disk full" in capsys.readouterr().err
    assert cloud.store.acquire_lease("rfcs", "next", 60.0)  # released


def test_a_lease_lost_during_the_download_publishes_nothing(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import rfc_corpus

    def install(*_a: Any, **_k: Any) -> None:
        _write_rfc_db(_BUILD)
        holder = cloud.store._control.lease_holder("rfcs")
        assert holder is not None
        cloud.store.release_lease("rfcs", holder)
        assert cloud.store.acquire_lease("rfcs", "another-host", 600.0)

    _seed_offers(monkeypatch, install)
    reason = rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0)
    assert reason and "could not be published" in reason
    assert cloud.store.resolve_current("rfcs") is None
    assert cloud.store._control.lease_holder("rfcs") == "another-host"


def test_a_long_download_keeps_its_lease(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from ietf_llm.gather.sources import rfc_corpus

    monkeypatch.setattr(singleton_sync, "RENEW_INTERVAL", 0.05)
    renewals: List[str] = []
    real = cloud.store.renew_lease

    def counting(name: str, owner: str, ttl: float) -> bool:
        renewals.append(name)
        return real(name, owner, ttl)

    monkeypatch.setattr(cloud.store, "renew_lease", counting)

    def install(*_a: Any, **_k: Any) -> None:
        time.sleep(0.3)
        _write_rfc_db(_BUILD)

    _seed_offers(monkeypatch, install)
    assert rfc_corpus.ensure_rfc_corpus(Verbosity.QUIET, interval=0.0) is None
    assert len(renewals) >= 2
    assert rfc_corpus.installed_build() == _BUILD

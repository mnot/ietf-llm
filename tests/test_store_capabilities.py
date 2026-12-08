"""Store capabilities, the factory that reports them, and the read-only
inspection group the admin commands build on."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import List, Optional

import pytest

from ietf_llm.store import corpus as store_corpus
from ietf_llm.store.blobs import BlobDeleteError, FileBlobStore
from ietf_llm.paths import get_cache_dir
from ietf_llm.store.capabilities import CLOUD, LOCAL, LeaseInfo, VersionInfo
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.corpus import LocalCorpusStore, store_capabilities
from ietf_llm.store.corpus import CorpusStore
from ietf_llm.store.kv import ABSENT, ANY, InMemoryKvStore, KvStore, Record


@pytest.fixture(autouse=True)
def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("IETF_LLM_STORE_BACKEND", "IETF_LLM_STORE_URL"):
        monkeypatch.delenv(var, raising=False)


def test_local_is_the_default(isolated_home: Path) -> None:
    assert store_capabilities() == LOCAL
    assert LocalCorpusStore.capabilities == LOCAL
    assert not LocalCorpusStore().holds_singletons()


def test_cloud_capabilities_come_from_config_without_building_the_store(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://bucket/prefix")
    assert store_capabilities() == CLOUD
    assert store_corpus._STORES is None
    assert CloudCorpusStore.capabilities == CLOUD


def test_capabilities_follow_a_config_change_after_the_store_is_built(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(store_corpus.get_corpus_store(), LocalCorpusStore)
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://bucket/prefix")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    assert store_capabilities() == CLOUD
    assert isinstance(store_corpus.get_corpus_store(), CloudCorpusStore)
    assert store_capabilities() == CLOUD


def test_a_backend_without_capabilities_is_refused_at_definition() -> None:
    with pytest.raises(TypeError, match="must set `capabilities`"):

        class _Unsaid(CorpusStore):  # pyright: ignore[reportUnusedClass]
            pass


def test_unknown_backend_raises(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "Cloud")
    with pytest.raises(ValueError, match="unrecognised IETF_LLM_STORE_BACKEND"):
        store_capabilities()
    with pytest.raises(ValueError, match="unrecognised IETF_LLM_STORE_BACKEND"):
        store_corpus.get_corpus_store()


def test_only_config_and_the_factory_read_the_backend_name() -> None:
    """Everything else asks a capability, so a caller says what it depends on
    rather than which backend it assumes."""
    root = Path(store_corpus.__file__).parent.parent
    readers = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if re.search(r"\bstore_backend\(\)", path.read_text(encoding="utf-8"))
    )
    assert [r for r in readers if not r.startswith("config/")] == ["store/corpus.py"]


# --- inspection ---------------------------------------------------------------


def _cloud(tmp_path: Path) -> CloudCorpusStore:
    return CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(tmp_path / "bucket")),
        str(tmp_path / "scratch"),
    )


def _workspace(tmp_path: Path, name: str) -> str:
    ws = tmp_path / name
    (ws / "files").mkdir(parents=True)
    (ws / "files" / "a.md").write_text(name)
    return str(ws)


def test_cloud_list_versions_marks_current_and_orphans(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    store.publish("tls", _workspace(tmp_path, "one"), version="v1")
    store.publish("tls", _workspace(tmp_path, "two"), version="v2")
    orphan = tmp_path / "bucket" / "corpora" / "tls" / "versions" / "v3" / "files"
    orphan.mkdir(parents=True)
    (orphan / "a.md").write_text("half an upload")
    assert store.list_versions("tls") == [
        VersionInfo("v1", complete=True, current=False),
        VersionInfo("v2", complete=True, current=True),
        VersionInfo("v3", complete=False, current=False),
    ]
    assert store.list_versions("ghost") == []


def test_cloud_lease_and_slots_are_read_as_stored(tmp_path: Path) -> None:
    store = _cloud(tmp_path)
    assert store.lease("tls") is None
    assert store.gather_slots() == {}
    assert store.acquire_lease("tls", "host-a", 60.0)
    assert store.acquire_gather_slot("host-a:tls", "tls", 60.0, 2)
    lease = store.lease("tls")
    assert lease is not None
    assert lease.owner == "host-a"
    assert lease.expires_at == pytest.approx(lease.acquired_at + 60.0)
    slots = store.gather_slots()
    assert list(slots) == ["host-a:tls"]
    assert slots["host-a:tls"].corpus == "tls"
    store.release_lease("tls", "host-a")
    assert store.lease("tls") == LeaseInfo("host-a", lease.acquired_at, 0.0)
    store.release_gather_slot("host-a:tls")
    assert store.gather_slots() == {}


def test_local_inspection(isolated_home: Path) -> None:
    store = LocalCorpusStore()
    assert store.list_versions("tls") == []
    (Path(get_cache_dir()) / "tls" / "files").mkdir(parents=True)
    assert store.list_versions("tls") == [VersionInfo("local", True, True)]
    assert store.acquire_lease("tls", "me", 60.0)
    try:
        assert store.lease("tls") is None
    finally:
        store.release_lease("tls", "me")
    assert store.gather_slots() == {}
    assert store.conditional_write_problems() == []
    assert store.probe_reads() == 0
    assert store.delete_problems() == []


# --- conditional-write self-test ---------------------------------------------


class _IgnoresPreconditions(InMemoryKvStore):
    """A bucket that accepts every write, whatever its precondition says."""

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        return super().put(key, value)


class _RefusesEverything(InMemoryKvStore):
    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        return None


def _probe_keys(kv: InMemoryKvStore) -> List[str]:
    return kv.list_children("doctor/")


def test_conditional_writes_pass_on_a_store_that_enforces_them(tmp_path: Path) -> None:
    kv = InMemoryKvStore()
    store = CloudCorpusStore(
        KvControlPlane(kv), FileBlobStore(str(tmp_path / "b")), str(tmp_path / "s")
    )
    assert store.conditional_write_problems() == []
    assert _probe_keys(kv) == []


def test_conditional_writes_fail_on_a_store_that_ignores_them() -> None:
    kv = _IgnoresPreconditions()
    problems = KvControlPlane(kv).conditional_write_problems()
    assert len(problems) == 4
    assert any("8 of 8 concurrent create-only" in p for p in problems)
    assert any("replaced an existing object" in p for p in problems)
    assert any("stale If-Match" in p for p in problems)
    assert any("gave 8 winners" in p for p in problems)
    assert _probe_keys(kv) == []


class _ChecksThenWrites(InMemoryKvStore):
    """Honours each precondition on its own, but checks it and writes in two
    steps, so concurrent writers that all pass the check all write."""

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        current = self.get(key)
        if expect is ABSENT and current is not None:
            return None
        if expect not in (ABSENT, ANY) and (current is None or current[1] != expect):
            return None
        time.sleep(0.05)
        return super().put(key, value)


def test_conditional_writes_fail_on_a_store_whose_checks_are_not_atomic() -> None:
    kv = _ChecksThenWrites()
    problems = KvControlPlane(kv).conditional_write_problems()
    assert len(problems) == 2
    assert any("concurrent create-only" in p for p in problems)
    assert any("same If-Match token" in p for p in problems)
    assert _probe_keys(kv) == []


def test_conditional_writes_report_a_store_that_refuses_a_fresh_create() -> None:
    kv = _RefusesEverything()
    problems = KvControlPlane(kv).conditional_write_problems()
    assert len(problems) == 1
    # A bucket may refuse every racer with a 409, so this is not a verdict.
    assert problems[0].startswith("inconclusive: no create-only write")
    assert "in 3 races" in problems[0]


class _RefusesTheFirstRaces(InMemoryKvStore):
    """Refuses the first `n` conditional writes, as a bucket answering every
    overlapping writer with 409 would, then enforces preconditions."""

    def __init__(self, n: int) -> None:
        super().__init__()
        self._left = n
        self._count_lock = threading.Lock()

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        with self._count_lock:
            refuse = expect is not ANY and self._left > 0
            self._left -= refuse
        return None if refuse else super().put(key, value, expect=expect)


def test_a_race_with_no_winner_is_run_again() -> None:
    # The whole first create race (8 writers) loses; the second has one winner.
    kv = _RefusesTheFirstRaces(8)
    assert KvControlPlane(kv).conditional_write_problems() == []
    assert _probe_keys(kv) == []


def test_a_swap_race_that_never_has_a_winner_is_inconclusive() -> None:
    class _RefusesSwaps(InMemoryKvStore):
        def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
            if isinstance(expect, str) and value.startswith(b"swap"):
                return None
            return super().put(key, value, expect=expect)

    problems = KvControlPlane(_RefusesSwaps()).conditional_write_problems()
    assert problems == [
        "inconclusive: no write with the current If-Match token succeeded in 3 "
        "races of 8 concurrent writers"
    ]


def test_more_than_one_winner_fails_without_a_rerun() -> None:
    kv = _IgnoresPreconditions()
    races: List[str] = []
    plane = KvControlPlane(kv)
    original = plane._race

    def race(key: str, expect: object, label: str) -> int:
        races.append(label)
        return original(key, expect, label)

    plane._race = race  # type: ignore[method-assign]
    problems = plane.conditional_write_problems()
    assert races == ["create0", "swap0"]
    assert any("8 of 8 concurrent create-only" in p for p in problems)


def test_conditional_write_probe_errors_propagate() -> None:
    class _Down(KvStore):
        def get(self, key: str) -> Optional[Record]:
            raise RuntimeError("bucket unreachable")

        def put(
            self, key: str, value: bytes, *, expect: object = ANY
        ) -> Optional[str]:
            raise RuntimeError("bucket unreachable")

        def delete(self, key: str) -> None:
            pass

        def list_children(self, prefix: str) -> List[str]:
            return []

    with pytest.raises(RuntimeError, match="unreachable"):
        KvControlPlane(_Down()).conditional_write_problems()


# --- delete self-test ---------------------------------------------------------


@pytest.mark.parametrize("prefix", ["corpora/", "doctor/", "fleet/doctor/x/"])
def test_delete_problems_refuses_a_prefix_outside_the_probe_one(tmp_path: Path, prefix: str) -> None:
    blobs = FileBlobStore(str(tmp_path / "b"))
    blobs.put("corpora/tls/pointer", b"v1")
    with pytest.raises(ValueError, match="not a probe prefix"):
        blobs.delete_problems(prefix)
    assert blobs.exists("corpora/tls/pointer")


def test_delete_problems_cleans_up_after_a_put_that_fails_late(tmp_path: Path) -> None:
    class _FailsAfterWriting(FileBlobStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            raise ConnectionError("reply lost")

    blobs = _FailsAfterWriting(str(tmp_path / "b"))
    with pytest.raises(ConnectionError):
        blobs.delete_problems("doctor/x/")
    assert blobs.list_prefix("") == []


def test_delete_problems_names_the_object_it_leaves(tmp_path: Path) -> None:
    class _CannotDelete(FileBlobStore):
        def delete_prefix(self, prefix: str) -> None:
            raise BlobDeleteError("AccessDenied")

    problems = _CannotDelete(str(tmp_path / "b")).delete_problems("doctor/x/")
    assert len(problems) == 1
    assert "the probe object doctor/x/probe is left in the bucket" in problems[0]

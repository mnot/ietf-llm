"""`ietf-llm status` and `ietf-llm versions` (`ietf_llm.cli.admin`), against the
in-memory control plane with a file blob store, and against the local cache."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm import freshness
from ietf_llm.cli import admin
from ietf_llm.cli import main as cli_main
from ietf_llm.cli.commands import parse_command
from ietf_llm.paths import get_cache_dir
from ietf_llm.store import corpus as store_corpus
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.corpus import CorpusStore, LocalCorpusStore
from ietf_llm.store.kv import ANY, InMemoryKvStore, Record


class _Kv(InMemoryKvStore):
    """Records every write, so a test can say a command made none, and every
    read, so it can count them."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: List[str] = []
        self.reads: List[str] = []

    def get(self, key: str) -> Optional[Record]:
        self.reads.append(key)
        return super().get(key)

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        self.writes.append(key)
        return super().put(key, value, expect=expect)

    def delete(self, key: str) -> None:
        self.writes.append(key)
        super().delete(key)


class _Blobs(FileBlobStore):
    def __init__(self, base_dir: str) -> None:
        super().__init__(base_dir)
        self.writes: List[str] = []
        self.reads: List[str] = []

    def list_prefix(self, prefix: str) -> List[str]:
        self.reads.append(f"list {prefix}")
        return super().list_prefix(prefix)

    def list_children(self, prefix: str) -> List[str]:
        self.reads.append(f"children {prefix}")
        return super().list_children(prefix)

    def exists(self, key: str) -> bool:
        self.reads.append(f"head {key}")
        return super().exists(key)

    def get(self, key: str) -> bytes:
        self.reads.append(f"get {key}")
        return super().get(key)

    def put(self, key: str, data: bytes) -> None:
        self.writes.append(key)
        super().put(key, data)

    def put_file(self, key: str, path: str) -> None:
        self.writes.append(key)
        super().put_file(key, path)

    def delete(self, key: str) -> None:
        self.writes.append(key)
        super().delete(key)

    def delete_prefix(self, prefix: str) -> None:
        self.writes.append(prefix)
        super().delete_prefix(prefix)


def _workspace(tmp_path: Path, name: str, rel: str = "files/a.md") -> str:
    path = tmp_path / "ws" / name / rel
    path.parent.mkdir(parents=True)
    path.write_text(name)
    return str(tmp_path / "ws" / name)


def _use(monkeypatch: pytest.MonkeyPatch, store: CorpusStore) -> None:
    monkeypatch.setattr(admin, "get_corpus_store", lambda: store)
    monkeypatch.setattr(store_corpus, "get_corpus_store", lambda: store)


@pytest.fixture
def cloud(tmp_path: Path, isolated_home: Path) -> Any:
    """A bucket holding: `tls`, two versions and a live lease; `quic`, a failed
    first gather (an orphan version and a lapsed lease, no pointer); a held
    gather slot; a sweep record; and a published `_rfc` mirror."""
    kv = _Kv()
    blobs = _Blobs(str(tmp_path / "bucket"))
    control = KvControlPlane(kv)
    store = CloudCorpusStore(control, blobs, str(tmp_path / "scratch"))
    store.publish("tls", _workspace(tmp_path, "one"), version="20261101T030000Z-aaaaaaaa")
    store.publish("tls", _workspace(tmp_path, "two"), version="20261201T030000Z-bbbbbbbb")
    control.set_gather_status(
        "tls", json.dumps({"corpus": "tls", "state": "done", "updated": "2026-12-01T03:05:00Z"})
    )
    store.record_access("tls")
    assert store.acquire_lease("tls", "host-a", 600.0)
    assert store.acquire_gather_slot("host-a:tls", "tls", 600.0, 3)
    blobs.put("corpora/quic/versions/20261205T000000Z-cccccccc/files/a.md", b"half")
    assert control.acquire_lease("quic", "host-b", 60.0, now=time.time() - 3600)
    store.record_last_run(
        {"ended_at": "2026-12-08T03:00:00Z", "gathered": 1, "fresh": 2, "busy": 0,
         "retired": 0, "failed": 0, "exit_status": 0}
    )
    store.publish("_rfc", _workspace(tmp_path, "rfc", "rfcs.json"))
    kv.writes.clear()
    blobs.writes.clear()
    store.recorders = (kv, blobs)  # type: ignore[attr-defined]
    return store


def test_cloud_status_reports_each_corpus_and_the_fleet(cloud: CloudCorpusStore) -> None:
    report = admin.store_status(cloud)
    assert report["backend"] == "cloud"
    by_name: Dict[str, Dict[str, Any]] = {c["corpus"]: c for c in report["corpora"]}
    assert sorted(by_name) == ["quic", "tls"]

    tls = by_name["tls"]
    assert tls["version"] == "20261201T030000Z-bbbbbbbb"
    assert tls["gathered_at"] == "2026-12-01T03:00:00Z"
    assert (tls["versions"], tls["pointerless"]) == (2, False)
    assert tls["lease"]["owner"] == "host-a" and tls["lease"]["state"] == "live"
    assert tls["lock"] is None
    assert tls["gather_state"] == "done"
    assert tls["last_access"] is not None

    quic = by_name["quic"]
    assert quic["version"] is None and quic["pointerless"] is True
    assert quic["lease"]["state"] == "lapsed"
    assert quic["gather_state"] is None and quic["last_access"] is None

    assert report["slots"] == [
        {"owner": "host-a:tls", "corpus": "tls", "live": True,
         "expires_at": report["slots"][0]["expires_at"]}
    ]
    assert report["last_run"]["gathered"] == 1
    assert report["singletons"]["_rfc"] is not None
    assert report["singletons"]["_catalog"] is None


def test_cloud_status_only_reads(cloud: CloudCorpusStore) -> None:
    admin.store_status(cloud)
    admin.versions_report(cloud, "tls")
    kv, blobs = cloud.recorders  # type: ignore[attr-defined]
    assert kv.writes == [] and blobs.writes == []


def test_status_reads_little_per_corpus(cloud: CloudCorpusStore, tmp_path: Path) -> None:
    kv, blobs = cloud.recorders  # type: ignore[attr-defined]
    big = tmp_path / "ws" / "big" / "files"
    big.mkdir(parents=True)
    for i in range(50):
        (big / f"f{i}.md").write_text(str(i))
    cloud.publish("tls", str(big.parent), version="20261202T030000Z-ffffffff")
    kv.reads.clear()
    blobs.reads.clear()
    admin.store_status(cloud)
    # One delimiter LIST per corpus names its versions; no file is listed and
    # no manifest is read.
    assert sorted(blobs.reads) == [
        "children corpora/quic/versions/",
        "children corpora/tls/versions/",
    ]
    # The lease is read once per corpus, the gather status relabel included.
    assert kv.reads.count("corpora/tls/lease") == 1
    assert kv.reads.count("corpora/quic/lease") == 1
    blobs.reads.clear()
    report = admin.versions_report(cloud, "tls")
    assert [v["complete"] for v in report["versions"]] == [True, True]
    assert sorted(blobs.reads) == [
        "children corpora/tls/versions/",
        "head corpora/tls/versions/20261201T030000Z-bbbbbbbb/manifest.json",
        "head corpora/tls/versions/20261202T030000Z-ffffffff/manifest.json",
    ]


def test_status_relabels_a_running_gather_without_a_live_lease(
    cloud: CloudCorpusStore,
) -> None:
    control = cloud._control
    for name in ("tls", "quic"):
        control.set_gather_status(name, json.dumps({"corpus": name, "state": "running"}))
    states = {c["corpus"]: c["gather_state"] for c in admin.store_status(cloud)["corpora"]}
    # tls's lease is live; quic's lapsed.
    assert states == {"tls": "running", "quic": "interrupted"}
    assert json.loads(control.get_gather_status("quic") or "")["state"] == "running"


def test_last_run_has_a_fixed_shape(cloud: CloudCorpusStore) -> None:
    run = admin.store_status(cloud)["last_run"]
    assert list(run) == list(admin._LAST_RUN_FIELDS)
    assert (run["gathered"], run["host"]) == (1, None)


def test_status_text(
    cloud: CloudCorpusStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, cloud)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "status"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("store: cloud")
    tls = next(ln for ln in lines if ln.startswith("tls "))
    assert "20261201T030000Z-bbbbbbbb" in tls and "2026-12-01 03:00Z" in tls
    assert "host-a until" in tls and "done" in tls
    quic = next(ln for ln in lines if ln.startswith("quic "))
    assert "none (1 stored, no pointer)" in quic and "lapsed (host-b" in quic
    assert "gather slots: host-a:tls (tls, until" in out
    assert "last sweep: ended 2026-12-08 03:00Z, exit 0: 1 gathered, 2 not due" in out
    assert "_catalog never" in out


def test_status_json(
    cloud: CloudCorpusStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, cloud)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "status", "--json"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert [c["corpus"] for c in report["corpora"]] == ["quic", "tls"]


def test_versions(
    cloud: CloudCorpusStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, cloud)
    assert admin.versions_report(cloud, "tls")["versions"] == [
        {"version": "20261101T030000Z-aaaaaaaa", "gathered_at": "2026-11-01T03:00:00Z",
         "complete": True, "current": False},
        {"version": "20261201T030000Z-bbbbbbbb", "gathered_at": "2026-12-01T03:00:00Z",
         "complete": True, "current": True},
    ]
    assert admin.versions_report(cloud, "quic")["versions"] == [
        {"version": "20261205T000000Z-cccccccc", "gathered_at": "2026-12-05T00:00:00Z",
         "complete": False, "current": False},
    ]
    assert admin.run(parse_command(["versions", "tls"]).admin) == 0  # type: ignore[arg-type]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["version", "gathered", "manifest"]
    assert lines[2].endswith("yes       current")
    assert admin.run(parse_command(["versions", "ghost"]).admin) == 1  # type: ignore[arg-type]
    assert "no versions of 'ghost'" in capsys.readouterr().err
    assert admin.run(parse_command(["versions", "../x"]).admin) == 1  # type: ignore[arg-type]
    assert "not a valid corpus name" in capsys.readouterr().err


def test_local_status(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalCorpusStore()
    _use(monkeypatch, store)
    for name in ("tls", "quic"):
        (Path(get_cache_dir()) / name / "files").mkdir(parents=True)
    freshness.record_gather("tls")
    assert store.acquire_lease("quic", "me", 60.0)
    try:
        report = admin.store_status(store)
    finally:
        store.release_lease("quic", "me")
    assert report["backend"] == "local" and report["cache"] == get_cache_dir()
    by_name = {c["corpus"]: c for c in report["corpora"]}
    assert by_name["tls"]["version"] == "local"
    assert by_name["tls"]["gathered_at"] is not None
    assert (by_name["tls"]["lock"], by_name["quic"]["lock"]) == ("free", "held")
    assert by_name["tls"]["lease"] is None
    assert report["slots"] == [] and report["last_run"] is None
    assert "local  " in admin.render_status(report)


def test_local_lock_state_unknown(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = LocalCorpusStore()
    _use(monkeypatch, store)
    (Path(get_cache_dir()) / "tls" / "files").mkdir(parents=True)
    monkeypatch.setattr(store, "gather_lock_held", lambda corpus: None)
    report = admin.store_status(store)
    assert report["corpora"][0]["lock"] == "unknown"
    tls = next(ln for ln in admin.render_status(report).splitlines() if ln.startswith("tls "))
    assert "unknown" in tls and "free" not in tls

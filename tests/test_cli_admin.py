"""`ietf-llm status` and `ietf-llm versions` (`ietf_llm.cli.admin`), against the
in-memory control plane with a file blob store, and against the local cache."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm import freshness
from ietf_llm.cli import admin
from ietf_llm.cli import main as cli_main
from ietf_llm.cli.commands import parse_command
from ietf_llm.log import Verbosity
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


# --- rollback, unlock, rm ----------------------------------------------------


def _writable(tmp_path: Path) -> Any:
    """A bucket with `tls` (v1, v2 current) and `quic` (one version), each with
    the keys a gather leaves: status, access, config, stored mail and a routing
    entry. Built with the raw KvStore so `rm` reaches the gather caches."""
    from ietf_llm.corpus import routing

    kv = _Kv()
    control = KvControlPlane(kv)
    store = CloudCorpusStore(
        control, _Blobs(str(tmp_path / "bucket")), str(tmp_path / "scratch"), kv=kv
    )
    store.publish("tls", _workspace(tmp_path, "one"), version="20261101T030000Z-aaaaaaaa")
    store.publish("tls", _workspace(tmp_path, "two"), version="20261201T030000Z-bbbbbbbb")
    store.publish("quic", _workspace(tmp_path, "q"), version="20261201T040000Z-cccccccc")
    for name in ("tls", "quic"):
        control.set_gather_status(name, json.dumps({"corpus": name, "state": "done"}))
        control.set_access(name, "2026-12-07T00:00:00Z")
        control.set_config(name, "gather", "{}")
        kv.put(f"corpora/{name}/gather-cache/imap/{name}/index.json", b"{}")
        kv.put(f"corpora/{name}/gather-cache/http-cache.tar", b"tar")
        routing.persist_corpus_entry(kv, name, {"centroids": []})
    return store


_V1, _V2 = "20261101T030000Z-aaaaaaaa", "20261201T030000Z-bbbbbbbb"


def test_rollback_to_the_previous_version(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    assert admin.rollback(store, "tls") == 0
    assert store._control.resolve_current("tls") == _V1
    assert f"tls: {_V1} is current (was {_V2})" in capsys.readouterr().out
    # Taken under the lease and released after.
    lease = store.lease("tls")
    assert lease is not None and lease.owner.endswith(":rollback") and lease.expires_at == 0.0
    # Nothing older than v1 is stored.
    assert admin.rollback(store, "tls") == 1
    assert "no complete version older than" in capsys.readouterr().err


def test_rollback_to_a_named_version(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    store._blobs.put("corpora/tls/versions/20261115T000000Z-dddddddd/files/a.md", b"half")
    for bad, why in (
        ("v9", "not a complete stored version"),
        ("20261115T000000Z-dddddddd", "not a complete stored version"),
        (_V2, "already current"),
    ):
        assert admin.rollback(store, "tls", bad) == 1
        assert why in capsys.readouterr().err
    assert store._control.resolve_current("tls") == _V2
    assert admin.rollback(store, "tls", _V1) == 0
    assert store._control.resolve_current("tls") == _V1
    with pytest.raises(ValueError, match="not stored complete"):
        store.set_current_version("tls", "20261115T000000Z-dddddddd", _V1)


def test_the_next_publish_keeps_the_version_rolled_back_to(
    tmp_path: Path, isolated_home: Path
) -> None:
    store = _writable(tmp_path)
    assert admin.rollback(store, "tls") == 0
    store.publish("tls", _workspace(tmp_path, "three"), version="20261208T030000Z-eeeeeeee")
    assert [v.version for v in store.list_versions("tls")] == [_V1, "20261208T030000Z-eeeeeeee"]


def test_rollback_is_refused_while_a_gather_holds_the_lease(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "gatherer", 600.0)
    assert admin.rollback(store, "tls") == 1
    assert "a gather holds tls's lease (gatherer" in capsys.readouterr().err
    assert store._control.resolve_current("tls") == _V2
    # --force moves the pointer and leaves the lease with its holder.
    assert admin.rollback(store, "tls", force=True) == 0
    assert store._control.resolve_current("tls") == _V1
    assert store._control.lease_holder("tls") == "gatherer"


def test_a_gather_cannot_start_during_a_rollback(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _writable(tmp_path)
    real = store.set_current_version
    seen: List[bool] = []

    def flip(corpus: str, version: str, expect: Optional[str]) -> bool:
        seen.append(store.acquire_lease(corpus, "gatherer", 600.0))
        return real(corpus, version, expect)

    monkeypatch.setattr(store, "set_current_version", flip)
    assert admin.rollback(store, "tls") == 0
    assert seen == [False]


def test_a_publish_racing_a_rollback_has_one_winner(
    tmp_path: Path, isolated_home: Path
) -> None:
    store = _writable(tmp_path)
    control = store._control
    # A publish that read the pointer before the rollback loses its flip.
    before = control.pointer_record("tls")
    assert before is not None
    assert store.set_current_version("tls", _V1, _V2)
    assert control.set_current("tls", "20261208T030000Z-eeeeeeee", expect=before[1]) is False
    # A rollback that read the pointer before a publish changes nothing.
    store.publish("tls", _workspace(tmp_path, "three"), version="20261208T030000Z-eeeeeeee")
    assert store.set_current_version("tls", _V1, _V2) is False
    assert control.resolve_current("tls") == "20261208T030000Z-eeeeeeee"


def test_rollback_on_the_local_backend(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (Path(get_cache_dir()) / "tls" / "files").mkdir(parents=True)
    assert admin.rollback(LocalCorpusStore(), "tls") == 1
    assert "keeps one version" in capsys.readouterr().err


def test_unlock_releases_the_lease_and_the_slot(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.store.corpus import LeaseLost

    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "host-a:1:x", 600.0)
    assert store.acquire_gather_slot("host-a:1:x:tls", "tls", 600.0, 3)
    assert admin.unlock(store, "tls", yes=True) == 0
    out = capsys.readouterr().out
    assert "gather lease held by host-a:1:x since" in out
    assert "gather slot host-a:1:x:tls" in out
    assert store._control.lease_holder("tls") is None
    assert store.gather_slots() == {}
    # The holder, if it was alive after all, finds its lease gone.
    assert store.renew_lease("tls", "host-a:1:x", 600.0) is False
    with pytest.raises(LeaseLost):
        store.publish("tls", _workspace(tmp_path, "late"), lease_owner="host-a:1:x")
    assert store.acquire_lease("tls", "host-b", 600.0)
    assert admin.unlock(store, "quic", yes=True) == 1
    assert "quic has no gather lease" in capsys.readouterr().err
    # A shared mirror's lease, under `fleet/singletons/`.
    assert store.acquire_lease("_rfc", "host-a:1:x", 600.0)
    assert admin.unlock(store, "_rfc", yes=True) == 0
    assert store._control.lease_holder("_rfc") is None


def test_unlock_refuses_a_lease_that_changed_while_asking(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "host-a", 600.0)

    def renewed(question: str, yes: bool) -> None:
        assert store.renew_lease("tls", "host-a", 900.0)

    monkeypatch.setattr(admin, "_confirm", renewed)
    assert admin.unlock(store, "tls") == 1
    assert "changed since it was read" in capsys.readouterr().err
    assert store._control.lease_holder("tls") == "host-a"


def _lose_the_reply(monkeypatch: pytest.MonkeyPatch, store: CloudCorpusStore, suffix: str) -> None:
    """Apply each conditional write to a key ending in `suffix`, then report it
    refused: what botocore's retry of a write whose reply timed out sees."""
    kv = store._control._kv
    put = kv.put

    def lossy(key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        token = put(key, value, expect=expect)
        return None if key.endswith(suffix) and expect is not ANY else token

    monkeypatch.setattr(kv, "put", lossy)


def test_a_rollback_whose_reply_was_lost_still_reports_the_move(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _writable(tmp_path)
    _lose_the_reply(monkeypatch, store, "/pointer")
    assert admin.rollback(store, "tls") == 0
    assert f"tls: {_V1} is current (was {_V2})" in capsys.readouterr().out
    assert store._control.resolve_current("tls") == _V1


def test_an_unlock_whose_reply_was_lost_still_releases_the_slot(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "host-a:1:x", 600.0)
    assert store.acquire_gather_slot("host-a:1:x:tls", "tls", 600.0, 3)
    _lose_the_reply(monkeypatch, store, "/lease")
    assert admin.unlock(store, "tls", yes=True) == 0
    assert "lease released" in capsys.readouterr().out
    assert store._control.lease_holder("tls") is None
    assert store.gather_slots() == {}


def test_unlock_and_rm_ask_first(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "host-a", 600.0)

    class _Stdin:
        def __init__(self, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    # Not a terminal and no --yes: refused, untouched.
    monkeypatch.setattr(admin.sys, "stdin", _Stdin(False))
    assert admin.unlock(store, "tls") == 1
    assert admin.remove(store, "quic") == 1
    assert "pass --yes" in capsys.readouterr().err
    assert store._control.lease_holder("tls") == "host-a"
    assert "quic" in store.stored_corpora()
    # A terminal: the answer decides.
    monkeypatch.setattr(admin.sys, "stdin", _Stdin(True))
    answers = iter(["n", "", "y", "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert admin.unlock(store, "tls") == 1
    assert admin.remove(store, "quic") == 1
    assert store._control.lease_holder("tls") == "host-a"
    assert admin.unlock(store, "tls") == 0
    assert admin.remove(store, "quic") == 0
    assert store._control.lease_holder("tls") is None
    assert "quic" not in store.stored_corpora()


def test_unlock_on_the_local_backend(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (Path(get_cache_dir()) / "tls" / "files").mkdir(parents=True)
    assert admin.unlock(LocalCorpusStore(), "tls", yes=True) == 1
    assert "file lock" in capsys.readouterr().err


def test_rm_deletes_everything_stored_for_one_corpus(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.corpus import routing

    store = _writable(tmp_path)
    kv, blobs = store._kv, store._blobs
    assert admin.remove(store, "tls", yes=True) == 0
    out = capsys.readouterr().out
    assert "2 version(s) stored" in out
    assert "older than the --months window can't be fetched again" in out
    assert store.stored_corpora() == ["quic"]
    assert kv.list_children("corpora/tls/") == []
    assert blobs.list_prefix("corpora/tls/") == []
    assert store.resolve_current("tls") is None and store.list_corpora() == ["quic"]
    assert list(routing.read_fleet_table(kv)) == ["quic"]
    # The other corpus is untouched.
    assert store.resolve_current("quic") == "20261201T040000Z-cccccccc"
    assert len(kv.list_children("corpora/quic/")) == 5
    assert admin.remove(store, "tls", yes=True) == 1
    assert "nothing is stored for tls" in capsys.readouterr().err


def test_rm_refusals(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "gatherer", 600.0)
    assert admin.remove(store, "tls", yes=True) == 1
    assert "`ietf-llm unlock tls`" in capsys.readouterr().err
    assert store.resolve_current("tls") == _V2
    assert admin.remove(store, "_rfc", yes=True) == 1
    assert "shared mirror" in capsys.readouterr().err
    assert admin.remove(LocalCorpusStore(), "tls", yes=True) == 1
    assert "rm works on the cloud store" in capsys.readouterr().err


def test_rm_takes_over_a_lapsed_lease_and_holds_it_while_deleting(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _writable(tmp_path)
    assert store._control.acquire_lease("tls", "dead", 60.0, now=time.time() - 3600)
    real = store.remove_corpus
    seen: List[bool] = []

    def removing(corpus: str, owner: str) -> None:
        seen.append(store.acquire_lease(corpus, "gatherer", 600.0))
        real(corpus, owner)

    monkeypatch.setattr(store, "remove_corpus", removing)
    assert admin.remove(store, "tls", yes=True) == 0
    assert seen == [False]
    assert store.lease("tls") is None
    # A gather after rm is a first gather.
    assert store.acquire_lease("tls", "gatherer", 600.0)


def test_rm_renews_its_lease_while_deleting(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _writable(tmp_path)
    monkeypatch.setattr(admin, "ADMIN_LEASE_TTL", 0.2)
    real = store._blobs.delete_prefix
    live: List[bool] = []

    def slow(prefix: str) -> None:
        lease = store.lease("tls")
        live.append(lease is not None and lease.expires_at > time.time())
        time.sleep(0.15)
        real(prefix)

    monkeypatch.setattr(store._blobs, "delete_prefix", slow)
    assert admin.remove(store, "tls", yes=True) == 0
    # Two versions take longer than one TTL; the lease was live at each.
    assert live == [True, True]


def test_rm_stops_when_its_lease_is_taken(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _writable(tmp_path)
    real = store._blobs.delete_prefix

    def unlocked_meanwhile(prefix: str) -> None:
        real(prefix)
        lease = store.lease("tls")
        if lease is not None and lease.owner.endswith(":rm"):
            assert store.break_lease("tls", lease)
            assert store.acquire_lease("tls", "gatherer", 600.0)

    monkeypatch.setattr(store._blobs, "delete_prefix", unlocked_meanwhile)
    assert admin.remove(store, "tls", yes=True) == 1
    err = capsys.readouterr().err
    assert "rm stopped before deleting version" in err
    assert "a gather holds tls's lease (gatherer" in err
    # The gather keeps its lease, and the records rm hadn't reached are kept.
    assert store._control.lease_holder("tls") == "gatherer"
    assert store._control.get_gather_status("tls") is not None


def test_an_interrupted_rm_leaves_no_version_looking_complete(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _writable(tmp_path)
    real = store._blobs.delete_prefix

    def killed(prefix: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(store._blobs, "delete_prefix", killed)
    with pytest.raises(KeyboardInterrupt):
        admin.remove(store, "tls", yes=True)
    versions = store.list_versions("tls")
    assert [v.version for v in versions] == [_V1, _V2]
    assert not any(v.complete for v in versions)
    # Its lease was released, so rm can run again.
    monkeypatch.setattr(store._blobs, "delete_prefix", real)
    assert admin.remove(store, "tls", yes=True) == 0


def test_refusals_name_what_holds_the_lease(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    assert store.acquire_lease("tls", "host-a:1:rm", 600.0)
    assert admin.rollback(store, "tls") == 1
    assert "an rm holds tls's lease (host-a:1:rm" in capsys.readouterr().err
    assert store.acquire_lease("quic", "host-a:1:rollback", 600.0)
    assert admin.remove(store, "quic", yes=True) == 1
    assert "a rollback holds quic's lease (host-a:1:rollback" in capsys.readouterr().err


def test_rollback_when_the_current_version_is_gone(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    v3 = "20261208T030000Z-eeeeeeee"
    store.publish("tls", _workspace(tmp_path, "three"), version=v3)
    store._blobs.delete_prefix(f"corpora/tls/versions/{v3}/")
    # Without --to: the newest complete version that isn't the broken one.
    assert admin.rollback(store, "tls") == 0
    assert store._control.resolve_current("tls") == _V2
    assert f"tls: {_V2} is current (was {v3})" in capsys.readouterr().out
    # With --to, from a pointer whose version has only its files left.
    store.publish("tls", _workspace(tmp_path, "four"), version="20261209T030000Z-ffffffff")
    store._blobs.delete("corpora/tls/versions/20261209T030000Z-ffffffff/manifest.json")
    assert admin.rollback(store, "tls", _V2) == 0
    assert store._control.resolve_current("tls") == _V2


def test_rollback_never_moves_forward_on_its_own(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    assert admin.rollback(store, "tls") == 0
    # Rolled back from v2 to v1, then v1's manifest is lost: v2 is the only
    # complete version, and the one the operator moved away from.
    store._blobs.delete(f"corpora/tls/versions/{_V1}/manifest.json")
    capsys.readouterr()
    assert admin.rollback(store, "tls") == 1
    err = capsys.readouterr().err
    assert f"no complete version older than {_V1} is stored (complete: {_V2})" in err
    assert "--to VERSION" in err
    assert store._control.resolve_current("tls") == _V1
    assert admin.rollback(store, "tls", _V2) == 0
    assert store._control.resolve_current("tls") == _V2


def test_rollback_with_no_pointer(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _writable(tmp_path)
    store._control.delete_pointer("tls")
    store._cache_version("tls", None)
    assert admin.rollback(store, "tls") == 0
    assert store._control.resolve_current("tls") == _V2
    assert f"tls: {_V2} is current (was no pointer)" in capsys.readouterr().out
    store._control.delete_pointer("tls")
    store._cache_version("tls", None)
    assert admin.rollback(store, "tls", _V1) == 0
    assert store._control.resolve_current("tls") == _V1
    # Nothing complete to point at.
    store._control.delete_pointer("quic")
    store._cache_version("quic", None)
    store._blobs.delete("corpora/quic/versions/20261201T040000Z-cccccccc/manifest.json")
    assert admin.rollback(store, "quic") == 1
    assert "no complete version of quic is stored" in capsys.readouterr().err


def test_an_access_stamp_after_rm_leaves_no_corpus(cloud_replica: Path) -> None:
    """The race: a replica that still had the corpus cached reads it after `rm`."""
    store = store_corpus.get_corpus_store()
    assert isinstance(store, CloudCorpusStore)
    store.publish("a", _workspace(cloud_replica.parent, "a"))
    store.publish("b", _workspace(cloud_replica.parent, "b"))
    assert admin.remove(store, "a", yes=True) == 0
    store.record_access("a")
    assert store.last_accessed("a") is None
    # A stamp written between that pointer check and the write is not a corpus.
    store._control.set_access("a", "2026-12-08T00:00:00Z")
    assert store.stored_corpora() == ["b"]
    assert [c["corpus"] for c in admin.store_status(store)["corpora"]] == ["b"]
    assert store.list_corpora() == ["b"]


def test_rm_deletes_a_stray_access_stamp(
    cloud_replica: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One written before `record_access` checked for a pointer."""
    store = store_corpus.get_corpus_store()
    assert isinstance(store, CloudCorpusStore)
    store.publish("b", _workspace(cloud_replica.parent, "b"))
    store._control.set_access("a", "2026-12-08T00:00:00Z")
    assert admin.remove(store, "a") == 0
    assert "removed a stray access stamp" in capsys.readouterr().out
    assert store._control.get_access("a") is None
    assert admin.remove(store, "a", yes=True) == 1
    assert "nothing is stored for a" in capsys.readouterr().err
    # A corpus with more than its stamp is never touched this way.
    assert store.delete_stray_access("b") is False
    assert store.resolve_current("b") is not None


# --- reaping pointerless corpora (`--all`) -----------------------------------

_HOUR, _DAY = 3600.0, 86400.0


def _orphan(store: CloudCorpusStore, name: str, age: float, lease_at: float, ttl: float = _HOUR) -> str:
    """Leave `name` as a first gather that failed after uploading: a version
    `age` seconds old, a status record and a lease taken `lease_at` seconds ago."""
    stamp = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    version = f"{stamp}-dddddddd"
    store._blobs.put(f"corpora/{name}/versions/{version}/files/a.md", b"half")
    store._control.set_gather_status(name, json.dumps({"corpus": name, "state": "failed"}))
    assert store._control.acquire_lease(name, "host-b", ttl, now=time.time() - lease_at)
    return version


def _reap(store: CloudCorpusStore) -> List[str]:
    return admin.reap_pointerless(store, Verbosity.QUIET)


def test_reap_deletes_an_idle_pointerless_corpus(tmp_path: Path, isolated_home: Path) -> None:
    store = _writable(tmp_path)
    kv = store._kv
    assert kv is not None
    _orphan(store, "dead", 2 * _DAY, 2 * _DAY)
    assert store.acquire_gather_slot("host-a:tls", "tls", 600.0, 3)
    kv.put("fleet/gather-cache/github-users.json", b"{}")
    before = {n: kv.list_children(f"corpora/{n}/") for n in ("tls", "quic")}
    assert _reap(store) == ["dead"]
    assert "dead" not in store.stored_corpora()
    assert kv.list_children("corpora/dead/") == []
    assert store._blobs.list_prefix("corpora/dead/") == []
    # Published corpora and the fleet keys are untouched.
    assert {n: kv.list_children(f"corpora/{n}/") for n in ("tls", "quic")} == before
    assert store.resolve_current("tls") == _V2
    assert "host-a:tls" in store.gather_slots()
    assert kv.get("fleet/gather-cache/github-users.json") is not None
    assert _reap(store) == []


@pytest.mark.parametrize(
    ("age", "lease_at", "ttl"),
    [
        pytest.param(2 * _HOUR, 2 * _DAY, _HOUR, id="young-version"),
        pytest.param(2 * _DAY, 2 * _HOUR, _HOUR, id="lease-lapsed-recently"),
        pytest.param(2 * _DAY, 2 * _DAY, 3 * _DAY, id="lease-live"),
        pytest.param(2 * _DAY, 60.0, _HOUR, id="first-gather-uploading"),
    ],
)
def test_reap_keeps_a_pointerless_corpus_until_it_is_idle(
    tmp_path: Path, isolated_home: Path, age: float, lease_at: float, ttl: float
) -> None:
    store = _writable(tmp_path)
    version = _orphan(store, "dead", age, lease_at, ttl)
    lease = store.lease("dead")
    assert _reap(store) == []
    assert [v.version for v in store.list_versions("dead")] == [version]
    assert store.lease("dead") == lease


@pytest.mark.parametrize("listed", [True, False])
def test_reap_never_touches_a_corpus_with_a_pointer(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    store = _writable(tmp_path)
    kv, blobs = store._kv, store._blobs
    assert isinstance(kv, _Kv) and isinstance(blobs, _Blobs)
    # Old versions and a lapsed lease, but the pointer names a version that is
    # no longer stored.
    _orphan(store, "dangling", 2 * _DAY, 2 * _DAY)
    assert store._control.set_current("dangling", "20260101T000000Z-eeeeeeee")
    if not listed:
        # A corpora listing cached from before any of them had a pointer.
        monkeypatch.setattr(store, "list_corpora", lambda: [])
    kv.writes.clear()
    blobs.writes.clear()
    assert _reap(store) == []
    assert kv.writes == [] and blobs.writes == []
    assert store._control.resolve_current("dangling") == "20260101T000000Z-eeeeeeee"


def test_reap_keeps_a_corpus_published_between_scan_and_delete(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _writable(tmp_path)
    version = _orphan(store, "dead", 2 * _DAY, 2 * _DAY)
    real = store.acquire_lease

    def published_first(corpus: str, owner: str, ttl: float) -> bool:
        # A gather took the lease, published and released it after the scan.
        assert store._control.set_current(corpus, version)
        return real(corpus, owner, ttl)

    monkeypatch.setattr(store, "acquire_lease", published_first)
    assert _reap(store) == []
    assert store._control.resolve_current("dead") == version
    assert [v.version for v in store.list_versions("dead")] == [version]
    # The reaper's lease is released, so the next gather can take it.
    assert store._control.lease_holder("dead") is None


def test_reap_keeps_a_pointerless_corpus_with_a_complete_version(
    tmp_path: Path, isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A kill between the manifest write and the flip, or a restore that lost
    # the pointer: the operator decides.
    store = _writable(tmp_path)
    version = _orphan(store, "dead", 2 * _DAY, 2 * _DAY)
    store._blobs.put(f"corpora/dead/versions/{version}/manifest.json", b"{}")
    assert admin.reap_pointerless(store, Verbosity.STATUS) == []
    assert [v.version for v in store.list_versions("dead")] == [version]
    err = capsys.readouterr().err
    assert "`ietf-llm rollback dead`" in err and "`ietf-llm rm dead`" in err
    assert store._control.lease_holder("dead") is None


def test_reap_after_a_restore_that_lost_every_pointer(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No pointers, so `--all` takes the empty-store path; its housekeeping
    # still reaps, and must leave every complete version alone.
    from ietf_llm.cli import list as cli_list

    store = _writable(tmp_path)
    for name in ("tls", "quic"):
        store._control.delete_pointer(name)
    before = {n: store.list_versions(n) for n in ("tls", "quic")}
    for name in ("ensure_rfc_index", "ensure_rfc_corpus", "ensure_catalog_index",
                 "ensure_groups_index", "ensure_attendance_index", "sync_if_pristine"):
        monkeypatch.setattr(cli_main, name, lambda *a, **k: None)
    monkeypatch.setattr(cli_main, "get_corpus_store", lambda: store)
    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: store)
    reaped: List[List[str]] = []
    real = admin.reap_pointerless
    monkeypatch.setattr(
        cli_main, "reap_pointerless", lambda s, v: reaped.append(real(s, v)) or []
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all", "--quiet"])
    with pytest.raises(SystemExit):
        cli_main.main()
    assert reaped == [[]]
    assert {n: store.list_versions(n) for n in ("tls", "quic")} == before


@pytest.mark.parametrize("complete", [True, False])
def test_reap_racing_a_forced_rollback_loses_nothing(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], complete: bool,
) -> None:
    # `rollback --force` takes no lease, so it can land after the re-check.
    store = _writable(tmp_path)
    version = _orphan(store, "dead", 2 * _DAY, 2 * _DAY)
    if complete:
        store._blobs.put(f"corpora/dead/versions/{version}/manifest.json", b"{}")
    real = store.remove_corpus
    rolled: List[int] = []

    def rolled_back_first(corpus: str, owner: str) -> None:
        rolled.append(admin.rollback(store, corpus, force=True))
        real(corpus, owner)

    monkeypatch.setattr(store, "remove_corpus", rolled_back_first)
    if complete:
        # Never reaches the delete, so the rollback can't be wiped out.
        assert _reap(store) == [] and rolled == []
        assert [v.version for v in store.list_versions("dead")] == [version]
    else:
        # Nothing complete to roll back to, so nothing to lose.
        assert _reap(store) == ["dead"] and rolled == [1]
        assert "no complete version" in capsys.readouterr().err


def test_reap_skips_the_local_backend(isolated_home: Path) -> None:
    (Path(get_cache_dir()) / "tls" / "files").mkdir(parents=True)
    assert admin.reap_pointerless(LocalCorpusStore(), Verbosity.QUIET) == []


def test_write_commands_parse() -> None:
    cmd = parse_command(["rollback", "tls", "--to", "v1", "--force"])
    assert cmd.admin is not None
    assert (cmd.admin.corpus, cmd.admin.to, cmd.admin.force) == ("tls", "v1", True)
    cmd = parse_command(["unlock", "tls", "-y"])
    assert cmd.admin is not None and cmd.admin.yes
    cmd = parse_command(["rm", "--yes", "tls"])
    assert cmd.admin is not None and (cmd.admin.corpus, cmd.admin.yes) == ("tls", True)
    assert parse_command(["gather", "rm"]).corpora == ("rm",)

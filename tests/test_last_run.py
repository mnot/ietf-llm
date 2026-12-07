"""The `--all` sweep record (issue #537): written by the sweep at the end of each
run, read back by the serve side as a dead-man's switch on /metrics and /health.

The end-to-end tests drive the real `ietf-llm --all` and read the record back
through the HTTP endpoints, on both backends; the cloud one runs over an
in-memory control plane installed as the process's store."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ietf_llm import mcp
from ietf_llm.cli import main as cli_main
from ietf_llm.gather import sequencer
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.last_run import LOCAL_FILE, SweepTally
from ietf_llm.paths import get_cache_dir
from ietf_llm.store import cloud as store_cloud
from ietf_llm.store import corpus as store_corpus
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore, _clear_resolve_cache
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store
from ietf_llm.store.kv import ANY, InMemoryKvStore


class _FakeServer:
    def streamable_http_app(self, **_kwargs: Any) -> Any:
        return Starlette(routes=[])


def _reset_memo() -> None:
    with store_corpus._CLOUD_STORE_LOCK:
        store_corpus._CLOUD_STORE.clear()
    _clear_resolve_cache()


@pytest.fixture(params=["local", "cloud"])
def backend(
    request: pytest.FixtureRequest, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    """The process's store: the local cache, or a cloud store over an in-memory
    control plane, installed where `get_corpus_store` memoizes it so every
    module reaches it without patching names."""
    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    monkeypatch.delenv("IETF_LLM_STORE_URL", raising=False)
    if request.param == "cloud":
        scratch = isolated_home / "scratch"
        monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
        monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://in-memory")
        monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(scratch))
        _reset_memo()
        store = CloudCorpusStore(
            KvControlPlane(InMemoryKvStore()),
            FileBlobStore(str(isolated_home / "bucket")),
            str(scratch),
        )
        with store_corpus._CLOUD_STORE_LOCK:
            store_corpus._CLOUD_STORE[store_cloud.store_config_key()] = store
    mcp.serve._reset_sweep_cache()
    yield request.param
    _reset_memo()
    mcp.serve._reset_sweep_cache()


def _add_corpus(isolated_home: Path, backend: str, name: str) -> None:
    if backend == "local":
        os.makedirs(os.path.join(get_cache_dir(), name, "files"), exist_ok=True)
        return
    ws = isolated_home / "ws" / name
    (ws / "files").mkdir(parents=True, exist_ok=True)
    (ws / "files" / "charter.txt").write_text("hi")
    get_corpus_store().publish(name, str(ws))


def _quiet_housekeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "ensure_rfc_index", "ensure_rfc_corpus", "ensure_catalog_index",
        "ensure_groups_index", "sync_if_pristine",
    ):
        monkeypatch.setattr(cli_main, name, lambda *a, **k: None)


def _sweep(
    monkeypatch: pytest.MonkeyPatch, verdicts: Dict[str, GatherOutcome], argv: List[str]
) -> int:
    """Run `ietf-llm --all` with preflight answering from `verdicts` (a corpus
    not named proceeds) and every gather that proceeds succeeding."""

    def preflight(args: argparse.Namespace, _v: Any, *, gathered_at: Any = None) -> Any:
        return sequencer.Preflight(verdicts.get(args.wg), {}, False, True)

    def gather_one(args: argparse.Namespace, _v: Any, **_kw: Any) -> GatherOutcome:
        files = Path(get_cache_dir()) / args.wg / "files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "charter.txt").write_text("gathered")
        return GatherOutcome.GATHERED

    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(cli_main, "preflight", preflight)
    monkeypatch.setattr(cli_main, "_gather_one", gather_one)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all", *argv])
    try:
        cli_main.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _gauge(body: str, name: str) -> Optional[int]:
    for line in body.splitlines():
        if line.startswith(f"{name} "):
            return int(line.split()[1])
    return None


def test_a_sweep_is_recorded_and_served(
    backend: str, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("aa", "bb", "cc", "dd"):
        _add_corpus(isolated_home, backend, name)
    # Another gatherer holds `aa` for the whole sweep.
    assert get_corpus_store().acquire_lease("aa", "other-host:1:abcd", 1000.0)
    try:
        code = _sweep(
            monkeypatch,
            {"cc": GatherOutcome.SKIPPED, "dd": GatherOutcome.UNUSABLE},
            [],
        )
    finally:
        get_corpus_store().release_lease("aa", "other-host:1:abcd")
    assert code == 1  # dd failed; aa being busy is not a failure

    record = get_corpus_store().last_run()
    assert record is not None
    assert record["busy_corpora"] == ["aa"] and record["busy"] == 1
    assert record["failed_corpora"] == ["dd"] and record["failed"] == 1
    assert (record["gathered"], record["fresh"], record["retired"]) == (1, 1, 0)
    assert record["started_at"] <= record["ended_at"]
    assert record["host"] and record["version"]

    client = TestClient(mcp.serve._http_app(_FakeServer()))
    body = client.get("/metrics").text
    age = _gauge(body, "ietf_llm_fleet_last_run_age_seconds")
    assert age is not None and 0 <= age < 60
    assert _gauge(body, "ietf_llm_fleet_last_run_failed") == 1
    assert _gauge(body, "ietf_llm_fleet_last_run_busy") == 1

    health = client.get("/health").json()
    assert health["last_run"]["busy_corpora"] == ["aa"]
    assert health["last_run"]["failed_corpora"] == ["dd"]
    assert "host" not in health["last_run"]


def test_no_record_leaves_the_gauges_out(backend: str) -> None:
    client = TestClient(mcp.serve._http_app(_FakeServer()))
    assert "ietf_llm_fleet_last_run" not in client.get("/metrics").text
    assert client.get("/health").json()["last_run"] is None


@pytest.mark.parametrize(
    ("corpora", "argv", "code", "retired"),
    [
        pytest.param([], [], 1, 0, id="empty-store"),
        pytest.param(["aa", "bb"], ["--used-within", "30"], 0, 2, id="all-retired"),
    ],
)
def test_an_idle_sweep_is_recorded(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    corpora: List[str], argv: List[str], code: int, retired: int,
) -> None:
    # A sweep with nothing to gather still ran: the switch must not fire.
    for name in corpora:
        _add_corpus(isolated_home, "local", name)
    monkeypatch.setattr(cli_main.cli_list, "filter_recently_used", lambda names, days: [])
    assert _sweep(monkeypatch, {}, argv) == code
    record = LocalCorpusStore().last_run()
    assert record is not None
    assert record["retired"] == retired
    assert record["gathered"] == record["busy"] == record["failed"] == 0


def test_a_refused_record_write_keeps_the_exit_status(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_corpus(isolated_home, "local", "aa")

    def refuse(_self: Any, _run: Any) -> None:
        raise PermissionError("AccessDenied on fleet/last-run")

    monkeypatch.setattr(LocalCorpusStore, "record_last_run", refuse)
    assert _sweep(monkeypatch, {}, []) == 0
    assert "could not record the sweep" in capsys.readouterr().err


def test_a_named_gather_writes_no_record(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(
        cli_main, "preflight",
        lambda args, _v, *, gathered_at=None: sequencer.Preflight(
            GatherOutcome.SKIPPED, {}, False, True
        ),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "aa"])
    cli_main.main()
    assert not os.path.exists(os.path.join(get_cache_dir(), LOCAL_FILE))


# --- the record's compare-and-swap --------------------------------------------


def _run(ended_at: str) -> Dict[str, Any]:
    return {**SweepTally().finish(), "ended_at": ended_at}


def test_an_earlier_sweep_never_replaces_a_later_one() -> None:
    cp = KvControlPlane(InMemoryKvStore())
    assert cp.set_last_run(_run("2026-12-07T03:00:00Z"))
    assert not cp.set_last_run(_run("2026-12-07T02:00:00Z"))
    record = cp.get_last_run()
    assert record is not None and record["ended_at"] == "2026-12-07T03:00:00Z"
    assert cp.set_last_run(_run("2026-12-07T04:00:00Z"))


class _Interloper(InMemoryKvStore):
    """Lands `other` on the key just before the first conditional write, as a
    sweep on another host finishing at the same moment would."""

    def __init__(self, other: Dict[str, Any]) -> None:
        super().__init__()
        self.other: Optional[Dict[str, Any]] = other

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        if self.other is not None and expect is not ANY:
            other, self.other = self.other, None
            super().put(key, json.dumps(other).encode())
        return super().put(key, value, expect=expect)


@pytest.mark.parametrize(
    ("theirs", "winner"),
    [
        pytest.param("2026-12-07T05:00:00Z", "2026-12-07T05:00:00Z", id="theirs-later"),
        pytest.param("2026-12-07T01:00:00Z", "2026-12-07T04:00:00Z", id="ours-later"),
    ],
)
def test_a_lost_race_keeps_the_later_finisher(theirs: str, winner: str) -> None:
    cp = KvControlPlane(_Interloper(_run(theirs)))
    cp.set_last_run(_run("2026-12-07T04:00:00Z"))
    record = cp.get_last_run()
    assert record is not None and record["ended_at"] == winner


def test_an_unreadable_record_is_replaced() -> None:
    kv = InMemoryKvStore()
    kv.put("fleet/last-run", b"not json")
    cp = KvControlPlane(kv)
    assert cp.get_last_run() is None
    assert cp.set_last_run(_run("2026-12-07T04:00:00Z"))


def test_the_local_record_keeps_the_later_finisher(isolated_home: Path) -> None:
    store = LocalCorpusStore()
    store.record_last_run(_run("2026-12-07T03:00:00Z"))
    store.record_last_run(_run("2026-12-07T02:00:00Z"))
    record = store.last_run()
    assert record is not None and record["ended_at"] == "2026-12-07T03:00:00Z"

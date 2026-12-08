"""Feature 6 capstone: an in-session gather publishes to the cloud backend, and
the published version is then served by the read path — gather to read, end to
end, over an S3-compatible object store (moto in-process)."""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from ietf_llm.gather import sequencer as main_mod
from ietf_llm import config, corpus
from ietf_llm.mcp import corpus as mcp_corpus
from ietf_llm.gather import lifecycle
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.gather import runner as gather_runner
from ietf_llm.store.corpus import get_corpus_store
from ietf_llm.paths import get_cache_dir
from ietf_llm.store.kv_s3 import S3KvStore

# These tests stub `run_gather` / the stages, which only works in-process.
pytestmark = pytest.mark.usefixtures("gather_in_process")


def _wait_done(corpus: str, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = gather_runner.read_status(corpus)
        if status and status.get("state") in ("done", "failed"):
            assert status["state"] == "done", status
            return
        time.sleep(0.01)
    raise AssertionError(f"gather for {corpus} did not finish in {timeout}s")

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
)


@pytest.fixture(autouse=True)
def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)


def test_cloud_gather_publishes_and_serves(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub the pipeline: write a files/ tree into the local cache (the gather's
    # natural output, which on a cloud node is ephemeral scratch), report
    # success. The worker then publishes that tree to the cloud backend.
    def _fake_run_gather(argv: list[str], _verbosity: object, progress: object = None, note_fn: object = None) -> GatherOutcome:
        corpus = argv[0]
        digests = Path(get_cache_dir()) / corpus / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\nbody\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", _fake_run_gather)

    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    _wait_done("tls")

    # A fresh store (same config) resolves the published version and
    # materialises its files for the read path.
    store = get_corpus_store()
    assert store.resolve_current("tls") is not None
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "# Overview\nbody\n"


def test_listing_classification_degrades_then_reads_through_seam(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """`kind_status` / `describe` (the `list_corpora` classification) must go
    through the CorpusStore seam: never create a junk local cache dir and never
    download a corpus's blobs just to classify it. A corpus not yet staged on
    this replica degrades to the config-only path; once a real read stages it,
    classification reads `group.md` from the staged tree."""
    base = isolated_home / "store"
    # Publish a group corpus straight to the cloud store: a files/group.md
    # carrying a name and status.
    workspace = isolated_home / "ws"
    (workspace / "files").mkdir(parents=True)
    (workspace / "files" / "group.md").write_text(
        "# tls\n**Name:** Transport Layer Security\n**Status:** active\n"
    )
    store = get_corpus_store()
    store.publish("tls", str(workspace))

    # Before any read materialises tls, classification has nothing to go on
    # (no staged group.md, no config): `unknown`, not a claim that it is
    # ad hoc. It must not download blobs or create a dir either.
    assert corpus.kind_status("tls") == ("unknown", "")
    assert corpus.describe("tls") == ""
    assert not (Path(get_cache_dir()) / "tls" / "files").exists()
    assert not (base / "scratch" / "tls").exists()

    # A real read stages the version onto scratch (the seam materialises here).
    assert get_corpus_store().local_cache_dir("tls") is not None

    # Now the same classification reads group.md through the staged tree.
    assert corpus.kind_status("tls") == ("group", "active")
    assert corpus.describe("tls") == "Transport Layer Security"
    # Still no junk dir under the local cache root — the seam owns scratch.
    assert not (Path(get_cache_dir()) / "tls" / "files").exists()


def test_list_corpora_does_not_call_a_cold_group_ad_hoc(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """A replica that has not staged a corpus yet cannot tell a chartered group
    from an ad-hoc corpus; the listing must say so rather than label every
    group "ad-hoc corpus, not a chartered group" until something reads it."""
    workspace = isolated_home / "ws"
    (workspace / "files").mkdir(parents=True)
    (workspace / "files" / "group.md").write_text(
        "# tls\n**Name:** Transport Layer Security\n**Status:** active\n"
    )
    get_corpus_store().publish("tls", str(workspace))

    def _row() -> str:
        out = mcp_corpus.tool_list_corpora()
        return next(ln for ln in out.splitlines() if ln.startswith("tls"))

    cold = _row()
    assert "ad-hoc" not in cold
    assert "not a chartered group" not in cold
    assert "unknown" in cold
    assert not (isolated_home / "store" / "scratch" / "tls").exists()

    assert get_corpus_store().local_cache_dir("tls") is not None
    warm = _row()
    assert "group · active" in warm
    assert "Transport Layer Security" in warm


def _publish_group(isolated_home: Path, name: str) -> None:
    workspace = isolated_home / f"ws-{name}"
    (workspace / "files").mkdir(parents=True)
    (workspace / "files" / "group.md").write_text(
        f"# {name}\n**Name:** Some Group\n**Status:** active\n"
    )
    get_corpus_store().publish(name, str(workspace))


def test_cold_group_with_its_real_gather_config_is_unknown(
    cloud_replica: Path, isolated_home: Path
) -> None:
    """A group gather persists config (months, github, ...) that is shared via
    the control plane, so a replica that has not staged the corpus sees a
    non-empty config. That must not read as ad hoc."""
    _publish_group(isolated_home, "aipref")
    config.save(
        "aipref",
        "gather",
        {
            "months": 24,
            "github": ["ietf-wg-aipref/drafts"],
            "add_mentioned_drafts": True,
            "github_discovered": ["ietf-wg-aipref/drafts"],
        },
    )
    assert corpus.kind_status("aipref") == ("unknown", "")
    assert corpus.describe("aipref") == ""
    assert not (isolated_home / "store" / "scratch" / "aipref").exists()


@pytest.mark.parametrize(
    ("cfg", "kind"),
    [
        ({"author": "someone@example.com", "months": 12}, "custom"),
        ({"new_drafts": True, "months": 6}, "custom"),
        ({"mailing_list": ["last-call@ietf.org"], "months": 12}, "list"),
    ],
)
def test_cold_corpus_is_classified_only_when_config_proves_it(
    cloud_replica: Path, isolated_home: Path, cfg: dict[str, object], kind: str
) -> None:
    _publish_group(isolated_home, "x")
    config.save("x", "gather", cfg)
    assert corpus.kind_status("x") == (kind, "")


def test_all_statuses_includes_control_plane_on_cloud(cloud_replica: Path) -> None:
    # On the cloud backend, a no-corpus gather_status listing must see gathers
    # recorded in the control plane by other replicas, not only the corpora
    # cached on this host (which here is none).
    store = get_corpus_store()
    store.put_gather_status(
        "tls", {"corpus": "tls", "state": "running", "updated": "2026-06-06T00:00:00Z"}
    )
    store.put_gather_status(
        "quic", {"corpus": "quic", "state": "queued", "updated": "2026-06-06T00:01:00Z"}
    )
    corpora = {s.get("corpus") for s in gather_runner.all_statuses()}
    assert {"tls", "quic"} <= corpora


def test_fleet_slot_blocks_a_gather_until_released(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_INFLIGHT", "1")
    monkeypatch.setattr(lifecycle, "SLOT_POLL_S", 0.02)

    def _fake_run_gather(argv: list[str], _v: object, progress: object = None, note_fn: object = None) -> GatherOutcome:
        digests = Path(get_cache_dir()) / argv[0] / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("ok\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", _fake_run_gather)

    # Another host already holds the one fleet slot.
    store = get_corpus_store()
    assert store.acquire_gather_slot("other-host", "x", 1000.0, 1) is True

    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    # tls cannot get a slot, so it waits in `queued` (the worker is polling).
    deadline = time.time() + 2.0
    while time.time() < deadline:
        st = gather_runner.read_status("tls")
        if st and st.get("state") == "queued":
            break
        time.sleep(0.01)
    assert gather_runner.read_status("tls")["state"] == "queued"

    # Free the fleet slot; tls now acquires it, runs, and publishes.
    store.release_gather_slot("other-host")
    _wait_done("tls")
    assert get_corpus_store().resolve_current("tls") is not None


def _wait_state(corpus: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = gather_runner.read_status(corpus)
        if status and status.get("state") in ("done", "failed"):
            return status
        time.sleep(0.01)
    raise AssertionError(f"gather for {corpus} did not finish in {timeout}s")


def _imap_dir(corpus: str) -> Path:
    return Path(get_cache_dir()) / "imap-cache" / corpus / corpus


def test_cloud_gather_restores_the_mail_cache_on_a_fresh_container(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #260: the second gather runs on a host whose imap-cache is empty,
    # and must find the first gather's mail restored before any stage runs.
    monkeypatch.setenv("IETF_LLM_GATHER_MIN_INTERVAL", "0")  # re-gather at once
    seen: list[list[str]] = []

    def _fake_run_gather(argv: list[str], _verbosity: object, progress: object = None, note_fn: object = None) -> GatherOutcome:
        corpus = argv[0]
        mail = _imap_dir(corpus)
        if not seen:
            mail.mkdir(parents=True, exist_ok=True)
            for uid in (1, 2, 700):
                (mail / f"{uid}.eml").write_text(f"Message-Id: <{uid}@x>\n\nbody\n")
            (mail / ".uidvalidity").write_text("7")
        seen.append(sorted(p.name for p in mail.glob("*.eml")))
        digests = Path(get_cache_dir()) / corpus / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", _fake_run_gather)

    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_state("tls")["state"] == "done"
    shutil.rmtree(Path(get_cache_dir()) / "imap-cache")  # a fresh container

    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_state("tls")["state"] == "done"
    assert seen[1] == ["1.eml", "2.eml", "700.eml"]


def test_cloud_gather_fails_before_any_stage_when_stored_mail_cannot_be_fetched(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_GATHER_MIN_INTERVAL", "0")  # re-gather at once
    ran: list[str] = []

    def _fake_run_gather(argv: list[str], _verbosity: object, progress: object = None, note_fn: object = None) -> GatherOutcome:
        ran.append(argv[0])
        mail = _imap_dir(argv[0])
        mail.mkdir(parents=True, exist_ok=True)
        (mail / "1.eml").write_text("Message-Id: <1@x>\n\nbody\n")
        digests = Path(get_cache_dir()) / argv[0] / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", _fake_run_gather)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_state("tls")["state"] == "done"
    version = get_corpus_store().resolve_current("tls")
    shutil.rmtree(Path(get_cache_dir()) / "imap-cache")

    real_get = S3KvStore.get

    def _get(self: S3KvStore, key: str):  # type: ignore[no-untyped-def]
        if "gather-cache/imap/" in key and key.endswith(".tar.gz"):
            raise OSError("bucket unreachable")
        return real_get(self, key)

    monkeypatch.setattr(S3KvStore, "get", _get)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    status = _wait_state("tls")
    assert status["state"] == "failed"
    assert "GatherCacheRestoreError" in status["error"] and "'tls'" in status["error"]
    assert ran == ["tls"]  # the second gather never reached a stage
    assert get_corpus_store().resolve_current("tls") == version  # nothing published

# --- the CLI on the cloud backend (issue #258) ----------------------------


def _quiet_cli_housekeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.cli import main as cli_main

    for name in (
        "ensure_rfc_index",
        "ensure_rfc_corpus",
        "ensure_catalog_index",
        "ensure_groups_index", "ensure_attendance_index",
        "sync_if_pristine",
    ):
        monkeypatch.setattr(cli_main, name, lambda *a, **k: None)


def test_cli_gather_publishes_to_the_cloud_store(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ietf-llm <corpus>` with the cloud backend selected must publish what it
    gathered — before #258 it populated local scratch and stopped, leaving the
    bucket untouched — and record the gather fleet-visibly as the CLI's."""
    from ietf_llm.cli import main as cli_main
    from ietf_llm.gather.lifecycle import GatherOutcome

    _quiet_cli_housekeeping(monkeypatch)

    def _fake_gather_one(args: object, _v: object, **_kw: object) -> GatherOutcome:
        digests = Path(get_cache_dir()) / "tls" / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\nfrom the CLI\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", _fake_gather_one)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    cli_main.main()

    store = get_corpus_store()
    assert store.resolve_current("tls") is not None
    cache = store.local_cache_dir("tls")
    assert cache is not None
    assert (Path(cache) / "digests" / "index.md").read_text() == "# Overview\nfrom the CLI\n"
    status = store.get_gather_status("tls")
    assert status is not None
    assert status["state"] == "done" and status["driver"] == "cli"
    # Lease and slot were released: another gather can start at once.
    assert store.acquire_lease("tls", "someone-else", 10.0) is True


def test_cli_all_on_an_empty_real_cloud_store_runs_housekeeping(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh bucket has no corpora: `--all` still exits 1, and (the gate being
    the real cloud store's `holds_singletons`, over moto) runs the housekeeping
    that publishes the RFC, group, catalog and attendance data."""
    from ietf_llm.cli import main as cli_main

    ran: list[str] = []
    for name in (
        "ensure_rfc_index",
        "ensure_rfc_corpus",
        "ensure_catalog_index",
        "ensure_groups_index", "ensure_attendance_index",
        "sync_if_pristine",
    ):
        monkeypatch.setattr(cli_main, name, lambda *a, _n=name, **k: ran.append(_n))
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert len(ran) == 6


def test_cli_gather_refused_while_another_host_holds_the_lease(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.cli import main as cli_main

    _quiet_cli_housekeeping(monkeypatch)
    store = get_corpus_store()
    assert store.acquire_lease("tls", "other-host:1:abcd", 1000.0) is True
    monkeypatch.setattr(
        cli_main,
        "_gather_one",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not gather")),
    )
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 1
    assert store.resolve_current("tls") is None


def test_cli_gather_of_a_fresh_corpus_downloads_nothing(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep over a corpus that is not due must cost one small read: the
    debounce answers from the published version's own timestamp, before the
    workspace is seeded (which downloads the whole version)."""
    from ietf_llm.cli import main as cli_main

    _quiet_cli_housekeeping(monkeypatch)
    store = get_corpus_store()
    digests = Path(get_cache_dir()) / "tls" / "files" / "digests"
    digests.mkdir(parents=True, exist_ok=True)
    (digests / "index.md").write_text("# Overview\n")
    first = store.publish("tls", str(Path(get_cache_dir()) / "tls"))
    assert store.resolve_current("tls") == first

    def forbidden(*_a: object, **_k: object) -> object:
        raise AssertionError("a corpus that is not due must not be seeded")

    monkeypatch.setattr(type(store), "seed_workspace", forbidden)
    monkeypatch.setattr(cli_main, "_gather_one", forbidden)
    monkeypatch.setattr(main_mod, "_resolve_corpus_shape", lambda a, *r, **k: (False, True, a))
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    cli_main.main()
    assert store.resolve_current("tls") == first
    assert store.get_gather_status("tls") is None


def test_cli_clear_cache_wipes_the_stores_copy_of_the_mail_too(
    cloud_replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ietf-llm tls --clear-cache` on the cloud backend: the old mail is gone
    from this host and from the store, so neither this gather nor a later fresh
    container gets it back, and what the gather fetched afresh is what persists."""
    from ietf_llm.cli import main as cli_main
    from ietf_llm.gather.lifecycle import GatherOutcome
    from ietf_llm.store import cache_sync

    _quiet_cli_housekeeping(monkeypatch)

    def _gather_one(args: object, _v: object, **_kw: object) -> GatherOutcome:
        mail = _imap_dir("tls")
        mail.mkdir(parents=True, exist_ok=True)
        for uid in fresh_uids:
            (mail / f"{uid}.eml").write_text(f"Message-Id: <{uid}@x>\n\nbody\n")
        (mail / ".uidvalidity").write_text("7")
        digests = Path(get_cache_dir()) / "tls" / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", _gather_one)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls"])
    fresh_uids = (1, 2, 700)
    seen: list[list[str]] = []
    cli_main.main()  # the first gather: mail now stored

    kv = get_corpus_store()._kv  # type: ignore[attr-defined]
    assert any("gather-cache/imap/tls/" in key for key in _stored_keys(kv))

    def _gather_after_clear(args: object, _v: object, **_kw: object) -> GatherOutcome:
        mail = _imap_dir("tls")
        seen.append(sorted(p.name for p in mail.glob("*.eml")) if mail.exists() else [])
        assert not (Path(get_cache_dir()) / "tls" / "files" / "digests").exists()
        mail.mkdir(parents=True, exist_ok=True)
        (mail / "5.eml").write_text("Message-Id: <5@x>\n\nbody\n")
        (mail / ".uidvalidity").write_text("7")
        digests = Path(get_cache_dir()) / "tls" / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text("# Overview\n")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(cli_main, "_gather_one", _gather_after_clear)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "tls", "--clear-cache"])
    cli_main.main()
    assert seen[-1] == []  # nothing from before was restored

    shutil.rmtree(Path(get_cache_dir()) / "imap-cache")  # a fresh container
    assert cache_sync.hydrate(kv, "tls") == []
    assert sorted(p.name for p in _imap_dir("tls").glob("*.eml")) == ["5.eml"]


def _stored_keys(kv: object) -> list[str]:
    from ietf_llm.store.kv import KvStore

    assert isinstance(kv, KvStore)
    found: list[str] = []

    def walk(prefix: str) -> None:
        for name in kv.list_children(prefix):
            if kv.get(prefix + name) is not None:
                found.append(prefix + name)
            walk(f"{prefix}{name}/")

    walk("corpora/tls/")
    return found


def _publish_tree(corpus: str, root: Path) -> str:
    """Publish a minimal corpus tree straight to the cloud store."""
    (root / "files").mkdir(parents=True)
    (root / "files" / "group.md").write_text("# tls\n**Status:** active\n")
    return get_corpus_store().publish(corpus, str(root))


def test_start_on_a_fresh_replica_debounces_on_the_published_gather_time(
    cloud_replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #290: this replica has no local last-gathered sentinel, but the
    # published version is minutes old. The debounce must read the store, or it
    # admits the request and downloads the version only to find it fresh.
    version = _publish_tree("tls", isolated_home / "ws")
    assert not (Path(get_cache_dir()) / "tls").exists()

    def _unreachable(*_a: object, **_k: object) -> GatherOutcome:
        raise AssertionError("a fresh corpus must not be gathered")

    monkeypatch.setattr(main_mod, "run_gather", _unreachable)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result["started"] is False and result["reason"] == "fresh"
    assert get_corpus_store().resolve_current("tls") == version


def test_a_skipped_gather_publishes_nothing(
    cloud_replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #290: a pipeline that found nothing to do left the seeded workspace
    # untouched; publishing it would upload an identical version.
    version = _publish_tree("tls", isolated_home / "ws")
    monkeypatch.setattr(
        main_mod, "run_gather", lambda *a, **k: GatherOutcome.SKIPPED
    )

    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls", force=True))[
        "started"
    ]
    status = _wait_state("tls")
    assert status["state"] == "done"
    assert any("nothing published" in note for note in status["notes"])
    assert get_corpus_store().resolve_current("tls") == version
    assert len(get_corpus_store()._list_versions("tls")) == 1


def test_a_regather_on_the_same_host_downloads_nothing(
    cloud_replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #543: the workspace already is the version this host published, so
    # the next gather fetches none of it -- until another host publishes.
    from ietf_llm.log import Verbosity

    store = get_corpus_store()
    fetched: list[str] = []
    for name in ("get", "materialise_prefix"):
        real = getattr(store._blobs, name)  # type: ignore[attr-defined]

        def counting(key: str, *rest: object, _real: object = real) -> object:
            if "/versions/" in key:
                fetched.append(key)
            return _real(key, *rest)  # type: ignore[operator]

        monkeypatch.setattr(store._blobs, name, counting)  # type: ignore[attr-defined]

    def run(_progress: object, _note: object) -> GatherOutcome:
        digests = Path(get_cache_dir()) / "tls" / "files" / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        (digests / "index.md").write_text(f"# Overview {time.time_ns()}\n")
        return GatherOutcome.GATHERED

    def gather() -> None:
        lifecycle.gather_and_publish(
            store, "tls", run, spec={"corpus": "tls"}, verbosity=Verbosity.QUIET
        )

    def notes() -> list[str]:
        status = store.get_gather_status("tls")
        assert status is not None
        return [n for n in status.get("notes", []) if "workspace" in n]

    gather()
    published = store.resolve_current("tls")
    gather()
    assert fetched == []
    assert notes() == [
        f"workspace already holds published version {published}; seed skipped"
    ]

    elsewhere = _publish_tree("tls", isolated_home / "elsewhere")
    gather()
    assert fetched and all(f"/versions/{elsewhere}/" in key for key in fetched)
    assert notes() == [f"seeded workspace from published version {elsewhere}"]


# --- first gather seeds from the public seed store (issue #374) ------------


def _local_seed_store(
    path: Path, monkeypatch: pytest.MonkeyPatch, **kw: object
) -> str:
    """`test_seed_gather._store`, built on the local backend: the seed publisher
    refuses to run on cloud."""
    from test_seed_gather import _store

    with monkeypatch.context() as local:
        for var in _STORE_ENV:
            local.delenv(var, raising=False)
        return str(_store(path, **kw))


def _seed_store_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Publish an `httpbis` snapshot built with a remote embedding model (so the
    index is not usable by the default client), wipe it from the local cache,
    and point the client at it."""
    from test_seed_gather import _REMOTE

    seed_url = _local_seed_store(tmp_path / "seedhome", monkeypatch, model=_REMOTE)
    shutil.rmtree(Path(get_cache_dir()) / "httpbis")
    monkeypatch.setenv("IETF_LLM_SEED_URL", seed_url)


def _gather_seeding(corpus: str = "httpbis") -> GatherOutcome:
    """One CLI-style cloud gather whose pipeline is just the seed step."""
    from ietf_llm.log import Verbosity
    from test_seed_gather import _seed_args

    def run(progress: object, note: object) -> GatherOutcome:
        main_mod._maybe_seed(_seed_args(corpus), True, Verbosity.QUIET, note)  # type: ignore[arg-type]
        return GatherOutcome.GATHERED

    return lifecycle.gather_and_publish(
        get_corpus_store(), corpus, run, spec={"corpus": corpus},
        verbosity=Verbosity.QUIET,
    )


def test_cloud_first_gather_seeds_then_publishes(
    cloud_replica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_store_snapshot(tmp_path, monkeypatch)
    assert get_corpus_store().resolve_current("httpbis") is None

    assert _gather_seeding() is GatherOutcome.GATHERED

    store = get_corpus_store()
    assert store.resolve_current("httpbis") is not None
    files = store.local_cache_dir("httpbis")
    assert files is not None
    assert (Path(files) / "charter.txt").read_text() == "charter httpbis"
    root = Path(store.local_corpus_dir("httpbis") or "")
    assert (root / "documents.json").is_file()
    assert (root / "last-gathered").is_file()
    # The snapshot's index was built with another model and is not published.
    assert not (root / "embeddings.db").exists()
    assert not (root / "topics.json").exists()
    assert (root / "seed-source").is_file()


def test_cloud_later_gather_starts_from_the_published_version(
    cloud_replica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.log import Verbosity
    from test_seed_gather import _seed_args

    _seed_store_snapshot(tmp_path, monkeypatch)
    _gather_seeding()
    installs: list[str] = []
    monkeypatch.setattr(
        "ietf_llm.seed.fetch.install", lambda *a, **k: installs.append("x")
    )

    # A second gather: the workspace comes from the published version.
    monkeypatch.setenv("IETF_LLM_GATHER_MIN_INTERVAL", "0")
    assert _gather_seeding() is GatherOutcome.GATHERED
    assert installs == []

    # A host whose workspace is empty (the version failed to seed) must still
    # not reach for the seed store: the published version is the base.
    shutil.rmtree(Path(get_cache_dir()) / "httpbis")
    main_mod._maybe_seed(_seed_args("httpbis"), True, Verbosity.QUIET)
    assert installs == []
    assert not (Path(get_cache_dir()) / "httpbis").exists()


@pytest.mark.parametrize("how", ["no-seed", "url-off", "clear-cache"])
def test_cloud_first_gather_honours_seed_opt_outs(
    cloud_replica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    from ietf_llm.config import service
    from ietf_llm.log import Verbosity
    from test_seed_gather import _seed_args

    _seed_store_snapshot(tmp_path, monkeypatch)
    args = _seed_args("httpbis")
    if how == "no-seed":
        service.set_seeding_enabled(False)
    elif how == "url-off":
        monkeypatch.setenv("IETF_LLM_SEED_URL", "off")
    else:
        args.clear_cache = True
    main_mod._maybe_seed(args, True, Verbosity.QUIET)
    assert not (Path(get_cache_dir()) / "httpbis").exists()


def test_cloud_leftover_workspace_is_never_reseeded(
    cloud_replica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No published version, but a leftover workspace that did finish a gather
    # (`last-gathered` set), and a snapshot the client could use whole: only a
    # cold install applies on cloud, so neither --refresh-base nor an old
    # workspace re-seeds over it.
    from ietf_llm.log import Verbosity
    from test_seed_gather import _seed_args

    # Default model: full-index compatible.
    seed_url = _local_seed_store(tmp_path / "seedhome", monkeypatch)
    marker = Path(get_cache_dir()) / "httpbis" / "files" / "LOCAL"
    marker.write_text("x")
    (Path(get_cache_dir()) / "httpbis" / "last-gathered").write_text(
        "2020-01-01T00:00:00Z"
    )
    monkeypatch.setenv("IETF_LLM_SEED_URL", seed_url)
    installs: list[str] = []
    monkeypatch.setattr(
        "ietf_llm.seed.fetch.install", lambda *a, **k: installs.append("x")
    )
    for refresh in (False, True):
        args = _seed_args("httpbis", refresh_base=refresh)
        main_mod._maybe_seed(args, True, Verbosity.QUIET)
    assert installs == []
    assert marker.exists()


def test_cloud_store_error_counts_as_published(
    cloud_replica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A control plane that can't answer must not be read as "nothing published":
    # seeding then would replace what a published version may already hold.
    from ietf_llm.log import Verbosity
    from test_seed_gather import _seed_args

    _seed_store_snapshot(tmp_path, monkeypatch)
    installs: list[str] = []
    monkeypatch.setattr(
        "ietf_llm.seed.fetch.install", lambda *a, **k: installs.append("x")
    )

    class _Broken:
        def resolve_current(self, corpus: str) -> str:
            raise OSError("control plane unreachable")

    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", lambda: _Broken())
    main_mod._maybe_seed(_seed_args("httpbis"), True, Verbosity.QUIET)
    assert installs == []

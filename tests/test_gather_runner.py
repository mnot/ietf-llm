"""Tests for the background gather runner (ietf_llm.gather.runner) and the
guard that the stages `_gather_one` runs, and the work each does, match
`stage_plan` for each corpus shape.

The runner spawns a daemon thread that calls `__main__.run_gather`; tests
stub that out so no network/pipeline runs, and poll the on-disk status file
the runner writes under the sandboxed HOME.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from ietf_llm.gather import sequencer as main_mod
from ietf_llm import config, freshness, months, serve_metrics
from ietf_llm.gather import debounce
from ietf_llm.gather import runner as gather_runner
from ietf_llm.paths import valid_corpus_name
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

# These tests stub `run_gather` / the stages, which only works in-process.
pytestmark = pytest.mark.usefixtures("gather_in_process")


# --- to_argv suppression flags --------------------------------------------


def test_to_argv_always_suppresses_pdf() -> None:
    # An MCP gather is the only caller of to_argv; it never wants the slide
    # .pdf sources.
    argv = gather_runner.GatherSpec(corpus="httpbis").to_argv()
    assert "--no-pdf" in argv
    assert "--no-raw" not in argv


# --- github archives write no raw/ dump ----------------------------------


def test_download_github_archives_writes_only_the_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import paths
    from ietf_llm.gather.sources import github

    def fake_download(
        repo: str, json_path: str, verbose: Any = None, note_fn: Any = None
    ) -> bool:
        with open(json_path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        return True

    monkeypatch.setattr(github, "download_github_issues", fake_download)
    cache = str(tmp_path)
    github.download_github_archives(["o/r"], cache, Verbosity.QUIET)
    assert os.path.exists(paths.github_archive_path(cache, "o/r"))
    assert not os.path.exists(os.path.join(cache, "raw"))


# --- stage order guard ----------------------------------------------------


def _stub_pipeline(
    monkeypatch: pytest.MonkeyPatch, shape: Tuple[bool, bool]
) -> None:
    """No-op every gather worker so `_gather_one` runs its stage skeleton
    only, and force the resolved shape."""
    monkeypatch.setattr(main_mod, "_resolve_corpus_shape", lambda a, p, v: (*shape, a))
    for name in (
        "process_charter", "write_group_info", "sync_mailing_list",
        "process_transcripts", "enrich_transcripts", "process_documents",
        "process_extra_drafts", "_gather_dynamic_drafts", "extract_all_pdfs",
        "write_issue_files", "write_pull_files",
        "write_thread_files",
        "write_citations_digest", "_gather_mentioned_drafts",
        "write_people_digest", "write_timeline_digest", "generate_digests",
        "build_index", "record_gather",
    ):
        monkeypatch.setattr(main_mod, name, lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "process_meetings", lambda *a, **k: [])
    monkeypatch.setattr(main_mod, "download_github_archives", lambda *a, **k: [])
    monkeypatch.setattr(main_mod, "build_registry", lambda *a, **k: object())
    monkeypatch.setattr(main_mod, "scan_citations", lambda *a, **k: {})
    monkeypatch.setattr(main_mod, "validate_draft_names", lambda names, v: list(names))
    monkeypatch.setattr(main_mod, "validate_list_names", lambda names, v: list(names))
    monkeypatch.setattr(
        main_mod, "validate_github_repos", lambda names, verbose=None: list(names)
    )


def _emitted(args: Any) -> List[str]:
    seen: List[str] = []
    main_mod._gather_one(
        args, Verbosity.QUIET, progress=lambda n, i, t, d: seen.append(n)
    )
    return seen


def _gathered_months(monkeypatch: pytest.MonkeyPatch, args: Any) -> Any:
    """The month window the mailing-list stage was given."""
    seen: dict = {}
    monkeypatch.setattr(
        main_mod, "sync_mailing_list", lambda *a, **k: seen.update(months=k["months"])
    )
    main_mod._gather_one(args, Verbosity.QUIET)
    return seen["months"]


def test_stored_zero_months_degrades_without_force(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A prior forced `--months 0` persists 0; an unforced refresh must not
    # silently inherit all-history — it degrades to the default window.
    _stub_pipeline(monkeypatch, (False, True))
    config.save("myorg", main_mod.SCOPE, {"months": 0})
    args = main_mod.parse_gather_argv(["myorg"])
    assert _gathered_months(monkeypatch, args) == months.DEFAULT_MONTHS


def test_stored_zero_months_kept_with_force(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, (False, True))
    config.save("myorg", main_mod.SCOPE, {"months": 0})
    args = main_mod.parse_gather_argv(["myorg", "--force"])
    assert _gathered_months(monkeypatch, args) == 0  # all-history honoured


def test_emitted_stages_match_plan_group(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, (False, True))
    args = main_mod.parse_gather_argv(["myorg"])
    assert _emitted(args) == main_mod.stage_plan(args, group_backed=True)


def test_emitted_stages_match_plan_custom(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, (False, False))
    args = main_mod.parse_gather_argv(["mylist"])
    assert _emitted(args) == main_mod.stage_plan(args, group_backed=False)


def test_emitted_stages_match_plan_custom_with_sources(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, (False, False))
    args = main_mod.parse_gather_argv(
        ["myc", "--github", "o/r", "--draft", "draft-x", "--no-embed"]
    )
    emitted = _emitted(args)
    assert emitted == main_mod.stage_plan(args, group_backed=False)
    assert "github archives" in emitted and "github issues" not in emitted
    assert "drafts" in emitted
    assert "embedding index" not in emitted


#: What each stage calls, in order.
_STAGE_WORK = {
    "charter": ["process_charter", "write_group_info"],
    "meetings": ["process_meetings", "process_attendance"],
    "mailing list": ["sync_mailing_list"],
    "transcripts": ["process_transcripts", "enrich_transcripts"],
    "documents": ["process_documents"],
    "drafts": ["process_extra_drafts", "_gather_dynamic_drafts"],
    "pdf text": ["extract_all_pdfs"],
    "github archives": ["download_github_archives"],
    "identity registry": ["build_registry"],
    "issue + PR files": ["write_issue_files", "write_pull_files"],
    "thread files": ["write_thread_files"],
    "citations": ["scan_citations", "write_citations_digest", "_gather_mentioned_drafts"],
    "message citations": ["build_message_citations"],
    "item citations": ["build_item_citations"],
    "people": ["write_people_digest"],
    "timeline": ["write_timeline_digest"],
    "digests": ["generate_digests"],
    "embedding index": ["build_index", "_require_seeded_index"],
    "topic map": ["generate_topics"],
}

_AFTER_PDF = [
    "identity registry", "issue + PR files", "thread files", "citations",
    "message citations", "item citations", "people", "timeline", "digests",
]
_INDEX = ["embedding index", "topic map"]
_GROUP = ["charter", "meetings", "mailing list", "transcripts", "documents"]


#: What the stubbed workers hand to later stages. Neither equals its `_Run`
#: field's default, so a stage that drops one is caught.
_CLUSTERS = ["CLUSTERS"]
_REGISTRY = object()


class _Call:
    def __init__(self, stage: str, name: str, a: Any, k: Any) -> None:
        self.stage, self.name, self.args, self.kwargs = stage, name, a, k


def _work_by_stage(
    monkeypatch: pytest.MonkeyPatch, args: Any
) -> Tuple[List[str], List[_Call]]:
    """The stages `_gather_one` reported, and each worker it called with the
    stage in progress at the time."""
    current = ["(before any stage)"]
    stages: List[str] = []
    calls: List[_Call] = []
    returns = {
        "process_meetings": _CLUSTERS, "build_registry": _REGISTRY,
        "scan_citations": {}, "build_index": True,
    }

    def recorder(name: str) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            calls.append(_Call(current[0], name, a, k))
            return returns.get(name)
        return call

    for workers in _STAGE_WORK.values():
        for name in workers:
            monkeypatch.setattr(main_mod, name, recorder(name))
    # The topic map is then rebuilt only because the index changed.
    monkeypatch.setattr(main_mod, "has_topics", lambda wg: True)
    monkeypatch.setattr(main_mod, "topics_stale", lambda wg: False)

    def progress(name: str, index: int, total: int, detail: Any) -> None:
        if detail is None:
            stages.append(name)
        current[0] = name

    main_mod._gather_one(args, Verbosity.QUIET, progress=progress)
    return stages, calls


def _received(calls: List[_Call], name: str, pos: int, kw: str) -> Any:
    (call,) = [c for c in calls if c.name == name]
    return call.args[pos] if len(call.args) > pos else call.kwargs[kw]


@pytest.mark.parametrize(
    "argv, group_backed, expected",
    [
        (["myorg"], True, _GROUP + ["pdf text"] + _AFTER_PDF + _INDEX),
        (
            ["myorg", "--github", "o/r"], True,
            _GROUP + ["pdf text", "github archives"] + _AFTER_PDF + _INDEX,
        ),
        (["mylist"], False, ["mailing list", "pdf text"] + _AFTER_PDF + _INDEX),
        (
            ["myc", "--github", "o/r", "--draft", "draft-x", "--no-embed"], False,
            ["mailing list", "drafts", "pdf text", "github archives"] + _AFTER_PDF,
        ),
        (
            ["myc", "--author", "mnot@mnot.net"], False,
            ["mailing list", "drafts", "pdf text"] + _AFTER_PDF + _INDEX,
        ),
        (
            ["myc", "--new-drafts"], False,
            ["mailing list", "drafts", "pdf text"] + _AFTER_PDF + _INDEX,
        ),
    ],
)
def test_stages_and_their_work_run_in_the_planned_order(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    argv: List[str], group_backed: bool, expected: List[str],
) -> None:
    _stub_pipeline(monkeypatch, (False, group_backed))
    args = main_mod.parse_gather_argv(argv)
    stages, calls = _work_by_stage(monkeypatch, args)
    assert main_mod.stage_plan(args, group_backed) == expected
    assert stages == expected
    want: List[Tuple[str, str]] = []
    for stage in expected:
        for worker in _STAGE_WORK[stage]:
            if worker == "process_extra_drafts" and not args.draft:
                continue  # only --draft names extra drafts directly
            want.append((stage, worker))
        if stage == "pdf text" and "github archives" not in expected:
            # With no repos the archive download still runs, to prune the
            # archives of repos no longer tracked; it reports no stage.
            want.append(("pdf text", "download_github_archives"))
    assert [(c.stage, c.name) for c in calls] == want

    # What one stage hands a later one arrives.
    if group_backed:
        assert _received(calls, "process_attendance", 2, "meeting_clusters") is _CLUSTERS
        assert _received(calls, "process_transcripts", 2, "meeting_clusters") is _CLUSTERS
    for name, pos in (
        ("write_issue_files", 2), ("write_pull_files", 1),
        ("write_thread_files", 2), ("write_people_digest", 2),
        ("write_timeline_digest", 2), ("generate_digests", 2),
    ):
        assert _received(calls, name, pos, "registry") is _REGISTRY, name
    repos = _received(calls, "download_github_archives", 0, "repos")
    assert repos == (args.github or [])


def test_reading_the_registry_before_it_is_built_fails(isolated_home: Path) -> None:
    from ietf_llm.gather.stages import StageTracker
    run = main_mod._Run(
        main_mod.parse_gather_argv(["myorg"]), True, {}, "", Verbosity.QUIET,
        None, False, StageTracker(0, None),
    )
    with pytest.raises(RuntimeError, match="before it was built"):
        run.registry


# --- suppression threading: flags + cloud auto-trip -----------------------


def _capture_suppress(
    monkeypatch: pytest.MonkeyPatch, shape: Tuple[bool, bool]
) -> dict:
    """Stub the pipeline and capture the suppress_pdf boolean
    extract_all_pdfs receives, so we can assert the flag/cloud plumbing."""
    _stub_pipeline(monkeypatch, shape)
    seen: dict = {}

    def grab_pdf(*_a: Any, **k: Any) -> list:
        seen["pdf"] = k.get("suppress_pdf")
        return []

    monkeypatch.setattr(main_mod, "extract_all_pdfs", grab_pdf)
    return seen


def test_suppress_off_by_default_local(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod.service_config, "store_backend", lambda: "local")
    seen = _capture_suppress(monkeypatch, (False, True))
    args = main_mod.parse_gather_argv(["myorg"])
    main_mod._gather_one(args, Verbosity.QUIET)
    assert seen == {"pdf": False}


def test_suppress_follows_cli_flags(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod.service_config, "store_backend", lambda: "local")
    seen = _capture_suppress(monkeypatch, (False, True))
    # --no-raw is accepted and ignored.
    args = main_mod.parse_gather_argv(["myorg", "--no-raw", "--no-pdf"])
    main_mod._gather_one(args, Verbosity.QUIET)
    assert seen == {"pdf": True}


def test_cloud_backend_trips_both_without_flags(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A CLI gather against a cloud backend suppresses even with no flags.
    from ietf_llm.config.store import CloudConfigStore
    from ietf_llm.store.control import KvControlPlane
    from ietf_llm.store.kv import InMemoryKvStore

    monkeypatch.setattr(main_mod.service_config, "store_backend", lambda: "cloud")
    # config.load now routes through the ConfigStore; on cloud that's the control
    # plane, so give it an in-memory one rather than requiring a real S3 URL.
    cloud_config = CloudConfigStore(KvControlPlane(InMemoryKvStore()))
    monkeypatch.setattr(main_mod.config, "get_config_store", lambda: cloud_config)
    # The freshness debounce check (`cli_gather_skip` -> `debounce_reason`)
    # reads the local workspace directly (`local_last_gathered`), never the
    # CorpusStore seam, so no cloud CorpusStore double is needed here.
    seen = _capture_suppress(monkeypatch, (False, True))
    args = main_mod.parse_gather_argv(["myorg"])
    main_mod._gather_one(args, Verbosity.QUIET)
    assert seen == {"pdf": True}


# --- retired raw/ dumps and label settings --------------------------------


def _seed_raw(wg: str) -> str:
    files = get_wg_file_cache_dir(wg)
    os.makedirs(os.path.join(files, "raw"), exist_ok=True)
    with open(os.path.join(files, "raw", "mail-archive-2025.txt"), "w") as fh:
        fh.write("stale dump\n")
    with open(os.path.join(files, "charter.txt"), "w") as fh:
        fh.write("charter\n")
    return files


def test_gather_removes_a_leftover_raw_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, (False, True))
    files = _seed_raw("myorg")
    args = main_mod.parse_gather_argv(["myorg"])
    main_mod._gather_one(args, Verbosity.QUIET)
    assert not os.path.exists(os.path.join(files, "raw"))
    assert os.path.exists(os.path.join(files, "charter.txt"))


def test_a_raw_dir_that_survives_is_not_reported_as_removed(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_pipeline(monkeypatch, (False, True))
    files = get_wg_file_cache_dir("myorg")
    target = isolated_home / "elsewhere"
    target.mkdir()
    os.makedirs(files, exist_ok=True)
    os.symlink(target, os.path.join(files, "raw"))  # rmtree refuses a symlink
    args = main_mod.parse_gather_argv(["myorg"])
    main_mod._gather_one(args, Verbosity.STATUS)
    err = capsys.readouterr().err
    assert "Removed " not in err
    assert err.count("Could not fully remove") == 1
    assert target.is_dir()


def test_first_cloud_publish_carries_no_raw_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.lifecycle import gather_and_publish
    from ietf_llm.store.blobs import FileBlobStore
    from ietf_llm.store.cloud import CloudCorpusStore
    from ietf_llm.store.control import KvControlPlane
    from ietf_llm.store.kv import InMemoryKvStore

    _stub_pipeline(monkeypatch, (False, True))
    _seed_raw("myorg")
    bucket = isolated_home / "cloud" / "bucket"
    store = CloudCorpusStore(
        KvControlPlane(InMemoryKvStore()),
        FileBlobStore(str(bucket)),
        str(isolated_home / "cloud" / "scratch"),
    )
    args = main_mod.parse_gather_argv(["myorg"])
    outcome = gather_and_publish(
        store,
        "myorg",
        lambda _progress, _note: main_mod._gather_one(args, Verbosity.QUIET),
        spec={"corpus": "myorg"},
        verbosity=Verbosity.QUIET,
    )
    assert outcome is GatherOutcome.GATHERED
    published = [
        os.path.relpath(os.path.join(base, name), bucket)
        for base, _dirs, names in os.walk(bucket)
        for name in names
    ]
    assert any(rel.endswith("files/charter.txt") for rel in published)
    assert not any("files/raw" in rel for rel in published)


def test_saved_label_settings_are_dropped_with_a_warning(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_pipeline(monkeypatch, (False, True))
    config.save(
        "myorg",
        main_mod.SCOPE,
        {"github": ["o/r"], "github_label": ["l1"], "exclude_github_label": ["l2"]},
    )
    args = main_mod.parse_gather_argv(["myorg"])
    main_mod._gather_one(args, Verbosity.STATUS)
    saved = config.load("myorg", main_mod.SCOPE)
    assert "github_label" not in saved and "exclude_github_label" not in saved
    assert saved["github"] == ["o/r"]
    err = capsys.readouterr().err
    assert err.count("--github-label / --exclude-github-label no longer") == 1


def test_label_flags_are_accepted_and_do_not_bypass_the_debounce() -> None:
    args = main_mod.parse_gather_argv(
        ["myorg", "--github-label", "a", "--exclude-github-label", "b", "--no-raw"]
    )
    assert args.github_label == ["a"]
    assert "github_label" not in debounce._SOURCE_CHANGE_FLAGS


@pytest.mark.parametrize("outcome", list(GatherOutcome))
def test_run_gather_returns_the_outcome_not_a_success_flag(
    monkeypatch: pytest.MonkeyPatch, outcome: GatherOutcome
) -> None:
    # SKIPPED used to read as success, so the runner published an unchanged tree.
    monkeypatch.setattr(main_mod, "_gather_one", lambda *a, **k: outcome)
    assert main_mod.run_gather(["tls"]) is outcome


def test_gather_one_returns_false_on_unusable_name(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "_resolve_corpus_shape", lambda a, p, v: None)
    args = main_mod.parse_gather_argv(["typo"])
    assert main_mod._gather_one(args, Verbosity.QUIET) is GatherOutcome.UNUSABLE


# --- runner ---------------------------------------------------------------


def _wait_terminal(corpus: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = gather_runner.read_status(corpus)
        if status and status.get("state") in ("done", "failed", "cancelled"):
            return status
        time.sleep(0.01)
    raise AssertionError(f"gather for {corpus} did not finish in {timeout}s")


def test_start_runs_to_done_with_progress(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None) -> GatherOutcome:
        progress("mailing list", 1, 2)
        progress("digests", 2, 2)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result["started"] is True
    status = _wait_terminal("tls")
    assert status["state"] == "done"
    assert status["stage"] == "digests"
    assert status["stage_index"] == 2 and status["stage_total"] == 2
    assert status["started"] and status["finished"] and status["error"] is None


def test_gather_records_lifecycle_metrics(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run-to-done gather increments started + done and balances the gauge.
    # The terminal status is written in the inner finally and the metric in the
    # outer one, so poll the metric rather than racing it.
    serve_metrics.reset()
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert _wait_terminal("tls")["state"] == "done"

    deadline = time.time() + 5.0
    while time.time() < deadline:
        body = serve_metrics.render()
        if 'ietf_llm_gathers_total{state="done"} 1' in body:
            break
        time.sleep(0.01)
    assert 'ietf_llm_gathers_total{state="done"} 1' in body
    assert "ietf_llm_gathers_started_total 1" in body
    assert "ietf_llm_gathers_inflight 0" in body


def test_gather_records_failed_outcome_metric(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_metrics.reset()
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.UNUSABLE)
    gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert _wait_terminal("tls")["state"] == "failed"

    deadline = time.time() + 5.0
    while time.time() < deadline:
        body = serve_metrics.render()
        if 'ietf_llm_gathers_total{state="failed"} 1' in body:
            break
        time.sleep(0.01)
    assert 'ietf_llm_gathers_total{state="failed"} 1' in body
    assert "ietf_llm_gathers_inflight 0" in body


def test_progress_detail_lands_in_status(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A mid-stage detail call (4th arg) must surface in the published status so
    # gather_status can show a long stage moving.
    def fake_run(
        argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None
    ) -> GatherOutcome:
        progress("mailing list", 1, 2)
        progress("mailing list", 1, 2, "ietf-http-wg: 5/10 messages downloaded")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    status = _wait_terminal("tls")
    assert status["stage"] == "mailing list"
    assert status["stage_detail"] == "ietf-http-wg: 5/10 messages downloaded"


def test_pipeline_notes_land_in_status(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(
        argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None
    ) -> GatherOutcome:
        note_fn("Auto-tracked 1 GitHub repo(s): httpwg/http-extensions.")
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
    status = _wait_terminal("httpbis")
    assert status["notes"] == ["Auto-tracked 1 GitHub repo(s): httpwg/http-extensions."]


def test_start_returns_a_cancel_token(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert isinstance(result.get("cancel_token"), str) and result["cancel_token"]
    _wait_terminal("tls")


def test_request_stop_cancels_running_gather(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    proceed = threading.Event()

    def fake_run(
        argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None
    ) -> GatherOutcome:
        progress("mailing list", 1, 2)  # running; first cancel poll (none yet)
        started.set()
        proceed.wait(timeout=5.0)
        progress("digests", 2, 2)  # stage transition: polls, sees stop, raises
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    token = result["cancel_token"]
    assert started.wait(timeout=5.0)
    stop_result = gather_runner.request_stop("tls", token)
    assert stop_result["stopped"] is True
    proceed.set()
    status = _wait_terminal("tls")
    assert status["state"] == "cancelled"
    assert status["cancel_requested"] is True


def test_request_stop_rejects_bad_token(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _blocking_gather(monkeypatch)
    gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
    try:
        # The token hash is set at enqueue, so a wrong token is refused even
        # before the worker reaches "running".
        result = gather_runner.request_stop("httpbis", "not-the-token")
        assert result["stopped"] is False
        assert result["reason"] == "bad token"
    finally:
        release.set()
    assert _wait_terminal("httpbis")["state"] == "done"  # not cancelled


def test_request_stop_no_active_gather(isolated_home: Path) -> None:
    result = gather_runner.request_stop("ghost", "tok")
    assert result["stopped"] is False
    assert result["reason"] == "not running"


def test_start_records_failed_on_unusable_name(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.UNUSABLE)
    gather_runner.start(gather_runner.GatherSpec(corpus="typo"))
    status = _wait_terminal("typo")
    assert status["state"] == "failed"
    assert "not a recognized" in status["error"]


def test_start_records_failed_when_datatracker_unavailable(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main_mod, "run_gather", lambda *a, **k: GatherOutcome.UNAVAILABLE
    )
    gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
    status = _wait_terminal("httpbis")
    assert status["state"] == "failed"
    assert "Datatracker could not be reached" in status["error"]
    assert "not a recognized" not in status["error"]


def test_start_records_failed_on_exception(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> GatherOutcome:
        raise RuntimeError("network down")

    monkeypatch.setattr(main_mod, "run_gather", boom)
    gather_runner.start(gather_runner.GatherSpec(corpus="quic"))
    status = _wait_terminal("quic")
    assert status["state"] == "failed"
    assert "RuntimeError: network down" in status["error"]


def test_second_start_reports_already_running(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def blocking_run(argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None) -> GatherOutcome:
        progress("mailing list", 1, 1)
        release.wait(timeout=5.0)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", blocking_run)
    first = gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
    assert first["started"] is True
    try:
        second = gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
        assert second["started"] is False
        assert second["reason"] == "already running"
    finally:
        release.set()
    _wait_terminal("httpbis")


def test_restart_straight_after_a_terminal_status_is_accepted(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that sees `done` and re-calls `start` at once must not be told
    "already running" while the worker is still releasing the lease and the
    registry slot behind the terminal status. A slow lease release (a cloud
    store round-trip) widens that window so the test hits it every time."""
    from ietf_llm.store.corpus import LocalCorpusStore

    class _SlowRelease(LocalCorpusStore):
        def release_lease(self, corpus: str, owner: str) -> None:
            time.sleep(0.3)
            super().release_lease(corpus, owner)

    _patch_store(monkeypatch, _SlowRelease())
    ran: List[str] = []

    def fake_run(argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None) -> GatherOutcome:
        ran.append(argv[0])
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", fake_run)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_terminal("tls")["state"] == "done"
    # The terminal state is on disk; the worker is still inside release_lease.
    assert gather_runner.local_inflight("tls") is None
    second = gather_runner.start(gather_runner.GatherSpec(corpus="tls", force=True))
    assert second["started"] is True, second
    deadline = time.time() + 5.0
    while len(ran) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert ran == ["tls", "tls"]
    _wait_terminal("tls")


def test_start_gives_up_on_a_wedged_finish(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for a finishing job is bounded: a worker stuck in cleanup
    yields the ordinary refusal rather than hanging the caller."""
    monkeypatch.setattr(gather_runner, "_FINISH_WAIT_S", 0.05)
    with gather_runner._registry_lock:
        gather_runner._jobs["tls"] = "finishing"
    try:
        result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    finally:
        with gather_runner._registry_lock:
            gather_runner._jobs.pop("tls", None)
    assert result == {"started": False, "reason": "already running", "corpus": "tls"}


def _blocking_gather(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Patch run_gather to block on the returned event, so a gather stays in
    flight while the test inspects the queue."""
    release = threading.Event()

    def blocking_run(argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None) -> GatherOutcome:
        progress("mailing list", 1, 1)
        release.wait(timeout=5.0)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", blocking_run)
    return release


def test_two_corpora_run_concurrently(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default cap (3) lets a host run several gathers at once, so a second
    # client's gather does not wait behind the first.
    both_running = threading.Event()
    release = threading.Event()
    started: set[str] = set()
    lock = threading.Lock()

    def blocking_run(argv: List[str], verbosity: Any, progress: Any = None, note_fn: Any = None) -> GatherOutcome:
        progress("mailing list", 1, 1)
        with lock:
            started.add(argv[0])
            if len(started) >= 2:
                both_running.set()
        release.wait(timeout=5.0)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "run_gather", blocking_run)
    first = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    second = gather_runner.start(gather_runner.GatherSpec(corpus="quic"))
    assert first["started"] and first["queued_behind"] == 0
    # ahead=1 < cap, so quic starts at once (does not wait behind tls).
    assert second["started"] and second["queued_behind"] == 0
    try:
        assert both_running.wait(timeout=3.0), "gathers did not run concurrently"
    finally:
        release.set()
    _wait_terminal("tls")
    _wait_terminal("quic")


def test_queued_behind_reported_at_cap(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the cap at 1, the first gather fills it; the second is reported as
    # waiting behind 1 (the arithmetic the tool turns into a "queued" message).
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_INFLIGHT", "1")
    release = _blocking_gather(monkeypatch)
    first = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    try:
        second = gather_runner.start(gather_runner.GatherSpec(corpus="quic"))
        assert first["queued_behind"] == 0
        assert second["queued_behind"] == 1
    finally:
        release.set()
    _wait_terminal("tls")
    _wait_terminal("quic")


def test_queue_full_is_refused(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_GATHER_QUEUE_MAX", "1")
    release = _blocking_gather(monkeypatch)
    first = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert first["started"] is True
    try:
        # The backlog bound (1) is already reached by tls, so quic is refused.
        refused = gather_runner.start(gather_runner.GatherSpec(corpus="quic"))
        assert refused["started"] is False
        assert refused["reason"] == "queue full"
    finally:
        release.set()
    _wait_terminal("tls")


# --- cross-host gather visibility (cloud backend) -------------------------


def _patch_store(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    from ietf_llm.store import corpus as corpus_store

    monkeypatch.setattr(corpus_store, "get_corpus_store", lambda: store)


def test_start_refuses_when_another_host_is_running(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gather running on another host is fleet-visible through the control
    plane: `start()` must report it as already running and NOT spawn a thread
    that would clobber the holder's shared status."""
    from ietf_llm.store.corpus import LocalCorpusStore

    class _FleetRunning(LocalCorpusStore):
        def get_gather_status(self, corpus: str) -> Any:
            return {"corpus": corpus, "state": "running", "stage": "drafts"}

    _patch_store(monkeypatch, _FleetRunning())
    monkeypatch.setattr(
        main_mod,
        "run_gather",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    result = gather_runner.start(gather_runner.GatherSpec(corpus="httpbis"))
    assert result["started"] is False
    assert result["reason"] == "already running"


def test_start_refuses_even_with_force_when_running(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`force` overrides the freshness debounce only — never a live gather."""
    from ietf_llm.store.corpus import LocalCorpusStore

    class _FleetRunning(LocalCorpusStore):
        def get_gather_status(self, corpus: str) -> Any:
            return {"corpus": corpus, "state": "running"}

    _patch_store(monkeypatch, _FleetRunning())
    result = gather_runner.start(
        gather_runner.GatherSpec(corpus="httpbis", force=True)
    )
    assert result["started"] is False
    assert result["reason"] == "already running"


def test_lease_denied_at_enqueue_refuses_without_clobbering(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-corpus lease is taken at enqueue, so if another host owns the
    corpus, `start()` refuses synchronously (already running) without spawning
    a worker or writing any status over the holder's record."""
    from ietf_llm.store.corpus import LocalCorpusStore

    class _LeaseDenied(LocalCorpusStore):
        def acquire_lease(self, corpus: str, owner: str, ttl: float) -> bool:
            return False

    _patch_store(monkeypatch, _LeaseDenied())
    monkeypatch.setattr(
        main_mod,
        "run_gather",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("lease denied")),
    )
    result = gather_runner.start(gather_runner.GatherSpec(corpus="quic"))
    assert result["started"] is False
    assert result["reason"] == "already running"
    # No status persisted: the holder's record (None here) is left untouched.
    assert gather_runner.read_status("quic") is None


class _LeaseReleaseFails:
    """Mixin: a store whose lease release raises."""

    def release_lease(self, corpus: str, owner: str) -> None:
        raise OSError("bucket unreachable")


def test_worker_logs_a_failed_lease_release(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.store.corpus import LocalCorpusStore

    class _Store(_LeaseReleaseFails, LocalCorpusStore):
        pass

    _patch_store(monkeypatch, _Store())
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_terminal("tls")["state"] == "done"
    deadline = time.time() + 5.0
    while gather_runner.local_inflight("tls") is not None or "tls" in gather_runner._jobs:
        assert time.time() < deadline
        time.sleep(0.01)
    err = capsys.readouterr().err
    assert "[WARN] gather: could not release the lease on tls" in err
    assert "OSError: bucket unreachable" in err


def test_a_failed_slot_release_still_balances_the_inflight_gauge(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.store.corpus import LocalCorpusStore

    class _Store(LocalCorpusStore):
        def release_gather_slot(self, owner: str) -> None:
            raise OSError("bucket unreachable")

    serve_metrics.reset()
    _patch_store(monkeypatch, _Store())
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    assert gather_runner.start(gather_runner.GatherSpec(corpus="tls"))["started"]
    assert _wait_terminal("tls")["state"] == "done"
    deadline = time.time() + 5.0
    while "tls" in gather_runner._jobs or serve_metrics.gathers_inflight():
        assert time.time() < deadline
        time.sleep(0.01)
    assert 'ietf_llm_gathers_total{state="done"} 1' in serve_metrics.render()
    err = capsys.readouterr().err
    assert "[WARN] gather: could not release fleet slot" in err and ":tls" in err


def test_enqueue_rollback_logs_a_failed_lease_release(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.store.corpus import LocalCorpusStore

    class _Store(_LeaseReleaseFails, LocalCorpusStore):
        pass

    class _RefusingQueue:
        # Refuse at the put, so nothing is left queued for a live worker to run
        # after this test has torn down its stubs.
        def put(self, spec: Any) -> None:
            raise RuntimeError("queue unavailable")

    _patch_store(monkeypatch, _Store())
    monkeypatch.setattr(gather_runner, "_queue", _RefusingQueue())
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result == {"started": False, "reason": "could not start gather", "corpus": "tls"}
    err = capsys.readouterr().err
    assert "[WARN] gather: could not release the lease on tls" in err


def test_failed_worker_spawn_leaves_nothing_queued(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rollback releases the lease, so a spec left on the queue would be run
    # by a live pool worker with no lease. A private queue no worker reads keeps
    # the spec, if one is left, from reaching the real pool after the test.
    import queue

    def _refuse(owner: str) -> None:
        raise RuntimeError("can't start new thread")

    private: "queue.Queue[Any]" = queue.Queue()
    monkeypatch.setattr(gather_runner, "_queue", private)
    monkeypatch.setattr(gather_runner, "_ensure_worker", _refuse)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result == {"started": False, "reason": "could not start gather", "corpus": "tls"}
    assert private.empty()
    assert "tls" not in gather_runner._jobs


def test_all_statuses_and_read_status(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    assert gather_runner.read_status("nope") is None
    assert gather_runner.all_statuses() == []
    gather_runner.start(gather_runner.GatherSpec(corpus="cfrg"))
    _wait_terminal("cfrg")
    assert gather_runner.read_status("cfrg")["state"] == "done"
    names = [s["corpus"] for s in gather_runner.all_statuses()]
    assert "cfrg" in names


def test_local_inflight_reports_only_a_live_in_process_gather(
    isolated_home: Path,
) -> None:
    # Nothing recorded anywhere -> nothing in flight, no network consulted.
    assert gather_runner.local_inflight("tls") is None
    # A status file alone (e.g. a stale record a dead process left behind) is
    # NOT enough: local_inflight keys off the in-process registry, so it stays
    # silent rather than crying wolf on the read path for a gather that isn't
    # actually running here.
    path = gather_runner._status_path("tls")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "corpus": "tls",
                "state": "running",
                "stage_index": 2,
                "stage_total": 7,
                "stage": "mailing list",
            },
            handle,
        )
    assert gather_runner.local_inflight("tls") is None
    # Mark a live job in this process -> the running snapshot surfaces, with its
    # stage detail intact so the read-path caveat can name where it is.
    with gather_runner._registry_lock:
        gather_runner._jobs["tls"] = "running"
    try:
        live = gather_runner.local_inflight("tls")
        assert live is not None
        assert live["state"] == "running"
        assert live["stage_index"] == 2 and live["stage_total"] == 7
        assert live["stage"] == "mailing list"
    finally:
        with gather_runner._registry_lock:
            gather_runner._jobs.pop("tls", None)
    # Registry cleared -> silent again.
    assert gather_runner.local_inflight("tls") is None


# --- freshness debounce at the start() entry point ------------------------


def _backdate_hours(corpus: str, hours: float) -> None:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    Path(freshness._sentinel_path(corpus)).write_text(
        when.strftime("%Y-%m-%dT%H:%M:%SZ"), encoding="utf-8"
    )


def test_start_debounces_a_freshly_gathered_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> GatherOutcome:
        raise AssertionError("run_gather must not be reached for a fresh corpus")

    monkeypatch.setattr(main_mod, "run_gather", boom)
    freshness.record_gather("tls")  # just now -> inside the default 6h window
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result["started"] is False
    assert result["reason"] == "fresh"
    assert "skipped" in result["detail"]


def test_start_force_bypasses_debounce(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    freshness.record_gather("tls")
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls", force=True))
    assert result["started"] is True
    _wait_terminal("tls")


def test_start_source_change_bypasses_debounce(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A request that supplies sources isn't a plain refresh -> not debounced.
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    freshness.record_gather("tls")
    result = gather_runner.start(
        gather_runner.GatherSpec(corpus="tls", draft=["draft-x"])
    )
    assert result["started"] is True
    _wait_terminal("tls")


def test_start_not_debounced_once_stale(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    freshness.record_gather("tls")
    _backdate_hours("tls", debounce.GATHER_MIN_INTERVAL_DEFAULT_HOURS + 1)
    result = gather_runner.start(gather_runner.GatherSpec(corpus="tls"))
    assert result["started"] is True
    _wait_terminal("tls")


def test_has_sources_flags_only_real_sources() -> None:
    assert gather_runner.GatherSpec(corpus="tls").has_sources() is False
    assert gather_runner.GatherSpec(corpus="tls", force=True).has_sources() is False
    assert gather_runner.GatherSpec(corpus="tls", months=6).has_sources() is False
    assert gather_runner.GatherSpec(corpus="x", draft=["d"]).has_sources() is True
    assert gather_runner.GatherSpec(corpus="x", new_drafts=True).has_sources() is True


def test_force_is_rendered_to_argv() -> None:
    # force propagates to the background thread's _gather_one (which
    # re-checks the debounce), and parses cleanly through the CLI parser.
    argv = gather_runner.GatherSpec(corpus="tls", force=True).to_argv()
    assert "--force" in argv
    assert main_mod.parse_gather_argv(argv).force is True
    # Absent by default.
    assert "--force" not in gather_runner.GatherSpec(corpus="tls").to_argv()


# --- freshness debounce at the CLI entry point (_gather_one) ---------------
#
# The debounce lives inside `_gather_one` (on raw CLI args, before merge),
# so drive it directly via the stubbed pipeline and observe whether any
# stage runs: a debounced gather returns True and emits nothing.


def _ran_stages(
    monkeypatch: pytest.MonkeyPatch, argv: List[str], shape: Tuple[bool, bool]
) -> bool:
    _stub_pipeline(monkeypatch, shape)
    args = main_mod.parse_gather_argv(argv)
    seen = _emitted(args)
    return bool(seen)


def test_cli_debounces_fresh_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freshness.record_gather("tls")
    assert _ran_stages(monkeypatch, ["tls"], (False, True)) is False  # skipped


def test_cli_force_bypasses_debounce(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freshness.record_gather("tls")
    assert _ran_stages(monkeypatch, ["tls", "--force"], (False, True)) is True


def test_cli_source_flag_bypasses_debounce(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freshness.record_gather("tls")
    assert _ran_stages(monkeypatch, ["tls", "--draft", "draft-x"], (False, True))


def test_cli_gathers_when_stale(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freshness.record_gather("tls")
    _backdate_hours("tls", debounce.GATHER_MIN_INTERVAL_DEFAULT_HOURS + 1)
    assert _ran_stages(monkeypatch, ["tls"], (False, True)) is True


def test_cli_first_gather_never_debounced(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No sentinel yet -> the gather proceeds.
    assert _ran_stages(monkeypatch, ["new-corpus"], (False, True)) is True


# --- custom-corpus canonicalisation at the start() entry point ------------


def _seed_corpus(corpus: str, **sources: Any) -> None:
    get_wg_file_cache_dir(corpus)
    config.save(corpus, "gather", dict(sources))


def test_start_steers_new_overlapping_corpus_to_reuse(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> GatherOutcome:
        raise AssertionError("run_gather must not run for a duplicate corpus")

    monkeypatch.setattr(main_mod, "run_gather", boom)
    _seed_corpus("x-existing", draft=["draft-foo-bar"])
    result = gather_runner.start(
        gather_runner.GatherSpec(corpus="x-new", draft=["draft-foo-bar"])
    )
    assert result["started"] is False
    assert result["reason"] == "similar exists"
    assert "x-existing" in result["detail"]


def test_start_force_bypasses_canonicalisation(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    _seed_corpus("x-existing", draft=["draft-foo-bar"])
    result = gather_runner.start(
        gather_runner.GatherSpec(corpus="x-new", draft=["draft-foo-bar"], force=True)
    )
    assert result["started"] is True
    _wait_terminal("x-new")


def test_start_no_overlap_gathers(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "run_gather", lambda *a, **k: GatherOutcome.GATHERED)
    _seed_corpus("x-existing", draft=["draft-foo-bar"])
    result = gather_runner.start(
        gather_runner.GatherSpec(corpus="x-new", draft=["draft-distinct"])
    )
    assert result["started"] is True
    _wait_terminal("x-new")


# --- corpus-name validation (path-traversal guard) ------------------------


@pytest.mark.parametrize(
    "name", ["tls", "httpbis", "last-call", "x-webbotauth", "draft.foo_bar", "a"]
)
def test_valid_corpus_name_accepts_real_names(name: str) -> None:
    assert valid_corpus_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "", "..", "../evil", "../../etc/passwd", "/abs", "a/b", "a\\b",
        ".hidden", "-flag", "has space", "x" * 129,
    ],
)
def test_valid_corpus_name_rejects_unsafe(name: str) -> None:
    assert valid_corpus_name(name) is False


def test_start_rejects_traversal_without_writing(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = {"ran": False}
    monkeypatch.setattr(
        main_mod, "run_gather", lambda *a, **k: called.__setitem__("ran", True)
    )
    result = gather_runner.start(gather_runner.GatherSpec(corpus="../evil"))
    assert result["started"] is False
    assert result["reason"] == "invalid name"
    # Nothing ran, and no directory was materialised inside or outside cache.
    time.sleep(0.05)
    assert called["ran"] is False
    cache = isolated_home / ".cache" / "ietf-llm"
    assert not (cache.parent / "evil").exists()
    assert not (cache / ".." / "evil").exists()


# --- interrupted-gather (zombie status) detection -------------------------


def _write_status(corpus: str, **fields: Any) -> None:
    path = gather_runner._status_path(corpus)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"corpus": corpus, **fields}, handle)


def test_untracked_nonterminal_status_reads_as_interrupted(
    isolated_home: Path,
) -> None:
    # No live job in this process's registry, so a stuck non-terminal record is
    # a dead gather -> interrupted (covers both queued and running).
    _write_status("zombie", state="running", started="x")
    assert gather_runner.read_status("zombie")["state"] == "interrupted"
    _write_status("waiting", state="queued", started="x")
    assert gather_runner.read_status("waiting")["state"] == "interrupted"


def test_tracked_nonterminal_status_stays(isolated_home: Path) -> None:
    # While the corpus is tracked in this process's registry, its state is real.
    _write_status("live", state="running", started="x")
    _write_status("pend", state="queued", started="x")
    with gather_runner._registry_lock:
        gather_runner._jobs["live"] = "running"
        gather_runner._jobs["pend"] = "queued"
    try:
        assert gather_runner.read_status("live")["state"] == "running"
        assert gather_runner.read_status("pend")["state"] == "queued"
    finally:
        with gather_runner._registry_lock:
            gather_runner._jobs.pop("live", None)
            gather_runner._jobs.pop("pend", None)


def test_done_status_never_relabelled(isolated_home: Path) -> None:
    _write_status("fin", state="done", started="x")
    assert gather_runner.read_status("fin")["state"] == "done"


def test_read_status_rejects_unsafe_name(isolated_home: Path) -> None:
    assert gather_runner.read_status("../etc/passwd") is None


def test_spec_to_argv_round_trips_sources() -> None:
    spec = gather_runner.GatherSpec(
        corpus="x-foo",
        mailing_list=["a@ietf.org"],
        draft=["draft-x"],
        github=["o/r"],
        author="mnot@mnot.net",
        new_drafts=True,
        months=6,
    )
    argv = spec.to_argv()
    assert argv[0] == "x-foo"
    assert "--mailing-list" in argv and "a@ietf.org" in argv
    assert "--author" in argv and "mnot@mnot.net" in argv
    assert "--new-drafts" in argv
    assert "--months" in argv and "6" in argv
    # Parses cleanly through the real CLI parser.
    parsed = main_mod.parse_gather_argv(argv)
    assert parsed.wg == "x-foo"
    assert parsed.months == 6


def test_stored_new_drafts_with_all_history_skips_discovery_and_pruning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A stored --new-drafts meeting a forced `--months 0` must not search for
    # -00 submissions since today and then prune what was already gathered.
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("new-draft discovery or pruning ran")

    monkeypatch.setattr(main_mod, "fetch_new_draft_names", boom)
    monkeypatch.setattr(main_mod, "prune_drafts", boom)
    args = argparse.Namespace(
        wg="x-new", author=None, new_drafts=True, months=0, draft=None
    )
    main_mod._gather_dynamic_drafts(args, str(tmp_path), {}, Verbosity.QUIET)

"""Shared fixtures and helpers for the ietf-llm test suite.

The tool reads/writes under ~/.cache/ietf-llm/ and ~/.config/ietf-llm/.
Tests must never touch the real user directories, so the `isolated_home`
fixture monkeypatches $HOME (and $USERPROFILE on Windows) to a tmp dir
for the whole test. `os.path.expanduser("~")` honours these, so every
call to `get_cache_dir()` / `get_config_dir()` lands inside the sandbox.
Beneath that, `pytest_configure` sandboxes the same variables for the whole
session, for whatever runs after a test's patches are undone.
"""

from __future__ import annotations

import email.message
import email.policy
import email.utils
import json
import os
import queue
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import pytest

#: The developer's home as it was before `pytest_configure` replaced it, for the
#: one test that reads the real cache on purpose (`test_rfc_corpus_spotcheck`).
#: In the environment because an xdist worker inherits the controller's
#: already-sandboxed one.
REAL_HOME_VAR = "IETF_LLM_TESTS_REAL_HOME"
#: The `IETF_LLM_*` variables the session keeps: the saved home, and the
#: developer's opt-out of the real-cache spot-check.
_KEPT_VARS = frozenset({REAL_HOME_VAR, "IETF_LLM_RFC_SPOTCHECK"})
_saved_env: Dict[str, Optional[str]] = {}
_session_homes: List[str] = []


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001
    """Point $HOME at a temp dir and drop the developer's `IETF_LLM_*` settings
    for the whole session, in `os.environ` itself.

    Per-test isolation (`isolated_home`) is a monkeypatch, undone at teardown.
    A gather worker is a daemon thread, so a job can still be running then, and
    the child it spawns copies `os.environ`: without this both resolve the real
    `~/.cache/ietf-llm` (issue #617), or a real bucket if the store settings are
    exported."""
    home = tempfile.mkdtemp(prefix="ietf-llm-tests-home-")
    _session_homes.append(home)
    dropped = [
        name
        for name in os.environ
        if name.startswith("IETF_LLM_") and name not in _KEPT_VARS
    ]
    for name in ("HOME", "USERPROFILE", REAL_HOME_VAR, *dropped):
        _saved_env[name] = os.environ.get(name)
    os.environ.setdefault(REAL_HOME_VAR, os.path.expanduser("~"))
    os.environ["HOME"] = home
    os.environ["USERPROFILE"] = home
    for name in dropped:
        del os.environ[name]


def pytest_unconfigure(config: pytest.Config) -> None:  # noqa: ARG001
    for name, value in _saved_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    for home in _session_homes:
        shutil.rmtree(home, ignore_errors=True)


def _refuse_gather_child(_spec: object) -> List[str]:
    raise AssertionError(
        "this test would spawn a real gather child; use the "
        "`gather_in_process` fixture (stubbed pipeline) or "
        "`real_gather_child` (the actual subprocess)"
    )


@pytest.fixture(autouse=True, scope="session")
def _no_stray_gather_child() -> Iterable[Callable[..., List[str]]]:
    """Fail fast if anything would start a real gather child without asking for one.

    A forgotten opt-in would otherwise run the real pipeline in a subprocess,
    against the network. Session-wide, so a job still running after its test
    cannot start one either. Tests that substitute their own `_child_command`,
    or that request `real_gather_child`, are unaffected. Yields the real one."""
    from ietf_llm.gather import pipeline

    real = pipeline._child_command
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pipeline, "_child_command", _refuse_gather_child)
        yield real


@pytest.fixture
def gather_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the gather pipeline in-process, not in a subprocess.

    Production spawns a child so a CPU-heavy stage can't stall the server, but a
    test that stubs `run_gather` or the stages by monkeypatch needs the pipeline
    in its own process: the patch is invisible across a process boundary. Only
    those tests opt in (module-level `pytestmark`), because a child is where the
    cache sync's state has to cross a boundary, and an in-process run hides every
    bug there. The real child path is `real_gather_child` below."""
    monkeypatch.setenv("IETF_LLM_GATHER_INPROCESS", "1")


@pytest.fixture
def real_gather_child(
    monkeypatch: pytest.MonkeyPatch,
    _no_stray_gather_child: Callable[..., List[str]],
) -> None:
    """Let a test run the gather pipeline in a real child process (see
    `_no_stray_gather_child`), with the in-process flag cleared."""
    from ietf_llm.gather import pipeline

    monkeypatch.delenv("IETF_LLM_GATHER_INPROCESS", raising=False)
    monkeypatch.setattr(pipeline, "_child_command", _no_stray_gather_child)


_REAL_NUDGE_CLAIM: Any = None


@pytest.fixture(autouse=True, scope="session")
def _short_nudge_everywhere() -> Iterable[None]:
    """The first participation reminder in a process is the full text and every
    later one a single line, so a test comparing two calls (wire vs direct, cloud
    vs local) would see them differ. Give every call the short form; tests of the
    once-per-process behaviour opt back in with `once_per_process_nudge`."""
    global _REAL_NUDGE_CLAIM  # noqa: PLW0603
    from ietf_llm.mcp import banners

    _REAL_NUDGE_CLAIM = banners._claim_full_nudge
    banners._claim_full_nudge = lambda: False
    yield
    banners._claim_full_nudge = _REAL_NUDGE_CLAIM


@pytest.fixture
def once_per_process_nudge(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.mcp import banners

    monkeypatch.setattr(banners, "_claim_full_nudge", _REAL_NUDGE_CLAIM)
    monkeypatch.setattr(banners, "_full_nudge_shown", False)


@pytest.fixture(autouse=True)
def _no_seed_network(monkeypatch: pytest.MonkeyPatch) -> None:
    # Never reach the real seed store over the network during tests (the baked
    # default IETF_LLM_SEED_URL is a live host). Seed tests opt in by setting it
    # to a local file store; the disable tests set it explicitly.
    monkeypatch.setenv("IETF_LLM_SEED_URL", "off")


@pytest.fixture(autouse=True)
def _reset_seed_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the seed-catalog in-process refresh throttle before each test — it is
    process-global, so it would otherwise leak across the per-test isolated caches
    and suppress a legitimate refresh. The background refresh runs inline so tests
    are deterministic."""
    from ietf_llm.seed import catalog

    catalog.reset_state()
    monkeypatch.setattr(catalog, "RUN_INLINE", True)


@pytest.fixture(autouse=True)
def _isolated_etag_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test its own process-default ETag store, so a fetch that
    revalidates through it neither reads nor writes the real `~/.cache` one."""
    from ietf_llm.gather.sources import datatracker
    from ietf_llm.gather.sources.http_cache import HttpCache

    store = HttpCache(str(tmp_path / ".etag-store"), persist_at_exit=False)
    monkeypatch.setattr(datatracker, "_DEFAULT_CACHE", store)


@pytest.fixture(autouse=True)
def _reset_host_cooldowns() -> Iterable[None]:
    """Clear the per-host cool-downs, which are process-global: a test that
    drives a host to 429 must not leave the next test's requests refused."""
    from ietf_llm.net import http_governor

    http_governor.reset()
    yield
    http_governor.reset()


@pytest.fixture(autouse=True)
def _reset_health_sweep() -> None:
    """Drop the /health freshness-sweep cache before each test — it is
    process-global and would otherwise serve one test's corpora to the next."""
    from ietf_llm.mcp import http_app

    http_app._reset_sweep_cache()


@pytest.fixture(autouse=True)
def _empty_model_cache() -> Iterable[None]:
    """Start and end each test with an empty embedding-model cache.

    `_MODEL_CACHE` is process-global and a test installs its stub by assigning
    `_MODEL_CACHE["stub"]` directly, which nothing undoes. Under another test
    order a later test that expects no model (or its own, differently sized,
    stub) would find the leftover one."""
    from ietf_llm.embeddings import models, query_model

    cache = models._MODEL_CACHE  # noqa: SLF001
    cache.clear()
    query_model.reset_verdicts()
    query_model.set_log_verbosity(None)
    yield
    cache.clear()
    query_model.reset_verdicts()
    query_model.set_log_verbosity(None)


#: How long a test's leftover gather job gets to finish before the test fails.
_DRAIN_S = 5.0


def _drain_gather_queue(jobs: "queue.Queue[Any]", deadline: float) -> bool:
    """Wait until every spec on `jobs` has been taken and finished; False if one
    is still running at `deadline`, or is queued with no worker alive to take it.

    `unfinished_tasks` counts a spec from `put` until its worker's `task_done`,
    which comes after the worker's cleanup. `_jobs` is not enough: a spec can be
    on the queue without an entry there (#616)."""
    from ietf_llm.gather import runner as gather_runner

    with jobs.all_tasks_done:
        while jobs.unfinished_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not any(w.is_alive() for w in gather_runner._workers):
                return False
            jobs.all_tasks_done.wait(min(remaining, 0.05))
    return True


def _settle_gather_work(jobs: "queue.Queue[Any]") -> None:
    """Wait for the gather work on `jobs` to finish; if some is still left, drop
    the queued specs, stop the running jobs and fail the test."""
    from ietf_llm.gather import runner as gather_runner

    if _drain_gather_queue(jobs, time.monotonic() + _DRAIN_S):
        return
    dropped = []
    while True:
        try:
            spec = jobs.get_nowait()
        except queue.Empty:
            break
        dropped.append(spec.corpus)
        jobs.task_done()
    with gather_runner._registry_lock:
        for corpus in dropped:
            gather_runner._jobs.pop(corpus, None)
            gather_runner._cancel_tokens.pop(corpus, None)
            gather_runner._cancel_events.pop(corpus, None)
            gather_runner._lease_watches.pop(corpus, None)
        running = sorted(gather_runner._jobs)
        for event in gather_runner._cancel_events.values():
            event.set()
    # Let the stopped jobs unwind here, or the next test's drain waits on them.
    stopped = _drain_gather_queue(jobs, time.monotonic() + _DRAIN_S)
    pytest.fail(
        f"gather work outlived the test: running {running}"
        f"{'' if stopped else ' (still running after a stop)'}, "
        f"queued (now dropped) {dropped}"
    )


@pytest.fixture(autouse=True)
def _drain_gather_worker(monkeypatch: pytest.MonkeyPatch) -> Iterable[None]:  # noqa: ARG001
    """Fail a test that leaves gather work behind, after waiting for any job it
    started to finish.

    The workers are process-wide daemons, so a job can outlive the test that
    queued it and run in the next test's environment, or in none. Requesting
    `monkeypatch` makes this teardown run before the test's patches are undone,
    so a job finishes in the sandbox it started in. A fixture that holds a
    context (`mock_aws`) is torn down before this, so it settles the work
    itself before leaving that context."""
    from ietf_llm.gather import runner as gather_runner

    # Bound now: a test may patch `_queue` itself.
    jobs = gather_runner._queue
    yield
    _settle_gather_work(jobs)


@pytest.fixture(autouse=True)
def _clear_gather_runner_stop() -> Iterable[None]:
    """`gather.runner.shutdown` is one-way for a process, and a test that runs the
    HTTP app's lifespan with gather on calls it, which left every later gather in
    the process refused. Clear it after each test. Autouse fixtures are set up in
    name order, so this one is torn down after `_drain_gather_worker` has let the
    worker finish."""
    yield
    from ietf_llm.gather import runner as gather_runner

    gather_runner._shutdown.clear()
    gather_runner._shutdown_ran.clear()


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Sandbox $HOME for the duration of one test.

    Anything the code does with ~/.cache or ~/.config lands under
    tmp_path/.cache or tmp_path/.config and is cleaned up by pytest.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows
    # An ambient IETF_LLM_CACHE_DIR / _CONFIG_DIR would point the code at a
    # real corpus and defeat the HOME sandbox -- clear them so tests stay
    # isolated regardless of the developer's environment.
    monkeypatch.delenv("IETF_LLM_CACHE_DIR", raising=False)
    monkeypatch.delenv("IETF_LLM_CONFIG_DIR", raising=False)
    monkeypatch.delenv("IETF_LLM_INDEX_DIR", raising=False)
    return tmp_path


def _reset_cloud_store_state() -> None:
    """Drop the process's stores and the resolve cache, so one test's store (and
    its cached pointers) is never served to the next."""
    from ietf_llm.store.cloud import _clear_resolve_cache
    from ietf_llm.store.corpus import install_stores

    install_stores(None)
    _clear_resolve_cache()


@pytest.fixture(autouse=True)
def _fresh_process_stores() -> Iterable[None]:
    """Each test builds its stores from its own environment, as a fresh process
    would."""
    from ietf_llm.store.corpus import install_stores

    install_stores(None)
    yield
    install_stores(None)


@pytest.fixture(autouse=True, scope="session")
def _serialised_moto() -> Iterable[None]:
    """Handle one moto request at a time, in-process (`mock_aws`) or served
    (`ThreadedMotoServer`).

    moto is not thread-safe: a conditional put checks its precondition and then
    writes with nothing stopping another thread between the two, and replacing a
    key closes the buffer a concurrent read of it is still using. S3 makes each
    request atomic, so serialising moto's handling matches it, while the code
    under test still issues its requests concurrently.

    A no-op without moto, so an install without the test extras (the Windows
    job) can still run the tests that do not use it."""
    import threading

    try:
        from moto.core.botocore_stubber import BotocoreStubber
        from moto.core.utils import convert_to_flask_response
    except ImportError:
        yield
        return

    lock = threading.RLock()
    in_process = BotocoreStubber.process_request
    served = convert_to_flask_response.__call__

    def _in_process(self: BotocoreStubber, request: Any) -> Any:
        with lock:
            return in_process(self, request)

    def _served(self: convert_to_flask_response, args: Any = None, **kwargs: Any) -> Any:
        with lock:
            return served(self, args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(BotocoreStubber, "process_request", _in_process)
        patch.setattr(convert_to_flask_response, "__call__", _served)
        yield


@pytest.fixture
def cloud_replica(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterable[Path]:
    """Select the cloud backend through the real environment, over an in-process
    moto S3 bucket holding both the version content and the control-plane keys.

    Every module reaches the store through `get_corpus_store`, so nothing is
    patched by name and a module that binds that name cannot bypass it. Yields
    the scratch directory the store stages versions onto."""
    import boto3
    from moto import mock_aws

    from ietf_llm.gather import runner as gather_runner

    jobs = gather_runner._queue
    scratch = isolated_home / "store" / "scratch"
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket")
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(scratch))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    _reset_cloud_store_state()
    try:
        with mock_aws():
            boto3.client("s3").create_bucket(Bucket="test-bucket")
            yield scratch
            # Inside the mock, or a leftover job's S3 calls go to the network.
            _settle_gather_work(jobs)
    finally:
        _reset_cloud_store_state()


@pytest.fixture
def inject_cloud_store(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterable[Callable[[Any], None]]:
    """Install a hand-built cloud store (an in-memory control plane, a store
    sharing a bucket with a second writer) as the one `get_corpus_store` returns.

    The store becomes the process's own, with a cloud config store over its
    control plane, and the backend is selected through the environment, so
    every module that binds `get_corpus_store` reaches it; patching the name in
    a few modules leaves the rest on the local store."""
    import boto3
    from moto import mock_aws

    from ietf_llm.config.store import CloudConfigStore
    from ietf_llm.gather import runner as gather_runner
    from ietf_llm.store.corpus import ProcessStores, install_stores

    jobs = gather_runner._queue

    def inject(store: Any) -> None:
        monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
        monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://injected")
        monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(store._scratch))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
        _reset_cloud_store_state()
        install_stores(ProcessStores(store, CloudConfigStore(store._control)))
        boto3.client("s3").create_bucket(Bucket="injected")

    try:
        with mock_aws():
            yield inject
            _settle_gather_work(jobs)
    finally:
        _reset_cloud_store_state()


@pytest.fixture(autouse=True)
def _no_groups_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the chartered-group mirror's refresh off the network.

    Housekeeping runs it after every gather, so any test that drives the CLI
    end to end would otherwise fetch the live Datatracker (about 130 bulk
    requests, then ~900 charters) and stall for minutes. A fetcher returning
    None is a failed fetch, which the writer already tolerates. Tests of the
    writer inject their own `fetch` / `charter_fetch`.
    """
    from ietf_llm.gather.sources import groups

    monkeypatch.setattr(groups, "_fetch_all", lambda url, verbosity: None)
    monkeypatch.setattr(groups, "_fetch_charter", lambda doc, rev: None)


@pytest.fixture(autouse=True)
def _no_datatracker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub Datatracker-touching code paths in every test.

    The real calls hit https://datatracker.ietf.org/ — fine in production
    but a CI-fragility nightmare. Tests that want to exercise these
    surfaces should monkeypatch this fixture out, or directly invoke
    the relevant Registry method (for roles) or stub `_get_json` in
    `datatracker_history` (for governance events).
    """
    from ietf_llm.people import build as people
    from ietf_llm.gather.sources import (
        ballots,
        datatracker,
        datatracker_github,
        datatracker_history,
        datatracker_people,
        document_authors,
        drafts,
        github_users,
    )

    def _noop(wg: str, registry: object, verbose: object) -> None:  # noqa: ARG001
        return

    monkeypatch.setattr(people, "_ingest_datatracker_roles", _noop)
    # Block the document/state/roles JSON API at the network boundary.
    # get_wg_documents -> draft_state_slugs() / iter_group_documents() both
    # route through this; with it returning None the draft-state map is
    # empty (state recorded as None, drafts still embed) and document
    # listing is empty. Tests exercising these stub iter_group_documents /
    # draft_state_slugs on the drafts module, or this attribute directly.
    monkeypatch.setattr(
        datatracker, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # Block the GitHub-username profile-resource lookups (the new linking
    # pass) at the network boundary. With `_get_json` returning None the
    # index build aborts and the pass is a no-op. Tests exercising the
    # link path monkeypatch this attribute with canned responses.
    monkeypatch.setattr(
        datatracker_github, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # Block the mail-address → person-id resolver (the mail-reconciliation
    # pass) at the network boundary. With `_get_json` returning None each
    # chunk is treated as a transient failure and the pass is a no-op. Tests
    # exercising it monkeypatch this attribute with canned responses.
    monkeypatch.setattr(
        datatracker_people, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # Block HTTP calls from datatracker_history at the network boundary;
    # the real fetch_* functions still run, they just receive None and
    # return []. Tests that want to exercise the parsing path
    # monkeypatch this same attribute to supply canned responses.
    monkeypatch.setattr(
        datatracker_history, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # Same treatment for the ballot fetcher — the timeline build calls
    # into it now, and we don't want any test that builds a timeline
    # to hit datatracker.ietf.org. Tests exercising ballot parsing
    # monkeypatch this attribute to supply canned ballot responses.
    monkeypatch.setattr(
        ballots, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # Block the per-document authorship/affiliation lookups. This one has
    # its own binding to patch: `document_authors` does `from .datatracker
    # import _get_json`, so rebinding the attribute on `datatracker` above
    # leaves its copy pointing at the real function. With it returning
    # None every document falls back to the draft text, which is also what
    # an offline gather does. Tests exercising the authoritative path stub
    # this attribute with canned rows.
    monkeypatch.setattr(
        document_authors, "_get_json",
        lambda path_or_url, timeout=10.0: None,  # noqa: ARG005
    )
    # `drafts` also binds `_get_json` by name (the draft revision lookup).
    monkeypatch.setattr(
        drafts, "_get_json",
        lambda path_or_url, timeout=10.0, **_kw: None,  # noqa: ARG005
        raising=False,
    )
    # Block GitHub user lookups too — tests that want to exercise the
    # name-resolution path stub `_fetch_one` (or `resolve_logins`)
    # directly. Default: act as if every login is uncacheable
    # transient-failure, so the registry's canonical_name stays unchanged.
    monkeypatch.setattr(
        github_users, "_fetch_one",
        lambda login, headers, verbose: github_users._Outcome(  # noqa: ARG005
            name=None, cacheable=False,
        ),
    )


# --- Helpers for building synthetic corpus files ---------------------------


def write_eml(
    cache_root: Path,
    wg: str,
    list_name: str,
    uid: int,
    subject: str,
    from_addr: str,
    date: str,
    body: str = "body text",
) -> Path:
    """Create one .eml file in the IMAP cache layout that mbox.py uses:

        <cache_root>/.cache/ietf-llm/imap-cache/<wg>/<list_name>/<uid>.eml
    """
    imap_dir = (
        cache_root / ".cache" / "ietf-llm" / "imap-cache" / wg / list_name
    )
    imap_dir.mkdir(parents=True, exist_ok=True)
    msg = email.message.EmailMessage(policy=email.policy.default)
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["Date"] = date
    msg.set_content(body)
    path = imap_dir / f"{uid}.eml"
    path.write_bytes(bytes(msg))
    return path


def write_github_archive(
    cache_root: Path,
    wg: str,
    repo: str,
    issues: Iterable[dict[str, Any]],
    pulls: Iterable[dict[str, Any]] | None = None,
    labels: Iterable[dict[str, Any]] | None = None,
) -> Path:
    """Create a GitHub archive JSON in the post-reorg cache layout:

        <cache_root>/.cache/ietf-llm/<wg>/files/github/<slug>.json

    `pulls` / `labels` are omitted from the JSON entirely when not given,
    matching the REST-fallback archive shape (which has neither) — so a
    test that passes only issues exercises the degraded-archive path.
    """
    archives_dir = (
        cache_root / ".cache" / "ietf-llm" / wg / "files" / "github"
    )
    archives_dir.mkdir(parents=True, exist_ok=True)
    slug = repo.replace("/", "-").lower()
    path = archives_dir / f"{slug}.json"
    payload: dict[str, Any] = {
        "repo": repo,
        "timestamp": "2026-05-26T00:00:00Z",
        "issues": list(issues),
    }
    if pulls is not None:
        payload["pulls"] = list(pulls)
    if labels is not None:
        payload["labels"] = list(labels)
    path.write_text(json.dumps(payload))
    return path


def make_pull(
    number: int,
    title: str,
    state: str = "MERGED",
    labels: list[str] | None = None,
    author: str = "alice",
    updated_at: str = "2026-05-01T00:00:00Z",
    body: str = "pull body",
    comments: list[dict[str, Any]] | None = None,
    reviews: list[dict[str, Any]] | None = None,
    merged_by: str | None = "bob",
    merge_oid: str | None = "0123456789abcdef0123456789abcdef01234567",
) -> dict[str, Any]:
    """Build a pull-request dict matching the archive.json schema."""
    merged = state.upper() == "MERGED"
    return {
        "number": number,
        "title": title,
        "state": state,
        "author": author,
        "createdAt": updated_at,
        "updatedAt": updated_at,
        "closedAt": updated_at if state.upper() != "OPEN" else None,
        "mergedAt": updated_at if merged else None,
        "mergedBy": merged_by if merged else None,
        "mergeCommit": {"oid": merge_oid} if merged and merge_oid else None,
        "baseRefName": "main",
        "headRefName": f"branch-{number}",
        "labels": labels or [],
        "body": body,
        "comments": comments or [],
        "reviews": reviews or [],
    }


def make_review(
    author: str = "bob",
    state: str = "APPROVED",
    body: str = "",
    created_at: str = "2026-05-02T00:00:00Z",
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a PR review dict. Inline comments carry no author of their
    own in the real archive — only position, body and timestamps."""
    return {
        "author": author,
        "state": state,
        "body": body,
        "createdAt": created_at,
        "updatedAt": created_at,
        "comments": comments or [],
    }


def write_cache_file(
    cache_root: Path, wg: str, name: str, content: str = "x"
) -> Path:
    """Drop a file into <cache_root>/.cache/ietf-llm/<wg>/files/<name>.

    `name` can include subdirectories (e.g. `digests/issues.md`); any
    parent directories needed for the target path are created.
    """
    files_dir = cache_root / ".cache" / "ietf-llm" / wg / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    path = files_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def make_issue(
    number: int,
    title: str,
    state: str = "open",
    labels: list[str] | None = None,
    author: str = "alice",
    updated_at: str = "2026-05-01T00:00:00Z",
    body: str = "issue body",
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an issue dict matching the archive.json schema."""
    return {
        "number": number,
        "title": title,
        "state": state,
        "author": author,
        "createdAt": updated_at,
        "updatedAt": updated_at,
        "labels": labels or [],
        "body": body,
        "comments": comments or [],
    }

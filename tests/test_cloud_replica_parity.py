"""A read tool must answer the same on a fresh cloud replica as on the local
backend that gathered the corpus.

Seed two corpora (and the chartered-group mirror) on the local backend, record
every corpus-reading tool's output through the registered MCP tool wrappers,
publish to an S3-compatible bucket (moto) through the env-selected store, wipe
the local cache and the replica's scratch directory, and record again. A tool
that composes a path from the local cache directory instead of going through the
store (issues #223, #296, #373) answers "not gathered" on the replica and fails
here.

The tool list comes from the registry, so a tool added without an entry in
`PARITY` or `EXEMPT` fails `test_every_registered_tool_is_classified` until
someone decides how it is covered.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple, Optional

import boto3
import pytest
from moto import mock_aws

from ietf_llm import embeddings
from ietf_llm.embeddings.search import build_index
from ietf_llm.embeddings.topics import generate_topics
from ietf_llm.formats import meeting_registration, plenary_attendance
from ietf_llm.gather.sources import singleton_sync
from ietf_llm.gather.sources.citations import scan_citations, write_citations_digest
from ietf_llm.gather.sources.message_citations import (
    scan_message_citations,
    write_message_citations_digest,
)
from ietf_llm.log import Verbosity
from ietf_llm.mcp import debug_log
from ietf_llm.mcp.server import _register_tools
from ietf_llm.paths import get_cache_dir, get_index_dir, get_wg_file_cache_dir
from ietf_llm.singletons import groups as group_reader
from ietf_llm.store.cloud import _clear_resolve_cache
from ietf_llm.store.corpus import get_corpus_store

from conftest import write_cache_file

pytest.importorskip("mcp.server.mcpserver")
from mcp.server.mcpserver import MCPServer  # noqa: E402

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
    "IETF_LLM_STORE_ENDPOINT_URL",
    "AWS_PROFILE",
    "AWS_ENDPOINT_URL",
)

CORPUS = "wg"
OTHER = "otherwg"
THREAD = "threads/2026-04-10-mlkem.md"
FORK = "threads/2026-04-12-fork.md"
DRAFT = "draft-ietf-wg-foo"
#: An individual draft has no owning group, so finding it sweeps every corpus.
INDIVIDUAL = "draft-someone-foo"
MSG_URL = "https://mailarchive.ietf.org/arch/msg/wg/aaa/"
#: Carries the IETF-wide attendance records `person_attendance` reads.
IETF = plenary_attendance.PLENARY_GROUP

#: Tools whose cloud behaviour is not a corpus-tree read, with why. A tool here
#: is covered elsewhere or has nothing to compare.
EXEMPT: dict[str, str] = {
    "draft_status": "live Datatracker lookup",
    "review_record": "live Datatracker lookup",
    "meeting_schedule": "live Datatracker lookup",
    "suggest_github_repos": "live GitHub lookup, gather-gated",
    "start_gather": "writes; gather control plane",
    "stop_gather": "writes; gather control plane",
    "gather_status": "reads the control plane, not the corpus tree",
    "get_session_log": "debug telemetry, no corpus",
    "get_rfc_info": "RFC singleton, read through helpers in test_cloud_singletons.py",
    "get_rfc_section": "RFC singleton (tests/test_cloud_singletons.py)",
    "search_rfc_index": "RFC singleton, read through helpers in test_cloud_singletons.py",
    "search_rfc_text": "RFC singleton (tests/test_cloud_singletons.py)",
    "search_groups": "needs the charter index (tests/test_cloud_singletons.py)",
    "find_efforts": "effort catalog singleton (tests/test_cloud_singletons.py)",
    "read_ietf_interpretation_norms": "static text, no corpus",
    "read_ietf_participation_norms": "static text, no corpus",
}

#: tool -> argument sets to call it with (several where a mode reads a
#: different file). Order matters: `list_corpora` is last so that every corpus
#: has been staged by then and its source inventory is comparable unnormalised;
#: the cold listing has its own test.
PARITY: dict[str, list[dict[str, Any]]] = {
    "overview": [{"corpus": CORPUS}],
    "list_files": [{"corpus": CORPUS}],
    "list_labels": [{"corpus": CORPUS}],
    "which_corpus": [{"query": "mlkem key exchange"}],
    "read_digest": [{"corpus": CORPUS}, {"corpus": CORPUS, "kind": "issues"}],
    "search_corpus": [{"corpus": CORPUS, "query": "mlkem"}],
    "search_corpora": [
        {"corpora": [CORPUS], "query": "mlkem"},
        {"corpora": [CORPUS, OTHER], "query": "mlkem"},
    ],
    "find_related": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 0}],
    "read_topic": [{"corpus": CORPUS, "query": "MLKEM", "limit": 5}],
    "find_replies": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 1}],
    "tally_positions": [{"corpus": CORPUS, "file": THREAD}],
    "get_chunk_text": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 0}],
    "get_chunks_batch": [
        {"corpus": CORPUS, "requests": [{"file": THREAD, "chunk_idx": 0}]}
    ],
    "read_file_section": [{"corpus": CORPUS, "file": THREAD}],
    "get_by_url": [{"corpus": CORPUS, "url": MSG_URL}],
    "get_issue": [{"corpus": CORPUS, "number": "1"}],
    "get_draft": [{"name": DRAFT}, {"name": INDIVIDUAL}],
    "draft_authors": [{"name": DRAFT}, {"name": INDIVIDUAL}],
    "list_drafts": [{"corpus": CORPUS}],
    "list_meetings": [{"corpus": CORPUS}],
    "read_minutes": [{"corpus": CORPUS, "meeting": "ietf125"}],
    "grep_corpus": [{"corpus": CORPUS, "pattern": "MLKEM"}],
    "find_citations": [{"corpus": CORPUS, "draft_name": DRAFT}],
    "find_message_citations": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 1}],
    "get_group_info": [{"acronym": CORPUS}],
    "list_milestones": [{"group": CORPUS}],
    "group_timeline": [{"acronym": CORPUS}],
    "person_attendance": [{"person": "Alice Example"}],
    "list_corpora": [{}],
}

#: Text the seeded data must put in a tool's answer, so that a tool that answers
#: "no digest" or "no replies" on both sides cannot pass for parity.
MUST_SHOW = {
    "find_citations": THREAD,
    "find_message_citations": FORK,
    "find_replies": "Bob",
    "list_milestones": "Submit the foo draft",
    "group_timeline": "Charter approved",
    "get_group_info": "Submit the foo draft",
    "person_attendance": "IETF 108",
}

#: What each tool says when the corpus is not on the replica. Anything not
#: listed answers "Unknown corpus".
ABSENT_SAYS = {
    "list_corpora": "no corpora gathered",
    "which_corpus": "No gathered corpus has a topic map",
    "search_corpora": "not gathered",
    "get_draft": "No cached draft",
    "draft_authors": "No cached copy",
    "get_group_info": "has not been published",
    "list_milestones": "has not been published",
    "group_timeline": "has not been published",
    "person_attendance": "is not available here",
}


class _Stub:
    """Content-aware: an axis per keyword, so the two corpora separate."""

    _AXES = {"mlkem": 0, "dnssec": 1}

    def embed(self, text: str) -> list[float]:
        low = text.lower()
        vec = [0.0] * 8
        vec[self._AXES[max(self._AXES, key=low.count)]] = 1.0
        return vec

    def embed_multi(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def _thread(subject: str, keyword: str) -> str:
    return (
        f"# {subject}\n\n**Span:** 2026-04-01 → 2026-04-02\n**Messages:** 1\n\n"
        f"## Messages\n\n### [1] 2026-04-02 10:00 — Alice\n\n"
        + f"{keyword} " * 30
        + "\n"
    )


_MAIN_THREAD = (
    "# MLKEM\n\n## Messages\n\n"
    "### [1] 2026-04-10 09:00 — Alice\n\n_Subject:_ MLKEM\n"
    f"_Archived-At:_ {MSG_URL}\n\nBody about MLKEM. See {DRAFT}.\n\n"
    "### [2] 2026-04-11 09:00 — Bob (reply to [1])\n\n_Subject:_ Re: MLKEM\n"
    "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/bbb/\n\n"
    "A reply. I support this.\n"
)

#: Cites the main thread's first message by its archive link.
_FORK_THREAD = (
    "# Fork\n\n## Messages\n\n"
    "### [1] 2026-04-12 09:00 — Carol\n\n_Subject:_ Fork\n"
    "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/ccc/\n\n"
    f"Forking per {MSG_URL} and mlkem.\n"
)

_DRAFT_TEXT = (
    "Internet-Draft\n\n1. Intro\n\n   Hello.\n\nAuthors' Addresses\n\n"
    "   Alice\n   Email: a@example.com\n"
)


def _seed_groups() -> None:
    """The chartered-group mirror a gather would have written."""
    files = Path(group_reader.groups_files_dir())
    (files / "charters").mkdir(parents=True)
    (files / "groups.json").write_text(
        json.dumps(
            [
                {
                    "acronym": CORPUS,
                    "name": "Test Group",
                    "type": "wg",
                    "state": "active",
                    "area": "wit",
                    "area_name": "Web and Internet Transport",
                    "description": "Post-quantum key exchange.",
                }
            ]
        )
    )
    (files / "charters" / f"{CORPUS}.md").write_text("The group does MLKEM.\n")
    (files / "milestones.json").write_text(
        json.dumps(
            {CORPUS: [{"desc": "Submit the foo draft", "due": "2099-01-01", "docs": [DRAFT]}]}
        )
    )
    (files / "timeline.json").write_text(
        json.dumps(
            {CORPUS: [{"t": "2026-03-01", "title": "Charter approved", "kind": "charter-approved"}]}
        )
    )


def _seed_attendance(home: Path) -> None:
    """The `ietf` corpus with only its attendance records, in the writers' format."""
    plenary = plenary_attendance.PlenaryAttendance(
        sessions=[
            plenary_attendance.PlenarySession(
                "28240", "108", "2020-07-27", "IETF Plenary", ["1"]
            )
        ],
        people={"1": "Alice Example"},
    )
    registration = meeting_registration.RegistrationRecord(
        meetings=[
            meeting_registration.MeetingRegistration(
                "108", "2020-07-27", [meeting_registration.Registrant("1", ["remote"], False)]
            )
        ],
        people={"1": "Alice Example"},
    )
    write_cache_file(home, IETF, "attendance/plenary.json", plenary_attendance.dump(plenary))
    write_cache_file(
        home, IETF, "attendance/registration.json", meeting_registration.dump(registration)
    )
    (Path(get_cache_dir()) / IETF / "last-gathered").write_text(
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _seed(home: Path) -> None:
    """Every artefact kind a read tool consumes, on the local backend."""
    for name, keyword in ((CORPUS, "mlkem"), (OTHER, "dnssec")):
        for n in range(8):  # over the topic-map floor
            write_cache_file(
                home, name, f"threads/2026-04-0{n + 1}-{keyword}-{n}.md",
                _thread(f"{keyword} item {n}", keyword),
            )
    write_cache_file(home, CORPUS, THREAD, _MAIN_THREAD)
    write_cache_file(home, CORPUS, FORK, _FORK_THREAD)
    write_cache_file(home, CORPUS, "digests/index.md", "# wg digest\nhello\n")
    write_cache_file(
        home, CORPUS, "digests/threads.md",
        "# wg: threads\n\n| Subject | Msgs | Participants | First | Last | File |\n"
        "|---|---|---|---|---|---|\n"
        f"| MLKEM | 2 | 2 | 2026-04-10 | 2026-04-11 | `{THREAD}` |\n",
    )
    write_cache_file(
        home, CORPUS, "digests/issues.md",
        "# wg: issues\n\n## org/repo\n\n"
        "| # | State | Title | Labels | Comments | Updated | Author |\n"
        "|---|---|---|---|---|---|---|\n"
        "| 1 | OPEN | First | x | 0 | 2026-05-14 | Mark |\n",
    )
    write_cache_file(
        home, CORPUS, "group.md", "# wg\n**Name:** Test Group\n**Status:** active\n"
    )
    write_cache_file(
        home, CORPUS, "issues/org-repo/1.md",
        "# First\n\nbody of issue 1\n\n_Labels:_ x\n",
    )
    write_cache_file(
        home, CORPUS, "meetings/ietf125/minutes.md", "# minutes\nAlice said things\n"
    )
    for draft in (DRAFT, INDIVIDUAL):
        write_cache_file(home, CORPUS, f"drafts/{draft}-00.txt", _DRAFT_TEXT)
    files = get_wg_file_cache_dir(CORPUS)
    # Through the gather's own writers, so the readers see what a gather leaves.
    write_citations_digest(files, scan_citations(files, verbose=Verbosity.QUIET), Verbosity.QUIET)
    write_message_citations_digest(files, scan_message_citations(files), Verbosity.QUIET)
    root = Path(get_cache_dir()) / CORPUS
    (root / "last-gathered").write_text(
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    (root / "documents.json").write_text(
        json.dumps({DRAFT: {"expires": "2099-01-01T00:00:00Z", "state": "active"}})
    )
    for name in (CORPUS, OTHER):
        build_index(
            name, get_wg_file_cache_dir(name), model_name="stub",
            verbose=Verbosity.QUIET,
        )
        # The sidecar the publish-time routing merge reads.
        assert generate_topics(name, verbose=Verbosity.QUIET)
        assert (Path(get_index_dir()) / name / "topics.json").exists()
    _seed_groups()
    _seed_attendance(home)


def _server(monkeypatch: pytest.MonkeyPatch) -> MCPServer:
    """The real registry with every gate open, so no tool is hidden from the
    classification check; the gates are closed again before any call."""
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    monkeypatch.setattr(debug_log, "_enabled", True)
    server = MCPServer("t")
    _register_tools(server)
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    monkeypatch.setattr(debug_log, "_enabled", False)
    return server


def _record(
    server: MCPServer,
    keep: Optional[Callable[[str, dict[str, Any]], bool]] = None,
) -> dict[str, str]:
    """Call each parity tool through its registered wrapper; one output per
    (tool, argument set). An exception is recorded, not raised, so a tool that
    breaks on the replica shows up as a difference."""

    async def run() -> dict[str, str]:
        out: dict[str, str] = {}
        for name, arg_sets in PARITY.items():
            for args in arg_sets:
                if keep is not None and not keep(name, args):
                    continue
                key = f"{name} {json.dumps(args, sort_keys=True)}"
                try:
                    result = await server.call_tool(name, args)
                    out[key] = "".join(getattr(c, "text", "") for c in result.content)
                except Exception as exc:  # noqa: BLE001
                    out[key] = f"EXC {type(exc).__name__}: {exc}"
        return out

    return asyncio.run(run())


def _tool(key: str) -> str:
    return key.split(" ", 1)[0]


def _diff(local: dict[str, str], cloud: dict[str, str]) -> str:
    return "\n".join(
        k + "\n" + "\n".join(
            difflib.unified_diff(
                local[k].splitlines(), cloud[k].splitlines(), "local", "cloud",
                lineterm="", n=0,
            )
        )
        for k in local
        if local[k] != cloud.get(k)
    )


@pytest.fixture
def replica(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Cloud backend over moto S3, selected through the environment as a real
    deployment does. Yields the scratch directory."""
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setitem(embeddings._MODEL_CACHE, "stub", _Stub())
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        yield isolated_home / "scratch"
    _clear_resolve_cache()


def _go_cloud(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket")
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(scratch))
    _clear_resolve_cache()


def _staged(scratch: Path) -> set[str]:
    """Corpora with a materialised version on this replica."""
    if not scratch.exists():
        return set()
    return {p.name for p in scratch.iterdir() if p.is_dir() and not p.name.startswith("_")}


class Published(NamedTuple):
    server: MCPServer
    scratch: Path
    local: dict[str, str]


@pytest.fixture
def published(
    replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Published:
    """Both corpora and the group mirror recorded on the local backend, then
    published, and the host reset to a fresh replica of the bucket."""
    server = _server(monkeypatch)
    _seed(isolated_home)
    local = _record(server)

    # A tool that answers "not gathered" locally has nothing to compare.
    empty = {
        key: text[:160]
        for key, text in local.items()
        if text.startswith("EXC ")
        or ABSENT_SAYS.get(_tool(key), "Unknown corpus") in text
        or MUST_SHOW.get(_tool(key), text) not in text
    }
    assert not empty, empty

    _go_cloud(replica, monkeypatch)
    store = get_corpus_store()
    for name in (CORPUS, OTHER, IETF):
        store.publish(name, str(Path(get_cache_dir()) / name))
    with singleton_sync.leased(group_reader.GROUPS_CORPUS, Verbosity.QUIET) as held:
        assert held is not None and held.publish_index(group_reader.groups_dir())

    for name in (CORPUS, OTHER, IETF, group_reader.GROUPS_DIR):
        shutil.rmtree(Path(get_cache_dir()) / name)
    shutil.rmtree(replica, ignore_errors=True)
    _clear_resolve_cache()
    return Published(server, replica, local)


def test_every_registered_tool_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = {t.name for t in asyncio.run(_server(monkeypatch).list_tools())}
    classified = set(PARITY) | set(EXEMPT)
    assert not set(PARITY) & set(EXEMPT), "a tool is both compared and exempt"
    assert registered - classified == set(), (
        "new tool(s) with no cloud-replica coverage: add each to PARITY (with "
        "arguments that return seeded data) or to EXEMPT (with the reason)"
    )
    assert classified - registered == set(), "stale entries for tools that no longer exist"


def test_a_fresh_replica_answers_like_the_local_backend(published: Published) -> None:
    cloud = _record(published.server)
    assert cloud.keys() == published.local.keys()
    assert cloud == published.local, _diff(published.local, cloud)
    # The local cache was only ever a source: nothing the tools did recreated it.
    assert not (Path(get_cache_dir()) / CORPUS).exists()


def test_a_tool_stages_only_the_corpora_it_reads(published: Published) -> None:
    """Listing and routing read control-plane keys and never download a corpus;
    a per-corpus tool stages that corpus and no other (issue #296).
    `person_attendance` reads the `ietf` corpus, whatever it is asked."""
    cold = _record(published.server, lambda name, _args: name in ("list_corpora", "which_corpus"))
    assert cold
    assert _staged(published.scratch) == set()

    # `search_corpora` over both corpora reads both, by design.
    _record(
        published.server,
        lambda name, args: not (name == "search_corpora" and OTHER in args["corpora"]),
    )
    assert _staged(published.scratch) == {CORPUS, IETF}


def test_a_cold_listing_never_misclassifies(published: Published) -> None:
    """Before a corpus is staged the replica cannot know its kind, and says so
    rather than guessing (#420); every other line matches the local listing."""
    (cloud,) = _record(published.server, lambda name, _args: name == "list_corpora").values()
    (local,) = (v for k, v in published.local.items() if _tool(k) == "list_corpora")
    rows = {line.split()[0]: line for line in cloud.splitlines() if line.startswith((CORPUS, OTHER, IETF))}
    assert set(rows) == {CORPUS, OTHER, IETF}
    for name, row in rows.items():
        assert row.split(None, 1)[1] == "unknown · not yet loaded on this server; any read of it loads details", row
    unstaged = [line for line in cloud.splitlines() if line not in rows.values()]
    assert unstaged == [
        line for line in local.splitlines() if not line.startswith((CORPUS, OTHER, IETF))
    ]


def test_nothing_published_answers_without_raising(
    replica: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch)
    _go_cloud(replica, monkeypatch)
    out = _record(server)
    capfd.readouterr()  # the corpus tools log "no index" to stderr
    wrong = {
        key: text[:160]
        for key, text in out.items()
        if ABSENT_SAYS.get(_tool(key), "Unknown corpus") not in text
    }
    assert not wrong, wrong
    assert not (Path(get_cache_dir()) / CORPUS).exists()
    assert _staged(replica) == set()

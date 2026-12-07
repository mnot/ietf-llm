"""A read tool must answer the same on a fresh cloud replica as on the local
backend that gathered the corpus.

Seed one corpus (and a second, to route against) on the local backend, record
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
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import boto3
import pytest
from moto import mock_aws

from ietf_llm import embeddings
from ietf_llm.embeddings.search import build_index
from ietf_llm.embeddings.topics import generate_topics
from ietf_llm.log import Verbosity
from ietf_llm.mcp import debug_log
from ietf_llm.mcp.server import _register_tools
from ietf_llm.paths import get_cache_dir, get_index_dir, get_wg_file_cache_dir
from ietf_llm.store.cloud import _clear_resolve_cache
from ietf_llm.store.corpus import get_corpus_store

from conftest import write_cache_file

pytest.importorskip("mcp.server.mcpserver")
from mcp.server.mcpserver import MCPServer  # noqa: E402

_STORE_ENV = ("IETF_LLM_STORE_BACKEND", "IETF_LLM_STORE_URL", "IETF_LLM_SCRATCH_DIR")

CORPUS = "wg"
OTHER = "otherwg"
THREAD = "threads/2026-04-10-mlkem.md"
DRAFT = "draft-ietf-wg-foo"
MSG_URL = "https://mailarchive.ietf.org/arch/msg/wg/aaa/"

#: Tools whose cloud behaviour is not a corpus-tree read, with why. A tool here
#: is covered elsewhere or has nothing to compare.
EXEMPT: dict[str, str] = {
    # Live Datatracker lookups and gather control: network or control plane,
    # not the published corpus tree.
    "draft_status": "live Datatracker lookup",
    "review_record": "live Datatracker lookup",
    "meeting_schedule": "live Datatracker lookup",
    "suggest_github_repos": "live GitHub lookup, gather-gated",
    "start_gather": "writes; gather control plane",
    "stop_gather": "writes; gather control plane",
    "gather_status": "reads the control plane, not the corpus tree",
    "get_session_log": "debug telemetry, no corpus",
    # Singletons are read from the store's own keys, not a per-corpus tree;
    # tests/test_cloud_singletons.py publishes and reads them.
    "get_rfc_info": "RFC singleton (tests/test_cloud_singletons.py)",
    "get_rfc_section": "RFC singleton (tests/test_cloud_singletons.py)",
    "search_rfc_index": "RFC singleton (tests/test_cloud_singletons.py)",
    "search_rfc_text": "RFC singleton (tests/test_cloud_singletons.py)",
    "get_group_info": "groups singleton (tests/test_cloud_singletons.py)",
    "search_groups": "groups singleton (tests/test_cloud_singletons.py)",
    "list_milestones": "groups singleton (tests/test_cloud_singletons.py)",
    "group_timeline": "groups singleton (tests/test_cloud_singletons.py)",
    "find_efforts": "groups singleton (tests/test_cloud_singletons.py)",
    "read_ietf_interpretation_norms": "static text, no corpus",
    "read_ietf_participation_norms": "static text, no corpus",
}

#: tool -> argument sets to call it with (several where a mode reads a
#: different file). Corpus-bound tools only; see `EXEMPT` for the rest.
PARITY: dict[str, list[dict[str, Any]]] = {
    "overview": [{"corpus": CORPUS}],
    "list_files": [{"corpus": CORPUS}],
    "list_labels": [{"corpus": CORPUS}],
    "list_corpora": [{}],
    "which_corpus": [{"query": "mlkem key exchange"}],
    "read_digest": [{"corpus": CORPUS}, {"corpus": CORPUS, "kind": "issues"}],
    "search_corpus": [{"corpus": CORPUS, "query": "mlkem"}],
    "search_corpora": [{"corpora": [CORPUS, OTHER], "query": "mlkem"}],
    "find_related": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 0}],
    "read_topic": [{"corpus": CORPUS, "query": "MLKEM", "limit": 5}],
    "find_replies": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 0}],
    "tally_positions": [{"corpus": CORPUS, "file": THREAD}],
    "get_chunk_text": [{"corpus": CORPUS, "file": THREAD, "chunk_idx": 0}],
    "get_chunks_batch": [
        {"corpus": CORPUS, "requests": [{"file": THREAD, "chunk_idx": 0}]}
    ],
    "read_file_section": [{"corpus": CORPUS, "file": THREAD}],
    "get_by_url": [{"corpus": CORPUS, "url": MSG_URL}],
    "get_issue": [{"corpus": CORPUS, "number": "1"}],
    "get_draft": [{"name": DRAFT}],
    "draft_authors": [{"name": DRAFT}],
    "list_drafts": [{"corpus": CORPUS}],
    "list_meetings": [{"corpus": CORPUS}],
    "read_minutes": [{"corpus": CORPUS, "meeting": "ietf125"}],
    "grep_corpus": [{"corpus": CORPUS, "pattern": "MLKEM"}],
    "find_citations": [{"corpus": CORPUS, "draft_name": DRAFT}],
    "find_message_citations": [{"corpus": CORPUS, "file": THREAD}],
}

#: Tools that read other corpora by design; every other tool must stage only
#: the corpus it is asked about.
CROSS_CORPUS = {"list_corpora", "which_corpus", "search_corpora"}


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
    f"_Archived-At:_ {MSG_URL}\n\nBody about MLKEM. See draft-ietf-wg-foo.\n\n"
    "### [2] 2026-04-11 09:00 — Bob (reply to [1])\n\n_Subject:_ Re: MLKEM\n"
    "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/bbb/\n\n"
    "A reply. I support this.\n"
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
    write_cache_file(
        home, CORPUS, f"drafts/{DRAFT}-00.txt",
        "Internet-Draft\n\n1. Intro\n\n   Hello.\n\nAuthors' Addresses\n\n"
        "   Alice\n   Email: a@example.com\n",
    )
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


def _normalise(tool: str, text: str) -> str:
    """The one legitimate difference: `list_corpora` shows a corpus's source
    inventory only when its files are already on this host, and never downloads
    a corpus just to list it (see `_corpus_sources`)."""
    if tool == "list_corpora":
        return re.sub(r"  \([^)\n]*\)$", "", text, flags=re.MULTILINE)
    return text


def _record(server: MCPServer, names: Iterator[str] | list[str] | None = None) -> dict[str, str]:
    """Call each parity tool through its registered wrapper; one output per
    (tool, argument set). An exception is recorded, not raised, so a tool that
    breaks on the replica shows up as a difference."""

    async def run() -> dict[str, str]:
        out: dict[str, str] = {}
        for name, arg_sets in PARITY.items():
            if names is not None and name not in names:
                continue
            for args in arg_sets:
                key = f"{name} {json.dumps(args, sort_keys=True)}"
                try:
                    result = await server.call_tool(name, args)
                    text = "".join(getattr(c, "text", "") for c in result.content)
                    out[key] = _normalise(name, text)
                except Exception as exc:  # noqa: BLE001
                    out[key] = f"EXC {type(exc).__name__}: {exc}"
        return out

    return asyncio.run(run())


@pytest.fixture
def replica(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Cloud backend over moto S3, selected through the environment as a real
    deployment does. Yields the scratch directory."""
    scratch = isolated_home / "scratch"
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("IETF_LLM_STORE_ENDPOINT_URL", raising=False)
    monkeypatch.setitem(embeddings._MODEL_CACHE, "stub", _Stub())
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        yield scratch
    _clear_resolve_cache()


def _go_cloud(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket")
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(scratch))
    _clear_resolve_cache()


def _staged(scratch: Path) -> set[str]:
    """Corpora with a materialised version on this replica."""
    return {p.name for p in scratch.iterdir() if p.is_dir()} if scratch.exists() else set()


def test_every_registered_tool_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = {t.name for t in asyncio.run(_server(monkeypatch).list_tools())}
    classified = set(PARITY) | set(EXEMPT)
    assert not set(PARITY) & set(EXEMPT), "a tool is both compared and exempt"
    assert registered - classified == set(), (
        "new tool(s) with no cloud-replica coverage: add each to PARITY (with "
        "arguments that return seeded data) or to EXEMPT (with the reason)"
    )
    assert classified - registered == set(), "stale entries for tools that no longer exist"


def test_a_fresh_replica_answers_like_the_local_backend(
    replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server(monkeypatch)
    _seed(isolated_home)
    local = _record(server)
    # A tool that answers "not gathered" locally has nothing to compare.
    empty = {
        key: text[:160]
        for key, text in local.items()
        if text.startswith("EXC ")
        or _ABSENT_SAYS.get(key.split(" ")[0], "Unknown corpus") in text
    }
    assert not empty, empty

    _go_cloud(replica, monkeypatch)
    store = get_corpus_store()
    for name in (CORPUS, OTHER):
        store.publish(name, str(Path(get_cache_dir()) / name))

    # A fresh replica: nothing local, nothing staged, no resolve cache.
    for name in (CORPUS, OTHER):
        shutil.rmtree(Path(get_cache_dir()) / name)
    shutil.rmtree(replica, ignore_errors=True)
    _clear_resolve_cache()

    cloud = _record(server)
    assert cloud.keys() == local.keys()
    differing = [k for k in local if local[k] != cloud[k]]
    assert not differing, "\n".join(
        k + "\n" + "\n".join(
            difflib.unified_diff(
                local[k].splitlines(), cloud[k].splitlines(), "local", "cloud", lineterm="", n=0
            )
        )
        for k in differing
    )
    # The local cache was only ever a source: nothing the tools did recreated it.
    assert not (Path(get_cache_dir()) / CORPUS).exists()

    # A per-corpus tool stages that corpus and no other (issue #296).
    shutil.rmtree(replica, ignore_errors=True)
    _clear_resolve_cache()
    _record(server, [n for n in PARITY if n not in CROSS_CORPUS])
    assert _staged(replica) == {CORPUS}


#: What each tool says when the corpus is not on the replica. Anything not
#: listed answers "Unknown corpus".
_ABSENT_SAYS = {
    "list_corpora": "no corpora gathered",
    "which_corpus": "No gathered corpus has a topic map",
    "search_corpora": "not gathered",
    "find_related": "no related chunks",
    "get_draft": "No cached draft",
    "draft_authors": "No cached copy",
}


def test_nothing_published_answers_without_raising(
    replica: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server(monkeypatch)
    _go_cloud(replica, monkeypatch)
    out = _record(server)
    wrong = {
        key: text[:160]
        for key, text in out.items()
        if _ABSENT_SAYS.get(key.split(" ")[0], "Unknown corpus") not in text
    }
    assert not wrong, wrong
    assert not (Path(get_cache_dir()) / CORPUS).exists()
    assert _staged(replica) == set()

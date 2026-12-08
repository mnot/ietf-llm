"""Publish to the cloud backend, then read from a fresh HTTP server process.

The writer is this process; the reader is `ietf-llm-mcp` in a subprocess with
its own HOME, cache and scratch directory, talking to the same S3 endpoint (a
moto server on a real socket) and to a fake OpenAI-compatible embeddings
endpoint. Nothing in-process is shared between the two, which is the point: an
environment variable only one side sets, a store bound at import, a cache warm
in the writer and cold in the reader, a tool dropped from the HTTP
registration, a read that stages more than it needs.

Skipped, with a reason, only where `moto[server]` (flask) or a loopback socket
is genuinely unavailable, and on Windows. When the `CI` environment variable is
set those conditions fail instead, so a dropped dependency cannot silently
retire the test. `make image-check` covers the container; this needs no Docker.
"""

from __future__ import annotations

import asyncio
import atexit
import datetime
import http.client
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, NoReturn, Optional, Set

import pytest

from conftest import write_cache_file
from test_cloud_singletons import (
    _gather_catalog,
    _gather_groups,
    _gather_rfc_index,
    _publish_index,
    _seed_rfc_text_index,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX only: the Windows CI job runs just the gather-child transport "
    "test, and this harness (process groups, getppid watchdog) is not exercised there",
)

_BOUND = 15.0  # seconds: every wait and every request is capped at this
_HOST = "127.0.0.1"
_MODEL = "openai-embed/e2e"
_VECTOR = [1.0, 0.0, 0.0, 0.0]
_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
_AWS = {
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_DEFAULT_REGION": "us-east-1",
}

# The server's entry point, plus two things a bare `main()` cannot give a test:
# exit when the parent test process dies (a SIGKILLed pytest cannot clean up),
# and report whether torch was imported, since the serve path must stay
# torch-free.
_LAUNCH = """
import os, sys, threading, time
parent = os.getppid()
status = os.environ["E2E_STATUS_FILE"]
def watch():
    while True:
        if os.getppid() != parent:
            os._exit(1)
        with open(status + ".tmp", "w") as out:
            out.write("torch" if "torch" in sys.modules else "no-torch")
        os.replace(status + ".tmp", status)
        time.sleep(0.2)
threading.Thread(target=watch, daemon=True).start()
from ietf_llm.mcp import main
main()
"""

_THREAD = (
    "# MLKEM\n\n## Messages\n\n"
    "### [1] 2026-04-10 09:00 \u2014 Alice\n\n_Subject:_ MLKEM\n"
    "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/aaa/\n\n"
    "Body about MLKEM.\n"
)

# Backstop for a run that dies between Popen and the fixture's finally.
_LIVE: "Set[subprocess.Popen[str]]" = set()


def _signal_group(proc: "subprocess.Popen[str]", sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def _reap(proc: "subprocess.Popen[str]") -> None:
    try:
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            proc.wait(timeout=5)
    finally:
        _LIVE.discard(proc)


@atexit.register
def _reap_all() -> None:
    for proc in list(_LIVE):
        _reap(proc)


def _unavailable(reason: str) -> NoReturn:
    """Skip, or fail under CI where the environment is meant to be complete."""
    if os.environ.get("CI"):
        pytest.fail(f"{reason} (CI is set, so this is an error, not a skip)")
    pytest.skip(reason)


def _free_port() -> int:
    try:
        with socket.socket() as sock:
            sock.bind((_HOST, 0))
            return int(sock.getsockname()[1])
    except OSError as exc:
        _unavailable(f"cannot bind a loopback port: {exc}")


@pytest.fixture(scope="module")
def s3_endpoint() -> Iterator[str]:
    """A moto S3 server on a loopback port, shared by the module."""
    try:
        from moto.server import ThreadedMotoServer  # noqa: PLC0415
    except ImportError as exc:
        _unavailable(f"needs moto[server] (flask) for ThreadedMotoServer: {exc}")
    # Port 0: the OS picks, so there is no free-port race. `start()` blocks
    # forever if the bind fails in its thread, so bound it.
    server = ThreadedMotoServer(ip_address=_HOST, port=0, verbose=False)
    starter = threading.Thread(target=server.start, daemon=True)
    starter.start()
    starter.join(_BOUND)
    if starter.is_alive():
        _unavailable("moto server did not start (no loopback socket?)")
    port = server.get_host_and_port()[1]
    try:
        yield f"http://{_HOST}:{port}"
    finally:
        server.stop()


class _EmbedHandler(http.server.BaseHTTPRequestHandler):
    """POST /v1/embeddings: one constant vector per input, in input order."""

    def do_POST(self) -> None:  # noqa: N802
        size = int(self.headers.get("Content-Length", 0))
        inputs = json.loads(self.rfile.read(size))["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        body = json.dumps(
            {"data": [{"index": i, "embedding": _VECTOR} for i in range(len(inputs))]}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture(scope="module")
def embed_endpoint() -> Iterator[str]:
    try:
        server = http.server.ThreadingHTTPServer((_HOST, 0), _EmbedHandler)
    except OSError as exc:
        _unavailable(f"cannot bind a loopback port: {exc}")
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        yield f"http://{_HOST}:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def bucket(s3_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A fresh bucket, with this process pointed at it as a cloud writer."""
    import boto3  # noqa: PLC0415
    from ietf_llm.store.cloud import _clear_resolve_cache  # noqa: PLC0415

    name = f"b-{uuid.uuid4().hex[:12]}"
    boto3.client(
        "s3",
        endpoint_url=s3_endpoint,
        region_name=_AWS["AWS_DEFAULT_REGION"],
        aws_access_key_id=_AWS["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=_AWS["AWS_SECRET_ACCESS_KEY"],
    ).create_bucket(Bucket=name)
    for key, value in _env(s3_endpoint, name).items():
        monkeypatch.setenv(key, value)
    _clear_resolve_cache()
    yield name
    _clear_resolve_cache()


def _env(endpoint: str, bucket: str) -> Dict[str, str]:
    return {
        **_AWS,
        "IETF_LLM_STORE_BACKEND": "cloud",
        "IETF_LLM_STORE_URL": f"s3://{bucket}",
        "IETF_LLM_STORE_ENDPOINT_URL": endpoint,
        "NO_PROXY": _HOST,
        "no_proxy": _HOST,
    }


class _Stub:
    def embed(self, _text: str) -> List[float]:
        return list(_VECTOR)

    def embed_multi(self, texts: List[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]


def _stamp(root: Path) -> None:
    (root / "last-gathered").write_text(
        datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _seed(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two gathered corpora (with an embeddings index for the first), as the
    files a gather leaves; returns the first one's root."""
    from ietf_llm import embeddings  # noqa: PLC0415
    from ietf_llm.embeddings.search import build_index  # noqa: PLC0415
    from ietf_llm.log import Verbosity  # noqa: PLC0415
    from ietf_llm.paths import get_wg_file_cache_dir  # noqa: PLC0415

    write_cache_file(home, "wg", "threads/2026-04-10-mlkem.md", _THREAD)
    write_cache_file(home, "wg", "digests/index.md", "# wg digest\nhello from v1\n")
    write_cache_file(
        home, "wg", "group.md", "# wg\n**Name:** Test Group\n**Status:** active\n"
    )
    write_cache_file(
        home, "wg", "meetings/ietf125/minutes.md", "# minutes\nAlice said things\n"
    )
    write_cache_file(
        home,
        "wg",
        "drafts/draft-ietf-wg-foo-00.txt",
        "Internet-Draft\n\n1. Intro\n\n   Hello.\n\nAuthors' Addresses\n\n"
        "   Alice\n   Email: a@example.com\n",
    )
    write_cache_file(
        home, "other", "drafts/draft-ietf-other-bar-00.txt", "Internet-Draft\n\nBar.\n"
    )
    root = home / ".cache" / "ietf-llm" / "wg"
    (root / "documents.json").write_text(
        '{"draft-ietf-wg-foo": {"expires": "2099-01-01T00:00:00Z", "state": "active"}}'
    )
    _stamp(root)
    _stamp(home / ".cache" / "ietf-llm" / "other")

    # The index records the model the replica will query with.
    monkeypatch.setitem(embeddings._MODEL_CACHE, _MODEL, _Stub())
    build_index(
        "wg", get_wg_file_cache_dir("wg"), model_name=_MODEL, verbose=Verbosity.QUIET
    )
    return root


def _publish(
    home: Path, root: Optional[Path], scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.store.corpus import get_corpus_store  # noqa: PLC0415

    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(scratch))
    store = get_corpus_store()
    store.publish("wg", str(root or home / ".cache" / "ietf-llm" / "wg"))
    store.publish("other", str(home / ".cache" / "ietf-llm" / "other"))


def _publish_singletons(monkeypatch: pytest.MonkeyPatch) -> None:
    """The RFC index and text corpus, the group mirror and the effort catalog,
    through the writers' own entry points."""
    from ietf_llm import embeddings  # noqa: PLC0415
    from ietf_llm.embeddings.storage import _open_db  # noqa: PLC0415
    from ietf_llm.log import Verbosity  # noqa: PLC0415
    from ietf_llm.mcp import rfc_text  # noqa: PLC0415

    monkeypatch.setitem(embeddings._MODEL_CACHE, "stub", _Stub())
    _gather_rfc_index(monkeypatch)
    _gather_catalog(monkeypatch)
    _gather_groups()
    directory = _seed_rfc_text_index()
    # The text index must name the model the replica queries with.
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('model', ?)", (_MODEL,))
        conn.commit()
    finally:
        conn.close()
    assert _publish_index(rfc_text.RFC_CORPUS, directory, Verbosity.QUIET, {"build": "b1"})


class Replica:
    """A running `ietf-llm-mcp` HTTP process and a JSON-RPC client for it."""

    def __init__(self, proc: "subprocess.Popen[str]", base: Path, port: int) -> None:
        self.proc, self.base, self.port = proc, base, port
        self.log = base / "replica.log"
        self.scratch = base / "replica" / "scratch"
        self._ids = 10

    def get(self, path: str) -> "tuple[int, Dict[str, Any]]":
        conn = http.client.HTTPConnection(_HOST, self.port, timeout=_BOUND)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode())
        finally:
            conn.close()

    def rpc(self, body: Dict[str, Any]) -> Dict[str, Any]:
        conn = http.client.HTTPConnection(_HOST, self.port, timeout=_BOUND)
        try:
            conn.request("POST", "/mcp", json.dumps(body), _HEADERS)
            resp = conn.getresponse()
            text = resp.read().decode()
            assert resp.status == 200, (resp.status, text)
        finally:
            conn.close()
        for line in text.splitlines():  # SSE framing or a bare JSON body
            if line.startswith("data:"):
                return json.loads(line[5:])  # type: ignore[no-any-return]
        return json.loads(text)  # type: ignore[no-any-return]

    def call(self, tool: str, **arguments: Any) -> "tuple[bool, str]":
        self._ids += 1
        reply = self.rpc(
            {
                "jsonrpc": "2.0",
                "id": self._ids,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
        result = reply["result"]
        text = "".join(part.get("text", "") for part in result["content"])
        return bool(result.get("isError")), text

    def stderr(self) -> str:
        return self.log.read_text(errors="replace")

    def torch_status(self) -> str:
        deadline = time.monotonic() + _BOUND
        status = self.base / "status"
        while not status.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        return status.read_text()


def _start(base: Path, endpoint: str, embed: str, bucket: str, **extra: str) -> Replica:
    home = base / "replica"
    for sub in ("cache", "scratch", "config"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    port = _free_port()
    # Nothing from the developer's or CI's IETF_LLM_* / AWS_* leaks in: only
    # what is set here reaches the server.
    inherited = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("IETF_LLM_", "AWS_"))
    }
    env = {
        **inherited,
        **_env(endpoint, bucket),
        "E2E_STATUS_FILE": str(base / "status"),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "IETF_LLM_CACHE_DIR": str(home / "cache"),
        "IETF_LLM_SCRATCH_DIR": str(home / "scratch"),
        "IETF_LLM_CONFIG_DIR": str(home / "config"),
        "IETF_LLM_MCP_TRANSPORT": "http",
        "IETF_LLM_MCP_HOST": _HOST,
        "IETF_LLM_MCP_PORT": str(port),
        "IETF_LLM_SEED_URL": "off",
        # Remote embeddings, as `make image-check` does, so torch is never loaded.
        "IETF_LLM_EMBED_MODEL": _MODEL,
        "IETF_LLM_EMBED_BASE_URL": embed,
        **extra,
    }
    with (base / "replica.log").open("wb") as sink:
        proc = subprocess.Popen(
            [sys.executable, "-c", _LAUNCH],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,  # one process group to signal
        )
    _LIVE.add(proc)
    replica = Replica(proc, base, port)
    try:
        deadline = time.monotonic() + _BOUND
        while True:
            if proc.poll() is not None:
                raise AssertionError(f"server exited early:\n{replica.stderr()}")
            try:
                replica.get("/health")
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f"no /health in {_BOUND}s:\n{replica.stderr()}"
                    )
                time.sleep(0.1)
        replica.rpc(_INITIALIZE)
    except BaseException:
        _reap(proc)
        raise
    return replica


@pytest.fixture
def replica_factory(
    tmp_path: Path, s3_endpoint: str, embed_endpoint: str, bucket: str
) -> Iterator[Any]:
    started: List[Replica] = []

    def start(**extra: str) -> Replica:
        replica = _start(tmp_path, s3_endpoint, embed_endpoint, bucket, **extra)
        started.append(replica)
        return replica

    try:
        yield start
    finally:
        for replica in started:
            _reap(replica.proc)


def _expected_tools(monkeypatch: pytest.MonkeyPatch) -> Set[str]:
    """What the HTTP replica registers: every read tool, none of the gather ones."""
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    from ietf_llm.mcp import debug_log  # noqa: PLC0415
    from ietf_llm.mcp.server import _register_tools  # noqa: PLC0415

    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    monkeypatch.setattr(debug_log, "_enabled", False)
    server = MCPServer("t")
    _register_tools(server)
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_published_corpus_is_served_to_a_fresh_replica(
    isolated_home: Path,
    bucket: str,
    replica_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _seed(isolated_home, monkeypatch)
    _publish(isolated_home, root, isolated_home / "writer-scratch", monkeypatch)
    _publish_singletons(monkeypatch)
    expected_tools = _expected_tools(monkeypatch)
    # A short resolve TTL, well under the 10 s default, so the second version
    # below only arrives in time if the setting is honoured.
    replica = replica_factory(IETF_LLM_RESOLVE_TTL="1")

    # A draft is found through its owning group, so only that corpus is staged;
    # asked first, before anything else could stage `other`.
    is_error, text = replica.call("get_draft", name="draft-ietf-wg-foo")
    assert not is_error and "draft-ietf-wg-foo-00.txt" in text, text[:300]
    staged = {p.name for p in replica.scratch.iterdir()}
    assert "wg" in staged and "other" not in staged, staged

    tools = replica.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert {tool["name"] for tool in tools["result"]["tools"]} == expected_tools

    calls = {
        "list_corpora": ({}, "Test Group"),
        "overview": ({"corpus": "wg"}, "# wg \u2014 overview"),
        "read_digest": ({"corpus": "wg"}, "hello from v1"),
        "list_files": ({"corpus": "wg"}, "digests/index.md"),
        "read_minutes": ({"corpus": "wg", "meeting": "ietf125"}, "Alice said things"),
        "search_corpus": ({"corpus": "wg", "query": "mlkem"}, "MLKEM"),
        # The singletons, published to the store rather than read from a cache dir.
        "get_rfc_info": ({"rfc": "9111"}, "HTTP Caching"),
        "get_rfc_section": ({"rfc": "9111"}, "Storing Responses"),
        "search_rfc_text": ({"query": "caching"}, "RFC 9111"),
        "get_group_info": ({"acronym": "httpbis"}, "# httpbis \u2014 HTTP"),
        "find_efforts": ({"query": "http"}, "httpbis"),
    }
    for tool, (arguments, needle) in calls.items():
        is_error, text = replica.call(tool, **arguments)
        assert not is_error and needle in text, (tool, text[:300])
        assert "not published" not in text, (tool, text[:300])
    assert "other  unknown" in replica.call("list_corpora")[1]
    # The freshness line comes from the published version's sentinel.
    for tool in ("overview", "read_digest"):
        assert "corpus gathered" in replica.call(tool, corpus="wg")[1], tool

    status, health = replica.get("/health")
    assert status == 200 and health["status"] == "ok"
    assert replica.torch_status() == "no-torch"

    # A second version, published while the server runs, is served once the
    # replica's cached pointer expires.
    write_cache_file(
        isolated_home, "wg", "digests/index.md", "# wg digest\nhello from v2\n"
    )
    _publish(isolated_home, root, isolated_home / "writer-scratch", monkeypatch)
    deadline = time.monotonic() + 6.0
    text = ""
    while time.monotonic() < deadline:
        is_error, text = replica.call("read_digest", corpus="wg")
        assert not is_error, text[:300]
        if "hello from v2" in text:
            break
        time.sleep(0.25)
    else:
        raise AssertionError(f"replica never served v2: {text[:300]}")

    assert "Traceback" not in replica.stderr()


def test_nothing_published_is_an_unknown_corpus_not_a_crash(
    bucket: str, replica_factory: Any
) -> None:
    replica = replica_factory()
    status, health = replica.get("/health")
    assert status == 200 and health["status"] == "ok"

    _, text = replica.call("overview", corpus="wg")
    assert "Unknown corpus" in text, text[:300]
    assert "Traceback" not in replica.stderr()

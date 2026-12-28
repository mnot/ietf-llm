"""Server construction: instructions, prewarm, tool registration, main()."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
from importlib import import_module, metadata, resources
from types import ModuleType
from typing import Any, Optional, Tuple

import anyio

from .. import __version__
from ..config import check as config_check
from ..config.service import gather_enabled, set_deployment_mode, set_gather_default
from ..embeddings import _get_embed_model, index_model, is_remote_embed_model
from ..embeddings.query_model import (
    configured_query_model,
    query_model_for,
    set_log_verbosity,
)
from ..embeddings.storage import _open_ro
from ..log import LogLevel, Verbosity, graceful_keyboard_interrupt, log
from ..paths import get_index_dir
from ..store.corpus import store_capabilities
from ..store.singleton import GROUPS, RFC_TEXT, pins_singletons
from . import (
    attendance,
    chunks,
    citations,
    corpus,
    debug_log,
    digest,
    draft_diff,
    drafts,
    gather,
    grep,
    groups,
    meetings,
    norms,
    rfc_text,
    rfcs,
    search,
    shutdown,
    stdio,
    topic,
)
from .common import strip_frontmatter
from .env import log_verbosity, resolve_transport
from .http_app import index_immutable_enabled, run_http
from .session import session_section


def _prewarm_one(model_name: str) -> None:
    """Construct the embedding model and, for on-device models, force the
    lazy weight load with a real embed.

    A remote OpenAI-compatible backend has no weights to warm; constructing
    the client is enough, and we must NOT make a network round-trip on the
    prewarm path (R10: readiness must not depend on an upstream call).

    `background=True` makes this produce nothing on stderr: nobody asked for
    it, and the first search does a lazy load if it fails. Previously a
    transient first-run miss printed an alarming [ERROR] into the terminal
    and the client's logs for something that then worked fine on retry.
    `IETF_LLM_DEBUG_LOG` restores the failure (with a traceback) — see #205.
    """
    model = _get_embed_model(model_name, Verbosity.QUIET, background=True)
    if model is not None and not is_remote_embed_model(model_name):
        list(model.embed("warmup"))


def _quiet_embedding_stack_output() -> None:
    """Keep the embedding stack's INFO logs and progress bars off stderr.

    Constructing MCPServer calls its `configure_logging()`, which installs a
    rich handler at INFO on the root logger. sentence-transformers keys
    *both* its INFO records and its `Batches` progress bar off the effective
    level, so merely building the server turned a successful background
    prewarm into three artifacts in the client's log on every launch:

        INFO  Loading SentenceTransformer model from BAAI/bge-small-en-v1.5.
        Loading weights: 100%|##########| 199/199
        Batches: 100%|##########| 1/1

    The weight-loading bar comes from huggingface_hub and is independent of
    the log level, so it needs disabling separately. Applied once for the
    server process rather than around the prewarm alone: a lazy load on the
    first search would otherwise reproduce all three. Best-effort — the
    on-device stack is an optional extra, and the serve path must import
    neither it nor torch.
    """
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)
    try:
        # Imported dynamically, not with `from ... import`: huggingface_hub is
        # absent on a torch-free install and present on a local-embeddings one,
        # and a static import needs a *different* type: ignore in each case
        # (import-not-found when absent, attr-defined when present, since
        # `utils` does not re-export the name). `import_module` returns
        # ModuleType, so neither arises.
        import_module("huggingface_hub.utils").disable_progress_bars()
    except (ImportError, AttributeError):
        pass


def _prewarm_embedding_model_async() -> None:
    """Kick off embedding-model pre-warming in a background daemon
    thread. Returns immediately so the MCP server can register and
    accept tool calls without blocking on a ~10s sentence-transformers
    load (Claude startup felt like a hang otherwise).

    If a search_corpus call arrives before the prewarm finishes, the
    lazy load in `_get_embed_model` runs synchronously on the search
    thread — same total latency, paid by the call that needs it.
    The `_MODEL_LOAD_LOCK` in models.py serialises the two paths so
    we don't load twice.
    """
    # Before the index scan, so the muzzle is in place even when there is
    # nothing to prewarm and the first search does the load instead.
    _quiet_embedding_stack_output()
    # Scan the index dir (defaults to the cache root) for a model to warm.
    root = get_index_dir()
    if not os.path.isdir(root):
        return
    model_name: Optional[str] = None
    for name in sorted(os.listdir(root)):
        # Skips dot- and underscore-prefixed entries, matching
        # `paths.cached_wg_names`/`embeddings.any_indexed_wg`'s convention: a
        # leaked scratch/backup dir from an interrupted cloud-store seed or
        # seed-store install (`atomicio.scratch_sibling_name`) can itself
        # contain a staged, structurally valid `embeddings.db` and must not
        # be picked as the model to warm.
        if name.startswith(".") or name.startswith("_"):
            continue
        db_path = os.path.join(root, name, "embeddings.db")
        if not os.path.isfile(db_path):
            continue
        # Busy timeout so this read waits out a concurrent gather write
        # instead of erroring with "database is locked". A sqlite3 connection
        # used as a context manager only scopes the transaction, not the
        # connection, so close it explicitly to avoid leaking one fd per
        # corpus scanned before a model is found.
        conn = None
        try:
            conn = _open_ro(db_path)
            row = conn.execute("SELECT value FROM meta WHERE key='model'").fetchone()
            if row:
                model_name = row[0]
                break
        except sqlite3.Error:
            continue
        finally:
            if conn is not None:
                conn.close()
    if not model_name:
        return

    def _worker() -> None:
        try:
            _prewarm_one(model_name)
        except Exception:  # noqa: BLE001
            # Best-effort: any failure here means lazy load on the
            # first search_corpus call takes over. Stay silent — we're
            # in the background; the search-path error log will fire
            # if loading is genuinely broken.
            pass

    threading.Thread(
        target=_worker,
        name="ietf-llm-prewarm",
        daemon=True,
    ).start()


def _startup_check_corpora() -> "list[str]":
    """Indexes the startup query-model check may read, in order. The charter
    index is small; the RFC index (about 650 MB) only where it is already on
    disk, since a cloud replica would otherwise download it at boot."""
    if store_capabilities().stages_versions:
        return [GROUPS]
    return [GROUPS, RFC_TEXT]


def _check_query_model_at_startup() -> None:
    """Check `IETF_LLM_QUERY_MODEL` against the first of those indexes that
    exists, so a mismatch or an unreachable endpoint is logged (and shows in
    `/health`) at boot rather than on the first search that needs it. One
    index decides for every index recorded with the same model."""
    for name in _startup_check_corpora():
        if pins_singletons(name)(_check_query_model_on)(name):
            return


def _check_query_model_on(name: str) -> bool:
    """Run the check against the `name` index; False when there is none."""
    model = index_model(name)
    if model is None:
        return False
    query_model_for(name, model, log_verbosity())
    return True


def _check_query_model_async() -> None:
    """Start the startup query-model check in a daemon thread. It calls the
    embedding endpoint, which is our own infrastructure rather than upstream,
    and never gates readiness: a search arriving first waits for the same
    check, and a failed one is retried later."""
    if configured_query_model() is None:
        return

    def _worker() -> None:
        try:
            _check_query_model_at_startup()
        except Exception as err:  # noqa: BLE001
            log(
                f"IETF_LLM_QUERY_MODEL startup check failed: "
                f"{type(err).__name__}: {err}",
                log_verbosity(),
                level=LogLevel.WARN,
            )

    threading.Thread(
        target=_worker, name="ietf-llm-query-model-check", daemon=True
    ).start()


def _load_server_instructions() -> str:
    """Return the server's built-in routing + norms guidance, served as the
    MCP `instructions` field (which compliant clients surface to the model
    as system-prompt context).

    Loaded from the bundled `data/mcp-instructions.md` — the routing brain
    (recognise the corpus, prefer it to web search, the mandatory read-the-norms
    gate before drafting or characterising consensus, the tool playbook). It is
    the server's own guidance, not a skill: nothing installs it, and every
    client — Claude, Codex, Gemini, Cursor, Zed, opencode — gets the same
    routing from this field. Frontmatter (if any) is stripped; a missing file
    degrades to an empty string so the server still comes up.
    """
    try:
        path = resources.files("ietf_llm").joinpath("data/mcp-instructions.md")
        text = strip_frontmatter(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError):
        return ""
    # The mode-specific session facts must reach every client. Substitute at the
    # placeholder; if the bundled markdown ever drops it, prepend rather than let
    # the block silently vanish. The marker path is covered by
    # test_load_server_instructions_states_session_mode, the prepend fallback by
    # test_load_server_instructions_prepends_session_when_marker_missing.
    section = session_section()
    if "{{SESSION}}" in text:
        return text.replace("{{SESSION}}", section)
    return f"{section}\n\n{text}"


# Named capability flags a skill or downstream tool can gate on, so it
# checks "does feature X exist" instead of comparing version numbers
# (brittle the moment a feature is backported or renamed). The version
# itself is the canonical protocol identity in `serverInfo.version`; this
# list is the agent-readable feature set, surfaced in `instructions` (the
# model never sees `serverInfo`). Add a flag here when you land a feature a
# skill might depend on; never remove one without a real capability change.
SERVER_FEATURES: tuple[str, ...] = (
    "live-lookup",  # overview(live=), draft_status, get_draft authors, meeting_schedule
    "review-record",  # review_record — reviews + ballot positions, per revision
    "posted-drafts",  # posted_drafts — revisions posted in a date range, all groups
    "draft-diff",  # diff_draft — what changed between two revisions of a draft
    "label-digest",  # read_digest(label=) — label-filtered issue/thread digests
    "person-attendance",  # person_attendance — plenary attendance for a person
)


def _capability_footer() -> str:
    """A single agent-readable line stating the running server's version and
    capability flags, appended to the MCP `instructions` field so a skill can
    confirm a feature is present (and tell the user to upgrade if not).

    The model never sees `serverInfo.version` — that reaches the host, not the
    prompt — so feature-gating lives here, in text the client surfaces as
    system context. Gate on the named flags, not on the version number."""
    features = ", ".join(SERVER_FEATURES)
    return (
        f"\n\n---\n\n_ietf-llm server version {__version__}; "
        f"features: {features}. A skill that needs a feature should check "
        "for its flag here and ask the user to upgrade ietf-llm if absent._"
    )


async def _run_with_threaded_writer(server: Any) -> None:
    """Wire MCPServer's lowlevel server up to our threaded-writer stdio
    transport. Mirrors `MCPServer.run_stdio_async` (the function our
    transport replaces) line-for-line, swapping the transport."""
    async with stdio.stdio_server_threaded_writer() as (
        read_stream,
        write_stream,
    ):
        # `_lowlevel_server` is the `mcp.server.lowlevel.Server` MCPServer
        # wraps. Private attribute, but the upstream `run_stdio_async` uses
        # the same name and there is no public handle to it.
        lowlevel = server._lowlevel_server
        await lowlevel.run(
            read_stream, write_stream, lowlevel.create_initialization_options()
        )


def _startup_gather_default() -> bool:
    """The in-session gather default resolved at startup, before the
    registration gate.

    On for a local stdio server (that user can already run `ietf-llm`
    against the same cache), off for the shared HTTP deployment (which stays
    read-only), and off regardless when `IETF_LLM_INDEX_IMMUTABLE` marks the
    mount read-only — a read-only mount must not *default* a writer on (the
    HTTP path already hard-refuses the explicit `ENABLE_GATHER` + immutable
    combination; this keeps the stdio default from silently picking a writer
    that would fail at index-write time). `IETF_LLM_ENABLE_GATHER` is still
    an explicit override on top of this default, in either direction.
    """
    return resolve_transport() == "stdio" and not index_immutable_enabled()


def _installed_mcp_version() -> Optional[str]:
    """The installed `mcp` distribution's version, or None if absent."""
    try:
        return metadata.version("mcp")
    except metadata.PackageNotFoundError:
        return None


#: Extras, keyed by a distribution only that extra installs. `--force` drops
#: extras, so a hint omitting them downgrades the install it means to repair.
#: Only unambiguous markers: `boto3` (s3) is a common
#: transitive dep, so its presence would not imply the extra.
_EXTRA_MARKERS = (("local-embeddings", "llm-sentence-transformers"),)


def _reinstall_command() -> str:
    """A `pipx install --force` line preserving the extras already present.

    Best-effort: never raise from inside an error handler."""
    bare = "  pipx install --force ietf-llm"
    try:
        present = [
            extra
            for extra, dist in _EXTRA_MARKERS
            if _distribution_present(metadata, dist)
        ]
    except Exception:  # noqa: BLE001
        return bare
    if not present:
        return bare
    return f"  pipx install --force 'ietf-llm[{','.join(present)}]'"


def _distribution_present(metadata: Any, dist: str) -> bool:
    try:
        metadata.distribution(dist)
        return True
    except metadata.PackageNotFoundError:
        return False


def _load_codemode() -> Optional[Tuple[ModuleType, str]]:
    """`(codemode_module, mode)` when `IETF_LLM_CODE_MODE` opts in, else None.

    Imported only then: its sandbox (`pydantic-monty`) is the optional
    `codemode` extra, so a base install never loads it. Opted in without the
    extra is a startup error, not a silently missing tool."""
    from ..config.registry import env_get  # noqa: PLC0415

    raw = env_get("IETF_LLM_CODE_MODE", "").strip().lower()
    if raw in {"", "0", "false", "no", "off"}:
        return None
    mode = "pure" if raw == "pure" else "hybrid"
    try:
        from . import codemode  # noqa: PLC0415 -- optional extra
    except ImportError as exc:
        print(
            f"IETF_LLM_CODE_MODE is set but code mode cannot load ({exc}). "
            "Install it with: pip install 'ietf-llm[codemode]'",
            file=sys.stderr,
        )
        sys.exit(1)
    return codemode, mode


def _mcpserver_import_error(exc: ImportError) -> str:
    """Explain a failed `mcp.server.mcpserver` import.

    Not "mcp is missing": `stdio.py` imports `mcp.types` at module scope, so an
    absent SDK dies earlier with a traceback. Getting here means an `mcp` older
    than 2.0 is installed, typically because another package in the environment
    pins `mcp<2` (the separate `fastmcp` distribution does) or a venv was not
    re-resolved after the requirement moved."""
    version = _installed_mcp_version()
    lines = []
    if version is None:
        lines.append(
            "The `mcp` package is not installed — it should ship with ietf-llm."
        )
    else:
        lines += [
            f"The installed `mcp` SDK ({version}) does not provide "
            "`mcp.server.mcpserver`.",
            "ietf-llm's server is built on MCPServer, which arrived in mcp 2.0.",
        ]
    lines += [
        f"  interpreter:  {sys.executable}",
        f"  import error: {exc}",
        "",
        "Reinstall to pick up ietf-llm's requirement (mcp>=2,<3):",
        _reinstall_command(),
        "",
        "Another package in the same environment that pins `mcp<2` will hold "
        "the SDK back; install ietf-llm on its own (pipx gives it a venv).",
    ]
    return "\n".join(lines)


def _register_tools(server: Any) -> None:
    """Register every tool the running configuration exposes.

    Split out of `main()` so a test can build the real tool set, with the
    same gates, without starting a transport."""
    # --- register the read-only, always-on tools ---
    corpus.register(server)
    rfcs.register(server)
    groups.register(server)
    rfc_text.register(server)
    norms.register(server)
    citations.register(server)
    digest.register(server)
    search.register(server)
    grep.register(server)
    topic.register(server)
    chunks.register(server)
    drafts.register(server)
    meetings.register(server)
    attendance.register(server)

    # `get_session_log` is only registered when telemetry is enabled
    # (IETF_LLM_DEBUG_LOG=1). With logging off the tool wouldn't have
    # anything useful to return, so we leave it out of the advertised
    # tool list entirely rather than ship a no-op tool. It is stdio-only:
    # the log holds unredacted exception text, argv and paths, which must
    # not reach arbitrary HTTP callers. On HTTP the operator reads the file.
    if debug_log.is_enabled() and resolve_transport() == "stdio":
        gather.register_session_log(server)

    # `start_gather` / `gather_status` write to the cache and reach the
    # network — the one break from this server's read-only / no-network
    # contract — so they are registered only when gather is enabled. That
    # defaults on for local stdio and off for the shared HTTP replica;
    # IETF_LLM_ENABLE_GATHER overrides either way. `meeting_schedule` and
    # `draft_status` / `review_record` / `posted_drafts` reach Datatracker
    # live, and `diff_draft` the IETF draft archive, so they ride the same
    # gate.
    if gather_enabled():
        gather.register(server)
        meetings.register_live(server)
        drafts.register_live(server)
        draft_diff.register_live(server)

    loaded = _load_codemode()
    if loaded is not None:
        codemode_mod, mode = loaded
        codemode_mod.apply(server, mode)


_USAGE = """usage: ietf-llm-mcp [-h | --help] [--version]

Serve the ietf-llm MCP tools over stdio, or over HTTP with
IETF_LLM_MCP_TRANSPORT=http. Configured by IETF_LLM_* environment variables;
see docs/reference.md.
"""


def _parse_args() -> None:
    """Handle `--help` and `--version`, matched exactly. The server is configured
    by environment variables only. Any other argument is ignored with a warning
    rather than refused, because a client shows a server that exits at launch as
    a dead tool with no error, and client configs may pass stray arguments."""
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(_USAGE, end="")
        sys.exit(0)
    if "--version" in args:
        print(__version__)
        sys.exit(0)
    if args:
        log(f"Ignoring arguments: {' '.join(args)}", level=LogLevel.WARN)


@graceful_keyboard_interrupt
def main() -> None:
    _parse_args()
    if resolve_transport() != "http":
        # `run_http` runs the same check with its serve-only additions.
        config_check.enforce(config_check.check())
    try:
        from mcp.server.mcpserver import (  # noqa: PLC0415
            MCPServer,
        )
    except ImportError as exc:
        print(_mcpserver_import_error(exc), file=sys.stderr)
        sys.exit(1)

    # Diagnostic facility for investigating client-side stalls/timeouts.
    # Off by default; opt in per session by setting IETF_LLM_DEBUG_LOG=1
    # in the MCP server's launch env. When on, writes JSONL per-request
    # timing to a per-pid file under ~/.cache/ietf-llm/_debug/. On stdio the
    # `get_session_log` tool also returns its tail to the client; on HTTP
    # only the file is written.
    debug_log.init()

    # Resolve the in-session gather default up front (see
    # `_startup_gather_default`: stdio on, http off, immutable mount off). It
    # must be established *before* the gather tools' registration gate below
    # so the gate and the user-facing "go gather" hints read the same resolved
    # value; IETF_LLM_ENABLE_GATHER still overrides either way.
    transport = resolve_transport()
    set_gather_default(_startup_gather_default())
    # Record the transport so tool output can state the deployment topology
    # (local single-user vs possibly-shared) authoritatively — otherwise a
    # client infers it from transport-flavoured wording and hedges wrongly.
    set_deployment_mode(transport)

    # `instructions` is the MCP-spec mechanism for server-level guidance:
    # clients SHOULD surface it as system-prompt context. This carries the
    # full routing brain + the norms gate (from data/mcp-instructions.md) to
    # every client — Claude / Codex / Gemini / Cursor / Zed / opencode — so
    # routing needs no separately-installed skill. The version/feature footer
    # is appended so a client can feature-gate from the prompt.
    loaded_codemode = _load_codemode()
    code_instructions = (
        loaded_codemode[0].instructions_for(loaded_codemode[1])
        if loaded_codemode is not None
        else ""
    )
    server_instructions = (
        _load_server_instructions() + code_instructions + _capability_footer()
    )
    # `version` is what the `initialize` handshake and 2026-07-28 `server/discover`
    # report as `serverInfo.version` (what `claude mcp`, Cursor, etc. display);
    # left unset it would be the `mcp` SDK's. The HTTP settings (stateless
    # sessions, Host/Origin allow-list) are applied in `serve._http_app`.
    # `subscriptions=False`: the tool list is static and there are no
    # resources, so there is nothing to push; left on, 2026-07-28 clients are
    # offered `subscriptions/listen`, whose open stream stops uvicorn from
    # shutting down on SIGTERM.
    server = MCPServer(
        "ietf-llm",
        instructions=server_instructions,
        version=__version__,
        subscriptions=False,
    )

    _register_tools(server)

    _prewarm_embedding_model_async()
    # Searches embed quietly; a stand-in model's verdict follows the server's
    # own log level so an operator sees it whichever path decides it.
    set_log_verbosity(log_verbosity)
    _check_query_model_async()
    if transport == "http":
        # Shared-server deployment: standard MCP Streamable HTTP. The
        # threaded-writer transport below is stdio-specific.
        run_http(server)
        return
    # Replace MCPServer.run() with our own stdio transport. The default
    # upstream transport writes outbound responses on the asyncio loop
    # via `await stdout.write(...)`, and a slow client backpressures
    # those writes through the kernel pipe buffer — stalling every
    # queued response invisibly. Our transport hands serialized bytes
    # to a daemon thread via a bounded in-process queue, so the loop
    # never awaits a kernel write. See ietf_llm/mcp/stdio.py.
    if gather_enabled():
        shutdown.serve_stdio(lambda: _run_with_threaded_writer(server))
        return
    anyio.run(_run_with_threaded_writer, server)

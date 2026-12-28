"""Every `IETF_LLM_*` setting, declared once.

Each entry gives the variable, its type, whether the serve path, the gather path
or both read it, its default and meaning as `docs/reference.md` shows them, the
global `config.json` key that can also set it, and whether it is a secret. The
environment tables in `docs/reference.md` are generated from this table
(`make env-docs`).

This is the only module that reads an `IETF_LLM_*` name from the environment:
everything else calls `env_get` / `env_present` with a registered name, and
`config.values` parses switches, the global-config settings and their numbers
by `kind`, so every reader of one accepts the same values.
`tests/test_config_registry.py` enforces both. Stdlib only, so the leaves below
`config` (`log`, `paths`) can use it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Literal, Optional, Tuple, overload

Kind = Literal["str", "bool", "int", "float", "path", "list", "json"]
Scope = Literal["serve", "gather", "both"]

#: The `docs/reference.md` environment tables, in order.
SECTIONS: Tuple[str, ...] = (
    "MCP server",
    "Locations and storage",
    "Embeddings",
    "Summaries",
    "Gathering",
)


@dataclass(frozen=True)
class Setting:
    """One `IETF_LLM_*` setting. `default` and `description` are Markdown, as
    the docs table shows them; `section` is None for a setting kept out of the
    tables (test and maintainer switches, retired names). `minimum` is the
    smallest value a number parsed by `config.values` takes."""

    env: str
    kind: Kind
    scope: Scope
    default: str
    description: str
    section: Optional[str]
    key: Optional[str] = None
    secret: bool = False
    minimum: Optional[float] = None


SETTINGS: Tuple[Setting, ...] = (
    # MCP server
    Setting(
        env="IETF_LLM_MCP_TRANSPORT",
        kind="str",
        scope="serve",
        default="`stdio`",
        description="`http` (or `streamable-http`) serves over HTTP",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_MCP_HOST",
        kind="str",
        scope="serve",
        default="`127.0.0.1`",
        description="Bind address. Widen only behind an authenticating proxy",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_MCP_PORT",
        kind="int",
        scope="serve",
        default="`8000`",
        description="Bind port",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_MCP_ALLOWED_HOSTS",
        kind="list",
        scope="serve",
        default="unset",
        description=(
            "Comma-separated `Host` allow-list (`host`, `host:port` or `host:*`); "
            "setting it turns on DNS-rebinding protection and rejects others with "
            "`421`. `loopback` stands for `localhost`, `127.0.0.1` and `[::1]` at "
            "the bound port"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_MCP_ALLOWED_ORIGINS",
        kind="list",
        scope="serve",
        default="none; `http://` loopback origins if the hosts list `loopback`",
        description=(
            "Comma-separated `Origin` allow-list, replacing the default; applies "
            "only with `IETF_LLM_MCP_ALLOWED_HOSTS`. Others get `403`; a request "
            "with no `Origin` passes"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_ENABLE_GATHER",
        kind="bool",
        scope="serve",
        default=(
            "on for stdio, off for HTTP and whenever `IETF_LLM_INDEX_IMMUTABLE` "
            "is set"
        ),
        description=(
            "Register the gather tools and the live Datatracker lookups "
            "(`meeting_schedule`, `draft_status`, `review_record`, "
            "`posted_drafts`, and `person_attendance`'s live answer), and "
            "`diff_draft`, which fetches draft revisions from the IETF archive"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_TOOL_TIMEOUT",
        kind="float",
        scope="serve",
        default="`120`",
        description="Per-call deadline in seconds; `0` disables",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_GATHER_MAX_WAIT",
        kind="float",
        scope="serve",
        default="`10`",
        description="Seconds `start_gather` and `gather_status` block; `0` never blocks",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_SCAN_CONCURRENCY",
        kind="int",
        scope="serve",
        default="`4`",
        description="Concurrent `grep_corpus` and code-mode `execute` runs",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_CODE_MODE",
        kind="str",
        scope="serve",
        default="off",
        description=(
            "Experimental code mode (needs the `codemode` extra): `on` or "
            "`hybrid` registers `search` and `execute` alongside core direct "
            "tools and moves secondary tools behind `execute`; `pure` exposes "
            "only `search`, `execute`, the norms tools and (when gather is on) "
            "the gather tools"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_LIVE_TTL",
        kind="float",
        scope="serve",
        default="`300`",
        description="Seconds a live Datatracker lookup is cached",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_ROUTING_MIN_SCORE",
        kind="float",
        scope="serve",
        default="`0.30`",
        description=(
            "Confidence floor for `which_corpus`; recalibrate after changing the "
            "embedding model with `scripts/calibrate_routing.py` (from a "
            "repository checkout; `scripts/` isn't in the package)"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_GROUPS_MIN_SCORE",
        kind="float",
        scope="serve",
        default="`0.62`",
        description="Similarity floor for charter matches in `find_efforts`",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_RECORD_ACCESS",
        kind="bool",
        scope="serve",
        default="on",
        description=(
            "`off` stops recording which corpora are read (what `--used-within` "
            "uses)"
        ),
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_LOG_FORMAT",
        kind="str",
        scope="both",
        default="`text`",
        description="`json` for one structured record per line",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_LOG_LEVEL",
        kind="str",
        scope="serve",
        default="`status` on HTTP, `quiet` on stdio",
        description="`quiet` (or `0`), `status` (or `1`), or `verbose` (or `2` or "
        "`progress`)",
        section="MCP server",
    ),
    Setting(
        env="IETF_LLM_DEBUG_LOG",
        kind="bool",
        scope="serve",
        default="off",
        description=(
            "Per-request timing in `_debug/` under the cache, and a "
            "`get_session_log` tool on stdio. On HTTP only the file is written, "
            "unredacted"
        ),
        section="MCP server",
    ),
    # Locations and storage
    Setting(
        env="IETF_LLM_CACHE_DIR",
        kind="path",
        scope="both",
        default="`~/.cache/ietf-llm`",
        description="Corpus root",
        section="Locations and storage",
    ),
    Setting(
        env="IETF_LLM_CONFIG_DIR",
        kind="path",
        scope="both",
        default="`~/.config/ietf-llm`",
        description="Config root",
        section="Locations and storage",
    ),
    Setting(
        env="IETF_LLM_INDEX_DIR",
        kind="path",
        scope="both",
        default="the cache root",
        description="Where each corpus's `embeddings.db` lives",
        section="Locations and storage",
    ),
    Setting(
        env="IETF_LLM_INDEX_IMMUTABLE",
        kind="bool",
        scope="serve",
        default="off",
        description=(
            "Open indexes in SQLite immutable mode, for a read-only mount. Not "
            "with a gather writing them"
        ),
        section="Locations and storage",
    ),
    Setting(
        env="IETF_LLM_STORE_BACKEND",
        kind="str",
        scope="both",
        default="`cloud` if a store URL is set, else `local`",
        description=(
            "`local` or `cloud`. Startup refuses `cloud` without a store URL, and "
            "`local` with one, except that `local` in the environment overrides a "
            "`store_url` in `config.json`, with a warning"
        ),
        section="Locations and storage",
        key="store_backend",
    ),
    Setting(
        env="IETF_LLM_STORE_URL",
        kind="str",
        scope="both",
        default="unset",
        description="`s3://bucket/prefix`; setting it selects `cloud`",
        section="Locations and storage",
        key="store_url",
    ),
    Setting(
        env="IETF_LLM_STORE_ENDPOINT_URL",
        kind="str",
        scope="both",
        default="AWS",
        description="Endpoint for a non-AWS S3-compatible service. Environment only",
        section="Locations and storage",
    ),
    Setting(
        env="IETF_LLM_SCRATCH_DIR",
        kind="path",
        scope="both",
        default="`<cache dir>/.scratch`",
        description=(
            "Where `cloud` materialises published versions. Must be writable, on "
            "a local filesystem that supports `flock`"
        ),
        section="Locations and storage",
        key="scratch_dir",
    ),
    Setting(
        env="IETF_LLM_RESOLVE_TTL",
        kind="float",
        scope="both",
        default="`10`",
        description=(
            "Seconds a replica caches the current-version lookup and corpus list; "
            "`0` disables"
        ),
        section="Locations and storage",
        key="resolve_ttl",
        minimum=0,
    ),
    Setting(
        env="IETF_LLM_RETAIN_VERSIONS",
        kind="int",
        scope="gather",
        default="`2`",
        description="Published versions kept after a publish (minimum 1)",
        minimum=1,
        section="Locations and storage",
        key="retain_versions",
    ),
    Setting(
        env="IETF_LLM_S3_CONCURRENCY",
        kind="int",
        scope="both",
        default="`16`",
        description="Parallel object operations",
        section="Locations and storage",
    ),
    # Embeddings
    Setting(
        env="IETF_LLM_EMBED_MODEL",
        kind="str",
        scope="both",
        default="`sentence-transformers/BAAI/bge-small-en-v1.5`",
        description="Model id; `openai-embed/<model>` selects a remote endpoint",
        section="Embeddings",
        key="embed_model",
    ),
    Setting(
        env="IETF_LLM_NO_EMBED",
        kind="bool",
        scope="gather",
        default="off",
        description="Skip building the search index",
        section="Embeddings",
        key="no_embed",
    ),
    Setting(
        env="IETF_LLM_EMBED_DEVICE",
        kind="str",
        scope="both",
        default="`cpu`, or `cuda` if present",
        description="`cpu`, `mps` or `cuda` for the on-device model",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_QUERY_PREFIX",
        kind="bool",
        scope="serve",
        default="on",
        description="Prepend the bge query instruction to search queries",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_QUERY_MODEL",
        kind="str",
        scope="serve",
        default="unset",
        description=(
            "Model to embed queries with for an index built by another, "
            "once checked against it"
        ),
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_BASE_URL",
        kind="str",
        scope="both",
        default="unset",
        description="Remote endpoint base URL, such as `https://host/v1`",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_TOKEN",
        kind="str",
        scope="both",
        default="unset",
        description="Bearer token for it. Environment only",
        section="Embeddings",
        secret=True,
    ),
    Setting(
        env="IETF_LLM_EMBED_HEADERS",
        kind="json",
        scope="both",
        default="unset",
        description="Extra request headers, as a JSON object",
        section="Embeddings",
        secret=True,
    ),
    Setting(
        env="IETF_LLM_EMBED_BATCH",
        kind="int",
        scope="both",
        default="`96`",
        description="Inputs per request",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_TIMEOUT",
        kind="float",
        scope="both",
        default="`10`",
        description="Per-request timeout, seconds",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_RETRIES",
        kind="int",
        scope="gather",
        default="`3`",
        description="Retries on `429` or `5xx` while gathering",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_QUERY_RETRIES",
        kind="int",
        scope="serve",
        default="`1`",
        description="Retries for the single embed behind a search",
        section="Embeddings",
    ),
    Setting(
        env="IETF_LLM_EMBED_CONCURRENCY",
        kind="int",
        scope="gather",
        default="`8`",
        description="Files embedded in parallel during a gather (remote only)",
        section="Embeddings",
    ),
    # Summaries
    Setting(
        env="IETF_LLM_SUMMARIZE",
        kind="bool",
        scope="gather",
        default="off",
        description="Same as `--summarize`",
        section="Summaries",
        key="summarize",
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_MODEL",
        kind="str",
        scope="gather",
        default="the `llm` default",
        description=(
            "Model id; `openai-summarize/<model>` selects a chat-completions "
            "endpoint"
        ),
        section="Summaries",
        key="summarize_model",
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_BASE_URL",
        kind="str",
        scope="gather",
        default="unset",
        description="Endpoint base URL",
        section="Summaries",
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_TOKEN",
        kind="str",
        scope="gather",
        default="unset",
        description="Bearer token. Environment only",
        section="Summaries",
        secret=True,
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_HEADERS",
        kind="json",
        scope="gather",
        default="unset",
        description="Extra request headers, as a JSON object",
        section="Summaries",
        secret=True,
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_TIMEOUT",
        kind="float",
        scope="gather",
        default="`30`",
        description="Per-request timeout, seconds",
        section="Summaries",
    ),
    Setting(
        env="IETF_LLM_SUMMARIZE_RETRIES",
        kind="int",
        scope="gather",
        default="`3`",
        description="Retries on `429` or `5xx`",
        section="Summaries",
    ),
    # Gathering
    Setting(
        env="IETF_LLM_GATHER_MIN_INTERVAL",
        kind="float",
        scope="gather",
        default="`6`",
        description=(
            "Hours within which a corpus counts as fresh and isn't re-gathered; "
            "`0` disables. After a gather that hit an upstream outage, 0.5, "
            "doubling per such gather in a row up to this"
        ),
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_GATHER_MAX_INFLIGHT",
        kind="int",
        scope="gather",
        default="`3`",
        description="Gathers at once, per host and (cloud) across the fleet",
        minimum=1,
        section="Gathering",
        key="gather_max_inflight",
    ),
    Setting(
        env="IETF_LLM_GATHER_STALL_S",
        kind="float",
        scope="gather",
        default="`21600` on cloud, off locally",
        description=(
            "Seconds a running gather may make no progress before it's stopped "
            "and marked failed; `0` disables"
        ),
        section="Gathering",
        key="gather_stall_s",
        minimum=0,
    ),
    Setting(
        env="IETF_LLM_GATHER_QUEUE_MAX",
        kind="int",
        scope="gather",
        default="`16`",
        description=(
            "Queued plus running in-session gathers per host before "
            "`start_gather` is refused"
        ),
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_GATHER_NICE",
        kind="int",
        scope="gather",
        default="`10`",
        description=(
            "Scheduling-priority increment for in-session gather processes; `0` "
            "disables"
        ),
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_HTTP_MAX_PER_HOST",
        kind="int",
        scope="gather",
        default="`6`",
        description="Concurrent gather requests per upstream host",
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_HTTP_MAX_DATATRACKER",
        kind="int",
        scope="gather",
        default="`2`",
        description="Concurrent gather requests to the Datatracker",
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_SEED_ENABLED",
        kind="bool",
        scope="gather",
        default="on",
        description="Seeding on or off",
        section="Gathering",
        key="seed_enabled",
    ),
    Setting(
        env="IETF_LLM_SEED_URL",
        kind="str",
        scope="both",
        default="`https://seed-store.mnot.net/`",
        description="Seed store base URL; `off`, `none` or empty (unlike other "
        "settings) disables",
        section="Gathering",
        key="seed_url",
    ),
    Setting(
        env="IETF_LLM_SEED_STALE_DAYS",
        kind="float",
        scope="gather",
        default="`60`",
        description="Days behind the snapshot before a gather re-seeds",
        section="Gathering",
    ),
    Setting(
        env="IETF_LLM_SYSTEM_TRUST_STORE",
        kind="bool",
        scope="both",
        default="on",
        description=(
            "`off` verifies TLS against bundled certificates instead of the OS "
            "store, for an image without `ca-certificates`"
        ),
        section="Gathering",
    ),
    # Not in the tables
    Setting(
        env="IETF_LLM_GATHER_INPROCESS",
        kind="bool",
        scope="gather",
        default="off",
        description="Run in-session gathers in the server process, for tests",
        section=None,
    ),
    Setting(
        env="IETF_LLM_RFC_MIRROR",
        kind="path",
        scope="gather",
        default="`<cache dir>/_rfc/text`",
        description="Where `scripts/publish_seeds.py` keeps its RFC text mirror",
        section=None,
    ),
    Setting(
        env="IETF_LLM_MCP_STATELESS",
        kind="str",
        scope="serve",
        default="unset",
        description="Retired: the HTTP transport is always stateless; any value "
        "warns",
        section=None,
    ),
)

_BY_ENV: Dict[str, Setting] = {s.env: s for s in SETTINGS}


def lookup(name: str) -> Setting:
    """The registered setting `name`; KeyError for an unregistered name."""
    try:
        return _BY_ENV[name]
    except KeyError:
        raise KeyError(f"{name} is not in ietf_llm/config/registry.py") from None


def global_keys() -> Dict[str, str]:
    """Global `config.json` key -> environment variable, for the settings that
    have one."""
    return {s.key: s.env for s in SETTINGS if s.key is not None}


@overload
def env_get(name: str) -> Optional[str]: ...


@overload
def env_get(name: str, default: str) -> str: ...


def env_get(name: str, default: Optional[str] = None) -> Optional[str]:
    """The raw environment value of registered setting `name`, as
    `os.environ.get` returns it."""
    return os.environ.get(lookup(name).env, default)


def env_present(name: str) -> bool:
    """Whether registered setting `name` is in the environment at all, even
    empty."""
    return lookup(name).env in os.environ

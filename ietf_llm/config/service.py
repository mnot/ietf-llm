"""Service-scope configuration: settings that are properties of the tool /
deployment, not of a corpus.

Each non-secret key resolves **env > global config.json > default** — so an
operator can set it via the container environment, bake it into the shared
config file, or mix the two. The cloud store is object-store only: one
`IETF_LLM_STORE_URL` (an `s3://` locator) holds both the immutable version
content and the compare-and-swap control keys, and setting it selects the cloud
backend unless `IETF_LLM_STORE_BACKEND` is set. Its credentials are a secret,
read from the standard AWS environment / instance-role chain only, never a file.
This is the single place that resolves these knobs; `config/registry.py`
declares them and `config.values` parses them. See `docs/reference.md`.

| key             | env var                    | global config.json | secret |
|-----------------|----------------------------|--------------------|--------|
| store backend   | IETF_LLM_STORE_BACKEND     | store_backend      | no     |
| store URL       | IETF_LLM_STORE_URL         | store_url          | no     |
| scratch dir     | IETF_LLM_SCRATCH_DIR       | scratch_dir        | no     |
| resolve TTL (s) | IETF_LLM_RESOLVE_TTL       | resolve_ttl        | no     |
| gather max inflight | IETF_LLM_GATHER_MAX_INFLIGHT | gather_max_inflight | no |
| gather stall (s) | IETF_LLM_GATHER_STALL_S   | gather_stall_s     | no     |
| retain versions | IETF_LLM_RETAIN_VERSIONS   | retain_versions    | no     |
| seed store URL  | IETF_LLM_SEED_URL          | seed_url           | no     |
| seeding on/off  | IETF_LLM_SEED_ENABLED      | seed_enabled       | no     |

The **seed store** (issue #182) has two consumer knobs. `seed_url` is *where* — a
static mirror a local gather seeds a corpus from before freshening (unrelated to
the cloud `store_url` above); an empty / `off` / `none` value disables it. `seed_enabled`
is *whether* — a persistent on/off toggle, default **on** (opt-out), that
`--init --no-seed` / `--init --seed` flip via `set_seeding_enabled` (on a
gather the flags apply to that run only). Kept separate so turning
seeding off does not clobber a configured URL. Both use disable semantics the
generic `_resolve` cannot express, so `seed_url()` / `seeding_enabled()` implement
them directly.

The S3 endpoint for a non-AWS service (R2, MinIO) is `IETF_LLM_STORE_ENDPOINT_URL`
(env only), read by `store.s3`.

The per-host gather egress caps (`IETF_LLM_HTTP_MAX_PER_HOST`,
`IETF_LLM_HTTP_MAX_DATATRACKER`) are deliberately *not* read here: `http_governor`
owns them and reads them through `config.registry`, because it sits below
`config.fs` in the import graph (this module imports `config.fs`, which imports
`utils`, which the governor wraps) and must not depend on it.

This module reads **global** config only, and through the `config.fs` leaf rather
than `config` — because `config`'s per-WG path is now store-routed and the store
backend is selected *here* (`store_backend()`), so importing `config` would be a
cycle (`config` → `config.store` → `config.service`). Global config stays
filesystem-bound for exactly that reason.

The in-session gather gate (`gather_enabled`) and the deployment mode are here
too, outside the table: the gate resolves env > a default the MCP server sets
from its transport at startup, and the mode is set at startup only.
"""

from __future__ import annotations

import os
from typing import Any, Optional, Tuple

from ..paths import get_cache_dir
from . import fs, registry, values
from .registry import env_get


def _knob(env: str) -> Tuple[str, str]:
    key = registry.lookup(env).key
    if key is None:
        raise ValueError(f"{env} has no global config key")
    return env, key


#: (environment variable, global-config key) for each non-secret service knob.
STORE_BACKEND: Tuple[str, str] = _knob("IETF_LLM_STORE_BACKEND")
STORE_URL: Tuple[str, str] = _knob("IETF_LLM_STORE_URL")
SCRATCH_DIR: Tuple[str, str] = _knob("IETF_LLM_SCRATCH_DIR")
RESOLVE_TTL: Tuple[str, str] = _knob("IETF_LLM_RESOLVE_TTL")
GATHER_MAX_INFLIGHT: Tuple[str, str] = _knob("IETF_LLM_GATHER_MAX_INFLIGHT")
GATHER_STALL_S: Tuple[str, str] = _knob("IETF_LLM_GATHER_STALL_S")
RETAIN_VERSIONS: Tuple[str, str] = _knob("IETF_LLM_RETAIN_VERSIONS")
SEED_URL: Tuple[str, str] = _knob("IETF_LLM_SEED_URL")
SEED_ENABLED: Tuple[str, str] = _knob("IETF_LLM_SEED_ENABLED")
EMBED_MODEL: Tuple[str, str] = _knob("IETF_LLM_EMBED_MODEL")
NO_EMBED: Tuple[str, str] = _knob("IETF_LLM_NO_EMBED")

#: The baked-in default seed-store mirror (opt-out): a covered corpus seeds from
#: here with no configuration. Override with IETF_LLM_SEED_URL, or disable with
#: `off` / an empty value. A dedicated hostname (not a path on the main site) so
#: hosting can move to a CDN or bucket by repointing DNS without breaking the
#: baked-in default. The host must be serving before a release ships this default;
#: until it is, clients soft-fail to a cold gather. See docs/seed-store.md (#182).
_DEFAULT_SEED_URL: Optional[str] = "https://seed-store.mnot.net/"

#: Values that explicitly disable seeding (opt-out), case-insensitive.
_SEED_DISABLED = ("", "off", "none")

#: Default seconds to cache a current-version lookup on the cloud backend.
_DEFAULT_RESOLVE_TTL = 10.0

#: Default number of published versions a cloud publish keeps before reaping the
#: rest (current + previous). Two is the safe floor: a replica re-resolves every
#: `resolve_ttl` (≤10s) and publishes are ≥`gather_min_interval` (6h) apart, so a
#: replica can be at most one version behind — keeping the previous one means
#: every version any replica could still believe is current still exists. Raise
#: it for a paranoid deployment; the floor is 1.
_DEFAULT_RETAIN_VERSIONS = 2

#: Default max concurrent gathers (per host and fleet-wide). Small enough to
#: stay polite to shared upstreams, but >1 so a second client's gather does not
#: wait behind the first. Raise for more throughput, set 1 for strict serial.
_DEFAULT_GATHER_MAX_INFLIGHT = 3

#: Default seconds a running gather may go without reporting progress before it
#: is treated as stalled, on the cloud backend only. An upper bound on silence,
#: not an estimate of it: stages with no detail updates (e.g. summarising
#: threads one at a time under `--summarize`) can stay silent for hours on a big
#: corpus. Local gathers have no shared lease to release, so the default there
#: is off; set the variable to arm it.
_DEFAULT_GATHER_STALL_S = 21600.0


def _resolve(key: Tuple[str, str], default: Optional[str]) -> Optional[str]:
    return resolve_with_source(key)[0] or default


def resolve_with_source(key: Tuple[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """Text setting `key`'s value and where it came from: `"env"`, `"config"`,
    or None when unset in both."""
    value, source = values.resolve(key[0], fs.load_global())
    return value, source


def _setting(key: Tuple[str, str], default: Any) -> Any:
    """`key` parsed for its kind, env > global config, else `default`."""
    value, _source = values.resolve(key[0], fs.load_global())
    return default if value is None else value


def embed_model() -> Optional[str]:
    """The embedding model set in the environment or the global config, or
    None for the default. The CLI's `--embed-model` sits between the two
    (`config.merge_global`)."""
    return _setting(EMBED_MODEL, None)


def no_embed() -> bool:
    """Whether the environment or the global config turns embedding off."""
    return bool(_setting(NO_EMBED, False))


def store_backend() -> str:
    """The selected CorpusStore backend. An explicit `IETF_LLM_STORE_BACKEND`
    wins; otherwise a store URL selects `cloud`, and no URL `local`. Not
    validated here: `config.check` refuses an unknown value or a conflicting
    backend and URL at startup."""
    explicit = _resolve(STORE_BACKEND, None)
    if explicit is not None:
        return explicit
    return "cloud" if store_url() else "local"


def store_config_key() -> Tuple[Any, ...]:
    """Everything the store factory reads to build the process's stores, as a
    comparable tuple; the composition root rebuilds when it changes. Cheap
    enough to call on every store access: the environment is read directly and
    the global config file is re-parsed only when it changes. The `AWS_*`
    credential, region and profile variables are left out: the process
    environment is fixed in a deployment, and instance-role credentials refresh
    themselves."""
    saved = fs.load_global_if_changed()

    def setting(key: Tuple[str, str]) -> Any:
        return values.resolve(key[0], saved)[0]

    url = setting(STORE_URL)
    backend = setting(STORE_BACKEND) or ("cloud" if url else "local")
    if backend != "cloud":
        return (backend,)
    return (
        backend,
        url,
        setting(SCRATCH_DIR) or os.path.join(get_cache_dir(), ".scratch"),
        setting(RESOLVE_TTL),
        setting(RETAIN_VERSIONS),
        # Read by `store.s3.S3Bucket`: the endpoint, and the pool size.
        env_get("IETF_LLM_STORE_ENDPOINT_URL"),
        env_get("IETF_LLM_S3_CONCURRENCY"),
    )


def store_url() -> Optional[str]:
    """Locator for the cloud object store (None if unset). An `s3://bucket/prefix`
    locator naming the bucket that holds both the version content and the
    control-plane keys. Credentials come from the AWS environment / instance-role
    chain; a non-AWS endpoint (R2, MinIO) is set via `IETF_LLM_STORE_ENDPOINT_URL`."""
    return _resolve(STORE_URL, None)


def scratch_dir() -> str:
    """Local directory where the cloud backend materialises versions:
    `<cache dir>/.scratch` unless overridden. The dot prefix keeps it out of
    the corpus enumerations."""
    return _resolve(SCRATCH_DIR, None) or os.path.join(get_cache_dir(), ".scratch")


def scratch_dir_problem() -> Optional[str]:
    """Why the scratch dir cannot be used (None if it can): not creatable or not
    writable, as with a read-only cache mount and no `IETF_LLM_SCRATCH_DIR`. For
    boot validation, so it fails there rather than on the first read."""
    try:
        path = scratch_dir()
        os.makedirs(path, exist_ok=True)
    except OSError as err:
        return (
            f"the scratch directory cannot be created ({err}); set "
            "IETF_LLM_SCRATCH_DIR to a writable directory."
        )
    if not os.access(path, os.W_OK | os.X_OK):
        return (
            f"the scratch directory {path} is not writable; set "
            "IETF_LLM_SCRATCH_DIR to a writable directory."
        )
    return None


def seed_url() -> Optional[str]:
    """The seed-store mirror a local gather seeds from, or None when seeding is
    disabled (issue #182).

    Resolves env > global config > baked default like the others, but with
    **opt-out disable semantics** the generic `_resolve` cannot express: an
    explicitly empty / `off` / `none` value at either the env or the config layer
    turns seeding off (so a user can disable the baked default with
    `IETF_LLM_SEED_URL=`), rather than falling through to the default."""
    raw = registry.env_get(SEED_URL[0])
    if raw is not None:
        return _seed_value(raw)
    value = fs.load_global().get(SEED_URL[1])
    if isinstance(value, str):
        return _seed_value(value)
    if value is not None:
        values.warn(f"{SEED_URL[1]} in config.json", value, "not text")
    return _DEFAULT_SEED_URL


def _seed_value(raw: str) -> Optional[str]:
    """Normalise a seed-URL string: strip it, and map the explicit-disable
    tokens to None. A present-but-disabled value returns None (seeding off)."""
    value = raw.strip()
    return None if value.lower() in _SEED_DISABLED else value


def seeding_enabled(run: Optional[bool] = None) -> bool:
    """Whether seeding from the seed store is on (issue #182). Default **on**
    (opt-out). Resolves env `IETF_LLM_SEED_ENABLED` > `run` (this run's
    `--seed` / `--no-seed`, None when neither was given) > global
    `seed_enabled` > default."""
    env = values.from_env(SEED_ENABLED[0])
    if env is not None:
        return bool(env)
    if run is not None:
        return run
    return bool(_setting(SEED_ENABLED, True))


def set_seeding_enabled(enabled: bool) -> None:
    """Persist the seeding on/off toggle to the global config (`seed_enabled`), as
    `--init --no-seed` / `--init --seed` do. Env `IETF_LLM_SEED_ENABLED` still
    overrides a persisted value at read time."""
    data = dict(fs.load_global())
    data[SEED_ENABLED[1]] = enabled
    fs.save_global(data)


def resolve_ttl() -> float:
    """Seconds to cache a corpus's current-version lookup on the cloud backend,
    so a burst of reads coalesces to one control-plane call (default 10; 0
    disables). A new version becomes visible fleet-wide within this many seconds
    of a publish — the publishing process refreshes its own cache immediately,
    and since versions are immutable a stale read just serves a valid older
    version."""
    return float(_setting(RESOLVE_TTL, _DEFAULT_RESOLVE_TTL))


def gather_max_inflight() -> int:
    """Maximum gathers running concurrently (default 3). It bounds both the
    per-host worker pool and the fleet-wide slot count, so a single host runs up
    to this many at once and the whole deployment never exceeds it either. Keeps
    aggregate load on shared upstreams (datatracker, mailarchive, GitHub)
    bounded while letting a second client's gather start without waiting. On the
    local backend only the per-host pool applies (no control-plane slots)."""
    return int(_setting(GATHER_MAX_INFLIGHT, _DEFAULT_GATHER_MAX_INFLIGHT))


def gather_stall_s() -> float:
    """Seconds a running gather may go without progress before it is stopped; 0
    disables. Unset, it is 6 hours on the cloud backend, where a stuck gather
    holds a shared lease and fleet slot, and off locally. Progress is any record
    the gather emits: a stage starting, a detail update within a stage, or a
    note."""
    default = _DEFAULT_GATHER_STALL_S if store_backend() == "cloud" else 0.0
    return float(_setting(GATHER_STALL_S, default))


def retain_versions() -> int:
    """Number of published versions a cloud publish keeps before reaping older
    ones (default 2: the current version plus the immediately-previous one).
    Keeping the previous version preserves the never-torn-read guarantee — a
    replica can be at most one version behind, so the version it still believes
    is current must outlive the publish that superseded it. Raise it for a
    deployment that wants more headroom (e.g. forced back-to-back re-gathers);
    1 is the floor (the current version is never reaped)."""
    return int(_setting(RETAIN_VERSIONS, _DEFAULT_RETAIN_VERSIONS))


#: Fallback for `gather_enabled()` when `IETF_LLM_ENABLE_GATHER` is unset.
#: The MCP server sets this once at startup from the resolved transport
#: (stdio -> True, http -> False, via `set_gather_default`); every other
#: context (the CLI's freshness hints, import time) leaves it at the
#: conservative off. Kept here, beside `gather_enabled`, so the tool
#: registration gate and the user-facing "go gather" hints read one
#: resolved value and can't drift apart.
_GATHER_DEFAULT = False


def set_gather_default(enabled: bool) -> None:
    """Set the fallback `gather_enabled()` uses when `IETF_LLM_ENABLE_GATHER`
    is unset.

    Called once at MCP-server startup with the resolved transport so a local
    stdio server defaults in-session gather on and a shared HTTP server
    defaults it off. An explicit env value still overrides either way, so
    this only moves the *default* — it is not a second on-switch.
    """
    global _GATHER_DEFAULT  # noqa: PLW0603
    _GATHER_DEFAULT = enabled


#: The MCP transport this server runs, set once at startup via
#: `set_deployment_mode`: 'stdio' (local, single-user) or 'http' (possibly
#: shared / hosted). Defaults to 'stdio' — the local single-user case, and the
#: one that must NOT trigger shared-cost hedging; the HTTP entry point sets it
#: explicitly. Read so the server can state its topology authoritatively, rather
#: than leaving a client to infer it from transport-flavoured tool wording.
_DEPLOYMENT_MODE = "stdio"


def set_deployment_mode(mode: str) -> None:
    """Record the resolved MCP transport ('stdio' or 'http') at server startup,
    so tool output can state whether the deployment is local single-user or
    possibly shared (which is what scopes the 'a wide gather costs everyone'
    cautions). Anything but 'http' normalises to 'stdio'."""
    global _DEPLOYMENT_MODE  # noqa: PLW0603
    _DEPLOYMENT_MODE = "http" if mode == "http" else "stdio"


def deployment_mode() -> str:
    """The resolved MCP transport: 'stdio' (local, single-user) or 'http'."""
    return _DEPLOYMENT_MODE


def _gather_env_override() -> Optional[bool]:
    """The explicit `IETF_LLM_ENABLE_GATHER` setting as a bool, or None when
    unset (or invalid) so the caller falls back to `_GATHER_DEFAULT`."""
    value = values.from_env("IETF_LLM_ENABLE_GATHER")
    return None if value is None else bool(value)


def gather_enabled() -> bool:
    """True when in-session gather (the `start_gather` MCP tool) is enabled.

    `IETF_LLM_ENABLE_GATHER` is an explicit override in *both* directions: a
    truthy value (`1`/`true`/`yes`/`on`) forces gather on, a falsy value
    (`0`/`false`/`no`/`off`) forces it off. When unset (or unrecognised) the
    result is `_GATHER_DEFAULT` — which the MCP server sets from the transport
    (stdio on, http off) via `set_gather_default`, and which every other
    context leaves at the conservative off.

    Lives here, not only in `ietf_llm.mcp`, so any module that emits a
    "go gather this" hint can name the gather path the caller actually has:
    an MCP client can call `start_gather` but cannot run a shell command, so
    pointing it at `ietf-llm` is a dead end.
    """
    override = _gather_env_override()
    return _GATHER_DEFAULT if override is None else override


def gather_suggestion(corpus: str, *, purpose: str = "", force: bool = False) -> str:
    """One imperative clause telling the caller how to (re-)gather `corpus`,
    phrased for the environment.

    With in-session gather enabled it names the `start_gather` tool;
    otherwise the `ietf-llm gather <corpus>` shell command. `purpose` is an
    optional trailing clause (`"to refresh"`, `"to gather it"`); `force=True`
    adds the `force` argument for a deliberate re-gather of an already-cached
    corpus (no-op on the shell form, where the bare command re-gathers).
    """
    if gather_enabled():
        arg = ", force=True" if force else ""
        cmd = f'call `start_gather(corpus="{corpus}"{arg})`'
    else:
        cmd = f"run `ietf-llm gather {corpus}`"
    return f"{cmd} {purpose}".rstrip() if purpose else cmd

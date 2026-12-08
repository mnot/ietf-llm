"""
Per-WG persisted configuration, scoped by tool.

Each scope (today just `gather`, the `ietf-llm` CLI) keeps its own JSON file
under ~/.config/ietf-llm/<wg>/ so scopes don't fight over the same keys. The
on-disk shape per file is just:

    {"<scalar>": <value>, "<list>": [...], ...}

Persistence rules (per scope):
- Scalars: CLI overrides persisted. If CLI value is None or equals the
  declared default, the persisted value (if any) is used. A non-default
  CLI value is written back to disk.
- Lists: CLI extends persisted (set union; idempotent across runs).

A scope's `defaults` mapping is consulted only to decide whether a CLI
value should be treated as "user-supplied" or "argparse default fallback";
it does not itself contribute to the merged result.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional

from . import registry

if TYPE_CHECKING:
    from .store import ConfigStore

# Per-WG config (load / save / clear) is dispatched through the ConfigStore seam,
# so a cloud deployment shares it fleet-wide via the control plane with no
# IETF_LLM_CONFIG_DIR mount; the local backend keeps today's filesystem
# behaviour. Global config is *not* store-routed — it selects the backend — so
# load_global / save_global go straight to the filesystem leaf. See
# config/store.py / config/fs.py.
#
# `log` and `paths` read their settings through `config.registry`, which loads
# this package first, so nothing that imports them is imported here at module
# level.


def get_config_store() -> "ConfigStore":
    """The selected per-WG config store (see `config.store`)."""
    from .store import get_config_store as _get  # noqa: PLC0415

    return _get()


def load(wg: str, scope: str) -> Dict[str, Any]:
    """Return the persisted config dict for (wg, scope), or {}."""
    return get_config_store().load(wg, scope)


def save(wg: str, scope: str, data: Mapping[str, Any]) -> None:
    """Persist `data` for (wg, scope)."""
    get_config_store().save(wg, scope, data)


def clear(wg: str) -> bool:
    """Remove all of `wg`'s persisted config (every scope). Returns True if
    anything was removed."""
    return get_config_store().clear(wg)


def load_global() -> Dict[str, Any]:
    """The persisted global (non-WG) service config, or {}.

    Settings that are properties of the tool / deployment rather than a corpus
    (embedding model, summariser model, embed on/off), configured once and
    applied everywhere. Always filesystem (env-overridable via `config.service`),
    never store-routed — it is what selects the store backend.
    """
    from . import fs  # noqa: PLC0415

    return fs.load_global()


def save_global(data: Mapping[str, Any]) -> None:
    """Persist the global service config (filesystem only)."""
    from . import fs  # noqa: PLC0415

    fs.save_global(data)


def _coerce_env(raw: str, default: Any) -> Any:
    """Coerce an environment string to the type of `default` (bool or str)."""
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return raw.strip()


def flag_for(name: str, value: Any) -> str:
    """The CLI flag that sets option `name` to `value`: `--no-embed` /
    `--embed` for `no_embed`, `--seed` / `--no-seed` for `seed`, and
    `--embed-model M` for a string."""
    dashed = name.replace("_", "-")
    if value is True:
        return f"--{dashed}"
    if value is False:
        return f"--{dashed[3:]}" if dashed.startswith("no-") else f"--no-{dashed}"
    return f"--{dashed} {value}"


def run_only_note(flag: str, key: str, value: Any) -> str:
    """Says that `flag` applies to this run only, and how to make global key
    `key` hold `value` for every run."""
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    return (
        f"{flag} applies to this run only; to make it the default, run "
        f"`ietf-llm config set {key} {shlex.quote(text)}`."
    )


def merge_global(
    values: Mapping[str, Any],
    spec: Iterable["tuple[str, str, Any]"],
    *,
    save: bool = False,
    quiet: bool = False,
) -> "tuple[Dict[str, Any], Dict[str, str]]":
    """Resolve global service scalars from the CLI `values`.

    `spec` is an iterable of ``(arg_name, env_var, default)``; each `arg_name`
    is also the global config key. Precedence is **env > CLI >
    global-persisted > default**. The environment wins even over an explicit
    CLI flag -- a container's injected config is authoritative -- and a notice
    is logged when it overrides one.

    A CLI value applies to this run only, with a note when it differs from
    the saved value. With `save` (`--init`) it is written to the global
    config instead, even when the environment overrides it this run, so it is
    remembered once the env var is gone. `quiet` (`-q`) hides the notes.
    Secrets come from the environment only and are never persisted here.

    "Supplied on the CLI" means the value is not ``None``: callers use
    ``None`` as the unset sentinel (so a flag like ``--embed`` can carry an
    explicit ``False`` distinct from the declared default). Returns the
    resolved values and where each came from (``env`` / ``cli`` / ``config``
    / ``default``), for callers that want to explain a value.
    """
    from ..log import LogLevel, Verbosity, log  # noqa: PLC0415

    verbosity = Verbosity.QUIET if quiet else Verbosity.STATUS
    persisted = load_global()
    resolved: Dict[str, Any] = {}
    sources: Dict[str, str] = {}
    write = False
    for name, env_var, default in spec:
        cli_val = values.get(name)
        cli_supplied = cli_val is not None
        saved = persisted.get(name, default)
        if cli_supplied and save:
            persisted[name] = cli_val
            write = True
        env_raw = registry.env_get(env_var)
        if env_raw is not None and env_raw.strip():
            env_val = _coerce_env(env_raw, default)
            if cli_supplied and cli_val != env_val:
                log(
                    f"Ignoring --{name.replace('_', '-')}={cli_val}; "
                    f"{env_var} is set in the environment and takes precedence.",
                    verbosity,
                    level=LogLevel.STATUS,
                )
            resolved[name] = env_val
            sources[name] = "env"
        elif cli_supplied:
            resolved[name] = cli_val
            sources[name] = "cli"
            if not save and cli_val != saved:
                log(
                    run_only_note(flag_for(name, cli_val), name, cli_val),
                    verbosity,
                    level=LogLevel.STATUS,
                )
        elif name in persisted:
            resolved[name] = persisted[name]
            sources[name] = "config"
        else:
            resolved[name] = default
            sources[name] = "default"
    if write:
        save_global(persisted)
    return resolved, sources


def merge(
    values: Mapping[str, Any],
    wg: str,
    scope: str,
    scalars: Iterable[str],
    lists: Iterable[str],
    defaults: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge persisted config into the CLI `values` and persist updated values.

    Returns the merged value of each named scalar and list, leaving `values`
    as it was: a persisted scalar fills in one that wasn't set on the CLI (or
    that equals the declared default); a persisted list is union'd with the
    CLI list. Then writes the resulting merged dict back to disk so future
    runs see today's CLI values.
    """
    defaults = defaults or {}
    persisted = load(wg, scope)
    merged: Dict[str, Any] = {}

    for key in scalars:
        val = values.get(key)
        default = defaults.get(key)
        is_default = val is None or val == default
        if is_default and key in persisted:
            merged[key] = persisted[key]
        else:
            merged[key] = val
            if not is_default:
                persisted[key] = val

    for key in lists:
        cli_vals: List[Any] = list(values.get(key) or [])
        persisted_vals = persisted.get(key, [])
        if isinstance(persisted_vals, str):  # tolerate old single-string form
            persisted_vals = [persisted_vals]
        combined = sorted(set(persisted_vals) | set(cli_vals))
        merged[key] = combined if combined else None
        if combined:
            persisted[key] = combined

    save(wg, scope, persisted)
    return merged

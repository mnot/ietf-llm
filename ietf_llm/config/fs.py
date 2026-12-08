"""Filesystem primitives for persisted configuration.

A leaf module (imports only `utils`) holding the on-disk read/write of per-WG
config (`~/.config/ietf-llm/<wg>/<scope>.json`) and the global service config
(`~/.config/ietf-llm/config.json`). It is the local backend of the `ConfigStore`
seam (`config/store.py`) and the *only* home of global config.

Why split out of `config.py`: per-WG config is dispatched through a store
(`config.load/save/clear` → `get_config_store()`), and the cloud store is chosen
by `config.service.store_backend()`, which reads global config. Keeping these
filesystem primitives here — depended on by `config.service` and the local store
but importing neither — keeps the graph one-directional, the same shape
`freshness.py` has. Global config in particular *must* stay filesystem/env-bound:
it selects the backend, so it can't route through a store chosen by itself.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from typing import Any, Dict, Mapping, Optional, Tuple

from ..atomicio import atomic_open
from ..log import LogLevel, log
from ..paths import get_config_dir


def config_path(wg: str, scope: str) -> str:
    return os.path.join(get_config_dir(), wg, f"{scope}.json")


def load(wg: str, scope: str) -> Dict[str, Any]:
    """Return the persisted config dict for (wg, scope), or {}."""
    path = config_path(wg, scope)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return dict(json.load(fh))
    except (json.JSONDecodeError, OSError):
        return {}


def save(wg: str, scope: str, data: Mapping[str, Any]) -> None:
    """Persist `data` for (wg, scope)."""
    wg_dir = os.path.join(get_config_dir(), wg)
    os.makedirs(wg_dir, exist_ok=True)
    path = config_path(wg, scope)
    try:
        with atomic_open(path) as fh:
            json.dump(dict(data), fh, indent=2, sort_keys=True)
    except OSError as err:
        log(f"Error saving config ({path}): {err}", level=LogLevel.ERROR)


def clear(wg: str) -> bool:
    """Remove the entire per-WG config directory. Returns True if removed."""
    wg_dir = os.path.join(get_config_dir(), wg)
    if os.path.exists(wg_dir):
        shutil.rmtree(wg_dir)
        return True
    return False


def _global_config_path() -> str:
    return os.path.join(get_config_dir(), "config.json")


def load_global() -> Dict[str, Any]:
    """Return the persisted global (non-WG) service config, or {}.

    Holds settings that are properties of the tool / deployment rather than
    of a corpus (the embedding model, summariser model, embed on/off),
    so they are configured once and apply to every corpus. Always filesystem
    (env-overridable via `config.service`) — never store-routed, since it is
    what selects the store backend.
    """
    try:
        return read_global()
    except (ValueError, OSError):
        return {}


#: The last `load_global_if_changed` result, keyed by the file's path and stat.
_GLOBAL_SNAPSHOT: Tuple[Optional[Tuple[Any, ...]], Mapping[str, Any]] = (None, {})
_GLOBAL_SNAPSHOT_LOCK = threading.Lock()
#: How recent an mtime `load_global_if_changed` will not trust.
_RACY_NS = 2_000_000_000


def load_global_if_changed() -> Mapping[str, Any]:
    """`load_global`, re-parsed only when the file's inode, mtime or size has
    changed since the last call, for a caller that checks on every access.
    Treat the result as read-only: it is shared between calls."""
    global _GLOBAL_SNAPSHOT  # noqa: PLW0603
    path = _global_config_path()
    try:
        st = os.stat(path)
        stamp: Optional[Tuple[Any, ...]] = (
            path,
            st.st_ino,
            st.st_mtime_ns,
            st.st_size,
        )
        # A same-size rewrite within one mtime tick leaves the stat unchanged,
        # so a stat this recent proves nothing until it ages.
        if time.time_ns() - st.st_mtime_ns < _RACY_NS:
            stamp = None
    except OSError:
        stamp = (path,)
    if stamp is None:
        with _GLOBAL_SNAPSHOT_LOCK:
            _GLOBAL_SNAPSHOT = (None, load_global())
            return _GLOBAL_SNAPSHOT[1]
    with _GLOBAL_SNAPSHOT_LOCK:
        if _GLOBAL_SNAPSHOT[0] != stamp:
            _GLOBAL_SNAPSHOT = (stamp, load_global())
        return _GLOBAL_SNAPSHOT[1]


def read_global() -> Dict[str, Any]:
    """The global config file's settings, or {} when there is no file. Unlike
    `load_global`, raises OSError when the file can't be read and ValueError
    when it doesn't hold a JSON object, for a caller about to rewrite it."""
    path = _global_config_path()
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("it does not hold a JSON object")
    return data


def save_global(data: Mapping[str, Any]) -> None:
    """Persist the global service config, logging a failure."""
    try:
        write_global(data)
    except OSError as err:
        path = _global_config_path()
        log(f"Error saving global config ({path}): {err}", level=LogLevel.ERROR)


def write_global(data: Mapping[str, Any]) -> None:
    """Write the global config file; raises OSError on failure."""
    os.makedirs(get_config_dir(), exist_ok=True)
    with atomic_open(_global_config_path()) as fh:
        json.dump(dict(data), fh, indent=2, sort_keys=True)

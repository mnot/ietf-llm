"""`ietf-llm config show`, `config set KEY VALUE` and `config unset KEY`.

`show` lists every setting in `config.registry` with the value in force and
where it comes from: the environment, the global config file, or the default.
`set` and `unset` edit the global config file, the only place a corpus run's
flags no longer write.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any, Dict, List, Sequence

from ..config import fs, registry
from ..config.registry import Setting

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")

#: The smallest value each numeric key's reader accepts; below it, the reader
#: falls back to the default.
_MINIMUM = {
    "resolve_ttl": 0,
    "gather_stall_s": 0,
    "gather_max_inflight": 1,
    "retain_versions": 1,
}

#: Settings whose empty value means something, and what.
_EMPTY = {"IETF_LLM_SEED_URL": "(empty: seeding off)"}


class ConfigFileError(Exception):
    """The global config file can't be read, parsed or written."""


def run(args: argparse.Namespace) -> int:
    """Run `config` subcommand `args.config_command`; returns the exit status."""
    try:
        if args.config_command == "show":
            report = show_report()
            print(json.dumps(report, indent=2) if args.json else render(report))
            return 0
        if args.config_command == "set":
            print(set_value(args.key, args.value))
        else:
            print(unset_value(args.key))
        return 0
    except ConfigFileError as exc:
        print(f"ietf-llm config {args.config_command}: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"ietf-llm config {args.config_command}: {exc}", file=sys.stderr)
        return 2


def show_report() -> Dict[str, Any]:
    """Every setting with its value and source, as a JSON-ready dict. The
    internal ones (`section` None) are left out unless set."""
    saved = fs.load_global()
    entries = [_entry(s, saved) for s in registry.SETTINGS]
    return {
        "config_file": fs._global_config_path(),
        "settings": [
            e
            for e, s in zip(entries, registry.SETTINGS, strict=True)
            if s.section is not None or e["source"] != "default"
        ],
    }


def _entry(setting: Setting, saved: Dict[str, Any]) -> Dict[str, Any]:
    raw = registry.env_get(setting.env)
    stored = saved.get(setting.key) if setting.key is not None else None
    if raw is not None and raw.strip():
        source, value = "env", raw
    elif raw is not None and setting.env in _EMPTY:
        source, value = "env", _EMPTY[setting.env]
    elif _counts(setting, stored):
        source, value = "config", _text(stored).strip() or _EMPTY[setting.env]
    else:
        source, value = "default", setting.default.replace("`", "")
    if setting.secret and source != "default":
        value = "(set, hidden)"
    return {
        "env": setting.env,
        "key": setting.key,
        "value": value,
        "source": source,
        "scope": setting.scope,
        "secret": setting.secret,
    }


def _counts(setting: Setting, stored: Any) -> bool:
    """Whether a value from the config file is in force: a blank string is
    read as unset, except where empty means something."""
    if stored is None:
        return False
    blank = isinstance(stored, str) and not stored.strip()
    return not blank or setting.env in _EMPTY


def render(report: Dict[str, Any]) -> str:
    rows = [
        [e["env"], e["key"] or "-", e["value"], e["source"]] for e in report["settings"]
    ]
    table = _table(["setting", "config key", "value", "source"], rows)
    return f"config file: {report['config_file']}\n{table}"


def set_value(key: str, raw: str) -> str:
    """Save global config `key` as `raw`, parsed for its type; returns what
    to print. ValueError for an unknown key or a value the key's reader
    would ignore; ConfigFileError when the file can't be read or written."""
    setting = _setting(key)
    value = _parse(setting, raw)
    data = _read()
    data[key] = value
    _write(data)
    return f"{key} = {_text(value)}{_overridden(setting)}"


def unset_value(key: str) -> str:
    """Remove global config `key`; returns what to print."""
    setting = _setting(key)
    data = _read()
    if data.pop(key, None) is None:
        return f"{key} was not set"
    _write(data)
    return f"{key} removed; the default applies{_overridden(setting)}"


def _read() -> Dict[str, Any]:
    """The config file's settings, refusing one that doesn't parse so a write
    can't drop the settings it holds."""
    path = fs._global_config_path()
    try:
        return fs.read_global()
    except OSError as exc:
        raise ConfigFileError(f"can't read {path}: {exc}") from None
    except ValueError as exc:
        raise ConfigFileError(
            f"{path} can't be parsed ({exc}); fix or remove it first"
        ) from None


def _write(data: Dict[str, Any]) -> None:
    try:
        fs.write_global(data)
    except OSError as exc:
        raise ConfigFileError(
            f"can't write {fs._global_config_path()}: {exc}"
        ) from None


def _setting(key: str) -> Setting:
    for setting in registry.SETTINGS:
        if setting.key == key:
            return setting
    keys = ", ".join(sorted(registry.global_keys()))
    raise ValueError(f"unknown key {key!r}; the keys are {keys}")


def _parse(setting: Setting, raw: str) -> Any:
    """`raw` as the global config file holds it for `setting`: a bool for a
    switch, otherwise the string itself, checked as a number where one is
    expected. The numeric settings are read back as strings."""
    text = raw.strip()
    key = setting.key
    if setting.kind == "bool":
        if text.lower() in _TRUE:
            return True
        if text.lower() in _FALSE:
            return False
        raise ValueError(f"{key} takes true or false, not {raw!r}")
    if setting.kind in ("int", "float"):
        _check_number(setting, text, raw)
    elif not text and setting.env not in _EMPTY:
        raise ValueError(
            f"{key} can't be empty; `ietf-llm config unset {key}` restores "
            "the default"
        )
    if key == "store_backend" and text not in ("local", "cloud"):
        raise ValueError(f"store_backend takes local or cloud, not {raw!r}")
    return text


def _check_number(setting: Setting, text: str, raw: str) -> None:
    key = str(setting.key)
    what = "an integer" if setting.kind == "int" else "a number"
    try:
        number = int(text) if setting.kind == "int" else float(text)
    except ValueError:
        raise ValueError(f"{key} takes {what}, not {raw!r}") from None
    low = _MINIMUM.get(key, 0)
    if not math.isfinite(number) or number < low:
        raise ValueError(f"{key} takes {what} of at least {low}, not {raw!r}")


def _overridden(setting: Setting) -> str:
    raw = registry.env_get(setting.env)
    if raw is not None and (raw.strip() or setting.env in _EMPTY):
        return f" ({setting.env} is set in the environment and wins)"
    return ""


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _table(header: Sequence[str], rows: List[List[str]]) -> str:
    widths = [max(len(r[i]) for r in [list(header), *rows]) for i in range(len(header))]

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            c.ljust(w) for c, w in zip(cells, widths, strict=True)
        ).rstrip()

    return "\n".join([line(header), *(line(r) for r in rows)])

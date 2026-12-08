"""`ietf-llm config show`, `config set KEY VALUE` and `config unset KEY`.

`show` lists every setting in `config.registry` with the value in force and
where it comes from: the environment, the global config file, or the default.
Switches and the global settings are shown as `config.values` parses them,
since that is what their readers see. `set` and `unset` edit the global config
file, the only place a corpus run's flags no longer write.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import fs, registry, values
from ..config.registry import Setting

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
    entry: Dict[str, Any] = {"env": setting.env, "key": setting.key}
    ignored: List[str] = []
    stored = saved.get(setting.key) if setting.key is not None else None
    layers = [("env", setting.env, registry.env_get(setting.env))]
    if setting.key is not None:
        layers.append(("config", f"{setting.key} in config.json", stored))
    source, value = "default", setting.default.replace("`", "")
    for layer, where, raw in layers:
        shown, problem = _shown(setting, raw)
        if problem is not None:
            ignored.append(f"{where}={raw!r} ({problem})")
        elif shown is not None:
            source, value = layer, shown
            break
    if setting.secret and source != "default":
        value = "(set, hidden)"
    entry.update(value=value, source=source, scope=setting.scope, secret=setting.secret)
    if ignored and not setting.secret:
        entry["ignored"] = ignored
    return entry


def _shown(setting: Setting, raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """How `show` prints `raw` for `setting` -- None when it leaves the
    setting unset -- or why the setting's reader ignores it."""
    if isinstance(raw, str) and not raw.strip() and setting.env in _EMPTY:
        return _EMPTY[setting.env], None
    if setting.kind != "bool" and setting.key is None:
        # Read by its own reader, so shown as given.
        text = raw.strip() if isinstance(raw, str) else None
        return text or None, None
    try:
        value = values.parse(setting, raw)
    except ValueError as exc:
        return None, str(exc)
    return (None if value is None else values.text(value)), None


def render(report: Dict[str, Any]) -> str:
    rows = [
        [e["env"], e["key"] or "-", _with_ignored(e), e["source"]]
        for e in report["settings"]
    ]
    table = _table(["setting", "config key", "value", "source"], rows)
    return f"config file: {report['config_file']}\n{table}"


def _with_ignored(entry: Dict[str, Any]) -> str:
    ignored = entry.get("ignored")
    if not ignored:
        return str(entry["value"])
    return f"{entry['value']} (ignoring {'; '.join(ignored)})"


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
    """`raw` as the global config file holds it for `setting`, refused where
    `config.values` would ignore it: a JSON boolean for a switch, otherwise
    the stripped string."""
    text = raw.strip()
    key = setting.key
    if not text and setting.env in _EMPTY:
        return text
    try:
        value = values.parse(setting, text)
    except ValueError as exc:
        raise ValueError(f"{key} can't be {raw!r}: {exc}") from None
    if value is None:
        raise ValueError(
            f"{key} can't be empty; `ietf-llm config unset {key}` restores "
            "the default"
        )
    if key == "store_backend" and text not in ("local", "cloud"):
        raise ValueError(f"store_backend takes local or cloud, not {raw!r}")
    return value if isinstance(value, bool) else text


def _overridden(setting: Setting) -> str:
    raw = registry.env_get(setting.env)
    if raw is not None and (raw.strip() or setting.env in _EMPTY):
        return f" ({setting.env} is set in the environment and wins)"
    return ""


def _text(value: Any) -> str:
    return values.text(value)


def _table(header: Sequence[str], rows: List[List[str]]) -> str:
    widths = [max(len(r[i]) for r in [list(header), *rows]) for i in range(len(header))]

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            c.ljust(w) for c, w in zip(cells, widths, strict=True)
        ).rstrip()

    return "\n".join([line(header), *(line(r) for r in rows)])

"""`ietf-llm config show`, `config set KEY VALUE` and `config unset KEY`.

`show` lists every setting in `config.registry` with the value in force and
where it comes from: the environment, the global config file, or the default.
`set` and `unset` edit the global config file, the only place a corpus run's
flags no longer write.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Sequence

from ..config import fs, registry
from ..config.registry import Setting

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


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
    if raw is not None and raw.strip():
        source, value = "env", raw
    elif setting.key is not None and setting.key in saved:
        source, value = "config", _text(saved[setting.key])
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


def render(report: Dict[str, Any]) -> str:
    rows = [
        [e["env"], e["key"] or "-", e["value"], e["source"]] for e in report["settings"]
    ]
    table = _table(["setting", "config key", "value", "source"], rows)
    return f"config file: {report['config_file']}\n{table}"


def set_value(key: str, raw: str) -> str:
    """Save global config `key` as `raw`, parsed for its type; returns what
    to print. ValueError for an unknown key or a value of the wrong type."""
    setting = _setting(key)
    value = _parse(setting, raw)
    data = fs.load_global()
    data[key] = value
    fs.save_global(data)
    return f"{key} = {_text(value)}{_overridden(setting)}"


def unset_value(key: str) -> str:
    """Remove global config `key`; returns what to print."""
    setting = _setting(key)
    data = fs.load_global()
    if data.pop(key, None) is None:
        return f"{key} was not set"
    fs.save_global(data)
    return f"{key} removed; the default applies{_overridden(setting)}"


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
    if setting.kind == "bool":
        if text.lower() in _TRUE:
            return True
        if text.lower() in _FALSE:
            return False
        raise ValueError(f"{setting.key} takes true or false, not {raw!r}")
    number = {"int": (int, "an integer"), "float": (float, "a number")}
    if setting.kind in number:
        convert, what = number[setting.kind]
        try:
            convert(text)
        except ValueError:
            raise ValueError(f"{setting.key} takes {what}, not {raw!r}") from None
    return text


def _overridden(setting: Setting) -> str:
    raw = registry.env_get(setting.env)
    if raw is not None and raw.strip():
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

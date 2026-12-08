"""Parsing for the settings `config.registry` declares, so every reader of a
setting accepts the same values.

A switch takes `1`, `true`, `yes` or `on`, and `0`, `false`, `no` or `off`, in
any case. A number must be finite and at least the setting's `minimum`. Text
is stripped. An empty value is unset, and so is an invalid one, which is
logged once as a warning; either way the next source, or the default, applies.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Optional, Set, Tuple, Union

from . import registry
from .registry import Setting

_TRUE = frozenset(("1", "true", "yes", "on"))
_FALSE = frozenset(("0", "false", "no", "off"))

#: (where, value) pairs already warned about in this process, since some
#: readers run on every request.
_warned: Set[Tuple[str, str]] = set()

Number = Union[int, float]


def parse_switch(value: Any) -> Optional[bool]:
    """`value` as a switch: None when unset or blank. ValueError when it is
    not one of the switch words (or a JSON boolean, `0` or `1`)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return None
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    raise ValueError("a switch takes 1, true, yes or on, or 0, false, no or off")


def parse_number(setting: Setting, value: Any) -> Optional[Number]:
    """`value` as `setting`'s number (a string or a JSON number): None when
    unset or blank. ValueError when it isn't a finite number of the setting's
    kind at least its `minimum`. An integer may be written `2.0`, as a string
    or as a JSON number alike."""
    integer = setting.kind == "int"
    what = "an integer" if integer else "a number"
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number: Number = int(text) if integer else float(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                raise ValueError(f"not {what}") from None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = value
    else:
        raise ValueError(f"not {what}")
    if not math.isfinite(number):
        raise ValueError("not a finite number")
    if integer:
        if not float(number).is_integer():
            raise ValueError(f"not {what}")
        number = int(number)
    if setting.minimum is not None and number < setting.minimum:
        raise ValueError(f"below the minimum, {_number_text(setting.minimum)}")
    return number


def parse_text(value: Any) -> Optional[str]:
    """`value` stripped: None when unset or blank. ValueError when it isn't
    a string."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("not text")
    return value.strip() or None


def parse(setting: Setting, value: Any) -> Any:
    """`value` parsed for `setting`'s kind; see the parsers above."""
    if setting.kind == "bool":
        return parse_switch(value)
    if setting.kind in ("int", "float"):
        return parse_number(setting, value)
    return parse_text(value)


def switch(name: str, default: bool) -> bool:
    """Environment switch `name`, or `default` when it is unset or invalid."""
    value = from_env(name)
    return default if value is None else bool(value)


def from_env(name: str) -> Any:
    """`name` from the environment, parsed; None when unset or invalid."""
    return _parsed(registry.lookup(name), registry.env_get(name), name)


def from_config(name: str, saved: Mapping[str, Any]) -> Any:
    """`name`'s global config key in `saved`, parsed; None when unset or
    invalid."""
    setting = registry.lookup(name)
    if setting.key is None:
        return None
    return _parsed(setting, saved.get(setting.key), f"{setting.key} in config.json")


def resolve(name: str, saved: Mapping[str, Any]) -> Tuple[Any, Optional[str]]:
    """`name`'s value and its source: the environment (`env`), then the global
    config `saved` (`config`); `(None, None)` when neither sets it."""
    value = from_env(name)
    if value is not None:
        return value, "env"
    value = from_config(name, saved)
    if value is not None:
        return value, "config"
    return None, None


def text(value: Any) -> str:
    """A parsed value as `config show` prints it."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)):
        return _number_text(value)
    return str(value)


def _number_text(value: Number) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _parsed(setting: Setting, value: Any, where: str) -> Any:
    try:
        return parse(setting, value)
    except ValueError as exc:
        warn(where, value, str(exc))
        return None


def warn(where: str, value: Any, problem: str) -> None:
    """Log, once per process, that `value` from `where` is ignored."""
    if (where, repr(value)) in _warned:
        return
    _warned.add((where, repr(value)))
    from ..log import LogLevel, log  # noqa: PLC0415

    log(f"Ignoring {where}={value!r}: {problem}.", level=LogLevel.WARN)

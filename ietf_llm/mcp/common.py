"""Argument helpers shared by the MCP tools: line and range caps, loose string
parameters, date validation, and frontmatter stripping."""

from __future__ import annotations

import datetime
from typing import Annotated, Optional, Union, overload

MAX_LINES_DEFAULT = 400

#: A text parameter whose value looks like a number (an RFC number, a section
#: label, an issue number). A client that sends the bare `3` or `3.3` delivers a
#: JSON number, which a plain `str` parameter rejects before the tool runs.
LooseStr = Union[str, int, float]

#: Marks a `LooseParam`.
LOOSE = "loose"

#: A `tool_*` parameter the body reads as a string that a client may send as a
#: number: the registered tool takes a `LooseStr` and passes `loose_str(value)`
#: (see `wire.register_tool`).
LooseParam = Annotated[str, LOOSE]


def float_section_note(value: object) -> str:
    """A leading note for a section that arrived as a float, else "".

    A float cannot keep a trailing zero, so `3.10` reaches the tool as `3.1`
    and resolves to a different section without any error. The caller can
    only learn that from the reply.
    """
    if not isinstance(value, float) or float(value).is_integer():
        return ""
    return (
        f"_Note: `section` arrived as the number {value!r}, and a number drops "
        f"trailing zeros (`3.10` becomes `3.1`). If you meant a different "
        f'label, pass it as a string: `section="3.10"`._\n\n'
    )


@overload
def loose_str(value: None) -> None: ...


@overload
def loose_str(value: LooseStr) -> str: ...


def loose_str(value: Optional[LooseStr]) -> Optional[str]:
    """`value` as the string the tool bodies expect, `None` passing through.

    An integral float (`3.0`) becomes `"3"`. A float cannot carry a trailing
    zero, so a section `3.10` arrives as `3.1`; the tool docstrings tell
    callers to pass a string for those.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return str(int(value))
    return str(value)


# Raised from 2000 once consumers reported hitting it on long issue
# threads. 5000 covers virtually every per-issue file in one call —
# even high-traffic issues like httpbis adoption debates cap out
# around 3-4k lines. Still a real ceiling so a runaway file can't
# blow the context window in one read.
MAX_LINES_HARD_CAP = 5000


# Cap on how many chunks one get_chunk_text call can return when a range
# is requested.
MAX_CHUNK_RANGE = 20


def _invalid_date_message(value: Optional[str], field: str) -> Optional[str]:
    """Error message if `value` is set but not a real `YYYY-MM-DD` date,
    else None — so a fat-fingered date fails loudly instead of silently
    matching nothing."""
    if not value:
        return None
    try:
        datetime.datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return (
            f"Invalid {field} date {value!r} — use ISO format YYYY-MM-DD "
            "(e.g. 2026-05-01)."
        )
    return None


def _date_refusal(since: Optional[str], until: Optional[str]) -> Optional[str]:
    """The first invalid-date message for a tool's `since`/`until`, else None.
    Every tool that takes the pair calls this before searching."""
    return _invalid_date_message(since, "since") or _invalid_date_message(
        until, "until"
    )


def _strip_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block (`--- ... ---`). Skill files carry
    `name:` / `description:` metadata for the skill router; MCP clients want
    only the body. Tolerates absence — returns the text unchanged."""
    stripped = text.lstrip()
    if stripped.startswith("---"):
        end_marker = stripped.find("\n---", 3)
        if end_marker != -1:
            body_start = stripped.find("\n", end_marker + 4)
            if body_start != -1:
                return stripped[body_start + 1 :].lstrip()
    return text

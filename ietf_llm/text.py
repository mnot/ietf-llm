"""Generic text helpers used across digest builders, thread
reconstruction, and chunking.

These are not digest-specific — `_normalize_subject` works for any
mail-derived data, `_parse_date` is just RFC 5322 with tz normalisation,
`_short_addr` is a display helper. Promoting them out of `digest/` lets
non-digest consumers (e.g. `mail_threads`) use them without dragging the
digest package's other dependencies along (and avoids a circular import
when `gather/digest/threads.py` consumes `mail_threads.build_threads()`).
"""

from __future__ import annotations

import email.utils
import re
from datetime import datetime, timezone
from typing import Optional

_SUBJECT_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|fwd|fw|aw|sv)\s*:\s*|\[[^\]]+\]\s*)+",
    re.IGNORECASE,
)


_REPLY_TOKEN_RE = re.compile(
    r"\s*(?:(re|fwd|fw|aw|sv)\s*:|\[[^\]]+\])\s*", re.IGNORECASE
)


def _has_reply_prefix(subject: str) -> bool:
    """Whether `subject` carries a reply or forward prefix (`Re:`, `Fwd:`, `Aw:`
    and the other forms `_normalize_subject` strips), anywhere among its leading
    prefixes. A bare `[wg]` list tag is not one: `[wg] Re: x` is a reply and
    `[wg] x` is not."""
    pos = 0
    while True:
        match = _REPLY_TOKEN_RE.match(subject, pos)
        if match is None:
            return False
        if match.group(1):
            return True
        pos = match.end()


def _normalize_subject(subject: str) -> str:
    """Strip Re:/Fwd:/[wg]-style prefixes for thread grouping."""
    prev = None
    cur = subject.strip()
    # Repeatedly strip until stable (handles "Re: [wg] Re: ...")
    while prev != cur:
        prev = cur
        cur = _SUBJECT_PREFIX_RE.sub("", cur).strip()
    return cur or subject.strip()


def _parse_date(date_header: Optional[str]) -> Optional[datetime]:
    """Parse an RFC 5322 Date header; always return tz-aware (or None).

    Mail dates from the wild come in both tz-aware and tz-naive forms;
    normalising to UTC-aware here means downstream comparisons across
    threads never raise.
    """
    if not date_header:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(str(date_header))
    except (ValueError, TypeError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _short_addr(from_header: str) -> str:
    """Reduce a From header to a display name or local-part."""
    name, addr = email.utils.parseaddr(from_header)
    if name:
        return name.strip().strip('"')
    if addr and "@" in addr:
        return addr.split("@", 1)[0]
    return from_header.strip() or "(unknown)"


# Lines the readers treat as structure: a message-section header (looser than
# `formats.mail_threads.THREAD_MSG_HEADER_RE`, so it need not track it) and the per-message
# `_Archived-At:_` citation line.
_STRUCTURAL_LINE_RE = re.compile(r"^(?=### \[\d|_Archived-At:_)", re.MULTILINE)
_CR_RE = re.compile(r"\r\n?")
_LINE_BREAKS_RE = re.compile(r"[\r\n]+")


def neutralise_section_headers(body: str) -> str:
    """Backslash-escape body lines that spell a `### [N] ...` section header
    or an `_Archived-At:_` line.

    Thread, issue and PR files mark message boundaries with such lines, and
    every reader splits on them, so a body line that looks like one would
    start a message "from" whoever its author names, or supply a message's
    citation URL. Markdown renders the escaped line as plain text. Line
    endings are normalised to `\\n` first: readers open files with universal
    newlines, so a lone `\\r` starts a line for them but not for `^`.
    """
    return _STRUCTURAL_LINE_RE.sub("\\\\", _CR_RE.sub("\n", body))


def single_line(value: str) -> str:
    """Collapse line breaks in a header-derived field to a space.

    An RFC 2047 encoded word can decode to text containing a newline, which
    would put the rest of the field at the start of a line of its own.
    """
    return _LINE_BREAKS_RE.sub(" ", value)

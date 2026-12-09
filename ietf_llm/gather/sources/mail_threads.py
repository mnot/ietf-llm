"""Reconstruct real email threads from the IMAP cache and write one
markdown file per thread to the WG's files/ cache.

This turns the mailing list into navigable conversations. The
per-thread .md files are what an LLM agent should read when following
a discussion.

Threading uses the same approach every mail client does:

  0. De-duplicate by `Message-Id`. A message cross-posted to two lists
     (e.g. tls + last-call) is cached once under each list, so the same
     id appears more than once under `imap-cache/<wg>/`. Collapsing to
     one object per id keeps the parent/children graph a forest — two
     copies of a thread *root* would otherwise self-parent during the
     subject-merge below and send the subtree walk into an unbounded
     loop.
  1. Parse `Message-Id`, `In-Reply-To`, and `References` from each
     cached `.eml`. These headers are what RFC 5322 designed for the
     job; using them is far more reliable than subject-string matching.
  2. Link each message to its parent (`In-Reply-To` first; fall back
     to the last entry of `References`).
  3. Messages whose parent isn't in our archive (because it was posted
     elsewhere or pre-dates our retention window) become thread roots.
  4. As a safety net, a root whose subject carries a `Re:`/`Fwd:` prefix
     is merged into an earlier same-subject conversation if it falls
     within `SUBJECT_MERGE_WINDOW` of that conversation's last message.
     Catches cases where someone "replied" by composing a new message
     without preserving References. Prefix-less roots (a weekly digest,
     an `I-D Action:` notice) are new conversations and are never merged,
     so a recurring subject doesn't chain into one multi-year thread.
  5. A root whose subject renames an earlier one, `New (was: Old)`, stays a
     thread of its own but is linked to the `Old` thread in both headers
     (`subject_renames`).

One file per thread:

  <cache>/files/<wg>-thread-<YYYY-MM-DD>-<slug>.md

Inside, messages appear in date order with an outline view at the top,
then one section per message. Quoted text from earlier messages in the
thread is elided so the file is genuinely readable end-to-end.
"""

from __future__ import annotations

import email
import email.errors
import email.header
import email.message
import email.policy
import multiprocessing
import os
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from ...atomicio import normalise_newlines, write_if_changed
from ...formats.thread_provenance import opened_by, provenance_lines
from ...log import LogLevel, Verbosity, log
from ...paths import get_cache_dir, thread_path, threads_dir
from ...people import Registry
from ...text import (
    _has_reply_prefix,
    _normalize_subject,
    _parse_date,
    _short_addr,
    neutralise_section_headers,
    single_line,
)
from .mbox import extract_text_content
from .message_citations import thread_openings


@dataclass
class Message:
    """One mailing list message, parsed from a cached .eml."""

    message_id: str  # synthetic for messages with no Message-Id header
    subject: str
    sender: str  # display name (or local-part) from From header
    date: Optional[datetime]
    body: str
    in_reply_to: Optional[str] = None
    references: List[str] = field(default_factory=list)
    parent_id: Optional[str] = None  # resolved after threading
    # IETF mail archive permalink, set by IETF mailman in the
    # `Archived-At:` header (e.g.
    # https://mailarchive.ietf.org/arch/msg/<list>/<token>/). Optional
    # because non-IETF lists won't have it, and some malformed messages
    # may drop the header. When present, we propagate it down to the
    # rendered thread file and ultimately to search hits as a citeable
    # URL for the individual message.
    archived_at: Optional[str] = None
    # The cached lists this message arrived on: more than one for a cross-post,
    # which build_threads keeps once.
    lists: List[str] = field(default_factory=list)


@dataclass
class Thread:
    root: Message
    members: List[Message]  # in date order, root first if dated earliest

    @property
    def subject(self) -> str:
        return _normalize_subject(self.root.subject)

    @property
    def lists(self) -> set[str]:
        return {name for msg in self.members for name in msg.lists}

    @property
    def participants(self) -> List[str]:
        return sorted({msg.sender for msg in self.members})

    @property
    def span(self) -> "tuple[Optional[datetime], Optional[datetime]]":
        dates = [msg.date for msg in self.members if msg.date]
        if not dates:
            return (None, None)
        return (min(dates), max(dates))


# --- Parsing ---------------------------------------------------------------


_MSGID_RE = re.compile(r"<[^<>\s]+>")


def _normalize_msgid(value: Optional[str]) -> Optional[str]:
    """Extract <id@host> tokens from a Message-Id-style header value.

    Mail clients are inconsistent here: some put extra commentary
    around the angle-bracketed id; some omit the brackets entirely.
    We normalise to the first `<...>` form if present, else strip.
    """
    if not value:
        return None
    match = _MSGID_RE.search(value)
    if match:
        return match.group(0)
    stripped = value.strip()
    return stripped or None


def _extract_references(value: Optional[str]) -> List[str]:
    """Pull all `<id>` tokens out of a References header in order."""
    if not value:
        return []
    return _MSGID_RE.findall(value)


_CONTROL_RUN_RE = re.compile(r"[\x00-\x20\x7f]+")


def _from_header(msg: email.message.Message) -> str:
    """The From header's text, as the registry ingests it. Never raises;
    `_one_line` folds it for a rendered sender.

    The default policy raises on some From values (an RFC 2047 word that
    decodes to a newline, or input its address parser trips over), and one
    odd sender must not abort a gather. Fall back to the raw value, decoded
    leniently.
    """
    try:
        text = str(msg.get("From") or "")
    except Exception:  # noqa: BLE001
        raw = str(next((v for k, v in msg.raw_items() if k.lower() == "from"), ""))
        try:
            text = "".join(
                part if isinstance(part, str) else _decode_lenient(part, charset)
                for part, charset in email.header.decode_header(raw)
            )
        except Exception:  # noqa: BLE001
            text = raw
    return text


def _one_line(text: str) -> str:
    return _CONTROL_RUN_RE.sub(" ", text).strip()


def _decode_lenient(data: bytes, charset: Optional[str]) -> str:
    try:
        return data.decode(charset or "ascii", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class ParsedMail:
    """One cached .eml, parsed without reference to a registry.

    The identity registry and threading both read every message, and parsing
    is most of what either costs, so `load_mailbox` parses each once and both
    read the result. The registry is built *from* this parse, which is why the
    sender is held raw and only resolved in `to_message`."""

    path: str
    from_header: str  # as `_from_header` gives it, not yet folded to one line
    message_id: str
    subject: str
    date: Optional[datetime]
    body: str
    in_reply_to: Optional[str]
    references: Tuple[str, ...]
    archived_at: Optional[str]

    def to_message(self, registry: Optional[Registry] = None) -> Message:
        """A fresh `Message` (build_threads mutates it) whose sender is the
        canonical name `registry` resolves, or the display name without one."""
        raw_from = _one_line(self.from_header)
        sender = _short_addr(raw_from)
        if registry is not None:
            sender = registry.canonical_for_email(raw_from) or sender
        return Message(
            message_id=self.message_id,
            subject=self.subject,
            sender=sender,
            date=self.date,
            body=self.body,
            in_reply_to=self.in_reply_to,
            references=list(self.references),
            archived_at=self.archived_at,
            lists=[os.path.basename(os.path.dirname(self.path))],
        )


def parse_eml(path: str, registry: Optional[Registry] = None) -> Optional[Message]:
    """Parse one .eml file. Returns None on unrecoverable read errors.

    If `registry` is supplied, the sender field is set to the canonical
    name resolved through it (so "Mark Nottingham via Datatracker" and
    "Mark Nottingham" both render as "Mark Nottingham"). Without a
    registry we fall back to plain display-name extraction.
    """
    parsed = parse_mail(path)
    return None if parsed is None else parsed.to_message(registry)


def parse_mail(path: str) -> Optional[ParsedMail]:
    """Parse one .eml file without a registry. Returns None on unrecoverable
    read errors. Module-level so a worker process can run it."""
    try:
        with open(path, "rb") as fh:
            msg = email.message_from_binary_file(fh, policy=email.policy.default)
    except (OSError, email.errors.MessageError):
        return None

    subject = str(msg.get("Subject") or "(no subject)")
    date = _parse_date(msg.get("Date"))
    msgid = _normalize_msgid(msg.get("Message-Id"))
    if not msgid:
        # Synthetic id keyed off the .eml's path so the message is still
        # identifiable in the graph (with no parent). Include the parent
        # (list) directory, not just the basename: a WG with several lists
        # caches each under its own subdir and UIDs restart per list, so the
        # basename alone collides across lists — and build_threads now
        # de-duplicates by Message-Id, which would wrongly merge two distinct
        # no-Message-Id messages that happen to share a UID.
        rel = os.path.join(
            os.path.basename(os.path.dirname(path)), os.path.basename(path)
        )
        msgid = f"<synthetic-{rel}@local>"
    in_reply_to = _normalize_msgid(msg.get("In-Reply-To"))
    archived_at = _normalize_archived_at(msg.get("Archived-At"))

    try:
        # Store the raw plain-text body, `>` markers intact. elide_quotes
        # is the sole quote handler for the rendered thread file — feeding
        # it pre-stripped text (the old clean_email_text here) blanked the
        # `>` runs it keys on, so an inline / bottom-posted reply was left
        # as a bare attribution + prose and the trail-cut ate the prose.
        body = extract_text_content(msg)
    except Exception:  # noqa: BLE001
        body = ""

    return ParsedMail(
        path=path,
        from_header=_from_header(msg),
        message_id=msgid,
        subject=subject,
        date=date,
        body=body,
        in_reply_to=in_reply_to,
        references=tuple(_extract_references(msg.get("References"))),
        archived_at=archived_at,
    )


def _normalize_archived_at(value: Optional[str]) -> Optional[str]:
    """Extract a URL from an `Archived-At:` header.

    RFC 5064 allows the URL to be enclosed in `<...>` brackets, and some
    mail clients wrap it in angle brackets even when the spec doesn't
    strictly require them. We unwrap exactly that — anything else
    (commentary, multiple URLs) we pass through unchanged rather than
    risk producing a broken URL.
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    # A bare scheme like "http://" or "https://" is a useful sanity
    # check — without it we're probably looking at garbage. Don't be
    # stricter than this; archive URL schemes vary.
    if "://" not in text:
        return None
    return text


# --- Quote elision ---------------------------------------------------------


#: An "-----Original Message-----" separator, in English or Chinese
#: (`邮件原件` Outlook, `原始邮件` QQ Mail). Android clients run the header
#: fields on after it, so nothing is required to follow the dashes.
_ORIGINAL_MSG_RE = re.compile(
    r"^-{2,}\s*(?:Original Message|邮件原件|原始邮件)\s*-{2,}", re.IGNORECASE
)

#: QQ Mail's bare "Original" divider, which sits above a header block.
_BARE_ORIGINAL_RE = re.compile(r"^Original$", re.IGNORECASE)

#: The verb-tail of an attribution line in any language we've seen in the
#: corpus. The line ends in `<verb>[ <name>]?<optional whitespace>:`.
#: German `schrieb` and Dutch `schreef` carry a name between verb and colon
#: (`schrieb Peter Gutmann:`); the others put the verb immediately before
#: the colon.
_ATTRIBUTION_VERB_RE = re.compile(
    r"(?:"
    r"wrote|writes"  # English
    r"|a écrit"  # French
    r"|ha scritto"  # Italian
    r"|escreveu"  # Portuguese
    r"|escribió"  # Spanish
    r"|schrieb [^:]+"  # German "schrieb <Name>"
    r"|geschrieben"  # German alt
    r"|schreef [^:]+"  # Dutch "schreef <Name>"
    r")\s*:\s*$"
)

#: A "<word> <date>" prefix that marks the line as a quoted-reply
#: attribution rather than prose. Each word is the language's
#: equivalent of English "On" in `On <date>, <Name> wrote:`.
_DATE_PREFIX_RE = re.compile(r"^(?:On|Le|Il|Am|Op|Em|El|W dniu)\s+\S.*\d")

#: Bare wrapped tails of a multi-line attribution, e.g. when `On <date>,
#: <Name> <addr>\nwrote:` wraps to its own line.
_BARE_TAIL_ATTRIBUTIONS = frozenset({"wrote:", "writes:"})


def _is_attribution(stripped: str) -> bool:
    """A no-`>` attribution line that introduces a quoted reply trail —
    `On <date>, <Name> <addr> wrote:` and its non-English equivalents
    (`Am … schrieb <Name>:`, `Le … a écrit :`, etc.). Needs a quote-source
    signal (an address, or a date prefix) so it doesn't fire on prose like
    'the authors wrote:'."""
    if not _ATTRIBUTION_VERB_RE.search(stripped):
        return False
    if "@" in stripped or "<" in stripped:
        return True
    if _DATE_PREFIX_RE.match(stripped):
        return True
    return stripped in _BARE_TAIL_ATTRIBUTIONS


#: Quoted-header field labels by role, as clients localize them. Labels are
#: compared lowercased with all whitespace removed (`主 题`, `Enviado el`,
#: `Send Time`), and before either colon (`:` or the full-width `：`).
_HEADER_LABELS = {
    "from": frozenset({"from", "de", "von", "da", "van", "发件人"}),
    "sent": frozenset(
        {"sent", "date", "sendtime", "gesendet", "datum", "envoyé", "enviado"}
        | {"enviadoel", "enviadaem", "enviadoem", "fecha", "data", "inviato"}
        | {"verzonden", "发送时间", "发件时间", "时间", "日期"}
    ),
    "subject": frozenset(
        {"subject", "betreff", "objet", "asunto", "assunto", "oggetto"}
        | {"onderwerp", "主题", "主旨"}
    ),
}
_HEADER_LABEL_RE = re.compile(r"^\s*([^:：\n]{1,20}?)\s*[:：]")

#: Non-blank lines after a `From:` that may carry the rest of its header block.
_HEADER_BLOCK_LINES = 8


def _header_role(line: str) -> Optional[str]:
    """`from`, `sent` or `subject` if `line` opens with such a field label."""
    match = _HEADER_LABEL_RE.match(line)
    if not match:
        return None
    label = re.sub(r"\s+", "", match.group(1)).casefold()
    for role, labels in _HEADER_LABELS.items():
        if label in labels:
            return role
    return None


def _has_outlook_header_block(lines: List[str], i: int) -> bool:
    """A `From:` line (or its localization) that opens an Outlook/Exchange
    quoted-header block — a sent/date field and a subject field among the
    next few non-blank lines. Some HTML-to-text conversions put blank lines
    between the fields, so blanks are not counted against the window."""
    if _header_role(lines[i]) != "from":
        return False
    following = [ln for ln in lines[i + 1 : i + 40] if ln.strip()]
    roles = {_header_role(ln) for ln in following[:_HEADER_BLOCK_LINES]}
    return {"sent", "subject"} <= roles


#: A line that only marks an omission between an attribution and the `>` quote
#: it introduces: `...`, `[...]`, `Snip`, or a short bracketed note such as
#: `[ removed dance@ from the thread ]`.
_SNIP_LINE_RE = re.compile(
    r"^(?:\.{3}|\u2026|snip\.?|[\[(<{][^\]\)>}]{0,60}[\])>}])$", re.IGNORECASE
)

#: How many such lines may follow the attribution before the `>` quote.
_ATTRIBUTION_SNIP_LINES = 2

#: A Pine/Alpine quote line: `| `, `|>` or a bare `|` in the first column.
#: Spec excerpts and markdown tables start with `|` too, so these count as
#: quotes only below an attribution that introduces them.
_PIPE_QUOTE_RE = re.compile(r"^\|(?:[\s>]|$)")

#: A markdown table row or separator, which closes with a `|` of its own.
_TABLE_ROW_RE = re.compile(r"^\|.*\|\s*$")


def _is_pipe_quote(line: str) -> bool:
    """Whether `line` has a `|` quote prefix and is not a table row."""
    return bool(_PIPE_QUOTE_RE.match(line)) and not _TABLE_ROW_RE.match(line)


def _quote_after(lines: List[str], i: int) -> Optional[str]:
    """The first `>`- or `|`-quoted line after index `i`, allowing a snip line
    or two in between, or None if another unquoted line comes first."""
    snips = 0
    for line in lines[i + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(">") or _is_pipe_quote(line):
            return line
        snips += 1
        if snips > _ATTRIBUTION_SNIP_LINES or not _SNIP_LINE_RE.match(stripped):
            return None
    return None


def _is_marked_quote_after(lines: List[str], i: int) -> bool:
    """Whether quoted text follows index `i` (see `_quote_after`). An
    attribution followed by `>`- or `|`-prefixed quoting is an inline /
    bottom-posted reply (the dominant IETF style): the per-line run-collapse
    already keeps the author's own interleaved prose and collapses only the
    quoted runs, so the whole trail must NOT be cut. The trail-cut is for the
    *unprefixed* verbatim pastes, where the attribution is followed by the
    prior message with no per-line signal to collapse on. Any other unquoted
    line before the first `>` means this is such a paste, whose own older
    `>` quoting sits further down."""
    return _quote_after(lines, i) is not None


def _pipe_quoting_start(lines: List[str]) -> int:
    """Index of the first attribution that introduces `|`-prefixed quoting,
    or `len(lines)` if none does."""
    return next(
        (
            i
            for i, line in enumerate(lines)
            if _is_attribution(line.strip())
            and _is_pipe_quote(_quote_after(lines, i) or "")
        ),
        len(lines),
    )


def _is_quote_line(line: str, pipe: bool) -> bool:
    """Whether `line` is quoted: `>`-prefixed, or `|`-prefixed when `pipe`."""
    return line.lstrip().startswith(">") or (pipe and _is_pipe_quote(line))


def _is_trail_boundary(lines: List[str], i: int) -> bool:
    """Whether line `i` opens a no-`>` quoted trail: an Original Message
    separator, an Outlook header block, or an attribution that no `>` quote
    follows."""
    stripped = lines[i].strip()
    if _ORIGINAL_MSG_RE.match(stripped):
        return True
    if _has_outlook_header_block(lines, i):
        return True
    if _BARE_ORIGINAL_RE.match(stripped):
        j = next(
            (j for j in range(i + 1, i + 6) if j < len(lines) and lines[j].strip()),
            None,
        )
        return j is not None and _has_outlook_header_block(lines, j)
    return _is_attribution(stripped) and not _is_marked_quote_after(lines, i)


def _is_boundary(lines: List[str], i: int) -> bool:
    """Whether line `i` ends a signature block: it starts a quote, an
    attribution, or a trail."""
    return (
        lines[i].lstrip().startswith(">")
        or _is_attribution(lines[i].strip())
        or _is_trail_boundary(lines, i)
    )


#: A mailing-list footer rule (Mailman puts a line of underscores above it).
_LIST_FOOTER_RE = re.compile(r"^_{10,}\s*$")

#: A line holding only a URL, such as a Safelinks URL wrapped off a quote.
_URL_ONLY_RE = re.compile(r"^<?(?:https?|mailto):\S+>?$", re.IGNORECASE)


def _has_prose(lines: List[str]) -> bool:
    """Whether the author wrote anything of their own in `lines`: a line that
    is neither quoted, an attribution, a bare URL, nor part of a trail or list
    footer cut at the end."""
    end = _quoted_trail_start(lines)
    footer = next((i for i, ln in enumerate(lines) if _LIST_FOOTER_RE.match(ln)), None)
    if footer is not None and (end is None or footer < end):
        end = footer
    pipe_start = _pipe_quoting_start(lines)
    return any(
        re.search(r"\w", ln)
        and not _is_quote_line(ln, i > pipe_start)
        and not _is_attribution(ln.strip())
        and not _URL_ONLY_RE.match(ln.strip())
        for i, ln in enumerate(lines[:end])
    )


def _wrapped_attribution_start(lines: List[str], i: int) -> int:
    """Where the trail cut should begin for the boundary at `i`. A wrapped
    attribution (`On <date>, <name> <addr>` / `wrote:`) is only recognised on
    its last line; start at the first so the opener isn't left dangling."""
    if i > 0 and _is_attribution(lines[i].strip()):
        prev = lines[i - 1].strip()
        if _DATE_PREFIX_RE.match(prev) and not prev.endswith(":"):
            return i - 1
    return i


def _quoted_trail_start(lines: List[str]) -> Optional[int]:
    """Index of the first line that begins a no-`>` quoted reply trail
    (Outlook / Exchange / Apple top-post markers), or None. Everything
    from there to the end of a top-posted message is the prior thread
    re-quoted verbatim. An `On … wrote:` attribution that introduces a
    `>`-prefixed quote is skipped — that is an inline reply, handled by the
    run-collapse so the author's own prose survives."""
    for i, line in enumerate(lines):
        if line.strip() and _is_trail_boundary(lines, i):
            return _wrapped_attribution_start(lines, i)
    return None


#: Leading `>` markers, whitespace and bullets, stripped before comparing a
#: trail line with the parent message, whose own quoting the pasted copy may
#: have lost or (Outlook) turned into `* ` bullets. Only text the parent
#: carries is marked, so an author's own bullets are unaffected.
_QUOTE_PREFIX_RE = re.compile(r"^(?:[\s>]|[*\-•](?=\s))+")

#: Below this length a trail line matches the parent only as a whole line or
#: as the rewrapped tail of the line before, so a short reply such as `+1.`
#: is not taken for a chance match inside the parent's prose.
_PARENT_SUBSTRING_MIN = 20

#: How far into a trail its quoted-header block (`From:` … `Subject:`) runs.
_TRAIL_HEADER_SCAN = 12

#: How many lines at the end of a message a mailing-list footer may take.
_LIST_FOOTER_LINES = 8


def _normalise_quoted(line: str) -> str:
    """`line` without quote markers, zero-width characters or runs of space."""
    line = line.replace("\u200b", "").replace("\ufeff", "")
    return " ".join(_QUOTE_PREFIX_RE.sub("", line).split())


def _trail_opening(trail: List[str]) -> Tuple[int, int]:
    """How many lines open `trail`: an attribution (kept as is), or a divider
    and/or header block (to be marked as quoted). Returns (attribution lines,
    header lines); one of them is zero."""
    if _is_attribution(trail[0].strip()):
        return 1, 0
    if len(trail) > 1 and _is_attribution(trail[1].strip()):
        return 2, 0  # wrapped: the opener, then `wrote:`
    header = 1
    for j, line in enumerate(trail[1:_TRAIL_HEADER_SCAN], 1):
        if _is_header_field(line):
            header = j + 1
    return 0, header


def _is_header_field(line: str) -> bool:
    """Whether `line` is a field of a quoted-header block, including `To:` and
    `Cc:` and the `*From:*` some HTML conversions produce."""
    plain = line.replace("*", "")
    match = _HEADER_LABEL_RE.match(plain)
    if not match:
        return False
    return bool(_header_role(plain)) or match.group(1).strip().casefold() in (
        "to",
        "cc",
    )


def _is_own_line(line: str) -> bool:
    """Whether a line of a parent-marked trail is the author's: unquoted, with
    a letter or digit, and not an attribution or a bare URL."""
    stripped = line.strip()
    return (
        bool(re.search(r"[^\W_]", stripped))
        and not stripped.startswith(">")
        and not _is_attribution(stripped)
        and not _URL_ONLY_RE.match(stripped)
    )


def _mark_parent_lines(trail: List[str], parent: str) -> Optional[List[str]]:
    """`trail` with every line the parent message also carries `>`-prefixed,
    so the run-collapse folds the pasted copy of the parent and keeps the
    replies the author wrote below or among it. None if the author wrote
    nothing there."""
    parent_norm = [n for n in map(_normalise_quoted, parent.splitlines()) if n]
    whole = set(parent_norm)
    joined = " ".join(parent_norm)
    kept, header = _trail_opening(trail)
    out = trail[:kept] + [f"> {line}" for line in trail[kept : kept + header]]
    prev = ""  # the last line matched to the parent, for rewrapped tails
    for line in trail[kept + header :]:
        norm = _normalise_quoted(line)
        if not norm or line.lstrip().startswith(">"):
            out.append(line)
            prev = norm
            continue
        quoted = (
            norm in whole
            or (len(norm) >= _PARENT_SUBSTRING_MIN and norm in joined)
            or bool(prev and f"{prev} {norm}" in joined)
        )
        out.append(f"> {line}" if quoted or _is_header_field(line) else line)
        prev = norm if quoted else ""
    # A bullet, `...` or rule just above a piece of the parent belongs to it.
    for i in range(len(out) - 1, kept - 1, -1):
        line = out[i]
        if line.strip() and not line.lstrip().startswith(">"):
            if not re.search(r"[^\W_]", line):
                after = next((ln for ln in out[i + 1 :] if ln.strip()), "")
                if after.lstrip().startswith(">"):
                    out[i] = f"> {line}"
    # Not `_has_prose`: an attribution nested in the parent's own quoting, or
    # Outlook's underscore rule above it, would end its scan before the
    # replies. A list footer is a rule among the last few lines.
    footer = next(
        (
            i
            for i in range(max(kept, len(out) - _LIST_FOOTER_LINES), len(out))
            if _LIST_FOOTER_RE.match(out[i])
        ),
        len(out),
    )
    if not any(_is_own_line(ln) for ln in out[kept:footer]):
        return None
    return out


#: Armor lines of an inline (clear-signed) OpenPGP message, per RFC 4880.
#: The signed-message header (and its `Hash:`/armor-header lines up to the
#: blank separator) and the whole signature block are noise in a rendered
#: thread — the crypto is not human-readable and only clutters the record.
_PGP_SIGNED_HEADER_RE = re.compile(r"^-----BEGIN PGP SIGNED MESSAGE-----\s*$")
_PGP_SIG_BEGIN_RE = re.compile(r"^-----BEGIN PGP SIGNATURE-----\s*$")
_PGP_SIG_END_RE = re.compile(r"^-----END PGP SIGNATURE-----\s*$")


def _strip_pgp(lines: List[str]) -> List[str]:
    """Drop inline OpenPGP armor from a plain-text body.

    Removes the `-----BEGIN PGP SIGNED MESSAGE-----` header and its armor
    headers (up to the blank line before the signed content) and the entire
    `-----BEGIN PGP SIGNATURE-----`…`-----END PGP SIGNATURE-----` block. A
    signature block with no closing marker (truncated body) is dropped to
    EOF. Within the signed content, RFC 4880 dash-escaping (`- ` prefix) is
    undone so the original text is restored.
    """
    out: List[str] = []
    i = 0
    total = len(lines)
    in_signed = False
    while i < total:
        line = lines[i]
        stripped = line.strip()
        if _PGP_SIGNED_HEADER_RE.match(stripped):
            i += 1
            while i < total and lines[i].strip():  # skip Hash:/armor headers
                i += 1
            if i < total:  # skip the blank separator too
                i += 1
            in_signed = True
            continue
        if _PGP_SIG_BEGIN_RE.match(stripped):
            in_signed = False
            i += 1
            while i < total and not _PGP_SIG_END_RE.match(lines[i].strip()):
                i += 1
            if i < total:  # skip the closing END line
                i += 1
            continue
        if in_signed and line.startswith("- "):
            line = line[2:]  # undo dash-escaping
        out.append(line)
        i += 1
    return out


def elide_quotes(
    text: str, keep_threshold: int = 2, parent: Optional[str] = None
) -> str:
    """Collapse quoted reply trails so a thread file is readable.

    Two shapes are handled. `>`-prefixed quote runs longer than
    `keep_threshold` collapse to a single `> [N lines elided]` marker,
    while the author's own (unprefixed) lines are kept — so an inline /
    bottom-posted reply, where new prose is interleaved with `>` quotes,
    survives intact. A blank line sitting between two quoted lines (some
    MUAs insert one between every quoted line) counts as interior to the
    run rather than breaking it, so such a quote still folds. And the
    no-`>` quoting that Outlook / Exchange / Apple
    Mail produce — a `-----Original Message-----` separator, a
    `From:`/`Sent:`/`Subject:` header block, or an `On … wrote:` attribution
    that is followed by unprefixed text, after which the prior thread is
    pasted verbatim with no prefix — is elided from the first such boundary
    to the end of the (top-posted) message. That trail is the earlier
    messages, which the thread file already carries as their own sections, so
    nothing is lost. An attribution followed by `>`-prefixed quoting is an
    inline reply, not a top-post trail, so it is left to the run-collapse.
    When the author wrote nothing above such a trail, their reply is below or
    among the pasted original: given the `parent` message's body, lines it
    carries are marked as quoted instead, and the rest are kept.
    Pine-style `|` quoting is treated as `>` below the attribution that
    introduces it, except for markdown table rows.

    Inline OpenPGP armor (a clear-signed message's header and signature
    block) is stripped up front — it is not human-readable and only clutters
    the thread file.
    """
    lines = _strip_pgp(text.splitlines())

    # Drop the signature block at the RFC 3676 `-- ` delimiter (also the bare
    # `--` some clients send). Only an unquoted delimiter counts — a quoted
    # `> --` stays with its quote run. The block runs to the next quote or
    # trail boundary, or to the end: some clients put the signature above the
    # quoted thread, and the inline replies below it must survive. This is the
    # one piece of signature trimming kept from the old clean_email_text
    # pre-pass; the aggressive heuristics there (Regards/Sent-from/dashes) are
    # dropped because they truncate real prose.
    for idx, line in enumerate(lines):
        if line.rstrip() == "--":
            resume = next(
                (j for j in range(idx + 1, len(lines)) if _is_boundary(lines, j)),
                len(lines),
            )
            if not _has_prose(lines[resume:]):
                resume = len(lines)
            lines = lines[:idx] + lines[resume:]
            break

    trail_marker: Optional[str] = None
    cut = _quoted_trail_start(lines)
    if cut is not None and parent and not _has_prose(lines[:cut]):
        marked = _mark_parent_lines(lines[cut:], parent)
        if marked is not None:
            lines = lines[:cut] + marked
            cut = None
    if cut is not None:
        trail_marker = f"[{len(lines) - cut} lines of quoted reply trail elided]"
        lines = lines[:cut]
    pipe_start = _pipe_quoting_start(lines)

    out: List[str] = []
    run: List[str] = []
    # Blank lines seen since the last quoted line, fate not yet decided. A
    # blank line *between* two quoted lines is interior spacing — some MUAs
    # insert one between every quoted line — and must not break the run, or a
    # long quote never reaches `keep_threshold` and so never folds. We hold
    # such blanks and drop them when the next non-blank line is another quote;
    # if instead the run ends (prose follows, or EOF), they were trailing
    # blanks after the quote block and are emitted before that prose.
    pending_blanks: List[str] = []

    def flush_run() -> None:
        if not run:
            return
        if len(run) > keep_threshold:
            out.append(f"> [{len(run)} quoted lines elided]")
        else:
            out.extend(run)
        run.clear()

    for i, line in enumerate(lines):
        if _is_quote_line(line, i > pipe_start):
            pending_blanks.clear()  # interior blanks: drop, keep the run whole
            run.append(line)
            continue
        if run and not line.strip():
            pending_blanks.append(line)
            continue
        flush_run()
        out.extend(pending_blanks)
        pending_blanks.clear()
        out.append(line)
    flush_run()
    if trail_marker is not None:
        while out and not out[-1].strip():
            out.pop()
        out.append(trail_marker)
    return "\n".join(out)


#: Header note for a thread file whose bodies carry quoted material, so a
#: reader doesn't take the sender count as the roster of whose words are here.
#:
#: Deliberately says nothing about *where* the attribution sits. Measured over
#: 11,711 quote blocks in the real caches, only 38% are introduced by an
#: `On … wrote:` line; 62% follow ordinary prose, because an inline reply
#: interleaves the sender's response with the quoted mail and one attribution
#: at the top covers every block beneath it. A gloss promising an attribution
#: immediately above each quote would be wrong more often than right — and a
#: reader who checked, found prose, and concluded the quote was unattributable
#: is back where issue #216 started.
_QUOTED_TEXT_GLOSS = (
    "_\">\"-quoted lines are someone else's words, not the sender's; where the "
    "sender kept an attribution it introduces the first such quote, and an "
    "inline reply may quote the same person repeatedly beneath it._"
)


#: The whole-trail marker `elide_quotes` leaves in place of a top-posted
#: quote trail. Unlike a run marker it carries no `>` prefix, so a `>` scan
#: alone would miss exactly the files with the most quoted content.
_TRAIL_MARKER_RE = re.compile(r"^\[\d+ lines of quoted reply trail elided\]")


def _has_quoted_text(body: str) -> bool:
    """True if an elided body still shows quoted material — a `>` line, or an
    elision marker standing in for one. Cheap: no attribution parsing, no name
    extraction. It only gates the gloss, so a miss costs a missing note, not a
    wrong one."""
    for line in body.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(">") or _TRAIL_MARKER_RE.match(stripped):
            return True
    return False


# --- Thread building -------------------------------------------------------


#: How long after a conversation's last message a same-subject root may still be
#: folded into it by the subject fallback, on top of the reply-prefix test in
#: `_mergeable_cluster`. A reply composed as a new message arrives within days
#: or weeks of the thread it belongs to; a longer gap is a new conversation that
#: happens to share a subject. Measured from the conversation's *last* message,
#: so it bounds gaps, not total span.
SUBJECT_MERGE_WINDOW = timedelta(days=60)


@dataclass
class _SubjectCluster:
    """A thread root and the date of its conversation's latest message, so far."""

    root: Message
    last: Optional[datetime]


def _last_date(root: Message, children: Dict[str, List[Message]]) -> Optional[datetime]:
    """Date of the latest message in `root`'s reply tree, or `None` if none of
    them is dated."""
    dates = [m.date for m in _collect_subtree(root, children) if m.date]
    return max(dates) if dates else None


def _mergeable_cluster(
    candidates: List[_SubjectCluster], msg: Message
) -> Optional[_SubjectCluster]:
    """The most recent cluster `msg` (dated no earlier than any cluster root)
    may join, or `None` to start a new thread. This is the one place the
    subject-fallback rule lives.

    Only a root whose raw subject carries a reply or forward prefix is a
    candidate: someone replying by composing a new message keeps the `Re:`,
    whereas a weekly digest, an `I-D Action:` notice or an errata report reuses
    its subject verbatim and is a new item each time, however close the last
    one. A candidate must also start within `SUBJECT_MERGE_WINDOW` of the
    cluster's last message. An undated cluster or message can't be placed in
    time, so it joins the most recent cluster."""
    if not _has_reply_prefix(msg.subject):
        return None
    for cluster in reversed(candidates):
        if msg.date is None or cluster.last is None:
            return cluster
        if msg.date - cluster.last <= SUBJECT_MERGE_WINDOW:
            return cluster
    return None


def _walk_imap_cache(wg: str) -> List[str]:
    """Return absolute paths of every .eml in the WG's IMAP cache, in os.walk
    order, which is filesystem-dependent. Callers that need a stable order
    sort: build_threads by path, the registry by date.
    """
    root = os.path.join(get_cache_dir(), "imap-cache", wg)
    if not os.path.isdir(root):
        return []
    out: List[str] = []
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(".eml"):
                out.append(os.path.join(dirpath, name))
    return out


#: Below this many messages, starting worker processes (each imports the
#: package afresh) costs more than parsing in this one.
PARALLEL_PARSE_MIN = 500
_PARSE_WORKERS_MAX = 8
_PARSE_CHUNK = 64

#: The last mailbox parsed, keyed by corpus and the (path, size, mtime) of
#: every .eml, so the registry and the thread stages of one gather share a
#: parse while a later IMAP sync still forces a fresh one. One entry, so an
#: `refresh` sweep holds one corpus's mail at a time. Gather-only: no read tool
#: parses mail.
_MAILBOX_MEMO: Dict[str, Tuple[Tuple[Tuple[str, int, int], ...], List[ParsedMail]]] = {}


def _mailbox_signature(paths: List[str]) -> Tuple[Tuple[str, int, int], ...]:
    sig: List[Tuple[str, int, int]] = []
    for path in paths:
        try:
            st = os.stat(path)
            sig.append((path, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((path, -1, -1))
    return tuple(sig)


def _parse_workers(count: int) -> int:
    """How many processes to parse `count` messages with. One core is left for
    the MCP server, as `pipeline._limit_child_cpu` does for the embedder."""
    if count < PARALLEL_PARSE_MIN:
        return 1
    return max(1, min(_PARSE_WORKERS_MAX, _cpu_budget() - 1, count // _PARSE_CHUNK))


def _cpu_budget() -> int:
    """CPUs this process may use. On Linux that is its affinity set, further
    capped by a cgroup v2 quota: a container limited to one CPU on a large
    host would otherwise start a worker per host core."""
    cpus = os.cpu_count() or 1
    if sys.platform == "linux":
        cpus = len(os.sched_getaffinity(0))
        try:
            with open("/sys/fs/cgroup/cpu.max", encoding="ascii") as fh:
                quota = _quota_cpus(fh.read())
        except OSError:
            quota = None
        if quota:
            cpus = min(cpus, quota)
    return cpus


def _quota_cpus(cpu_max: str) -> Optional[int]:
    """The whole CPUs a cgroup v2 `cpu.max` ("<quota> <period>" or "max
    <period>") allows, rounded up; None for no quota or unreadable text."""
    fields = cpu_max.split()
    if len(fields) != 2 or fields[0] == "max":
        return None
    try:
        quota, period = int(fields[0]), int(fields[1])
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return -(-quota // period)


def _exit_with_parent(parent: int) -> None:
    """Pool initializer: end this worker once the process that started it is
    gone. A gather child killed by a stop never runs the pool's shutdown, and
    each worker holds its own end of the call queue, so it would otherwise
    block on it forever, reparented to init."""

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(1.0)
        os._exit(0)

    threading.Thread(target=watch, name="exit-with-parent", daemon=True).start()


def _parse_all(paths: List[str], verbose: Verbosity) -> List[Optional[ParsedMail]]:
    """`parse_mail` over `paths`, in order. Header parsing under the default
    email policy is CPU-bound pure Python, so a large mailbox is spread over
    worker processes. "spawn", not "fork": the gather child runs a lease
    heartbeat thread, and forking a threaded process can deadlock the child."""
    workers = _parse_workers(len(paths))
    if workers > 1:
        log(
            f"  parsing {len(paths)} cached messages with {workers} processes",
            verbose,
            level=LogLevel.PROGRESS,
        )
        try:
            with ProcessPoolExecutor(
                max_workers=workers,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_exit_with_parent,
                initargs=(os.getpid(),),
            ) as pool:
                return list(pool.map(parse_mail, paths, chunksize=_PARSE_CHUNK))
        except (OSError, BrokenProcessPool) as exc:
            log(
                f"  parallel mail parse failed ({exc}); parsing serially",
                verbose,
                level=LogLevel.WARN,
            )
    return [parse_mail(path) for path in paths]


def load_mailbox(wg: str, verbose: Verbosity = Verbosity.STATUS) -> List[ParsedMail]:
    """Every readable .eml in the WG's IMAP cache, parsed, in
    `_walk_imap_cache` order (not sorted). A message cross-posted to several lists appears
    once per list; build_threads de-duplicates, the registry counts each."""
    paths = _walk_imap_cache(wg)
    sig = _mailbox_signature(paths)
    hit = _MAILBOX_MEMO.get(wg)
    if hit is not None and hit[0] == sig:
        return hit[1]
    mails = [m for m in _parse_all(paths, verbose) if m is not None]
    _MAILBOX_MEMO.clear()
    _MAILBOX_MEMO[wg] = (sig, mails)
    return mails


def _threads_better(new: Message, old: Message) -> bool:
    """Whether `new` is a better copy to keep than `old` for two messages
    that share a Message-Id (a cross-post cached under two lists).

    Prefer a copy that carries a threading signal (In-Reply-To /
    References) over one that doesn't, so the surviving copy links into
    its thread. Otherwise keep the first seen (return False)."""
    new_signal = bool(new.in_reply_to or new.references)
    old_signal = bool(old.in_reply_to or old.references)
    return new_signal and not old_signal


#: Three gather stages call build_threads with the same wg + registry, and
#: each would otherwise regroup the whole mailbox. Holding the registry keeps
#: `is` sound against id() reuse; a later gather brings a fresh one and
#: recomputes. Gather-only — no read tool builds threads, so this cannot go
#: stale under the MCP server.
_THREAD_MEMO: Dict[str, Tuple[Registry, List[Thread]]] = {}


def build_threads(wg: str, registry: Optional[Registry] = None) -> List[Thread]:
    """Reconstruct threads from the WG's IMAP cache.

    Pass `registry` (from `people.build.build_registry()`) to render senders
    using consolidated canonical names instead of raw display strings.
    """
    if registry is not None:
        hit = _THREAD_MEMO.get(wg)
        if hit is not None and hit[0] is registry:
            return hit[1]
    # De-duplicate by Message-Id as we parse. A message cross-posted to two
    # lists (e.g. tls + last-call) is cached once under each list, so the
    # same Message-Id appears more than once under imap-cache/<wg>/. Keeping
    # both copies would render the message twice in its thread and — far
    # worse — let the subject-merge below set parent_id == message_id on a
    # second root copy, a self-edge that makes _collect_subtree loop forever
    # (a cycle in the message-id graph; the cause of a 45GB OOM). One object
    # per id keeps the parent/children graph a forest, so no cycle is
    # reachable from a root. dict insertion order is preserved when a value
    # is replaced, so sorting by path makes the choice deterministic across
    # runs and machines.
    by_id: Dict[str, Message] = {}
    for mail in sorted(load_mailbox(wg), key=lambda m: m.path):
        parsed = mail.to_message(registry)
        prev = by_id.get(parsed.message_id)
        if prev is None or _threads_better(parsed, prev):
            if prev is not None:
                parsed.lists = sorted(set(prev.lists) | set(parsed.lists))
            by_id[parsed.message_id] = parsed
        else:
            prev.lists = sorted(set(prev.lists) | set(parsed.lists))
    if not by_id:
        return []
    msgs: List[Message] = list(by_id.values())

    # Resolve parent via In-Reply-To, falling back to References.
    for msg in msgs:
        parent: Optional[str] = None
        if msg.in_reply_to and msg.in_reply_to in by_id:
            parent = msg.in_reply_to
        else:
            for ref in reversed(msg.references):
                if ref in by_id:
                    parent = ref
                    break
        msg.parent_id = parent

    # Roots are messages whose parent isn't in our archive.
    # Safety net: roots that share a normalised subject and fall within
    # SUBJECT_MERGE_WINDOW of the same conversation's last message are
    # almost certainly one conversation (someone replied as new).
    reply_children: Dict[str, List[Message]] = defaultdict(list)
    for msg in msgs:
        if msg.parent_id is not None:
            reply_children[msg.parent_id].append(msg)
    roots = [msg for msg in msgs if msg.parent_id is None]
    # Oldest first, undated last: a cluster's last-message date is then settled
    # before any later root is compared against it, and the oldest root of a
    # cluster is always the one the rest parent to.
    roots.sort(key=lambda m: (m.date is None, m.date.timestamp() if m.date else 0.0))
    clusters: Dict[str, List[_SubjectCluster]] = defaultdict(list)
    cluster_roots: List[Message] = []
    for msg in roots:
        key = _normalize_subject(msg.subject).lower()
        if not key:
            continue
        last = _last_date(msg, reply_children)
        target = _mergeable_cluster(clusters.get(key, []), msg)
        if target is None:
            clusters[key].append(_SubjectCluster(msg, last))
            cluster_roots.append(msg)
            continue
        msg.parent_id = target.root.message_id
        if last and (target.last is None or last > target.last):
            target.last = last

    # Collect descendants per root.
    children: Dict[str, List[Message]] = defaultdict(list)
    for msg in msgs:
        if msg.parent_id is not None:
            children[msg.parent_id].append(msg)

    threads: List[Thread] = []
    for root in cluster_roots:
        members = _collect_subtree(root, children)
        # Order chronologically; messages without a date sink to the end.
        members.sort(key=lambda mm: mm.date.timestamp() if mm.date else float("inf"))
        threads.append(Thread(root=root, members=members))
    if registry is not None:
        _THREAD_MEMO[wg] = (registry, threads)
    return threads


#: The start of a renamed subject's `(was: Old subject)`, also `(was Old)`,
#: `[was; Old]` and a quoted old subject.
_WAS_RE = re.compile(r"[(\[]\s*was\b\s*[:;]?\s*", re.IGNORECASE)
_SPACE_RUN_RE = re.compile(r"\s+")
_CLOSERS = {"(": ")", "[": "]"}


def _subject_key(subject: str) -> str:
    """`subject` as subjects are compared across threads: prefixes stripped,
    case and whitespace runs folded (header folding doubles spaces)."""
    return _SPACE_RUN_RE.sub(" ", _normalize_subject(subject)).lower()


def _bracketed(text: str, start: int, opener: str) -> str:
    """`text` from `start` up to the bracket closing `opener`, balancing any
    brackets between; the rest of `text` when it is never closed."""
    stack = [_CLOSERS[opener]]
    for pos in range(start, len(text)):
        char = text[pos]
        if char in _CLOSERS:
            stack.append(_CLOSERS[char])
        elif char == stack[-1]:
            stack.pop()
            if not stack:
                return text[start:pos]
    return text[start:]


def renamed_from(subject: str) -> Optional[str]:
    """The `_subject_key` of the subject that `subject` says it was, or None
    when it names none."""
    text = _normalize_subject(subject)
    match = _WAS_RE.search(text)
    if match is None:
        return None
    old = _bracketed(text, match.end(), text[match.start()])
    return _subject_key(old.strip().strip("\"'").strip()) or None


def subject_renames(threads: List[Thread]) -> Dict[int, int]:
    """Map the index of each thread whose root renames an earlier subject,
    `New (was: Old)`, to the index of the `Old` thread: a continuation or a
    split, which the subject alone can't tell apart.

    Such a root is a new thread when its reply headers don't resolve here (it
    was sent as a new message, or its parent is outside the window), and is
    often where a chair posts the outcome of a call. The predecessor is the
    latest thread on a shared list with the old subject that started no later
    than the root and whose last message is within `SUBJECT_MERGE_WINDOW` of
    it. Undated threads are not linked."""
    by_key: Dict[str, List[int]] = defaultdict(list)
    for idx, thread in enumerate(threads):
        by_key[_subject_key(thread.root.subject)].append(idx)
    out: Dict[int, int] = {}
    for idx, thread in enumerate(threads):
        old = renamed_from(thread.root.subject)
        when = thread.root.date
        if old is None or when is None:
            continue
        lists = thread.lists
        best: Optional[Tuple[datetime, int]] = None
        for cand in by_key.get(old, []):
            first, last = threads[cand].span
            if cand == idx or first is None or last is None:
                continue
            if first > when or when - last > SUBJECT_MERGE_WINDOW:
                continue
            cand_lists = threads[cand].lists
            if lists and cand_lists and not lists & cand_lists:
                continue
            if best is None or first > best[0]:
                best = (first, cand)
        if best is not None:
            out[idx] = best[1]
    return out


def _collect_subtree(
    root: Message, children: Dict[str, List[Message]]
) -> List[Message]:
    out = [root]
    # Visited guard, keyed by the same message_id the children map is keyed
    # by. build_threads de-duplicates ids so this graph is a forest and the
    # guard is normally a no-op — but it makes the walk O(n) and immune to
    # any cycle (a self- or mutual-parent edge would otherwise loop forever,
    # growing `out` without bound). Defense in depth against the OOM.
    seen: set[str] = {root.message_id}
    stack = list(children.get(root.message_id, []))
    while stack:
        node = stack.pop()
        if node.message_id in seen:
            continue
        seen.add(node.message_id)
        out.append(node)
        stack.extend(children.get(node.message_id, []))
    return out


# --- Per-thread markdown files ---------------------------------------------


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def thread_slug(subject: str, first_date_iso: Optional[str]) -> str:
    """Stable, readable filename slug for a thread.

    Public so other modules (e.g. the digest table) can produce the
    same slug from the same inputs without re-importing the regex.
    """
    body = _normalize_subject(subject) or "no-subject"
    slug = _SLUG_RE.sub("-", body.lower()).strip("-")
    if len(slug) > 60:
        slug = slug[:60].rstrip("-")
    date_prefix = first_date_iso or "undated"
    return f"{date_prefix}-{slug}" if slug else date_prefix


def _thread_slug_for(thread: Thread) -> str:
    first_date = thread.span[0]
    iso = first_date.strftime("%Y-%m-%d") if first_date else None
    return thread_slug(thread.root.subject, iso)


def _name_with_role(sender: str, registry: Optional["Registry"]) -> str:
    """Append a short role tag if the registry knows one for this sender.

    "Mark Nottingham" → "Mark Nottingham (Chair)" when the registry has
    Mark as a WG chair. Returns the input unchanged when no registry is
    passed or the sender carries no role we surface. Used in both the
    outline bullets and the message section headers so role attribution
    is visible wherever an author name appears.
    """
    if registry is None or not sender:
        return sender
    tag = registry.role_tag(sender)
    return f"{sender} ({tag})" if tag else sender


def _format_msg_date(msg: "Message") -> str:
    """Render `msg.date` for the per-thread file's section headers.

    Always emits UTC ("YYYY-MM-DD HH:MM") regardless of the original
    Date header's timezone. This matters: the chunker re-parses
    these timestamps to build `chunks.chunk_date` for chronological
    sorting (read_topic, sort=date). If we render in the message's
    local timezone, a 15:00 PT message looks identical on the page
    to a 15:00 UTC message — and `read_topic` mis-orders them by
    up to 12 hours. Naive datetimes are treated as already-UTC.
    """
    if msg.date is None:
        return "(undated)"
    aware = msg.date if msg.date.tzinfo else msg.date.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


def _build_outline(thread: Thread, registry: Optional["Registry"] = None) -> str:
    """A short bulleted list of (date, sender, subject) for navigation."""
    lines = []
    for idx, msg in enumerate(thread.members, 1):
        when = _format_msg_date(msg)
        lines.append(f"- **[{idx}]** {when} — {_name_with_role(msg.sender, registry)}")
    return "\n".join(lines)


def _quoted_parent_body(msg: Message, body_of: Dict[str, str]) -> Optional[str]:
    """The body of the message `msg` replies to, which elide_quotes uses to
    tell a reply from an unmarked quote. None for a parent found by the
    subject fallback: that is the thread root, not the message quoted."""
    parent_id = msg.parent_id
    if parent_id is None or (
        parent_id != msg.in_reply_to and parent_id not in msg.references
    ):
        return None
    return body_of.get(parent_id)


def _thread_parts(
    thread: Thread, registry: Optional["Registry"] = None
) -> Tuple[str, str]:
    """The per-thread markdown document, split after the header fields so
    provenance lines can go in once every thread is rendered."""
    first, last = thread.span
    span_text = (
        f"{first.strftime('%Y-%m-%d')} → {last.strftime('%Y-%m-%d')}"
        if first and last
        else "(undated)"
    )
    parts: List[str] = []
    parts.append(f"# {single_line(_normalize_subject(thread.root.subject))}\n")
    parts.append(f"**Span:** {span_text}  ")
    parts.append(f"**Messages:** {len(thread.members)}  ")
    # Per-participant message counts + role + affiliation tags. Lets a
    # consumer see "plurality vs vocal minority" at a glance, plus
    # implementer signal (who's shipping code under which org).
    # Formats:
    #   `Name (12)`                          — no role, no affiliation
    #   `Name (Chair, 12)`                   — role only
    #   `Name (Foo Inc, 12)`                 — affiliation only
    #   `Name (Chair · Foo Inc, 12)`         — both
    # Affiliation comes from drafts the person has authored, NOT from
    # email domain — see Person.affiliations. It is collapsed, ranked
    # newest-first and capped by `affiliation_tag`, so a prolific author
    # reads `Cloudflare; Fastly; Akamai (+4 earlier)` rather than a
    # twenty-five-year list — see people/affiliation.py.
    msg_counts: Dict[str, int] = {}
    for msg in thread.members:
        msg_counts[msg.sender] = msg_counts.get(msg.sender, 0) + 1
    # Sort by message count descending, then name for stability.
    participants_detail: List[str] = []
    for sender, count in sorted(msg_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        role = registry.role_tag(sender) if registry else None
        aff = registry.affiliation_tag(sender) if registry else None
        bits: List[str] = []
        if role and aff:
            bits.append(f"{role} · {aff}")
        elif role:
            bits.append(role)
        elif aff:
            bits.append(aff)
        bits.append(str(count))
        participants_detail.append(f"{sender} ({', '.join(bits)})")
    # "Senders", not "Participants": this counts who *sent* a gathered
    # message, and in an author corpus gather collects one person's mail, so
    # it is 1 by construction while the bodies carry other people's words in
    # retained quote trails. A reader who took the old label at face value
    # concluded such a corpus was structurally one-sided and could not be
    # used to check whose argument was whose (issue #216).
    # Trailing double-space is a markdown hard break, as on Span / Messages
    # above — without it the gloss below folds onto this line when rendered.
    parts.append(
        f"**Message senders ({len(msg_counts)}):** "
        + ", ".join(participants_detail)
        + "  "
    )
    head = "\n".join(parts)
    parts = []
    # Elide once: the gloss below is gated on what the rendered bodies
    # actually contain, and the message sections reuse the same text.
    body_of = {msg.message_id: msg.body for msg in thread.members}
    bodies = [
        neutralise_section_headers(
            elide_quotes(msg.body or "", parent=_quoted_parent_body(msg, body_of))
        )
        for msg in thread.members
    ]
    if any(_has_quoted_text(body) for body in bodies):
        parts.append(_QUOTED_TEXT_GLOSS)
    parts.append("")
    parts.append("## Outline\n")
    parts.append(_build_outline(thread, registry))
    parts.append("")
    parts.append("## Messages\n")
    for idx, msg in enumerate(thread.members, 1):
        when = _format_msg_date(msg)
        header = f"### [{idx}] {when} — {_name_with_role(msg.sender, registry)}"
        # Note reply linkage when available.
        if msg.parent_id:
            for p_idx, candidate in enumerate(thread.members, 1):
                if candidate.message_id == msg.parent_id:
                    header += f" (reply to [{p_idx}])"
                    break
        parts.append(header)
        parts.append("")
        parts.append(f"_Subject:_ {single_line(msg.subject)}")
        if msg.archived_at:
            # IETF archive permalink for the individual message — chunker
            # picks this up and stamps the chunk so search hits surface
            # a citeable URL alongside the file path. Italicised inline
            # form mirrors `_Subject:_` so the file stays human-readable.
            parts.append(f"_Archived-At:_ {single_line(msg.archived_at)}")
        parts.append("")
        # Single trailing newline; the .splitlines() in elide_quotes
        # already strips the implicit one.
        parts.append(bodies[idx - 1])
        parts.append("")
    return head, "\n".join(parts) + "\n"


def _render_thread(thread: Thread, registry: Optional["Registry"] = None) -> str:
    """Build the per-thread markdown document, without provenance lines."""
    head, rest = _thread_parts(thread, registry)
    return f"{head}\n{rest}"


def write_thread_files(
    wg: str,
    cache_dir: str,
    registry: Optional[Registry] = None,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[str]:
    """Build threads and write one markdown file per thread.

    Returns the list of file paths created. Files are named
    `<wg>-thread-<YYYY-MM-DD>-<slug>.md` and live in `cache_dir`
    (the WG's files/ subdir). Pre-existing thread files are removed
    before writing so a re-gather cleanly reflects the current state.

    Pass `registry` to render senders with consolidated canonical names.
    """
    log("Reconstructing mailing list threads...", verbose, level=LogLevel.STATUS)
    threads = build_threads(wg, registry=registry)
    if not threads:
        return []

    out_dir = threads_dir(cache_dir)
    os.makedirs(out_dir, exist_ok=True)

    # Write-if-changed (NOT wipe-and-rewrite): a byte-identical
    # re-render leaves the file untouched, avoiding needless I/O and
    # mtime churn. (The embedder keys its skip on content hash, so an
    # unchanged re-render is a no-op for embedding regardless.)
    all_paths: List[str] = []
    changed: List[str] = []
    expected: set[str] = set()
    used_slugs: Dict[str, int] = {}
    # The provenance lines need every thread's citations, so each render is
    # held (newlines as stored, one copy) until all are done, with the length
    # of its header fields so the lines can be spliced in after them.
    renders: Dict[str, str] = {}
    head_len: Dict[str, int] = {}
    rels: List[str] = []
    for thread in threads:
        slug = _thread_slug_for(thread)
        # Disambiguate collisions deterministically.
        used_slugs[slug] = used_slugs.get(slug, 0) + 1
        if used_slugs[slug] > 1:
            slug = f"{slug}-{used_slugs[slug]}"
        path = thread_path(cache_dir, slug)
        expected.add(os.path.basename(path))
        all_paths.append(path)
        rel = os.path.relpath(path, cache_dir)
        rels.append(rel)
        head, rest = _thread_parts(thread, registry)
        head = normalise_newlines(head)
        head_len[rel] = len(head)
        renders[rel] = head + "\n" + normalise_newlines(rest)

    opening = thread_openings(renders)
    followers = opened_by(opening)
    renamed_from_of = {
        rels[succ]: rels[pred] for succ, pred in subject_renames(threads).items()
    }
    renamed_as = opened_by(renamed_from_of)
    for path in all_paths:
        rel = os.path.relpath(path, cache_dir)
        text, cut = renders.pop(rel), head_len[rel]
        lines = provenance_lines(
            opening.get(rel),
            followers.get(rel, []),
            renamed_from_of.get(rel),
            renamed_as.get(rel, []),
        )
        added = "".join(f"\n{line}" for line in lines)
        if write_if_changed(path, text[:cut] + added + text[cut:]):
            changed.append(path)

    # Remove orphans — thread files from a previous gather whose thread
    # no longer exists (e.g. fell out of the --months window).
    removed = 0
    for name in os.listdir(out_dir):
        if name.endswith(".md") and name not in expected:
            try:
                os.remove(os.path.join(out_dir, name))
                removed += 1
            except OSError:
                pass

    log(
        f"Thread files: {len(all_paths)} current "
        f"({len(changed)} written / changed, {removed} removed)",
        verbose,
        level=LogLevel.STATUS,
    )
    return all_paths

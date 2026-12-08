"""Citation URLs for meeting transcripts, which ietfminutes.org publishes.

The transcripts we gather come from github.com/ietf-minutes/ietf-minutes-data,
which also builds ietfminutes.org, and every transcript there is published. A
WG's sessions at one IETF meeting share the page
`/minutes/ietf<N>/<wg>-transcript.html`; an interim's sessions share one page
per date, `/minutes/<YYYY-MM-DD>/<wg>-transcript.html`. A page shows each
session under its own header, one paragraph per line of the text we cache,
`[00:03:27] **Speaker**: words` rendering as `[00:03:27] Speaker: words`. The
sessions are usually, but not always, in time order.

The pages carry no `id`s, so a chunk is anchored with a URL text directive
(`#:~:text=`, WICG "URL Fragment Text Directives"). A browser scrolls to the
directive's first match, and as the page's session order is not known, an
anchor is only text that occurs once across the sibling sessions on disk. A
session with timestamps is anchored on a `[hh:mm:ss]` alone; one without any
on the shortest unique start of a paragraph.
"""

from __future__ import annotations

import bisect
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

from ..paths import (
    DIR_MEETINGS,
    SUBDIR_TRANSCRIPTS,
    is_transcript_relpath,
    meeting_code_for_relpath,
)

PAGE_ROOT = "https://ietfminutes.org/minutes"

# The context header `gather.sources.transcript_context` prepends: this
# sentinel line, then `**Label:**` lines. The labels share the `**Name:**`
# shape of speaker cues, so readers (`people.meetings`, `paragraphs` here)
# skip them by `CONTEXT_HEADER_LABELS`; the writer builds its lines from the
# same constants, so the two stay in step.
CONTEXT_HEADER_SENTINEL = "<!-- ietf-llm:context-header -->"
LABEL_WG = "Working Group"
LABEL_DATETIME = "Date / time"
LABEL_MEETING = "Meeting"
LABEL_MINUTES = "Minutes"
CONTEXT_HEADER_LABELS = frozenset(
    label.lower() for label in (LABEL_WG, LABEL_DATETIME, LABEL_MEETING, LABEL_MINUTES)
)

_SESSION_FILE_RE = re.compile(r"^(?P<date>\d{8})(?P<time>\d{4})\.md$")

_NUMBERED_CODE_RE = re.compile(r"^ietf\d+$")

# `[00:03:27] **Speaker**: words` or, untimestamped, `**Speaker:** words`.
_UTTERANCE_RE = re.compile(
    r"^(?:\[(?P<ts>\d{2}:\d{2}:\d{2})\] )?"
    r"\*\*(?P<speaker>[^*\n]+?)(?::\*\*|\*\*:)(?: (?P<body>.*))?$"
)

_TIMESTAMP_RE = re.compile(r"\[\d{2}:\d{2}:\d{2}\]")

# Characters whose markdown rendering may differ from the cached text; a
# directive stops before a word holding one.
_UNSAFE = frozenset("*_`[]<>\\|~#")

_MD_LINK_RE = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")

# A first word that markdown turns into a list, quote or heading marker.
_BLOCK_MARKER_RE = re.compile(r"^(?:\d+[.)]|[-+>#=]+)$")

# Words a directive may grow to before giving up.
_MAX_WORDS = 16

# How many paragraphs back a chunk without timestamps may be anchored when
# its own paragraph cannot be. It bounds paragraphs, not distance: a long
# paragraph can put the anchor thousands of characters back. A longer run of
# unanchorable paragraphs is a block the transcript repeats, which the bare
# page cites more plainly than an anchor before the repeat.
_MAX_FALLBACK = 5

# `https://ietfminutes.org/minutes/<key>/<wg>[-transcript].html[#…]`, also
# the `.txt` Markdown version the page links to.
_PAGE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?ietfminutes\.org/minutes/"
    r"(?P<key>ietf\d+|\d{4}-\d{2}-\d{2})/(?P<wg>[^/?#]+?)"
    r"(?P<transcript>-transcript)?\.(?:html|txt)/?(?:\?[^#]*)?(?:#(?P<frag>.*))?$",
    re.IGNORECASE,
)


class TextDirective(NamedTuple):
    """The first `text=` directive of a fragment, percent-decoded."""

    prefix: Optional[str]
    start: str
    end: Optional[str]
    suffix: Optional[str]


class PageRef(NamedTuple):
    """An ietfminutes.org page URL, parsed."""

    key: str  # `ietf<N>` or `YYYY-MM-DD`
    wg: str
    transcript: bool  # False for the AI summary page `<wg>.html`
    directive: Optional[TextDirective]


@dataclass(frozen=True)
class Paragraph:
    line: int  # 1-indexed line in its session file
    timestamp: Optional[str]
    speaker: Optional[str]
    body: str


def page_key(relpath: str) -> Optional[str]:
    """The page a transcript file is published on: `ietf<N>` for an IETF
    meeting, else the session's `YYYY-MM-DD`. None for a non-transcript."""
    if not is_transcript_relpath(relpath):
        return None
    match = _SESSION_FILE_RE.match(os.path.basename(relpath))
    if match is None:
        return None
    code = meeting_code_for_relpath(relpath) or ""
    if _NUMBERED_CODE_RE.match(code):
        return code
    date = match.group("date")
    return f"{date[:4]}-{date[4:6]}-{date[6:]}"


def page_url(key: str, wg: str) -> str:
    return f"{PAGE_ROOT}/{key}/{wg.lower()}-transcript.html"


def parse_page_url(url: str) -> Optional[PageRef]:
    """Parse an ietfminutes.org minutes or transcript page URL, or None."""
    match = _PAGE_URL_RE.match(url.strip().strip("<>"))
    if match is None or match.group("wg").lower() == "index":
        return None
    return PageRef(
        key=match.group("key").lower(),
        wg=match.group("wg").lower(),
        transcript=match.group("transcript") is not None,
        directive=_parse_directive(match.group("frag") or ""),
    )


def _parse_directive(fragment: str) -> Optional[TextDirective]:
    _, sep, directives = fragment.partition(":~:")
    if not sep:
        return None
    for part in directives.split("&"):
        if not part.startswith("text="):
            continue
        terms = part[len("text=") :].split(",")
        prefix = suffix = None
        if terms and terms[0].endswith("-"):
            prefix = unquote(terms.pop(0)[:-1])
        if terms and terms[-1].startswith("-"):
            suffix = unquote(terms.pop()[1:])
        if not terms or len(terms) > 2 or not terms[0]:
            return None
        end = unquote(terms[1]) if len(terms) == 2 else None
        return TextDirective(prefix, unquote(terms[0]), end, suffix)
    return None


def _body_start(lines: Sequence[str]) -> int:
    """Index of the first line after the context header gather prepends."""
    if not lines or lines[0].strip() != CONTEXT_HEADER_SENTINEL:
        return 0
    for i in range(1, len(lines)):
        text = lines[i].strip()
        if not text or text.startswith("# "):
            continue
        match = _UTTERANCE_RE.match(text)
        if match and match.group("speaker").strip().lower() in CONTEXT_HEADER_LABELS:
            continue
        return i
    return len(lines)


def paragraphs(text: str) -> List[Paragraph]:
    """The non-empty lines of a transcript after its context header."""
    lines = text.split("\n")
    out: List[Paragraph] = []
    for i in range(_body_start(lines), len(lines)):
        if not lines[i].strip():
            continue
        match = _UTTERANCE_RE.match(lines[i])
        if match:
            out.append(
                Paragraph(
                    i + 1,
                    match.group("ts"),
                    match.group("speaker").strip(),
                    match.group("body") or "",
                )
            )
        else:
            out.append(Paragraph(i + 1, None, None, lines[i]))
    return out


def _render(para: Paragraph) -> str:
    """A paragraph as the page's text shows it, near enough to match on."""
    body = _MD_LINK_RE.sub(r"\1", para.body).replace("**", "").replace("`", "")
    if para.speaker is None:
        return body
    head = f"[{para.timestamp}] " if para.timestamp else ""
    return f"{head}{para.speaker}: {body}"


def _fold(text: str) -> str:
    """Text directives match case- and accent-insensitively."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.casefold().split())


def _encode(term: str) -> str:
    # `-`, `,` and `&` delimit directive terms, so they are encoded too.
    return quote(term, safe="").replace("-", "%2D")


def _candidates(para: Paragraph) -> List[str]:
    """Starts of untimestamped `para` as rendered, shortest first, that are
    safe to match. Each ends at a space in the text, so at a word boundary."""
    out: List[str] = []
    words = ""
    if para.speaker is not None:
        if _UNSAFE.intersection(para.speaker):
            return out
        words = f"{para.speaker}:"
        out.append(words)
    tokens = para.body.split(" ")
    if para.speaker is None and tokens and _BLOCK_MARKER_RE.match(tokens[0]):
        return out
    for token in tokens[:_MAX_WORDS]:
        if not token or _UNSAFE.intersection(token):
            break
        words = f"{words} {token}" if words else token
        out.append(words)
    return out


def _session_files(directory: str, key: str) -> List[str]:
    """Basenames of the sessions in `directory` on page `key`, in time order."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    numbered = bool(_NUMBERED_CODE_RE.match(key))
    date = key.replace("-", "")
    return sorted(
        n
        for n in names
        if (match := _SESSION_FILE_RE.match(n))
        and (numbered or match.group("date") == date)
    )


def page_sessions(files_dir: str, key: str) -> List[str]:
    """Relpaths of the cached sessions on page `key`, in time order (which
    the page may not follow). An interim date's sessions may sit under any
    meeting code."""
    if _NUMBERED_CODE_RE.match(key):
        codes = [key]
    else:
        try:
            codes = os.listdir(os.path.join(files_dir, DIR_MEETINGS))
        except OSError:
            return []
        codes = [c for c in codes if not _NUMBERED_CODE_RE.match(c)]
    found: List[str] = []
    for code in codes:
        sub = os.path.join(DIR_MEETINGS, code, SUBDIR_TRANSCRIPTS)
        found += [
            os.path.join(sub, n)
            for n in _session_files(os.path.join(files_dir, sub), key)
        ]
    return sorted(found, key=os.path.basename)


def read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


class TranscriptPage:
    """The text of one page, rebuilt from its cached sessions in time order,
    for placing and finding text directives. Matching is case- and
    accent-folded, as the directive spec's primary-level comparison is, so a
    browser-made directive (with words, prefix or suffix) also resolves."""

    def __init__(self, sessions: Sequence[Tuple[str, str]]) -> None:
        # `sessions` is `(name, text)` in time order.
        folded: List[str] = []
        self._stamps: Counter[str] = Counter()
        self._starts: List[int] = []
        self._where: List[Tuple[str, int]] = []
        self._offset: Dict[Tuple[str, int], int] = {}
        pos = 0
        for name, text in sessions:
            for para in paragraphs(text):
                rendered = _render(para)
                self._stamps.update(_TIMESTAMP_RE.findall(rendered))
                line = _fold(rendered)
                self._starts.append(pos)
                self._where.append((name, para.line))
                self._offset[(name, para.line)] = pos
                folded.append(line)
                pos += len(line) + 1
        self._text = "\n".join(folded)

    def directive(self, para: Paragraph) -> Optional[str]:
        """The encoded `text=` value for `para`: its timestamp, if that occurs
        once on the page; else None."""
        if para.timestamp is None:
            return None
        stamp = f"[{para.timestamp}]"
        return quote(stamp, safe="") if self._stamps[stamp] == 1 else None

    def text_directive(self, name: str, para: Paragraph) -> Optional[str]:
        """The encoded `text=` value matching `para` in session `name` and
        nowhere else on the page, or None if no start of the paragraph does."""
        target = self._offset.get((name, para.line))
        if target is None:
            return None
        for candidate in _candidates(para):
            folded = _fold(candidate)
            if (
                self._text.find(folded) == target
                and self._text.find(folded, target + 1) < 0
            ):
                return _encode(candidate)
        return None

    def locate(self, directive: TextDirective) -> List[Tuple[str, int]]:
        """`(name, line)` of each paragraph where `directive` matches, in
        time order. Ours match once; a browser takes the first match in the
        page's own order, which may differ."""
        start = _fold(directive.start)
        prefix = _fold(directive.prefix) if directive.prefix else None
        suffix = _fold(directive.suffix) if directive.suffix else None
        found: List[Tuple[str, int]] = []
        if not start:
            return found
        pos = self._text.find(start)
        while pos >= 0:
            before = self._text[:pos].rstrip()
            after = self._text[pos + len(start) :].lstrip()
            if (prefix is None or before.endswith(prefix)) and (
                suffix is None or directive.end is not None or after.startswith(suffix)
            ):
                where = self._where[bisect.bisect_right(self._starts, pos) - 1]
                if where not in found:
                    found.append(where)
            pos = self._text.find(start, pos + 1)
        return found


def load_page(
    files_dir: str, key: str, known: Optional[Tuple[str, str]] = None
) -> TranscriptPage:
    """The page `key` from the sessions cached under `files_dir`. `known` is
    a `(relpath, text)` already in hand, included even if not on disk."""
    names = page_sessions(files_dir, key)
    if known is not None and known[0] not in names:
        names = sorted([*names, known[0]], key=os.path.basename)
    sessions: List[Tuple[str, str]] = []
    for name in names:
        if known is not None and name == known[0]:
            sessions.append(known)
        else:
            sessions.append((name, read_text(os.path.join(files_dir, name)) or ""))
    return TranscriptPage(sessions)


def chunk_urls(
    files_dir: str, relpath: str, wg: str, text: str, first_lines: Sequence[int]
) -> List[Optional[str]]:
    """The citation URL for each chunk of transcript `relpath` (whose content
    is `text`), given the first line holding each chunk's text: its page with
    an anchor, or the page alone if none qualifies. A chunk starting in the
    header, which is not on the page, starts at the first paragraph.

    A session with timestamps anchors at the nearest paragraph at or before
    the chunk whose timestamp is unique on the page. One without any anchors
    at the paragraph the chunk starts in by text unique on the page, or
    failing that at one of the `_MAX_FALLBACK` paragraphs before it."""
    key = page_key(relpath)
    if key is None:
        return [None] * len(first_lines)
    base = page_url(key, wg)
    paras = paragraphs(text)
    if not paras:
        return [base] * len(first_lines)
    page = load_page(files_dir, key, (relpath, text))
    lines = [p.line for p in paras]
    anchors: List[Optional[str]] = []
    if any(p.timestamp for p in paras):
        # The anchor in force at each paragraph: its own, else the last before.
        for para in paras:
            anchors.append(page.directive(para) or (anchors[-1] if anchors else None))
    else:
        own = [page.text_directive(relpath, p) for p in paras]
        for k in range(len(paras)):
            back = range(k, max(k - _MAX_FALLBACK - 1, -1), -1)
            anchors.append(next((own[j] for j in back if own[j]), None))
    out: List[Optional[str]] = []
    for line in first_lines:
        found = anchors[max(bisect.bisect_right(lines, line) - 1, 0)]
        out.append(f"{base}#:~:text={found}" if found else base)
    return out

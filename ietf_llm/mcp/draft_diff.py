"""`diff_draft`: what changed between two revisions of an Internet-Draft.

A live tool, registered only behind the gather gate: a WG gather keeps only
each draft's current revision, so the other side of a diff usually comes from
the IETF archive. A revision a corpus does cache is read from there instead.
Nothing is written.

The diff is computed in process, on paragraphs rather than lines. Draft text
is paginated and hard-wrapped, so a one-word edit reflows the rest of its
paragraph and a new paragraph moves every page break after it; a line diff of
that is mostly noise. Page furniture is removed, prose paragraphs are
reflowed to one line each, and a changed paragraph is shown as a word diff.
Figures, code and tables keep their lines and get a line diff.

A page break hides whether the text either side of it is one paragraph, and
the two revisions usually break in different places. So whether to rejoin is
decided with the other revision as evidence (`_settle`), and guessed from the
layout only when that is silent.
"""

from __future__ import annotations

import bisect
import dataclasses
import difflib
import itertools
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Set, Tuple

from ..formats.citations import normalize_draft_name
from ..freshness import format_stamp
from .annotations import live_read
from .common import LooseParam, float_section_note
from .drafts import (
    _DRAFT_HEADING_RE,
    MAX_WINDOW_CHARS,
    _draft_headings,
    _is_descendant,
    _read_newest_draft,
    partial_notice,
)
from .rfc_text import normalise_section
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

_REV_SUFFIX_RE = re.compile(r"-(\d{2})(?:\.txt)?$", re.IGNORECASE)
_REV_RE = re.compile(r"^-?(\d{1,2})$")
_DRAFT_NAME_RE = re.compile(r"draft-[a-z0-9][a-z0-9-]*")

#: `Pauly    Expires 13 June 2024    [Page 1]`
_FOOTER_RE = re.compile(r"\S\s{3,}.*\[Page \d+\]\s*$")
#: `Internet-Draft    DNS Aliases Proxy-Status    December 2023`: text, a wide
#: gap, and a year at the end. Taken as a header only straight after a break.
_HEADER_RE = re.compile(r"^\S.*\s{2,}.*\d{4}\s*$")
#: A running header that is recognisable anywhere, for text with no form feeds.
_NAMED_HEADER_RE = re.compile(
    r"^(?:Internet[- ]Draft|INTERNET[- ]DRAFT|RFC \d+)\s{2,}.*\s{2,}.*\d{4}\s*$"
)
#: A table of contents entry's dot leader and page number, which shift with
#: every edit above them.
_TOC_PAGE_RE = re.compile(r"(?:\s?\.){3,}\s*\d+\s*$")
#: The first-page date, right-aligned after a wide gap.
_TRAILING_DATE_RE = re.compile(
    r"\s{2,}(?:\d{1,2}\s+)?(?:January|February|March|April|May|June|July|"
    r"August|September|October|November|December)(?:\s+\d{1,2},?)?\s+\d{4}\s*$"
)
#: Lines whose only content is the revision's own expiry date.
_EXPIRY_RE = re.compile(r"^\s*(?:Expires:|This Internet-Draft will expire on)")
#: A wrapped line is close to the 72-column margin; a paragraph's last line,
#: or a line of code, usually is not.
_FILLED = 50
_BULLET_RE = re.compile(r"^(\s*(?:[*o+-]|\d+\.|[a-z]\))\s+)")
#: First characters of a table or artwork line.
_ART_START = tuple("|+│┌└├╞╘╒╓╙╟")
#: Lines that only code has: a brace at the end, or an ABNF / ASN.1 /
#: assignment rule. Not a semicolon: prose wraps after one often enough.
_CODE_LINE_RE = re.compile(r"[{}]\s*;?\s*$|^\s*[\w-]+\s*(?:=|::=|=/)\s")
#: Unnumbered headings that may follow the numbered ones. Anywhere else in
#: the body, a short capitalised line at column 0 is more often a figure's.
_BACK_MATTER_RE = re.compile(
    r"(?:Acknowledge?ments?|Contributors?|Acknowledge?ments and Contributors|"
    r"(?:Authors?|Editors?)'?s?'? Address(?:es)?|Index|Full Copyright Statement|"
    r"Intellectual Property(?: Statement)?|Change ?Log|Document History|"
    r"Changes|Changes (?:since|from|in|between) .*|Since .*|"
    r"(?:Normative |Informative )?References|Security Considerations|"
    r"IANA Considerations|Copyright (?:Statement|Notice)|"
    r"Disclaimer of Validity|Credits|URIs)\s*",
    re.IGNORECASE,
)

#: Unchanged runs longer than this many words are elided in a word diff.
_KEEP_WORDS = 8
#: Words either side of a page break looked for in the other revision.
_BREAK_WORDS = 5
#: Above this many paragraph comparisons a replaced block is shown as removed
#: then added, unpaired: pairing is quadratic and a block that large is a
#: rewrite anyway.
_PAIR_LIMIT = 2500
_SIMILAR = 0.5


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _continues(before: str, after: str) -> bool:
    """A guess at whether the text either side of a page break is one
    paragraph, from the layout alone: the line before is filled to the
    margin, the line after is indented as a continuation of it, and the line
    before does not end a sentence or introduce something."""
    end = before.rstrip()
    if len(end) < _FILLED or _BULLET_RE.match(after) or end.endswith(":"):
        return False
    bullet = _BULLET_RE.match(before)
    hanging = len(bullet.group(1)) if bullet else _indent(before)
    if _indent(after) not in (_indent(before), hanging):
        return False
    return not end.endswith(".") or after.lstrip()[:1].islower()


def _strip_pages(text: str) -> Tuple[List[str], Dict[int, bool]]:
    """The lines of `text` without page footers, form feeds and running
    headers, and where the page breaks were: the index of the first line
    after each, mapped to `_continues`'s guess. A break always leaves a
    paragraph boundary here; `_settle` decides which to undo."""
    out: List[str] = []
    breaks: Dict[int, bool] = {}
    pending = header_seen = False
    for line in text.replace("\r\n", "\n").split("\n"):
        bare = line.replace("\f", "").rstrip()
        if "\f" in line or _FOOTER_RE.search(bare):
            pending, header_seen = True, False
        if _FOOTER_RE.search(bare) or _NAMED_HEADER_RE.match(bare):
            pending, header_seen = True, header_seen or "[Page" not in bare
            continue
        if (
            pending
            and not header_seen
            and _HEADER_RE.match(bare)
            and not _DRAFT_HEADING_RE.match(bare)
        ):
            # Only the first line of text after a break can be its header.
            header_seen = True
            continue
        if not bare.strip():
            if not pending:
                out.append("")
            continue
        if pending:
            while out and not out[-1].strip():
                out.pop()
            guess = bool(out) and _continues(out[-1], bare)
            if out:
                out.append("")
            breaks[len(out)] = guess
            pending = False
        out.append(bare)
    return out, breaks


def _clean(lines: List[str], base: str) -> List[str]:
    """`lines` without what differs between any two revisions but is not an
    edit: the expiry date, the first-page date, the revision in the title
    block, and table of contents page numbers. Line for line, so line numbers
    still match `lines`."""
    own_name = re.compile(rf"\s*{re.escape(base)}-\d{{2}}\s*", re.IGNORECASE)
    out: List[str] = []
    for line in lines:
        if _EXPIRY_RE.match(line):
            out.append("")
        elif own_name.fullmatch(line):
            out.append(line.rstrip()[:-3])
        else:
            line = _TRAILING_DATE_RE.sub("", _TOC_PAGE_RE.sub("", line))
            out.append(line.rstrip())
    return out


@dataclass(frozen=True)
class _Para:
    text: str
    #: Laid out (a figure, code, a table or table of contents): compared line
    #: by line.
    pre: bool
    #: 1-based line in the cleaned text where it starts.
    line: int
    #: Starts straight after a page break: `_continues`'s guess at whether it
    #: carries on the paragraph before. None when no break precedes it.
    after_break: Optional[bool] = None
    #: The cleaned lines it was made from, to remake it when joined.
    lines: Tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """What two paragraphs are compared on: the words, since spacing and
        line breaks within a paragraph are layout, not text."""
        return " ".join(self.text.split())


def _is_prose(block: List[str]) -> bool:
    if any(line.strip().startswith(_ART_START) for line in block):
        return False
    if any("   " in line.strip() or _CODE_LINE_RE.search(line) for line in block):
        return False
    rest = {_indent(line) for line in block[1:]}
    if len(rest) > 1 or (rest and _indent(block[0]) > min(rest)):
        return False
    # Wrapped prose fills each line but the last; code and addresses do not.
    # Two lines prove nothing: a long URL can push the first one short.
    short = sum(1 for line in block[:-1] if len(line) < _FILLED)
    return len(block) < 3 or short * 2 <= len(block) - 1


def _join_words(first: str, second: str) -> str:
    """Two runs of prose as one. xml2rfc breaks lines only at spaces and
    after hyphens, so a run ending in a hyphen joins the next with none."""
    if not first:
        return second
    if first[-1] == "-" and first[-2:-1].isalpha():
        return first + second
    return f"{first} {second}"


def _reflow(block: List[str]) -> str:
    text = ""
    for line in block:
        text = _join_words(text, " ".join(line.split()))
    return text


def _make_para(block: List[str], line: int, after: Optional[bool]) -> _Para:
    shown = block
    if all(row.lstrip().startswith("|") and row.count("|") == 1 for row in block):
        # An aside: prose behind a bar, not a table.
        shown = [row.replace("|", " ", 1) for row in block]
    if _is_prose(shown):
        return _Para(_reflow(shown), False, line, after, tuple(block))
    dedent = min(_indent(row) for row in shown)
    text = "\n".join(row[dedent:] for row in shown)
    return _Para(text, True, line, after, tuple(block))


def _paragraphs(lines: List[str], breaks: Dict[int, bool]) -> List[_Para]:
    out: List[_Para] = []
    block: List[str] = []
    start = 0
    for index, line in enumerate([*lines, ""]):
        # A bare bar separates the paragraphs of an aside.
        if line.strip() and line.strip() != "|":
            if not block:
                start = index
            block.append(line)
            continue
        if block:
            out.append(_make_para(block, start + 1, breaks.get(start)))
        block = []
    return out


def _words(para: _Para) -> List[str]:
    return para.text.split()


def _settle(paras: List[_Para], other: List[_Para], headings: Set[int]) -> List[_Para]:
    """`paras` with each page break that split a paragraph joined back up.

    The other revision is the evidence, since it usually breaks its pages
    somewhere else: the words either side of a break running on inside one
    of its paragraphs means one paragraph here too, and the same words
    ending one of its paragraphs and starting the next means two. When it
    says neither (the text was edited there), the layout guess stands. A
    heading (a line in `headings`) is never joined to anything: a table of
    contents runs headings together, and would vouch for it."""
    flat = [p.key for p in other]
    pairs: Set[Tuple[str, str]] = {
        (" ".join(_words(p)[-_BREAK_WORDS:]), " ".join(_words(q)[:_BREAK_WORDS]))
        for p, q in itertools.pairwise(other)
    }
    out: List[_Para] = []
    for para in paras:
        if para.after_break is None or not out or {para.line, out[-1].line} & headings:
            out.append(para)
            continue
        prev = out[-1]
        tail = " ".join(_words(prev)[-_BREAK_WORDS:])
        head = " ".join(_words(para)[:_BREAK_WORDS])
        if any(f"{tail} {head}" in text for text in flat):
            join = True
        elif (tail, head) in pairs:
            join = False
        else:
            join = para.after_break
        if not join:
            out.append(para)
            continue
        # Remade from the lines: a laid-out block's last line or two can look
        # like prose on their own.
        out[-1] = _make_para([*prev.lines, *para.lines], prev.line, prev.after_break)
    return out


Heading = Tuple[str, str, int]


@dataclass(frozen=True)
class _Revision:
    rev: str
    paras: List[_Para]
    headings: List[Heading]

    @property
    def heading_lines(self) -> Set[int]:
        return {line for _l, _t, line in self.headings}

    def section_of(self, para: _Para) -> Optional[Heading]:
        """The heading `para` sits under; None in the front matter."""
        starts = [line for _l, _t, line in self.headings]
        at = bisect.bisect_right(starts, para.line) - 1
        return self.headings[at] if at >= 0 else None


def _unnumbered_headings(lines: List[str], first_numbered: int) -> List[Heading]:
    """Headings with no number, labelled "": a short capitalised line at
    column 0 between blank lines. Before the first numbered heading that is
    `Abstract` and the like; after it, only the back-matter titles count, as
    figures and pseudocode put lines of the same shape at column 0."""
    out: List[Heading] = []
    for index, line in enumerate(lines):
        if not line[:1].isupper() or len(line) > 70 or re.search(r"\s{3}", line):
            continue
        if index and lines[index - 1].strip():
            continue
        if index + 1 < len(lines) and lines[index + 1].strip():
            continue
        if _DRAFT_HEADING_RE.match(line) or line.rstrip().endswith((".", ",")):
            continue
        if index + 1 > first_numbered and not _BACK_MATTER_RE.fullmatch(line):
            continue
        out.append(("", line.strip(), index + 1))
    return out


def _parse(text: str, base: str, rev: str) -> _Revision:
    lines, breaks = _strip_pages(text)
    # Headings from the text before `_clean`, which strips the dot leaders
    # `_draft_headings` uses to tell a table of contents from a heading.
    numbered = _draft_headings([line + "\n" for line in lines])
    first = numbered[0][2] if numbered else len(lines) + 1
    headings = sorted(
        [*numbered, *_unnumbered_headings(lines, first)], key=lambda h: h[2]
    )
    return _Revision(rev, _paragraphs(_clean(lines, base), breaks), headings)


def _settle_pair(old: _Revision, new: _Revision) -> Tuple[_Revision, _Revision]:
    return (
        dataclasses.replace(
            old, paras=_settle(old.paras, new.paras, old.heading_lines)
        ),
        dataclasses.replace(
            new, paras=_settle(new.paras, old.paras, new.heading_lines)
        ),
    )


@dataclass(frozen=True)
class _Change:
    old: Optional[_Para]
    new: Optional[_Para]


def _units(para: _Para) -> List[str]:
    # Laid-out text by line: a long figure's words would make the comparison
    # quadratic in a figure's length, and lines are what its diff shows.
    return para.text.split("\n") if para.pre else _words(para)


def _similar(old: _Para, new: _Para) -> bool:
    matcher = difflib.SequenceMatcher(None, _units(old), _units(new), autojunk=False)
    return matcher.quick_ratio() >= _SIMILAR and matcher.ratio() >= _SIMILAR


def _pair(olds: Sequence[_Para], news: Sequence[_Para]) -> List[_Change]:
    """Changes for a replaced block: a paragraph that resembles one on the
    other side is a modification, the rest are removals and additions. Order
    is kept, so a paragraph pairs only with one after the last pair."""
    removed = [_Change(old, None) for old in olds]
    added = [_Change(None, new) for new in news]
    if len(olds) * len(news) > _PAIR_LIMIT:
        return removed + added
    out: List[_Change] = []
    i = j = 0
    while i < len(olds) and j < len(news):
        match = next(
            (k for k in range(j, len(news)) if _similar(olds[i], news[k])), None
        )
        if match is None:
            out.append(removed[i])
            i += 1
            continue
        out.extend(added[j:match])
        out.append(_Change(olds[i], news[match]))
        i, j = i + 1, match + 1
    return out + removed[i:] + added[j:]


def _changes(old: _Revision, new: _Revision) -> List[_Change]:
    matcher = difflib.SequenceMatcher(
        None,
        [p.key for p in old.paras],
        [p.key for p in new.paras],
        autojunk=False,
    )
    out: List[_Change] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            out.extend(_pair(old.paras[i1:i2], new.paras[j1:j2]))
    return out


def _drop_moves(changes: List[_Change]) -> Tuple[List[_Change], List[_Change]]:
    """`changes` without paragraphs that were only moved (removed in one place
    and added unchanged in another), and those moves as `(old, new)` pairs. A
    reorganised draft is otherwise mostly its own text, printed twice."""
    removed: Dict[str, List[_Para]] = {}
    added: Dict[str, List[_Para]] = {}
    for change in changes:
        if change.old is not None and change.new is None:
            removed.setdefault(change.old.key, []).append(change.old)
        elif change.new is not None and change.old is None:
            added.setdefault(change.new.key, []).append(change.new)
    moves: List[_Change] = []
    dropped: Set[int] = set()
    for text, olds in removed.items():
        for old, new in zip(olds, added.get(text, []), strict=False):
            moves.append(_Change(old, new))
            dropped.update((id(old), id(new)))
    kept = [
        c
        for c in changes
        if not (
            (c.new is None and id(c.old) in dropped)
            or (c.old is None and id(c.new) in dropped)
        )
    ]
    return kept, moves


def _elide(words: List[str], first: bool, last: bool) -> str:
    """An unchanged run, shortened in the middle; the paragraph's own start
    and end are kept only as far as they lead up to a change."""
    if len(words) <= 2 * _KEEP_WORDS:
        return " ".join(words)
    head = [] if first else words[:_KEEP_WORDS]
    tail = [] if last else words[-_KEEP_WORDS:]
    return " ".join([*head, "…", *tail])


def _word_diff(old: str, new: str) -> str:
    before, after = old.split(), new.split()
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    opcodes = matcher.get_opcodes()
    parts: List[str] = []
    for index, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag == "equal":
            first, last = index == 0, index == len(opcodes) - 1
            parts.append(_elide(before[i1:i2], first, last))
            continue
        if i2 > i1:
            parts.append("[-" + " ".join(before[i1:i2]) + "-]")
        if j2 > j1:
            parts.append("{+" + " ".join(after[j1:j2]) + "+}")
    return " ".join(parts)


def _line_diff(old: str, new: str) -> str:
    rows = [
        "…" if row.startswith("@@") else row.rstrip("\n")
        for row in difflib.unified_diff(
            old.split("\n"), new.split("\n"), n=1, lineterm=""
        )
    ]
    return "```diff\n" + "\n".join(rows[2:]) + "\n```"


def _fenced(sign: str, text: str) -> str:
    return "```diff\n" + "\n".join(f"{sign}{row}" for row in text.split("\n")) + "\n```"


def _render_change(change: _Change) -> str:
    old, new = change.old, change.new
    if old is not None and new is not None:
        if old.pre or new.pre:
            return _line_diff(old.text, new.text)
        return f"~ {_word_diff(old.text, new.text)}"
    para = new if new is not None else old
    sign = "+" if new is not None else "-"
    if para is None:  # pragma: no cover - a change has at least one side
        return ""
    return _fenced(sign, para.text) if para.pre else f"{sign} {para.text}"


def _label(heading: Optional[Heading]) -> str:
    if heading is None:
        return "front matter"
    label, title, _line = heading
    if not label:
        return title
    return f"§{label}" if label[:1].isdigit() else f"Appendix {label}"


def _section(heading: Optional[Heading]) -> str:
    if heading is None:
        return "Front matter"
    if not heading[0]:
        return heading[1]
    return f"{_label(heading)} {heading[1]}"


def _where(change: _Change, old: _Revision, new: _Revision) -> Optional[Heading]:
    """The section a change is filed under: where it now is, or for a removal
    where it was."""
    if change.new is not None:
        return new.section_of(change.new)
    return old.section_of(change.old) if change.old is not None else None


def _under(heading: Optional[Heading], label: str) -> bool:
    return heading is not None and _is_descendant(heading[0], label)


def _heading_summary(old: _Revision, new: _Revision) -> List[str]:
    """Sections added and removed, matched by title, since an inserted section
    renumbers everything after it."""
    old_titles = {title.lower() for _l, title, _n in old.headings}
    new_titles = {title.lower() for _l, title, _n in new.headings}
    added = [h for h in new.headings if h[1].lower() not in old_titles]
    removed = [h for h in old.headings if h[1].lower() not in new_titles]
    out: List[str] = []
    if added:
        out.append(f"- **New in -{new.rev}:** " + "; ".join(_section(h) for h in added))
    if removed:
        out.append(
            f"- **Gone from -{old.rev}:** " + "; ".join(_section(h) for h in removed)
        )
    return out


def _counts(changes: List[_Change], moved: int) -> str:
    modified = sum(1 for c in changes if c.old is not None and c.new is not None)
    added = sum(1 for c in changes if c.old is None)
    removed = sum(1 for c in changes if c.new is None)
    out = f"{modified} modified, {added} added, {removed} removed"
    return out + (f", {moved} moved unchanged (not shown)" if moved else "")


_LEGEND = (
    "_`~` a changed paragraph, as a word diff: `[-removed-]{+added+}`, with "
    "long unchanged runs shortened to `…`. `+` / `-` a paragraph added or "
    "removed. Figures, code and tables are line diffs. Page layout, the "
    "expiry date and table of contents page numbers are ignored. Changes are "
    "filed under the section they are in now (a removal, where it was)._"
)


def _shorten(change: str, limit: int) -> str:
    """`change` cut to about `limit` characters, on a line or word boundary,
    with a fenced block closed again."""
    marker = f" …[{len(change) - limit:,} more characters cut]"
    if change.startswith("```"):
        cut = change.rfind("\n", 0, limit)
        return f"{change[: cut if cut > 0 else limit]}\n{marker.strip()}\n```"
    cut = change.rfind(" ", 0, limit)
    return change[: cut if cut > 0 else limit] + marker


def _fit(head: List[str], items: List[Tuple[str, str]], hint: str, budget: int) -> str:
    """`head` and the `(section heading, change)` `items` under their headings,
    within `budget` characters. When they don't all fit, a change bigger than
    a quarter of what's left for them is shortened, any other that doesn't
    fit is left out, and a partial-result banner goes at both ends."""
    text = "\n".join(head)
    whole = _join(text, items, [True] * len(items))
    if len(whole) <= budget:
        return whole
    # Sized for the largest figures it can carry, so the real one is shorter.
    count = len(items)
    notice = partial_notice(
        f"{count:,} of {count:,} changes, {count:,} of them shortened", hint
    )
    room = budget - len(text) - 2 * len(notice) - 16
    limit = room // 4
    shown: List[bool] = []
    out: List[Tuple[str, str]] = []
    last = ""
    shortened = 0
    for heading, change in items:
        if len(change) > limit:
            change = _shorten(change, limit)
            shortened += 1
        # A heading is repeated when its section resumes after another.
        cost = len(change) + 2 + (0 if heading == last else len(heading) + 2)
        shown.append(cost <= room)
        out.append((heading, change))
        if cost <= room:
            room -= cost
            last = heading
    summary = f"{sum(shown):,} of {count:,} changes"
    if shortened:
        summary += f", {shortened:,} of them shortened"
    notice = partial_notice(summary, hint)
    return _join(text, out, shown, notice)


def _join(
    text: str, items: List[Tuple[str, str]], shown: List[bool], notice: str = ""
) -> str:
    parts = [notice, text] if notice else [text]
    current = None
    for (heading, change), keep in zip(items, shown, strict=True):
        if not keep:
            continue
        if heading != current:
            parts.append(heading)
            current = heading
        parts.append(change)
    if notice:
        parts.append(notice)
    return "\n\n".join(parts).rstrip() + "\n"


def render_diff(
    name: str,
    old: _Revision,
    new: _Revision,
    section: Optional[str] = None,
    reserve: int = 0,
) -> str:
    """The diff of two parsed revisions as markdown, optionally only within
    `section` and the sections beneath it (numbered as in `new`; a removal,
    as in `old`), leaving `reserve` characters of the budget for notes."""
    old, new = _settle_pair(old, new)
    changes, moves = _drop_moves(_changes(old, new))
    title = f"# {name}: -{old.rev} → -{new.rev}"
    hint = "Pass `section=` with one of the sections above to see its changes."
    if section is not None:
        label = normalise_section(section)
        if label is None:
            return f'\'{section}\' is not a section label (try `"4.2"` or `"A"`).'
        if not any(_under(h, label) for h in [*old.headings, *new.headings]):
            return (
                f"Neither -{old.rev} nor -{new.rev} of `{name}` has a section "
                f"{label}. Call without `section` for every change."
            )
        changes = [c for c in changes if _under(_where(c, old, new), label)]
        moves = [
            m
            for m in moves
            if _under(old.section_of(m.old) if m.old else None, label)
            or _under(new.section_of(m.new) if m.new else None, label)
        ]
        title += f", section {label}"
        hint = f"Pass a subsection of {label} as `section=` to narrow it."
        if not changes:
            moved = f" ({len(moves)} paragraph(s) moved unchanged)" if moves else ""
            return f"{title}\n\nNo changes to section {label} or beneath it{moved}."
    if not changes:
        only = (
            f"{len(moves)} paragraph(s) moved unchanged, and no other"
            if moves
            else "No"
        )
        return (
            f"{title}\n\n{only} changes to the text (page layout, the expiry "
            "date and table of contents page numbers are ignored)."
        )
    touched: List[str] = []
    items: List[Tuple[str, str]] = []
    for change in changes:
        heading = _where(change, old, new)
        if _label(heading) not in touched:
            touched.append(_label(heading))
        items.append((f"## {_section(heading)}", _render_change(change)))
    head = [title, "", f"- **Paragraphs:** {_counts(changes, len(moves))}"]
    if section is None:
        head.extend(_heading_summary(old, new))
    head.append("- **Sections with changes:** " + ", ".join(touched))
    head.extend(["", _LEGEND])
    return _fit(head, items, hint, MAX_WINDOW_CHARS - reserve)


def _parse_rev(value: Optional[str]) -> Optional[str]:
    """A revision as the archive names it (`"05"`), from `5`, `"5"`, `"05"` or
    `"-05"`; None when absent. Raises ValueError for anything else."""
    if value is None or not value.strip():
        return None
    match = _REV_RE.match(value.strip())
    if match is None:
        raise ValueError(value)
    return f"{int(match.group(1)):02d}"


class _Unavailable(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _cached_text(base: str, rev: str) -> Optional[str]:
    """Revision `rev` of draft `base` from a gathered corpus, or None."""
    found: List[str] = []

    def _read(path: str) -> str:
        try:
            with open(path, encoding="utf-8") as handle:
                found.append(handle.read())
        except OSError:
            pass
        return ""

    # Also None when `requires_corpus` refuses the read (a first gather).
    _read_newest_draft(base, _read, "", rev=rev)
    return found[0] if found and found[0].strip() else None


def _revision_text(base: str, rev: str) -> Optional[str]:
    """Revision `rev` of draft `base`: a corpus's copy if one caches it, else
    the archive's. None when the archive has no such revision."""
    from .. import live_lookup  # noqa: PLC0415
    from ..live_lookup.draft_text import fetch_draft_text  # noqa: PLC0415

    cached = _cached_text(base, rev)
    if cached is not None:
        return cached
    try:
        return fetch_draft_text(base, rev)
    except live_lookup.LiveUnavailable as err:
        raise _Unavailable(
            f"Could not fetch `{base}-{rev}` from www.ietf.org (tried at "
            f"{format_stamp(err.tried_at)}). That is an outage, not an "
            "answer: the revision may well exist. Try again shortly."
        ) from err


def _current_rev(base: str) -> Tuple[Optional[str], str]:
    """`(rev, note)`: the draft's current revision from Datatracker, or None
    and the message to return instead."""
    from .. import live_lookup  # noqa: PLC0415

    try:
        status, fetched = live_lookup.fetch_draft_status(base)
    except live_lookup.LiveUnavailable as err:
        note = live_lookup.unreachable_note(
            f"the current revision of `{base}`", err.tried_at
        )
        return None, note + " Or pass `to_rev` to skip that lookup."
    if status is None:
        return None, (
            f"Datatracker has no document named `{base}`. Check the "
            "`draft-...` stem (version optional)."
        )
    if not status.rev:
        return None, f"Datatracker gives no revision for `{base}`. Pass `to_rev`."
    return status.rev, (
        f"_`to_rev` -{status.rev} is the current revision._ "
        + live_lookup.age_stamp(fetched)
    )


def _resolve_revs(
    name: str, from_rev: Optional[str], to_rev: Optional[str]
) -> Tuple[Optional[Tuple[str, str]], str]:
    """`((from, to), note)`, or `(None, message)` when they cannot be settled."""
    base = normalize_draft_name(name)
    try:
        old, new = _parse_rev(from_rev), _parse_rev(to_rev)
    except ValueError as err:
        return None, f"'{err}' is not a revision number; pass e.g. `5` or `\"05\"`."
    note = ""
    if new is None:
        suffix = _REV_SUFFIX_RE.search(name.strip())
        if suffix is not None:
            new = suffix.group(1)
        else:
            new, note = _current_rev(base)
            if new is None:
                return None, note
    if old is None:
        if int(new) == 0:
            return None, (
                f"`{base}-00` is the first revision, so it has no previous "
                "one. An adopted draft's predecessor is an individual draft "
                "under another name; `draft_status` or the Datatracker page "
                "names it."
            )
        old = f"{int(new) - 1:02d}"
    if int(old) >= int(new):
        return None, f"`from_rev` ({old}) must be earlier than `to_rev` ({new})."
    return (old, new), note


def tool_diff_draft(
    name: str,
    from_rev: Optional[LooseParam] = None,
    to_rev: Optional[LooseParam] = None,
    section: Optional[LooseParam] = None,
) -> str:
    """**What changed between two revisions of an Internet-Draft** — for
    "what's new in -07", checking that a revision addressed review
    comments, or catching up on a draft. Prefer it to reading both
    revisions and comparing them, which misses and misreports changes,
    and to the author's announcement, which can leave things out.

    Defaults to the previous revision → the current one (asked live of
    Datatracker). Returns a summary (paragraph counts, sections added and
    removed by title, the sections with changes), then each change under
    the heading of the section it is in: a changed paragraph as a word
    diff (`[-old-]{+new+}`), an added or removed one with `+` / `-`, and
    figures, code and tables as line diffs. Paragraphs moved unchanged
    are counted, not shown. Page layout, the expiry date and table of
    contents page numbers are ignored.

    Live: a revision not cached in a gathered corpus is fetched from the
    IETF archive. A large rewrite is capped, with a banner saying so;
    narrow it with `section`.

    Args:
        name: The draft name (`draft-ietf-httpbis-resumable-upload`). A
            version suffix (`...-07`) sets `to_rev`.
        from_rev: The earlier revision (`5` or `"05"`). Defaults to the
            one before `to_rev`. Pass it to diff across several revisions.
        to_rev: The later revision. Defaults to the current one.
        section: Only changes in this section and those beneath it,
            numbered as in `to_rev` (`"4.2"`, `"A"`); a removal counts
            where it was in `from_rev`. Pass it as a string: a JSON
            number drops trailing zeros (`4.10` arrives as `4.1`), and the
            reply then carries a note.
    """
    name = (name or "").strip()
    if not name:
        return "Provide a draft name, e.g. `draft-ietf-httpbis-resumable-upload`."
    base = normalize_draft_name(name)
    if not _DRAFT_NAME_RE.fullmatch(base):
        return f"`{name}` is not a draft name; pass e.g. `draft-ietf-wg-topic`."
    revs, note = _resolve_revs(name, from_rev, to_rev)
    if revs is None:
        return note
    texts: List[str] = []
    for rev in revs:
        try:
            text = _revision_text(base, rev)
        except _Unavailable as err:
            return err.message
        if text is None:
            return (
                f"The IETF archive has no `{base}-{rev}`. `draft_status` gives "
                "the current revision."
            )
        texts.append(text)
    old = _parse(texts[0], base, revs[0])
    new = _parse(texts[1], base, revs[1])
    # Room for the notes added around the diff: this one, and the wrapper's
    # `float_section_note`, whose figure is at most a float's repr.
    reserve = len(note) + 2 + len(float_section_note(0.1)) + 24
    out = render_diff(base, old, new, section, reserve)
    return f"{out.rstrip()}\n\n{note}\n" if note else out


def register_live(server: "MCPServer") -> None:
    register_tool(server, "diff_draft", tool_diff_draft, live_read("Diff draft"))

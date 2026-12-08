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
Figures and tables keep their lines and get a line diff.
"""

from __future__ import annotations

import bisect
import difflib
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, List, Optional, Sequence, Tuple

from ..formats.citations import normalize_draft_name
from .annotations import live_read
from .common import LooseParam
from .drafts import (
    _DRAFT_HEADING_RE,
    _draft_headings,
    _is_descendant,
    _read_newest_draft,
    cap_text,
)
from .rfc_text import normalise_section
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

_REV_SUFFIX_RE = re.compile(r"-(\d{2})(?:\.txt)?$", re.IGNORECASE)
_REV_RE = re.compile(r"^-?(\d{1,2})$")
_DRAFT_NAME_RE = re.compile(r"draft-[a-z0-9][a-z0-9-]*")

#: `Pauly    Expires 13 June 2024    [Page 1]`
_FOOTER_RE = re.compile(r"\[Page \d+\]\s*$")
#: `Internet-Draft    DNS Aliases Proxy-Status    December 2023`: text, a wide
#: gap, and a year at the end.
_HEADER_RE = re.compile(r"^\S.*\s{3,}.*\d{4}\s*$")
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
#: A wrapped line is close to the 72-column margin; a paragraph's last line
#: usually is not.
_FILLED = 55
_BULLET_RE = re.compile(r"^\s*(?:[*o+-]|\d+\.|[a-z]\))\s")
#: First characters of a table or artwork line.
_ART_START = tuple("|+│┌└├╞╘╒╓╙╟")

#: Unchanged runs longer than this many words are elided in a word diff.
_KEEP_WORDS = 8
#: Above this many paragraph comparisons a replaced block is shown as removed
#: then added, unpaired: pairing is quadratic and a block that large is a
#: rewrite anyway.
_PAIR_LIMIT = 2500
_SIMILAR = 0.5


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _continues(before: str, after: str) -> bool:
    """Whether the text either side of a page break is one paragraph. The
    blank lines around the break hide that, so it is guessed: the line before
    was filled to the margin, the indent is the same, and the line before
    does not end a sentence or the line after starts in lower case."""
    if len(before.rstrip()) < _FILLED or _BULLET_RE.match(after):
        return False
    if _indent(after) != _indent(before):
        return False
    return not before.rstrip().endswith((".", ":")) or after.lstrip()[:1].islower()


def _strip_pages(text: str) -> List[str]:
    """The lines of `text` without page footers, form feeds and running
    headers; a paragraph split by a page break is put back together."""
    raw = text.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    index = 0
    while index < len(raw):
        line = raw[index]
        index += 1
        if "\f" not in line:
            # The last page's footer has no form feed after it.
            if not (_FOOTER_RE.search(line) and re.search(r"\S\s{3,}\S", line)):
                out.append(line.rstrip())
            continue
        while out and not out[-1].strip():
            out.pop()
        if out and _FOOTER_RE.search(out[-1]):
            out.pop()
        while out and not out[-1].strip():
            out.pop()
        # Text sharing the form feed's line is the running header, or
        # content when it does not look like one.
        rest = line.replace("\f", "").rstrip()
        carry = rest if rest.strip() and not _HEADER_RE.match(rest.strip()) else None
        if carry is None:
            if not rest.strip():
                while index < len(raw) and not raw[index].strip():
                    index += 1
                if index < len(raw) and _HEADER_RE.match(raw[index].strip()):
                    index += 1
            while index < len(raw) and not raw[index].strip():
                index += 1
        after = carry if carry is not None else (raw[index] if index < len(raw) else "")
        if not (out and after.strip() and _continues(out[-1], after)):
            out.append("")
        if carry is not None:
            out.append(carry)
    return out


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
    #: Laid out (a figure, table or table of contents): compared line by line.
    pre: bool
    #: 1-based line in the cleaned text where it starts.
    line: int


def _is_prose(block: List[str]) -> bool:
    if any(line.strip().startswith(_ART_START) for line in block):
        return False
    if any("   " in line.strip() for line in block):
        return False
    rest = {_indent(line) for line in block[1:]}
    return len(rest) <= 1 and (not rest or _indent(block[0]) <= min(rest))


def _reflow(block: List[str]) -> str:
    """A prose block as one line. xml2rfc breaks lines only at spaces and
    after hyphens, so a line ending in a hyphen joins the next with none."""
    text = ""
    for line in block:
        words = " ".join(line.split())
        if text and not (text[-1] == "-" and text[-2:-1].isalpha()):
            text += " "
        text += words
    return text


def _paragraphs(lines: List[str]) -> List[_Para]:
    out: List[_Para] = []
    block: List[str] = []
    start = 0
    for index, line in enumerate([*lines, ""]):
        if line.strip():
            if not block:
                start = index
            block.append(line)
            continue
        if not block:
            continue
        if all(row.lstrip().startswith("|") and row.count("|") == 1 for row in block):
            # An aside: prose behind a bar, not a table.
            block = [row.replace("|", " ", 1) for row in block]
        if _is_prose(block):
            out.append(_Para(_reflow(block), False, start + 1))
        else:
            dedent = min(_indent(row) for row in block)
            out.append(_Para("\n".join(row[dedent:] for row in block), True, start + 1))
        block = []
    return out


Heading = Tuple[str, str, int]


@dataclass(frozen=True)
class _Revision:
    rev: str
    paras: List[_Para]
    headings: List[Heading]

    def section_of(self, para: _Para) -> Optional[Heading]:
        """The heading `para` sits under; None in the front matter."""
        starts = [line for _l, _t, line in self.headings]
        at = bisect.bisect_right(starts, para.line) - 1
        return self.headings[at] if at >= 0 else None


def _unnumbered_headings(lines: List[str]) -> List[Heading]:
    """Headings with no number (`Abstract`, `Acknowledgements`, `Author's
    Address`), labelled "": a short line at column 0 between blank lines,
    which is not part of the first-page header block."""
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
        out.append(("", line.strip(), index + 1))
    return out


def _parse(text: str, base: str, rev: str) -> _Revision:
    lines = _strip_pages(text)
    # Headings from the text before `_clean`, which strips the dot leaders
    # `_draft_headings` uses to tell a table of contents from a heading.
    headings = _draft_headings([line + "\n" for line in lines])
    headings = sorted([*headings, *_unnumbered_headings(lines)], key=lambda h: h[2])
    return _Revision(rev, _paragraphs(_clean(lines, base)), headings)


@dataclass(frozen=True)
class _Change:
    old: Optional[_Para]
    new: Optional[_Para]


def _similar(old: _Para, new: _Para) -> bool:
    matcher = difflib.SequenceMatcher(
        None, old.text.split(), new.text.split(), autojunk=False
    )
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
        [p.text for p in old.paras],
        [p.text for p in new.paras],
        autojunk=False,
    )
    out: List[_Change] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            out.extend(_pair(old.paras[i1:i2], new.paras[j1:j2]))
    return out


def _drop_moves(changes: List[_Change]) -> Tuple[List[_Change], int]:
    """`changes` without paragraphs that were only moved (removed in one place
    and added unchanged in another), and how many those were. A reorganised
    draft is otherwise mostly its own text, printed twice."""
    removed = Counter(
        c.old.text for c in changes if c.old is not None and c.new is None
    )
    added = Counter(c.new.text for c in changes if c.new is not None and c.old is None)
    moved = removed & added
    drop_old, drop_new = Counter(moved), Counter(moved)
    kept: List[_Change] = []
    for change in changes:
        old, new = change.old, change.new
        if new is None and old is not None and drop_old[old.text] > 0:
            drop_old[old.text] -= 1
            continue
        if old is None and new is not None and drop_new[new.text] > 0:
            drop_new[new.text] -= 1
            continue
        kept.append(change)
    return kept, sum(moved.values())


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


def _in_section(change: _Change, label: str, old: _Revision, new: _Revision) -> bool:
    sections = [
        old.section_of(change.old) if change.old is not None else None,
        new.section_of(change.new) if change.new is not None else None,
    ]
    return any(s is not None and _is_descendant(s[0], label) for s in sections)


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


def _counts(changes: List[_Change]) -> str:
    modified = sum(1 for c in changes if c.old is not None and c.new is not None)
    added = sum(1 for c in changes if c.old is None)
    removed = sum(1 for c in changes if c.new is None)
    return f"{modified} modified, {added} added, {removed} removed"


_LEGEND = (
    "_`~` a changed paragraph, as a word diff: `[-removed-]{+added+}`, with "
    "long unchanged runs shortened to `…`. `+` / `-` a paragraph added or "
    "removed. Figures and tables are line diffs. Page layout, the expiry "
    "date and table of contents page numbers are ignored. Changes are filed "
    "under the section they are in now (a removal, where it was)._"
)


def render_diff(
    name: str, old: _Revision, new: _Revision, section: Optional[str] = None
) -> str:
    """The diff of two parsed revisions as markdown, optionally only within
    `section` and the sections beneath it."""
    changes, moved = _drop_moves(_changes(old, new))
    title = f"# {name}: -{old.rev} → -{new.rev}"
    if section is not None:
        label = normalise_section(section)
        if label is None:
            return f'\'{section}\' is not a section label (try `"4.2"` or `"A"`).'
        if not any(_is_descendant(h[0], label) for h in [*old.headings, *new.headings]):
            return (
                f"Neither -{old.rev} nor -{new.rev} of `{name}` has a section "
                f"{label}. Call without `section` for every change."
            )
        changes = [c for c in changes if _in_section(c, label, old, new)]
        title += f", section {label}"
        if not changes:
            return f"{title}\n\nNo changes to section {label} or beneath it."
    if not changes:
        only = f"{moved} paragraph(s) moved unchanged, and no other" if moved else "No"
        return (
            f"{title}\n\n{only} changes to the text (page layout, the expiry "
            "date and table of contents page numbers are ignored)."
        )
    touched: List[str] = []
    body: List[str] = []
    current: Optional[str] = None
    for change in changes:
        heading = _where(change, old, new)
        if _section(heading) != current:
            current = _section(heading)
            body.append(f"## {current}")
            if _label(heading) not in touched:
                touched.append(_label(heading))
        body.append(_render_change(change))
    counts = _counts(changes)
    if moved and section is None:
        counts += f", {moved} moved unchanged (not shown)"
    lines = [title, "", f"- **Paragraphs:** {counts}"]
    if section is None:
        lines.extend(_heading_summary(old, new))
    lines.append("- **Sections with changes:** " + ", ".join(touched))
    lines.extend(["", _LEGEND, "", *[part + "\n" for part in body]])
    return "\n".join(lines).rstrip() + "\n"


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


def _revision_text(base: str, rev: str) -> Optional[str]:
    """Revision `rev` of draft `base`: a corpus's copy if one caches it, else
    the archive's. None when the archive has no such revision."""
    from .. import live_lookup  # noqa: PLC0415
    from ..live_lookup.draft_text import fetch_draft_text  # noqa: PLC0415

    found: List[str] = []

    def _read(path: str) -> str:
        try:
            with open(path, encoding="utf-8") as handle:
                found.append(handle.read())
        except OSError:
            return ""
        return ""

    _read_newest_draft(base, _read, "", rev=rev)
    if found and found[0].strip():
        return found[0]
    try:
        return fetch_draft_text(base, rev)
    except live_lookup.LiveUnavailable as err:
        raise _Unavailable(
            f"Could not reach www.ietf.org to fetch `{base}-{rev}` (tried at "
            f"{err.tried_at:%Y-%m-%d %H:%M:%SZ}). That is an outage, not an "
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
    "what's new in -07", checking that a revision addressed review comments,
    or catching up on a draft. Prefer it to reading both revisions and
    comparing them, which misses and misreports changes, and to the author's
    announcement, which can leave things out.

    Defaults to the previous revision → the current one (asked live of
    Datatracker). Returns a summary (paragraph counts, sections added and
    removed by title, the sections with changes), then each change under the
    heading of the section it is in: a changed paragraph as a word diff
    (`[-old-]{+new+}`), an added or removed one with `+` / `-`, and figures
    and tables as line diffs. Page layout, the expiry date and table of
    contents page numbers are ignored.

    Live: a revision not cached in a gathered corpus is fetched from the IETF
    archive. A large rewrite is capped; narrow it with `section`.

    Args:
        name: The draft name (`draft-ietf-httpbis-resumable-upload`). A
            version suffix (`...-07`) sets `to_rev`.
        from_rev: The earlier revision (`5` or `"05"`). Defaults to the one
            before `to_rev`. Pass it to diff across several revisions.
        to_rev: The later revision. Defaults to the current one.
        section: Only changes in this section and those beneath it, numbered
            as in `to_rev` (`"4.2"`, `"A"`); a removal counts where it was in
            `from_rev`. Pass it as a string: a JSON number drops trailing
            zeros (`4.10` arrives as `4.1`).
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
    out = cap_text(
        render_diff(base, old, new, section),
        "Pass `section=` to see one section's changes in full.",
    )
    return f"{out.rstrip()}\n\n{note}\n" if note else out


def register_live(server: "MCPServer") -> None:
    register_tool(server, "diff_draft", tool_diff_draft, live_read("Diff draft"))

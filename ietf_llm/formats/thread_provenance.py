"""Which earlier thread a mail thread opens by citing, and the header fields
that link threads.

The citation rule is shared by the gather that writes it into the thread
file's header (`gather.sources.mail_threads`) and `find_message_citations`,
which renders it from the message-citation digest, so the two agree once a
gather completes. The header also carries the renamed-subject link
(`New (was: Old)`) that gather finds by subject. `read_topic` and
`tally_positions` read the header fields back.
"""

from __future__ import annotations

import os
import re
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
)

_THREAD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_REPLY_SUBJECT_RE = re.compile(r"^(?:\[[^\]]*\]\s*)*re\s*:", re.IGNORECASE)
_SUBJECT_PREFIX = "_Subject:_"
# A thread series (a recurring subject, one file per posting) that is the
# only thread cited by this many openers is a stock footnote -- the chairs'
# monthly list-procedures reminder on tls -- not where those threads began.
_REFERENCE_OPENERS = 3


class CitationEdge(NamedTuple):
    """A message citing an archive URL: `tgt_file` is the thread file the
    cited message lies in, or None when it is not gathered here."""

    src_file: str
    src_chunk: int
    tgt_file: Optional[str]


def _thread_series(path: str) -> str:
    return _THREAD_DATE_RE.sub("", os.path.basename(path))


def opens_with_reply(lines: Iterable[str]) -> bool:
    """Whether a thread file's first gathered message is a reply, its root
    outside the window or on another list; then it is no thread's opener."""
    for line in lines:
        if line.startswith(_SUBJECT_PREFIX):
            subject = line[len(_SUBJECT_PREFIX) :].strip()
            return bool(_REPLY_SUBJECT_RE.match(subject))
    return False


def opening_citations(
    edges: Iterable[CitationEdge], is_reply: Callable[[str], bool]
) -> Dict[str, str]:
    """Map each thread file to the other thread file its first gathered
    message cites, when every message that opener cites lies in that one
    thread here.

    An opener citing ungathered messages or several threads is usually
    listing evidence (a moderation notice, a complaint), so it gets none; a
    reference-series target is dropped before that test. `is_reply(file)`
    is asked only of the openers that pass, and drops those it is true for.
    """
    targets: Dict[str, Set[str]] = {}
    external: Set[str] = set()
    for e in edges:
        if e.src_chunk != 1 or not e.src_file.startswith("threads/"):
            continue
        if e.tgt_file is None:
            external.add(e.src_file)
        elif e.tgt_file != e.src_file:
            targets.setdefault(e.src_file, set()).add(e.tgt_file)
    openers = {src: tgts for src, tgts in targets.items() if src not in external}
    sole: Dict[str, int] = {}
    for tgts in openers.values():
        series = {_thread_series(t) for t in tgts}
        if len(series) == 1:
            name = series.pop()
            sole[name] = sole.get(name, 0) + 1
    references = {name for name, n in sole.items() if n >= _REFERENCE_OPENERS}
    out: Dict[str, str] = {}
    for src, tgts in openers.items():
        kept = [t for t in tgts if _thread_series(t) not in references]
        if len(kept) == 1 and not is_reply(src):
            out[src] = kept[0]
    return out


def opened_by(opening: Dict[str, str]) -> Dict[str, List[str]]:
    """The reverse of `opening_citations`: each cited thread file to the
    thread files that open by citing it, sorted."""
    out: Dict[str, List[str]] = {}
    for src, tgt in sorted(opening.items()):
        out.setdefault(tgt, []).append(src)
    return out


OPENS_FIELD = "**Opens by citing:**"
OPENED_FIELD = "**Opened by citing this:**"
RENAMED_FROM_FIELD = "**Renamed from:**"
RENAMED_AS_FIELD = "**Renamed as:**"
_PATH_RE = re.compile(r"`([^`]+)`")


class ThreadLinks(NamedTuple):
    """A thread file's header links. `renamed_from` is the thread whose subject
    this one's `(was: …)` names; `renamed_as` the threads whose `(was: …)`
    names this one. A rename marks a continuation or a split alike."""

    opens: Optional[str]
    opened: List[str]
    renamed_from: Optional[str]
    renamed_as: List[str]


def _field(name: str, files: Sequence[str]) -> str:
    return f"{name} " + ", ".join(f"`{f}`" for f in files) + "  "


def provenance_lines(
    opens: Optional[str],
    opened: Sequence[str],
    renamed_from: Optional[str] = None,
    renamed_as: Sequence[str] = (),
) -> List[str]:
    """The thread-file header fields for one thread's links, each ending in
    a markdown hard break like the fields above them."""
    lines: List[str] = []
    if renamed_from:
        lines.append(_field(RENAMED_FROM_FIELD, [renamed_from]))
    if renamed_as:
        lines.append(_field(RENAMED_AS_FIELD, renamed_as))
    if opens:
        lines.append(_field(OPENS_FIELD, [opens]))
    if opened:
        lines.append(_field(OPENED_FIELD, opened))
    return lines


def read_provenance(lines: Iterable[str]) -> ThreadLinks:
    """The links in a thread file's header, read up to its first `##`
    heading."""
    single: Dict[str, Optional[str]] = {OPENS_FIELD: None, RENAMED_FROM_FIELD: None}
    multi: Dict[str, List[str]] = {OPENED_FIELD: [], RENAMED_AS_FIELD: []}
    for line in lines:
        if line.startswith("##"):
            break
        for name in single:
            if line.startswith(name):
                found = _PATH_RE.findall(line)
                single[name] = found[0] if found else None
        for name in multi:
            if line.startswith(name):
                multi[name] = _PATH_RE.findall(line)
    return ThreadLinks(
        single[OPENS_FIELD],
        multi[OPENED_FIELD],
        single[RENAMED_FROM_FIELD],
        multi[RENAMED_AS_FIELD],
    )

"""Draft / issue tools: list_drafts, get_draft,
get_issue, draft_status, review_record, posted_drafts."""

from __future__ import annotations

import datetime
import itertools
import os
import re
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Callable,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
    Union,
)

from ..config.service import gather_suggestion
from ..log import LogLevel, log
from ..formats.citations import normalize_draft_name
from ..formats.documents_manifest import load_documents_manifest
from ..formats.item_refs import (
    HEADER_LINES,
    ITEM_CITATIONS_DIGEST,
    SUBJECT_MARK,
    parse_item_header,
    read_item_section,
)
from ..singletons import groups as group_mirror
from ..paths import (
    DIR_DRAFTS,
    digest_path,
    drafts_dir,
    issue_path,
    issues_dir,
    pull_path,
    pulls_dir,
)
from ..store.blobs import parallel_each
from ..store.corpus import VersionVanished
from .annotations import live_read, offline_read
from .banners import with_freshness
from .common import LooseParam, LooseStr, float_section_note, loose_str
from .guards import (
    corpus_files_dir,
    first_gather_running,
    list_corpus_files,
    list_wgs,
    requires_corpus,
)
from .offload import offload_tool
from .rfc_text import normalise_section
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

    from ..live_lookup.drafts import DraftStatus  # pragma: no cover
    from ..live_lookup.history import StateChange, StateHistory  # pragma: no cover
    from ..live_lookup.reviews import ReviewRecord  # pragma: no cover
    from ..live_lookup.submissions import Submission  # pragma: no cover


_OWNED_DRAFT_RE = re.compile(r"draft-(?:ietf|irtf)-([a-z0-9-]+)")


def _owner_candidates(base: str, corpora: List[str]) -> List[str]:
    """Gathered corpora that could own `base`, most specific first.

    `draft-ietf-<wg>-...` and `draft-irtf-<rg>-...` name their group, but a
    group acronym may itself contain a hyphen, so every prefix of the remainder
    is tried against the corpora that exist. Individual drafts name no group.
    """
    match = _OWNED_DRAFT_RE.fullmatch(base)
    if match is None:
        return []
    parts = match.group(1).split("-")
    known = set(corpora)
    return [
        acronym
        for acronym in ("-".join(parts[:n]) for n in range(len(parts) - 1, 0, -1))
        if acronym in known
    ]


def _newest_revision(wg: str, pattern: "re.Pattern[str]") -> Optional[Tuple[int, str]]:
    """`(revision, filename)` of the highest cached revision in `wg`, or None.

    Asked of the store's `list_files`, which on the cloud backend reads the
    version's manifest rather than staging it, so a corpus that does not hold
    the draft costs one small GET and no download.
    """
    try:
        names = list_corpus_files(wg, DIR_DRAFTS)
    except VersionVanished:
        # Under `requires_corpus`, which re-runs the read on the new version.
        raise
    except Exception as err:  # noqa: BLE001
        # A corpus that cannot answer holds nothing for this lookup; one bad
        # manifest or store hiccup must not fail it for every draft (as
        # `rfcs._corpus_has`).
        log(f"list_files({wg!r}, {DIR_DRAFTS!r}) failed: {err!r}", level=LogLevel.WARN)
        return None
    hits = [
        (int(match.group(1)), fname)
        for fname in names
        if (match := pattern.match(fname.lower()))
    ]
    return max(hits) if hits else None


def _revision_pattern(name: str, rev: Optional[str] = None) -> "re.Pattern[str]":
    """Matches the cached files of draft `name`, capturing the revision: any
    revision, or only `rev` (two digits)."""
    base = normalize_draft_name(name)
    revs = re.escape(rev) if rev is not None else r"\d+"
    return re.compile(rf"^{re.escape(base)}-({revs})\.txt$")


def _draft_corpus(
    name: str,
    exclude: AbstractSet[str] = frozenset(),
    pattern: "Optional[re.Pattern[str]]" = None,
) -> Optional[str]:
    """The corpus to read draft `name` from, or None when none caches it.
    `pattern` narrows the files that count (default: any revision).

    The owning group's corpus is asked first, since it is where a draft is
    gathered, and a hit there ends the lookup: the owner's copy wins even if
    another corpus caches a newer revision. Otherwise every gathered corpus
    is asked concurrently, and the one with the highest revision wins (the
    first in sorted order on a tie, so the answer doesn't move between calls).
    Lists without staging: on the cloud backend a scan that staged each corpus
    would download the fleet to answer one draft. Read-only.

    A corpus whose first gather is running is asked only when no other holds
    the draft, since the guard refuses to read it.
    """
    corpora = [wg for wg in sorted(list_wgs()) if wg not in exclude]
    gathering = [wg for wg in corpora if first_gather_running(wg)]
    ready = [wg for wg in corpora if wg not in gathering]
    pattern = pattern or _revision_pattern(name)
    return _sweep(name, ready, pattern) or _sweep(name, gathering, pattern)


def _sweep(name: str, corpora: List[str], pattern: "re.Pattern[str]") -> Optional[str]:
    found: Optional[Tuple[str, str]] = None
    owners = _owner_candidates(normalize_draft_name(name), corpora)
    for owner in owners:
        hit = _newest_revision(owner, pattern)
        if hit is not None:
            found = (owner, hit[1])
            break
    if found is None:
        corpora = [wg for wg in corpora if wg not in owners]
        best: Dict[str, Tuple[int, str]] = {}

        def _ask(wg: str) -> None:
            hit = _newest_revision(wg, pattern)
            if hit is not None:
                best[wg] = hit

        parallel_each(_ask, corpora)
        top = -1
        for wg in corpora:
            if wg in best and best[wg][0] > top:
                top = best[wg][0]
                found = (wg, best[wg][1])
    return found[0] if found is not None else None


#: What `_render_newest` returns when the pinned version lacks the draft.
_PINNED_MISS = "\x00no cached revision in the pinned version"


def _read_newest_draft(
    name: str, render: Callable[[str], str], missing: str, rev: Optional[str] = None
) -> str:
    """`render(path)` of the newest cached revision of draft `name` (or of
    revision `rev`), read under `requires_corpus`'s guard on the corpus
    `_draft_corpus` picks; `missing` when no corpus caches it."""
    tried: Set[str] = set()
    pattern = _revision_pattern(name, rev)
    # Twice: the corpus picked can lose the draft (a re-gather in place, or a
    # publish) between the sweep and the pinned read.
    for _ in range(2):
        wg = _draft_corpus(name, exclude=tried, pattern=pattern)
        if wg is None:
            break
        out = _render_newest(wg, pattern, render)
        if out != _PINNED_MISS:
            return out
        tried.add(wg)
    return missing


@requires_corpus
def _render_newest(
    wg: str, pattern: "re.Pattern[str]", render: Callable[[str], str]
) -> str:
    # Listed again under the version pin, so the revision named is one the
    # staged version holds even if a publish landed since `_draft_corpus`.
    hit = _newest_revision(wg, pattern)
    if hit is None:
        return _PINNED_MISS
    return render(os.path.join(drafts_dir(corpus_files_dir(wg)), hit[1]))


def _render_authors(base: str, path: str) -> str:
    from ..formats.draft_authors import (  # noqa: PLC0415
        parse_authors,
    )

    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return f"Could not read the cached draft `{os.path.basename(path)}`."

    authors = parse_authors(text)
    fname = os.path.basename(path)
    if not authors:
        return (
            f"No parseable Authors' Addresses section in the cached `{fname}` — "
            "read the end of the draft with `get_draft(name, start_line=...)`."
        )
    lines = [
        f"# Authors of {base}\n",
        f"_From the Authors' Addresses section of the cached `{fname}`. "
        "These are the draft-stated addresses; a chair may have a better "
        "working address from mail._\n",
    ]
    for author in authors:
        role = "editor" if author.is_editor else "author"
        org = f", {author.organization}" if author.organization else ""
        email = author.email or "_no email listed_"
        lines.append(f"- **{author.name}** ({role}){org} — {email}")
    return "\n".join(lines)


#: Coarse draft lifecycle slugs (Datatracker draft-type states) → friendly
#: labels. This is the whole offline vocabulary — WG-process granularity (WGLC,
#: IESG evaluation) is not persisted and lives only in the live `draft_status`.
_DRAFT_LIFECYCLE_LABELS = {
    "active": "active I-D",
    "expired": "expired",
    "rfc": "published RFC",
    "repl": "replaced",
    "auth-rm": "withdrawn (author)",
    "ietf-rm": "withdrawn (IETF)",
}


@requires_corpus
def tool_list_drafts(wg: str, state: str = "") -> str:
    """List a corpus's drafts with their lifecycle state, offline from the
    cache: which are active, expired, became RFCs, were replaced, or
    withdrawn, with expiry dates. Optionally filter to one `state` slug.

    This is the corpus-wide, offline, COARSE view. It does NOT include
    WG-process state (WG Last Call, IESG evaluation) for a single draft —
    for that use `draft_status` (live, one draft by name). Adoption is
    derivable from the draft name (`draft-ietf-<wg>-` is adopted). Always
    available; `draft_status` is authoritative where the live path is on.
    """
    manifest = load_documents_manifest(wg)
    if not manifest:
        return with_freshness(
            wg,
            f"No draft lifecycle state recorded for {wg} — "
            f"{gather_suggestion(wg, purpose='to record it')}.",
        )
    rows = []
    for name in sorted(manifest):
        slug = manifest[name].get("state") or "unknown"
        if state and slug != state:
            continue
        expires = manifest[name].get("expires") or ""
        rows.append((name, _DRAFT_LIFECYCLE_LABELS.get(slug, slug), expires))
    if not rows:
        present = ", ".join(
            sorted({(rec.get("state") or "unknown") for rec in manifest.values()})
        )
        return with_freshness(
            wg, f"No drafts in state '{state}' for {wg}. States present: {present}."
        )
    name_w = max(len(n) for n, _, _ in rows)
    label_w = max(len(lab) for _, lab, _ in rows)
    lines = [
        f"{n.ljust(name_w)}  {lab.ljust(label_w)}  {e}".rstrip() for n, lab, e in rows
    ]
    body = (
        f"Draft lifecycle state for {wg} (name · state · expires), offline from "
        "the cache. This is the COARSE lifecycle only — active / expired / "
        "became-RFC / replaced / withdrawn. It does NOT include WG-process state "
        "(WG Last Call, IESG evaluation); for that use the live `draft_status`. "
        "Adoption is derivable from the name (`draft-ietf-<wg>-` is adopted).\n\n"
        + "\n".join(lines)
    )
    return with_freshness(wg, body)


#: Line caps for the verbatim artifact reads, so one call can't blow the
#: context window; both page via their start_line / read_file_section hint.
_DRAFT_MAX_LINES = 2000


_ISSUE_MAX_LINES = 3000


#: The bound that actually binds. A line cap is the wrong unit: 2000 lines of
#: draft text is ~88,000 characters, which overruns an MCP client's per-result
#: token limit, so the client truncates *again* — and its cut lands wherever it
#: lands, silently, after our own "continue with start_line=N" footer has been
#: chopped off the end. Two truncations disagreeing is how a caller ends up
#: reading half a document believing they read all of it. Bounding by
#: characters keeps a result under any plausible client limit, which is what
#: makes our own truncation notice the only one and therefore the true one.
MAX_WINDOW_CHARS = 40_000


def truncation_notice(start: int, end: int, total: int, extra: str = "") -> str:
    """The banner for a partial read.

    Deliberately not in the document's voice: the failure this exists to stop
    was a `#`-prefixed header line reading as part of the draft it introduced.
    It is emitted at both ends, because a client that truncates further eats
    the tail first.
    """
    shown = end - start + 1
    return (
        f"**PARTIAL READ — lines {start}–{end} of {total} "
        f"({shown * 100 // max(1, total)}% of the file).** "
        f"Continue with `start_line={end + 1}`{extra}."
    )


_LINE_CUT_MARK = " …[line truncated]"


def _split_lines(text: str) -> List[str]:
    """Lines of `text`, newline kept, split on newline only: `str.splitlines`
    also breaks on U+2028, form feed and the like, which can sit inside a
    table row."""
    pieces = text.split("\n")
    lines = [piece + "\n" for piece in pieces[:-1]]
    if pieces[-1]:
        lines.append(pieces[-1])
    return lines


def partial_notice(summary: str, hint: str) -> str:
    return (
        f"**PARTIAL RESULT — {summary}; the reply is capped at the "
        f"{MAX_WINDOW_CHARS:,}-character budget. {hint}**"
    )


def cap_text(text: str, hint: str, keep_last: bool = False) -> str:
    """`text` unchanged if it fits `MAX_WINDOW_CHARS` characters, else cut on
    a line boundary and stamped with a `PARTIAL RESULT` banner at both ends (a
    client that truncates further eats the tail first). The reply, banners
    included, stays within the budget. `hint` names the call that narrows the
    result. `keep_last` keeps the end of the text rather than the start; a
    single line over the budget is cut and marked.
    """
    if len(text) <= MAX_WINDOW_CHARS:
        return text
    lines = _split_lines(text)
    first_or_last = "last" if keep_last else "first"
    # Sized for the largest figures it can carry, so the real one is shorter.
    reserve = 2 * len(
        partial_notice(
            f"the {first_or_last} {len(lines):,} of {len(lines):,} lines "
            f"({len(text):,} of {len(text):,} characters)",
            hint,
        )
    )
    kept: List[str] = []
    budget = MAX_WINDOW_CHARS - reserve - 4
    for line in reversed(lines) if keep_last else lines:
        if len(line) > budget:
            if not kept:
                cut = max(0, budget - len(_LINE_CUT_MARK))
                kept.append(line[:cut].rstrip("\n") + _LINE_CUT_MARK + "\n")
            break
        kept.append(line)
        budget -= len(line)
    if keep_last:
        kept.reverse()
    shown = sum(len(line) for line in kept)
    notice = partial_notice(
        f"the {first_or_last} {len(kept):,} of {len(lines):,} lines "
        f"({shown:,} of {len(text):,} characters)",
        hint,
    )
    return f"{notice}\n\n{''.join(kept).rstrip()}\n\n{notice}"


def _glob_escape(prefix: str) -> str:
    """`prefix` as literal text in a path glob. `%` becomes `?`, because a
    pattern containing it is refused."""
    return re.sub(r"([*?\[])", r"[\1]", prefix).replace("%", "?")


def fitting_globs(
    items: List[Tuple[str, int]], budget: int = MAX_WINDOW_CHARS - 2000
) -> List[Tuple[str, int, int]]:
    """`(glob, count, size)` groups of `(path, size)` items, each a path-prefix
    glob whose items total at most `budget` (a lone item over it is its own
    group), shortest prefixes first. These are the narrowing calls a banner
    can name that will themselves fit; the default leaves room for the banner
    and headings."""
    out: List[Tuple[str, int, int]] = []

    def split(group: List[Tuple[str, int]], depth: int) -> None:
        size = sum(item[1] for item in group)
        if size <= budget or len(group) == 1:
            prefix = group[0][0][:depth]
            exact = len(group) == 1 and len(group[0][0]) == depth
            glob = _glob_escape(prefix) + ("" if exact else "*")
            out.append((glob, len(group), size))
            return
        buckets: Dict[str, List[Tuple[str, int]]] = {}
        for item in group:
            buckets.setdefault(item[0][depth : depth + 1], []).append(item)
        for key in sorted(buckets):
            members = buckets[key]
            if key == "":  # paths that end here
                for item in members:
                    out.append((_glob_escape(item[0]), 1, item[1]))
            else:
                split(members, depth + 1)

    if items:
        start = len(os.path.commonprefix([path for path, _size in items]))
        split(sorted(items), start)
    return out


def _read_file_window(
    path: str,
    start_line: int,
    max_lines: int,
    complete_at: Optional[int] = None,
    section_hint: str = "",
    footer: str = "",
) -> str:
    """Return a bounded, header-stamped line window of `path`, banner-stamped
    at both ends when it is partial. `footer` follows the lines, inside the
    closing banner and the character budget.

    Bounded by `max_lines` *and* `MAX_WINDOW_CHARS`, whichever binds first;
    the banner reports the cut that actually happened, so it never promises
    lines the caller did not get.

    `complete_at` is the line at which the caller's request is satisfied — the
    end of the file for a page read, the end of the section for a section
    read. Without it a fully-delivered section would be stamped "partial"
    merely because the *document* continues, which is the same
    read-it-as-content confusion this banner exists to end.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return f"Could not read `{os.path.basename(path)}`."
    total = len(lines)
    start = max(1, start_line)
    if start > total:
        return (
            f"# {os.path.basename(path)} ({total} lines)\n\n"
            f"_(start_line={start_line} is past the end — the file has "
            f"{total} lines.)_\n"
        )
    satisfied = min(total, complete_at if complete_at is not None else total)
    end = min(total, start - 1 + max(1, max_lines))
    body: List[str] = []
    budget = MAX_WINDOW_CHARS - len(footer)
    for offset, line in enumerate(lines[start - 1 : end]):
        if budget - len(line) < 0:
            if body:
                end = start + offset - 1
                break
            # One line longer than the whole budget: a pasted base64 blob or
            # log dump, which `get_issue` does see. Emitting it whole to avoid
            # an empty result would put the character bound back where it
            # started, so it is cut instead — and saying so matters, because a
            # silently shortened line is a misquote.
            body.append(line[:budget].rstrip("\n") + " …[line truncated]\n")
            end = start + offset
            break
        body.append(line)
        budget -= len(line)
    header = f"# {os.path.basename(path)} (lines {start}–{end} of {total})\n\n"
    if end >= satisfied:
        return header + "".join(body) + footer
    notice = truncation_notice(start, end, total, section_hint)
    return f"{notice}\n\n{header}" + "".join(body) + footer + f"\n{notice}\n"


#: A section heading at column 0: `1.  Introduction`, `3.1.  Overview`,
#: `Appendix B.  Rationale`, `B.5.  ...`.
#:
#: A bare single letter must carry the `Appendix` / `Annex` word. Without that
#: the branch matches the initial in a column-0 running footer — `R. Perlman,
#: et. al.  Expires: 17 May 2001` becomes "Appendix R". `B.1` is unambiguous
#: and stands alone.
_DRAFT_HEADING_RE = re.compile(
    r"^(?:(?P<word>Appendix|Annex)\s+)?"
    r"(?P<label>[0-9]+(?:\.[0-9]+)*|[A-Z]\.[0-9]+(?:\.[0-9]+)*|[A-Z])\."
    r"\s+(?P<title>\S.*?)\s*$"
)

#: A run of dots is a table-of-contents leader, never a section title.
_TOC_LEADER_RE = re.compile(r"\.{4,}")


def _draft_headings(lines: List[str]) -> List[Tuple[str, str, int]]:
    """`(label, title, line_number)` for each section heading, in document
    order. Reader-side: parsed from the cached text on every call, so this
    needs no re-gather and works on every corpus already on disk.

    Column 0 alone is not enough to identify a heading, which an earlier
    version assumed. Two things also live at column 0 and match the shape:

    * a **table of contents** in the older non-xml2rfc layout, where entries
      are unindented (`1.  Introduction......4`); and
    * **numbered pseudocode**, common in CFRG drafts (`1.  L =
      length(messages)`), sometimes blank-line separated like a heading.

    Either produces duplicate labels, and a duplicate is how `section="1"`
    comes to return the table of contents instead of the introduction — a
    wrong answer delivered silently, which is the failure this tool exists to
    end. So a heading must also be surrounded by blank lines and carry no dot
    leader. Across the 2,389 cached drafts that takes drafts with duplicated
    labels from 38 to 10; the cost is 9 of 2,247 drafts with a table of
    contents losing an entry from their outline, which is recoverable — a
    missing row answers "no section X" and shows what is there.
    """
    out: List[Tuple[str, str, int]] = []
    for index, line in enumerate(lines):
        match = _DRAFT_HEADING_RE.match(line.rstrip("\n"))
        if match is None:
            continue
        label = match.group("label")
        if len(label) == 1 and label.isalpha() and not match.group("word"):
            continue
        if _TOC_LEADER_RE.search(match.group("title")):
            continue
        if index and lines[index - 1].strip():
            continue
        if index + 1 < len(lines) and lines[index + 1].strip():
            continue
        out.append((label, match.group("title"), index + 1))
    return out


def _is_descendant(label: str, parent: str) -> bool:
    return label == parent or label.startswith(parent + ".")


def _section_span(
    headings: List[Tuple[str, str, int]], label: str, total: int
) -> Optional[Tuple[int, int]]:
    """The `(first_line, last_line)` of `label` and everything beneath it.

    A parent takes its descendants, matching `get_rfc_section`: asking for §7
    of a document whose content is in §7.1 and §7.2 should not return a
    heading and nothing else.

    Only the **first contiguous run** of descendants counts. `_draft_headings`
    filters out most false positives but cannot catch blank-line-separated
    pseudocode that reuses a low number, and spanning from the first match to
    the last would then stretch §1 from the introduction to somewhere near the
    end of the document — returning most of the draft under the name of one
    section. Stopping at the first heading that is *not* a descendant bounds
    the damage to what a correct parse would have returned anyway.
    """
    indices = [i for i, h in enumerate(headings) if _is_descendant(h[0], label)]
    if not indices:
        return None
    run_end = indices[0]
    for index in indices[1:]:
        if index != run_end + 1:
            break
        run_end = index
    start = headings[indices[0]][2]
    after = headings[run_end + 1][2] if run_end + 1 < len(headings) else None
    return (start, (after - 1) if after is not None else total)


def _render_draft_outline(
    fname: str, headings: List[Tuple[str, str, int]], total: int
) -> str:
    rows = []
    for index, (label, title, line) in enumerate(headings):
        nxt = headings[index + 1][2] if index + 1 < len(headings) else total + 1
        rows.append(f"| {label} | {title} | {line} | {nxt - line:,} |")
    return "\n".join(
        [
            f"# {fname} — {total:,} lines, {len(headings)} sections",
            "",
            "| Section | Title | Line | Lines |",
            "|---|---|---|---|",
            *rows,
            "",
            '_Read one with `get_draft(name, section="4.2")` — a parent label '
            "takes everything beneath it. `start_line=1` reads the document "
            'from the top instead, in pages; `section="authors"` lists the '
            "authors._",
        ]
    )


def _draft_by_section(path: str, section: Optional[str], max_lines: int) -> str:
    """The outline, or one section of it. Split out from `tool_get_draft` so
    the mode selection there stays a three-way choice rather than a chain."""
    fname = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return f"Could not read `{fname}`."
    headings = _draft_headings(lines)
    if not headings:
        # Some very old drafts carry no column-0 headings at all. Falling back
        # to the window keeps the tool useful rather than reporting an empty
        # outline that reads as "this draft has no sections".
        return (
            f"_No parseable section headings in `{fname}` — reading from the "
            "top instead._\n\n" + _read_file_window(path, 1, max_lines)
        )
    if section is None:
        return _render_draft_outline(fname, headings, len(lines))
    label = normalise_section(section)
    span = _section_span(headings, label, len(lines)) if label else None
    if span is None:
        missing = (
            f"'{section}' is not a section label"
            if label is None
            else (f"`{fname}` has no section {label}")
        )
        return f"{missing}.\n\n" + _render_draft_outline(fname, headings, len(lines))
    start, end = span
    return _read_file_window(
        path,
        start,
        min(end - start + 1, max_lines),
        complete_at=end,
        section_hint=" to finish this section",
    )


#: `section` values that ask for the authors, not for a numbered section.
_AUTHOR_SECTION_RE = re.compile(r"author(?:s'|'s|s)?(?: address(?:es)?)?")


def _fetch_hint(name: str) -> str:
    """How to get an uncached draft: gather the group its name gives it to."""
    parts = normalize_draft_name(name).split("-")
    if len(parts) < 4 or parts[1] not in ("ietf", "irtf"):
        return "Gather a corpus that tracks it (`draft=` names it)"
    # An acronym can itself be hyphenated, so prefer the longest known one.
    known = {g["acronym"] for g in group_mirror.load_groups() or []}
    prefixes = ("-".join(parts[2:end]) for end in range(len(parts) - 1, 2, -1))
    group = next((p for p in prefixes if p in known), parts[2])
    return (
        "The owning WG must be gathered — "
        f"{gather_suggestion(group, purpose='to fetch it')}"
    )


def tool_get_draft(
    name: str,
    section: Optional[str] = None,
    start_line: Optional[int] = None,
    max_lines: int = _DRAFT_MAX_LINES,
) -> str:
    """The cached copy of draft `name` (its newest revision there): its outline,
    one section of it, or a verbatim line window. The owning WG's corpus is
    preferred; another corpus's copy is used only when the owner has none.
    `section="authors"` gives the parsed Authors' Addresses instead."""
    name = (name or "").strip()
    if not name:
        return (
            "Provide a draft name, e.g. `draft-ietf-httpbis-resumable-upload` "
            "(the version suffix is optional)."
        )
    capped = min(max_lines, _DRAFT_MAX_LINES)
    wanted = (section or "").strip().lower().replace("’", "'")
    authors = _AUTHOR_SECTION_RE.fullmatch(wanted) is not None

    def _render(path: str) -> str:
        if authors:
            return _render_authors(normalize_draft_name(name), path)
        if start_line is not None:
            return _read_file_window(path, start_line, capped)
        return _draft_by_section(path, section, capped)

    return _read_newest_draft(
        name,
        _render,
        f"No cached draft matching '{name}'. {_fetch_hint(name)}, or call "
        "`list_corpora` to see what is available.",
    )


_ISSUE_NUMBER_RE = re.compile(r"[0-9]+")
#: `owner/repo`, or the slug the digests and `list_files` show
#: (`owner-repo`); a bare slug may not be only dots, since it is a directory name.
_REPO_RE = re.compile(r"[\w-]+/[\w.-]+|(?!\.+$)[\w.-]+", re.ASCII)


def _issue_ref_error(number: str, repo: str) -> Optional[str]:
    """Both become path components under `issues/` and `pulls/`."""
    if _ISSUE_NUMBER_RE.fullmatch(number) is None:
        return f"'{number}' is not an issue or PR number."
    if repo and _REPO_RE.fullmatch(repo) is None:
        return f"'{repo}' is not an owner/repo name."
    return None


def resolve_issue_file(cache: str, number: str, repo: str) -> Tuple[Optional[str], str]:
    """`_lookup_issue_file` behind a check that `number` and `repo` are what
    they claim to be, since they are joined into a path."""
    bad_ref = _issue_ref_error(number, repo)
    if bad_ref:
        return None, bad_ref
    return _lookup_issue_file(cache, number, repo)


def _lookup_issue_file(cache: str, number: str, repo: str) -> Tuple[Optional[str], str]:
    """Resolve a per-issue *or* per-PR file by number, within `repo` if given
    else searched across every gathered repo. Returns (path, note); path is
    None with an actionable note on a miss or an ambiguous number.

    Both trees are searched because GitHub numbers issues and pull requests
    in one sequence: a caller citing "#34" has no way to know which it is,
    and within a repo only one of the two can exist. Ambiguity is still
    possible ACROSS repos, and is reported the same way as before."""
    if repo:
        for path in (issue_path(cache, repo, number), pull_path(cache, repo, number)):
            if os.path.isfile(path):
                return path, ""
        return None, (
            f"No gathered issue or PR #{number} for repo '{repo}' in this corpus."
        )
    matches: List[Tuple[str, str]] = []
    roots = [issues_dir(cache), pulls_dir(cache)]
    if not any(os.path.isdir(root) for root in roots):
        return None, "This corpus has no gathered GitHub issues or pull requests."
    for root in roots:
        if not os.path.isdir(root):
            continue
        matches += [
            (slug, os.path.join(root, slug, f"{number}.md"))
            for slug in sorted(os.listdir(root))
            if os.path.isfile(os.path.join(root, slug, f"{number}.md"))
        ]
    if not matches:
        return None, f"No gathered issue or PR #{number} in any repo of this corpus."
    if len(matches) > 1:
        repos = ", ".join(slug for slug, _ in matches)
        return None, (
            f"#{number} exists in several gathered repos ({repos}); "
            "pass `repo` (owner/repo) to choose one."
        )
    return matches[0][1], ""


@requires_corpus
def tool_get_issue(
    wg: str,
    number: LooseParam,
    repo: str = "",
    start_line: int = 1,
    max_lines: int = _ISSUE_MAX_LINES,
) -> str:
    """Verbatim text of one GitHub issue OR pull request — opening
    description and comment / review thread — from a corpus, by number,
    as a bounded line window.

    GitHub numbers issues and PRs in one sequence, so pass the number you
    have and this resolves whichever it is; a PR additionally carries its
    merge disposition (merged by whom, into which commit), the issues it
    closes, and its review verdicts.

    Use this to quote the ACTUAL text for a citation rather than a
    search snippet. Pass `repo` (owner/repo) to disambiguate when the
    corpus tracks several repos and the number is ambiguous. Page a long
    record with `start_line` (the truncation footer says where to resume).

    The first page ends with **Cited in**: the threads, issues and PRs that
    cite this item, by URL or by a `#N` that can only mean it
    (`find_citations(corpus, "owner/repo#N")` gives each one's context).
    """
    cache = corpus_files_dir(wg)
    path, note = resolve_issue_file(cache, str(number), repo)
    if path is None:
        return with_freshness(wg, note)
    cited = _cited_in(wg, cache, path) if start_line <= 1 else ""
    return with_freshness(
        wg,
        _read_file_window(
            path, start_line, min(max_lines, _ISSUE_MAX_LINES), footer=cited
        ),
    )


#: Citing files `get_issue` lists before deferring to `find_citations`.
_CITED_IN_FILES = 10

_CITED_BULLET_RE = re.compile(r"^- `(?P<file>[^`]+)` (?P<where>\[[^\]]+\])")


def _cited_in(wg: str, cache: str, path: str) -> str:
    """The **Cited in** block for an issue / PR file, newest threads first,
    from `digests/item_citations.md`; "" when nothing cites it."""
    stem = os.path.splitext(os.path.basename(path))[0]
    try:
        with open(path, encoding="utf-8") as fh:
            header = parse_item_header(itertools.islice(fh, HEADER_LINES))
        with open(digest_path(cache, ITEM_CITATIONS_DIGEST), encoding="utf-8") as fh:
            digest = fh.read()
    except OSError:
        return ""
    if header is None or not stem.isdigit():
        return ""
    section = read_item_section(digest, header.repo, int(stem))
    if section is None:
        return ""
    by_file: Dict[str, List[str]] = {}
    for bullet in section.bullets:
        match = _CITED_BULLET_RE.match(bullet)
        if match:
            by_file.setdefault(match.group("file"), []).append(match.group("where"))
    threads = sorted((f for f in by_file if f.startswith("threads/")), reverse=True)
    ordered = threads + sorted(f for f in by_file if not f.startswith("threads/"))
    pointer = f'`find_citations("{wg}", "{section.ref}")`'
    lines = [
        "",
        "## Cited in",
        "",
        f"_{len(section.bullets)} citation(s) from {len(by_file)} file(s); "
        f"{pointer} gives each one's context. `{SUBJECT_MARK}`: the thread is "
        "about this item._",
        "",
    ]
    lines += [f"- `{f}` {', '.join(by_file[f])}" for f in ordered[:_CITED_IN_FILES]]
    if len(ordered) > _CITED_IN_FILES:
        lines.append(f"- … and {len(ordered) - _CITED_IN_FILES} more")
    return "\n".join(lines) + "\n"


#: What to call the per-stream state line, keyed by the doc's stream.
_STREAM_STATE_LABELS = {"ietf": "WG state", "irtf": "RG state"}

#: RFC Editor states that mean publication is held up, with what each says
#: about why. `Blocked` takes its reason from the history instead.
_QUEUE_HOLDS = {
    "Blocked": None,
    "REF": "holding for a normative reference",
    "MISSREF": "awaiting a missing normative reference",
    "TI": "publication tooling issue",
}

#: The day Datatracker rewrote queue states in bulk (`MISSREF` to `Blocked`,
#: `EDIT` to `In Progress`, …), so a change dated then may be only a new label.
_QUEUE_CONVERSION = "2026-05-20"

#: Human label per agenda-eligibility signal (`live_lookup.DraftStatus`).
_ELIGIBILITY_LABELS = {
    "in-wg": "in the WG — agenda-eligible",
    "in-iesg": "past the WG (IESG processing)",
    "in-rfc-queue": "past the group (with the RFC Editor)",
    "published": "published as an RFC",
    "dead": "expired or replaced",
    "unknown": "unknown",
}


def _hold_start(changes: List["StateChange"]) -> str:
    """When the unbroken run of hold states ending `changes` began. A row that
    names no earlier state is a fresh entry into the queue, ending the run."""
    start = changes[-1].date
    for change in reversed(changes):
        if change.state not in _QUEUE_HOLDS:
            break
        start = change.date
        if change.previous is None:
            break
    return start


def _rfc_editor_line(status: "DraftStatus", history: "StateHistory") -> Optional[str]:
    """The queue line, for a draft that is (or should be) with the RFC Editor."""
    state = status.rfc_editor_state
    if not state:
        queued = status.iesg_state == "RFC Ed Queue"
        if queued or status.stream_state_slug == "rfc-edit":
            return "- **RFC Editor state:** not reported by Datatracker"
        return None
    line = f"- **RFC Editor state:** {state}"
    dated = [c for c in history.changes if c.track == "RFC Editor"]
    latest = dated[-1] if dated and dated[-1].state == state else None
    # A date is only a start if no older row went unread.
    since = latest is not None and history.complete
    if state in _QUEUE_HOLDS:
        line += " (on hold"
        if since:
            line += f" since {_hold_start(dated)}"
        reason = latest.reason if latest else None
        reason = reason or _QUEUE_HOLDS[state]
        line += f"; reason: {reason})" if reason else ")"
    elif since and dated[-1].date != _QUEUE_CONVERSION:
        line += f", since {dated[-1].date}"
    if dated and history.complete:
        line += f"; first entered the queue {dated[0].date}"
    return line


def _history_lines(history: "StateHistory") -> List[str]:
    """The history section: one line per date, oldest first."""
    lines = ["", "## History (state changes, oldest first)", ""]
    for date, day in itertools.groupby(history.changes, key=lambda c: c.date):
        tracks: Dict[str, List[str]] = {}
        for change in day:
            reason = f" ({change.reason})" if change.reason else ""
            tracks.setdefault(change.track or "", []).append(change.state + reason)
        parts = [
            (f"{track}: " if track else "") + " → ".join(states)
            for track, states in tracks.items()
        ]
        lines.append(f"- {date} — {'; '.join(parts)}")
    if not history.complete:
        lines.append(
            "_Datatracker could not return the full history, so entries may be "
            "missing and a missing date says nothing. Try again shortly._"
        )
    elif not history.changes:
        lines.append("_No WG/stream, IESG or RFC Editor state changes recorded._")
    if any(
        c.track == "RFC Editor" and c.date == _QUEUE_CONVERSION for c in history.changes
    ):
        lines.append(
            f"_Datatracker converted its RFC Editor states on {_QUEUE_CONVERSION}, "
            "so a change on that date may be only a new label for an older state._"
        )
    return lines


def tool_draft_status(name: str) -> str:
    """**First call for where an IETF draft actually stands** — prefer
    it to web search for any "what state is draft-… in / how far along is
    it / is it in WGLC, IESG, or published" question. One draft's current
    status, **live** from Datatracker, with a derived eligibility signal.

    Returns the revision, the draft state (Active / Expired / Replaced /
    RFC), the **WG state** — the stream state the WG itself drives (`WG
    Document`, `In WG Last Call`, `WG Consensus: Waiting for Write-Up`,
    `Submitted to IESG for Publication`, …), which is where WGLC shows up
    — the IESG state (`I-D Exists`, `AD Evaluation`, `IESG Evaluation`,
    `RFC Ed Queue`, …), the expiry date, the intended status, and the RFC
    number if published — plus a derived signal: **in-wg** (still in WG
    hands), **in-iesg** (past the WG, in IESG processing),
    **in-rfc-queue** (another stream's draft, with the RFC Editor),
    **published**, or **dead** (expired or replaced). A draft in WGLC is still `I-D
    Exists` on the IESG side, so read the WG state line for where it sits
    in the WG's own process. The gather cache's curated active-draft list
    can lag the real state by days, so reach here when the *current*
    standing matters (deciding an agenda is the obvious case).

    **Also answers "how long has it been waiting" and "why is it stuck
    in the RFC Editor queue".** A queued draft gets its RFC Editor state,
    with whether it is on hold, since when and why (a stream hold, a
    reference not yet received, …), and every draft gets a dated history of
    its WG/stream, IESG and RFC Editor states.

    Live (short TTL + freshness stamp; it reaches the network).

    Args:
        name: The draft name (`draft-ietf-httpbis-resumable-upload`);
            the version suffix is optional.
    """
    # Imports `live_lookup` lazily; registered only behind the gather gate.
    from .. import live_lookup  # noqa: PLC0415

    name = (name or "").strip()
    if not name:
        return (
            "Provide a draft name, e.g. `draft-ietf-httpbis-resumable-upload` "
            "(the version suffix is optional)."
        )

    try:
        status, fetched = live_lookup.fetch_draft_status(name)
    except live_lookup.LiveUnavailable as err:
        return live_lookup.unreachable_note(
            f"`{normalize_draft_name(name)}`", err.tried_at
        )
    if status is None:
        canonical = normalize_draft_name(name)
        return (
            f"Datatracker has no document named `{canonical}`. Check the "
            "`draft-...` stem (version optional).\n\n" + live_lookup.age_stamp(fetched)
        )

    label = _ELIGIBILITY_LABELS.get(status.eligibility, status.eligibility)
    history = live_lookup.fetch_state_history(
        status.name, published=status.eligibility == "published"
    )
    rfc_number = status.rfc_number or history.rfc_number
    lines = [f"# {status.name}\n"]
    if status.rev:
        lines.append(f"- **Revision:** -{status.rev}")
    if status.draft_state:
        lines.append(f"- **Draft state:** {status.draft_state}")
    if status.stream_state:
        stream_label = _STREAM_STATE_LABELS.get(status.stream or "", "Stream state")
        lines.append(f"- **{stream_label}:** {status.stream_state}")
    if status.iesg_state:
        lines.append(f"- **IESG state:** {status.iesg_state}")
    editor_line = _rfc_editor_line(status, history)
    if editor_line:
        lines.append(editor_line)
    if rfc_number:
        lines.append(f"- **RFC:** {rfc_number}")
    if status.intended_status:
        lines.append(f"- **Intended status:** {status.intended_status}")
    if status.expires:
        lines.append(f"- **Expires:** {status.expires[:10]}")
    lines.append(f"- **Agenda eligibility:** {label}")
    if status.note:
        lines.append(f"\n> {status.note}")
    lines.extend(_history_lines(history))
    lines.append("")
    lines.append(live_lookup.age_stamp(min(fetched, history.fetched)))
    return "\n".join(lines)


def register(server: "MCPServer") -> None:
    register_tool(server, "list_drafts", tool_list_drafts, offline_read("List drafts"))

    @server.tool(**offline_read("Read draft"))
    async def get_draft(
        name: str,
        section: Optional[LooseStr] = None,
        start_line: Optional[int] = None,
        max_lines: int = 2000,
    ) -> str:
        """Verbatim text of a cached Internet-Draft by name (its newest cached
        revision). The owning WG's corpus is preferred even if another gathered
        corpus caches a newer revision; other corpora are consulted only when
        the owner has none.

        Use this to quote a draft's ACTUAL wording — to ground a review, a
        citation, or a contribution in primary text rather than a search
        snippet. The owning WG must be gathered.

        **`section="authors"`** gives the authors and editors, each with role,
        organisation and the email the draft itself lists, to reach a draft's
        owners. A chair may have a better working address from mail.

        For the text there are three modes, and the first is the one to reach
        for:

        - **No arguments but `name`** — the draft's outline: every section
          with its title, start line, and length. A draft is typically 2,000
          to 4,000 lines, far past what one result can carry, so start here
          and read what you need.
        - **`section="4.2"`** — that section, in full. Pass it as a string:
          `"4.2"`, `"§4.2"`, `"Section 4.2"` and `"Appendix B"` all work, and
          a parent label takes everything beneath it (`section="4"` gives §4,
          §4.1, §4.2…). A JSON number is tolerated, but it drops trailing
          zeros (`4.10` arrives as `4.1`), so the reply carries a note when a
          non-integer number is received.
        - **`start_line=1`** — the document from the top, in pages, for when
          you genuinely want to read it end to end.

        **A partial result says so, at both ends, in a banner that is not part
        of the document** (`PARTIAL READ — lines 1–412 of 3920`). Reads are
        bounded by characters as well as lines so the result stays inside a
        client's limit and that banner is the only truncation in play — but
        check for it before treating what you got as the whole section.
        """
        return float_section_note(section) + await offload_tool(
            tool_get_draft, name, loose_str(section), start_line, max_lines
        )

    def _get_draft_sync(
        name: str,
        section: Optional[LooseStr] = None,
        start_line: Optional[int] = None,
        max_lines: int = 2000,
    ) -> str:
        return float_section_note(section) + tool_get_draft(
            name, loose_str(section), start_line, max_lines
        )

    get_draft._ietf_sync = _get_draft_sync  # pyrefly: ignore[missing-attribute]

    register_tool(
        server, "get_issue", tool_get_issue, offline_read("Read issue or pull request")
    )


def _review_rows(record: "ReviewRecord") -> List[str]:
    """The review table: one row per assignment, produced or not.

    An assignment that produced nothing has no revision and no result, so its
    row says which state it ended in instead — a directorate that returned
    nothing is a fact about the review coverage, not a blank to hide."""
    out = [
        "| Rev | Team | Type | Reviewer | Result | Date |",
        "|---|---|---|---|---|---|",
    ]
    for row in record.reviews:
        result = row.result or f"_{row.state}_"
        out.append(
            f"| {'-' + row.reviewed_rev if row.reviewed_rev else '—'} "
            f"| {row.team or '—'} | {(row.kind or '—').upper()} "
            f"| {row.reviewer} | {result} | {row.when or '—'} |"
        )
    return out


def _position_rows(record: "ReviewRecord") -> List[str]:
    """The ballot table, in the order positions were cast."""
    out = ["| Rev | Position | Balloter | Date |", "|---|---|---|---|"]
    for row in record.positions:
        position = f"**{row.position}**" if row.discuss else row.position
        out.append(
            f"| {'-' + row.rev if row.rev else '—'} | {position} "
            f"| {row.balloter} | {row.when or '—'} |"
        )
    return out


def _behind(current: Optional[int], newest: int) -> str:
    """`-07 (1 revision behind)` — the gap from the current revision."""
    label = f"-{newest:02d}"
    if current is None or current <= newest:
        return label
    gap = current - newest
    return f"{label} ({gap} revision{'' if gap == 1 else 's'} behind)"


def _spread(revs: List[int], current: Optional[int]) -> str:
    """How a set of positions distributes across revisions, newest first.

    Reported per revision rather than as a single newest: a ballot where one
    AD has re-balloted on the current text and four have not is a different
    thing from four positions on the current text, and a max hides that.
    """
    counts: Dict[int, int] = {}
    for rev in revs:
        counts[rev] = counts.get(rev, 0) + 1
    return ", ".join(
        f"{counts[rev]} against {_behind(current, rev)}"
        for rev in sorted(counts, reverse=True)
    )


def _coverage_verdict(record: "ReviewRecord") -> List[str]:
    """The lines the whole tool exists for: whether anything has examined the
    text now in front of the reader — reported per half.

    The two halves are stated separately because they answer different
    questions and routinely disagree: on a document at the IESG the reviews
    can be two revisions behind while a single AD has re-balloted on the
    current text. A combined "newest input" would report that document as
    reviewed. Mechanical throughout — it counts revisions, and says nothing
    about whether the gap matters. That judgement is the reader's.
    """
    rev_text = record.rev or ""
    current = int(rev_text) if rev_text.isdigit() else None
    label = f"-{record.rev}" if record.rev else "the current revision"
    completed = [row for row in record.reviews if row.produced_review]
    unproductive = len(record.reviews) - len(completed)
    review_revs = [int(row.reviewed_rev) for row in completed if row.reviewed_rev]
    # A Recuse names a revision without being a look at it — see
    # `PositionRow.examined`.
    position_revs = [
        int(row.rev) for row in record.positions if row.rev and row.examined
    ]

    lines: List[str] = []
    if record.unavailable:
        # The verdict is a claim of absence, and these rows are unknown rather
        # than absent. Say so instead of rendering a confident "nobody has
        # looked at this" out of a Datatracker outage.
        halves = " and ".join(record.unavailable)
        return [
            f"**Datatracker did not answer for the {halves} — this record is "
            "incomplete.** What follows is only what came back; do not read "
            "it as what exists. Retry before concluding anything."
        ]
    seen = review_revs + position_revs
    # The headline is about a *gap* between what was examined and what is now
    # posted, so it needs something to have been examined. On a draft that has
    # never been reviewed there is no "since" and no earlier revision to diff,
    # and firing here reads as "reviewed, then moved on" — the opposite of the
    # truth. The two lines below already say the true thing.
    if current is not None and seen and current not in seen:
        lines.append(
            f"**Nothing in this record has examined {label}.** Text added or "
            "rewritten since has been seen by no reviewer and no balloter; "
            "`get_draft` on both revisions shows what moved."
        )
        lines.append("")
    if review_revs:
        note = (
            f" ({unproductive} assignment{'' if unproductive == 1 else 's'} "
            "produced no review)"
            if unproductive
            else ""
        )
        lines.append(f"- **Reviews:** {_spread(review_revs, current)}{note}.")
    elif record.reviews:
        lines.append(
            f"- **Reviews:** none completed — {len(record.reviews)} assignment(s), "
            "none of which produced a review."
        )
    else:
        lines.append("- **Reviews:** none requested.")
    if position_revs:
        lines.append(f"- **Ballot:** {_spread(position_revs, current)}.")
    elif record.positions:
        lines.append(
            f"- **Ballot:** {len(record.positions)} position(s), none carrying "
            "the revision they were cast against."
        )
    else:
        lines.append("- **Ballot:** not opened.")
    return lines


def tool_review_record(name: str) -> str:
    """**Who has reviewed which revision of a draft** — every directorate
    review and IESG ballot position, each with the revision it was cast
    against, plus the current revision. **Live** from Datatracker.

    Call this before reviewing or commenting on a draft at WGLC, IETF Last
    Call, or on an IESG telechat. It answers the question the individual
    records cannot: *has anyone looked at the text actually in front of
    them?* A revision posted after the reviews were written is unreviewed
    text, and that reframes a review — a finding in unexamined text a week
    before a telechat is a different contribution from the same finding in
    text four reviewers cleared.

    Returns a verdict line first (whether anything has been cast against
    the current revision, and how many revisions behind the newest input
    is), then the reviews, then the ballot. **Assignments that produced no
    review are included** — rejected, or assigned and never completed —
    because a directorate that returned nothing is a fact about the
    coverage, and filtering to completed rows hides it.

    Two things this is the only way to get: Datatracker's ballot *page*
    does not show which revision a position was cast against, so scraping
    it cannot answer the question; and the review and ballot halves live
    at separate endpoints, which is a join that is easy to get wrong by
    hand (three reviews collapse into one, the -06 rows vanish).

    `draft_status` for where the draft sits in the process;
    `read_digest(kind="timeline", event_kind="ballot")` and the gathered
    `ballots/<draft>.md` for DISCUSS text and the WG's own record.

    Live (short TTL + freshness stamp; it reaches the network).

    Args:
        name: The draft name (`draft-ietf-httpbis-no-vary-search`);
            the version suffix is optional.
    """
    # Imports `live_lookup` lazily; registered only behind the gather gate. See
    # `live_lookup.reviews` for why the join happens here, not in the caller.
    from .. import live_lookup  # noqa: PLC0415

    name = (name or "").strip()
    if not name:
        return (
            "Provide a draft name, e.g. `draft-ietf-httpbis-no-vary-search` "
            "(the version suffix is optional)."
        )
    try:
        record, fetched = live_lookup.fetch_review_record(name)
    except live_lookup.LiveUnavailable as err:
        return live_lookup.unreachable_note(
            f"`{normalize_draft_name(name)}`", err.tried_at
        )
    if record is None:
        canonical = normalize_draft_name(name)
        return (
            f"Datatracker has no document named `{canonical}`. Check the "
            "`draft-...` stem (version optional).\n\n" + live_lookup.age_stamp(fetched)
        )

    rev = f"-{record.rev}" if record.rev else "unknown"
    when = f" ({record.rev_date})" if record.rev_date else ""
    lines = [f"# {record.name} — review record\n", f"**Current revision:** {rev}{when}"]
    lines.append("")
    lines += _coverage_verdict(record)
    if record.reviews:
        lines += ["", f"## Reviews ({len(record.reviews)})", ""]
        lines += _review_rows(record)
    elif "reviews" in record.unavailable:
        lines += ["", "## Reviews", "", "_Not retrieved: Datatracker did not answer._"]
    else:
        lines += ["", "## Reviews", "", "_No review has been requested._"]
    if record.positions:
        lines += ["", f"## Ballot ({len(record.positions)} positions)", ""]
        lines += _position_rows(record)
        if any(row.discuss for row in record.positions):
            # The DISCUSS text is long and is already gathered per draft; this
            # tool carries the shape of the ballot, not its bodies.
            lines.append(
                "\n_A DISCUSS holds publication. Its text is in the gathered "
                f"`ballots/{record.name}.md` — read that for the substance._"
            )
    elif "ballot" in record.unavailable:
        lines += ["", "## Ballot", "", "_Not retrieved: Datatracker did not answer._"]
    else:
        lines += ["", "## Ballot", "", "_No ballot has been opened._"]
    lines.append("")
    lines.append(live_lookup.age_stamp(fetched))
    return "\n".join(lines)


_GROUP_ACRONYM = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: `group__acronym` values Datatracker's API turns into NULL.
_NULL_GROUPS = frozenset({"none", "nil"})

#: The most rows one `posted_drafts` call renders.
_POSTED_MAX_LIMIT = 500


def _posted_range(
    since: str, until: str, today: datetime.date
) -> Union[Tuple[datetime.date, datetime.date], str]:
    """`(since, until)` from the caller's ISO dates, or the message refusing
    them. Absent bounds default to the `MAX_SPAN_DAYS` ending today."""
    from .. import live_lookup  # noqa: PLC0415

    span = datetime.timedelta(days=live_lookup.MAX_SPAN_DAYS)
    parsed: Dict[str, Optional[datetime.date]] = {}
    for label, raw in (("since", since), ("until", until)):
        raw = raw.strip()
        try:
            parsed[label] = datetime.date.fromisoformat(raw) if raw else None
        except ValueError:
            return f"`{label}` must be a date like `2026-11-30`, not `{raw}`."
    start, end = parsed["since"], parsed["until"]
    if start is not None and start > today:
        return (
            f"`since` ({start}) is after today in Datatracker's time zone "
            f"(US Pacific, where it is {today}), so nothing has been posted yet."
        )
    if end is None:
        tomorrow = today + datetime.timedelta(days=1)
        end = min(start + span, tomorrow) if start else tomorrow
    if start is None:
        start = end - span
    if start >= end:
        return (
            f"`since` ({start}) must be before `until` ({end}); `until` is "
            "exclusive, so one day is `since=2026-11-30, until=2026-12-01`."
        )
    if end - start > span:
        return (
            f"{start} to {end} is {(end - start).days} days; one call covers at "
            f"most {live_lookup.MAX_SPAN_DAYS}. Split the range into weeks."
        )
    return start, end


#: Links in an abstract, which `query` ignores: most abstracts carry the
#: boilerplate Datatracker and mail-archive URLs, so `http` would match them all.
_LINK = re.compile(r"\S+://\S+|mailto:\S+")


def _matches(row: "Submission", terms: List[str]) -> bool:
    """Every term starts a word: `ai` would otherwise match `domain` and
    `chain`, which is most of a week's postings."""
    text = _LINK.sub(" ", f"{row.name} {row.title} {row.abstract}").lower()
    return all(re.search(r"\b" + re.escape(term), text) for term in terms)


def tool_posted_drafts(  # noqa: PLR0913, PLR0917
    since: str = "",
    until: str = "",
    group: str = "",
    query: str = "",
    abstracts: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """**Which Internet-Draft revisions were posted in a date range**, across
    every group and individual submissions too. **Live** from Datatracker.

    Use this for "what drafts came out last week", "what's new on <topic>
    since the meeting", or to find drafts relevant to a topic *before*
    choosing a corpus to gather. It needs no gathered corpus. For one
    draft's state use `draft_status`. For a gathered group's drafts over
    their whole life use `list_drafts`.

    One row per posted revision (a draft posted twice appears twice): date,
    `name-rev`, the group it was submitted to (or `individual`), title and
    Datatracker link. Newest first.

    Dates are Datatracker's, which are US Pacific, and are the day the
    revision was *uploaded*. A revision that waited for approval is listed
    under its upload day, so a past week can gain rows later.

    A busy week posts several hundred revisions, so narrow the result:

    - `query`: words that must each start a word in the name, title or
      abstract (case-insensitive, so `ai` doesn't match `domain`).
      `query="httpbis"` also finds individual drafts named for the group,
      e.g. `draft-someone-httpbis-foo`.
    - `group`: only revisions submitted to that group (`httpbis`).
      Datatracker files most individual drafts under no group, so this
      leaves them out; use `query` to include them.
    - `abstracts=True` adds each abstract. Use it on a narrowed result.

    Live (short TTL + freshness stamp; it reaches the network).

    Args:
        since: First day to include, `YYYY-MM-DD` (US Pacific). Defaults to
            seven days before `until`.
        until: First day to *exclude*, `YYYY-MM-DD` (US Pacific). Defaults to
            seven days after `since`, or tomorrow, whichever is earlier, so
            with neither the result covers the last seven days including
            today. The range is at most seven days.
        group: A group acronym (`httpbis`). Optional.
        query: Words that must each start a word in the name, title or
            abstract. Optional.
        abstracts: Include each revision's abstract.
        limit: Rows to show (default 100, at most 500).
        offset: Rows to skip, to page past `limit`.
    """
    # Imports `live_lookup` lazily; registered only behind the gather gate.
    from .. import live_lookup  # noqa: PLC0415

    bounds = _posted_range(since or "", until or "", live_lookup.datatracker_today())
    if isinstance(bounds, str):
        return bounds
    start, end = bounds
    acronym = (group or "").strip().lower()
    if acronym and not _GROUP_ACRONYM.match(acronym):
        return f"`group` must be a group acronym such as `httpbis`, not `{group}`."
    if acronym in _NULL_GROUPS:
        # Datatracker reads these as NULL, which drops the individual drafts
        # filed under its `none` group and labels the result "posted to none".
        return (
            "`group` takes a real group acronym. For individual drafts, leave "
            "`group` out and narrow with `query`."
        )
    terms = (query or "").lower().split()
    limit = max(1, min(limit, _POSTED_MAX_LIMIT))
    offset = max(0, offset)

    try:
        result, fetched = live_lookup.fetch_posted_drafts(start, end, acronym or None)
    except live_lookup.LiveUnavailable as err:
        return live_lookup.unreachable_note(
            f"the drafts posted {start} to {end}", err.tried_at
        )
    rows = [row for row in result.rows if _matches(row, terms)]
    last_day = end - datetime.timedelta(days=1)
    scope = f" to {acronym}" if acronym else ""
    when = f"on {start}" if start == last_day else f"from {start} to {last_day}"
    lines = [f"# Draft revisions posted{scope} {when}\n"]
    count = f"**{len(rows)} revision{'s' if len(rows) != 1 else ''}**"
    if terms:
        count += f" matching `{' '.join(terms)}` (of {len(result.rows)} posted)"
    page = rows[offset : offset + limit]
    if page:
        count += f"; showing {offset + 1}–{offset + len(page)}"
    lines.append(count + ".")
    if result.truncated:
        lines.append(
            "\n> Datatracker returned more revisions than one call reads; this "
            "list is incomplete. Narrow the dates or add `group`."
        )
    lines.append("")
    for row in page:
        where = row.group or ("individual" if row.individual else "group unknown")
        lines.append(
            f"- {row.date} `{row.name}-{row.rev}` ({where}): {row.title} <{row.url}>"
        )
        if abstracts and row.abstract:
            lines.append(f"  > {row.abstract}")
    if not page and rows:
        lines.append(f"_No rows past offset {offset}._")
    if offset + limit < len(rows):
        lines.append(f"\n_More: re-call with `offset={offset + limit}`._")
    lines.append("")
    lines.append(live_lookup.age_stamp(fetched))
    return "\n".join(lines)


def register_live(server: "MCPServer") -> None:
    register_tool(server, "draft_status", tool_draft_status, live_read("Draft status"))
    register_tool(
        server, "review_record", tool_review_record, live_read("Review record")
    )
    register_tool(
        server, "posted_drafts", tool_posted_drafts, live_read("Posted drafts")
    )

"""Cross-reference archive-permalink URLs cited between messages.

Consumer pain point: a message routinely cites an *earlier message* by
its mail-archive URL — an appeal links the post being appealed, a split
thread links the message it forked from, a reply footnotes the message
it answers. When that target is itself gathered (same corpus, often the
same thread cluster under an earlier subject), the content is already in
the corpus — but from a bare URL the consumer has no cheap way to see
that, and ends up either skipping it or wrongly concluding it "isn't in
the corpus". `get_by_url` resolves a single URL on demand; this module
builds the *graph* so the reverse direction ("who cites this message?")
and the cross-corpus references are visible at a glance.

This is the message-level analogue of `citations.py` (which does the
same for `draft-…` references). It scans the per-thread and per-issue
markdown files for `mailarchive.ietf.org/arch/msg/…` and
`www.w3.org/mid/…` URLs, resolves each against the `_Archived-At:_`
permalinks stamped on the gathered messages, and renders
`digests/message_citations.md`, consumed by the `find_message_citations`
MCP tool.

Detection rules:

- Two list-archive flavours: IETF mailarchive (an opaque token) and the
  W3C `mid` redirector (an RFC 5322 Message-ID). Both appear as
  `_Archived-At:_` lines *and* inline in bodies.
- Matching tolerates trailing slash / scheme / `www.`, and a body citing
  the other form from the one a list stamps still finds the message
  (`formats.archive_urls`), as `get_by_url` does.
- Skip quoted blocks (`> ` prefix) and each message's own
  `_Archived-At:_` line, so a message neither cites itself nor
  double-counts a URL it merely quoted.
- Dedupe per (file, chunk_idx, url): one message linking the same
  target three times is one citation.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ...atomicio import atomic_open
from ...log import LogLevel, Verbosity, log
from ...paths import (
    digest_path,
    iter_thread_issue_md_files,
    remove_stale_digest,
    threads_dir,
)
from ...formats.archive_urls import ArchiveUrlBridge
from ...formats.mail_threads import THREAD_MSG_HEADER_RE
from ...formats.thread_provenance import (
    CitationEdge,
    opening_citations,
    opens_with_reply,
)

# Archive permalinks, as they appear both on `_Archived-At:_` lines (the
# resolver index) and inline in bodies (the citations we scan). Trailing
# sentence / footnote punctuation is trimmed by `_trim_url`.
_ARCHIVE_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:mailarchive\.ietf\.org/arch/msg|w3\.org/mid)/\S+",
    re.IGNORECASE,
)

# Per-thread / per-issue section header — `### [N] DATE — Sender`.
_SECTION_RE = re.compile(r"^### \[(\d+)\]", re.MULTILINE)
_ARCHIVED_AT_RE = re.compile(r"^_Archived-At:_\s*(\S+)", re.MULTILINE)
_SUBJECT_RE = re.compile(r"^_Subject:_\s*(.+?)\s*$", re.MULTILINE)
# Mailarchive list shortname: `/arch/msg/<list>/<token>`.
_LIST_FROM_URL_RE = re.compile(r"/arch/msg/([^/]+)/", re.IGNORECASE)


@dataclass
class MessageRef:
    """A gathered message — the resolution target of an archive URL."""

    file: str  # path relative to the WG cache root
    chunk_idx: int  # message-section number (1-based)
    sender: str
    date: str
    subject: str


@dataclass
class MessageCitation:
    """One archive-URL reference found in a message body."""

    src_file: str
    src_chunk_idx: int
    url: str  # canonicalised
    context: str  # ~120-char excerpt around the match, single line
    target: Optional[MessageRef]  # None → external / not gathered here


def _trim_url(url: str) -> str:
    """Strip trailing punctuation / brackets a sentence wraps a URL in."""
    return url.strip().strip("<>").rstrip(").,;'\"’”]")


def canonical_archive_url(url: str) -> str:
    """Within-scheme canonical key for matching a cited URL to a stored
    `Archived-At:` permalink.

    Normalises scheme (→ https), a leading `www.`, a trailing slash, and
    drops a `#fragment`. Host is lowercased; the *path* is left as-is
    because a `w3.org/mid` Message-ID is case-sensitive. Mirrors the
    tolerance of `find_chunks_by_url`; `_resolve` bridges the two forms.
    """
    text = _trim_url(url).split("#", 1)[0]
    match = re.match(r"^(https?)://([^/]+)(.*)$", text, re.IGNORECASE)
    if not match:
        return text
    host = match.group(2).lower()
    if host.startswith("www."):
        host = host[4:]
    path = match.group(3).rstrip("/")
    return f"https://{host}{path}"


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _strip_for_scan(text: str) -> str:
    """Drop quoted lines and `_Archived-At:_` lines before scanning.

    Quoted content (`> …`) would double-count a forwarded link; a
    message's own `_Archived-At:_` line would make it cite itself.
    Section headers are left intact so offset→chunk mapping still works.
    """
    out = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(">"):
            out.append("")
            continue
        if stripped.startswith("_Archived-At:_"):
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


def _message_bounds(
    text: str, sections: List["re.Match[str]"], offset: int
) -> Tuple[int, int]:
    """Span of the message body `offset` falls in: from the end of its
    `### [N]` header line to the next header, so a context excerpt never
    takes in another message or a header."""
    lo, hi = 0, len(text)
    for section in sections:
        if section.start() > offset:
            hi = section.start()
            break
        line_end = text.find("\n", section.start())
        lo = line_end + 1 if 0 <= line_end < offset else section.start()
    return lo, hi


def _chunk_for_offset(sections: List["re.Match[str]"], offset: int) -> int:
    """chunk_idx (= section number) the given byte offset falls in; 0 if
    it precedes the first section (the file's outline / header area)."""
    chunk_idx = 0
    for section in sections:
        if section.start() > offset:
            break
        chunk_idx = int(section.group(1))
    return chunk_idx


def _index_thread(relpath: str, text: str, index: Dict[str, MessageRef]) -> None:
    """Add one thread file's messages to `index`, keyed by Archived-At."""
    sections = list(THREAD_MSG_HEADER_RE.finditer(text))
    for i, sec in enumerate(sections):
        end = sections[i + 1].start() if i + 1 < len(sections) else len(text)
        block = text[sec.start() : end]
        archived = _ARCHIVED_AT_RE.search(block)
        if not archived:
            continue
        subject = _SUBJECT_RE.search(block)
        index[canonical_archive_url(archived.group(1))] = MessageRef(
            file=relpath,
            chunk_idx=int(sec.group("idx")),
            sender=sec.group("sender").strip(),
            date=sec.group("date") or "",
            subject=subject.group(1).strip() if subject else "",
        )


def build_resolver(cache_dir: str) -> Dict[str, MessageRef]:
    """Map `canonical_archive_url(Archived-At) → MessageRef` for every
    gathered thread message. Only threads carry `_Archived-At:_` lines;
    issues have no per-comment permalink, so they are citation sources
    but never resolution targets.
    """
    index: Dict[str, MessageRef] = {}
    tdir = threads_dir(cache_dir)
    if not os.path.isdir(tdir):
        return index
    for dirpath, _dirnames, filenames in os.walk(tdir):
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            _index_thread(os.path.relpath(path, cache_dir), _read(path), index)
    return index


def _resolve(
    url: str, resolver: Dict[str, MessageRef], bridge: ArchiveUrlBridge
) -> Optional[MessageRef]:
    """The gathered message `url` names, in either archive form."""
    target = resolver.get(url)
    if target is None:
        stored = bridge.counterpart(url)
        target = resolver.get(stored) if stored is not None else None
    return target


def _scan_text(
    text: str,
    relpath: str,
    resolver: Dict[str, MessageRef],
    bridge: ArchiveUrlBridge,
) -> List[MessageCitation]:
    """Scan one thread / issue file's text for archive-URL citations,
    deduped per (file, chunk_idx, url). A URL that resolves to the *same*
    message it appears in is dropped (a stray self-reference)."""
    cleaned = _strip_for_scan(text)
    sections = list(_SECTION_RE.finditer(cleaned))
    seen: set[Tuple[str, int, str]] = set()
    out: List[MessageCitation] = []
    for match in _ARCHIVE_URL_RE.finditer(cleaned):
        url = canonical_archive_url(match.group(0))
        chunk_idx = _chunk_for_offset(sections, match.start())
        key = (relpath, chunk_idx, url)
        if key in seen:
            continue
        seen.add(key)
        target = _resolve(url, resolver, bridge)
        if target and target.file == relpath and target.chunk_idx == chunk_idx:
            continue
        lo, hi = _message_bounds(cleaned, sections, match.start())
        start = max(lo, match.start() - 40)
        end = min(hi, match.end() + 80)
        out.append(
            MessageCitation(
                src_file=relpath,
                src_chunk_idx=chunk_idx,
                url=url,
                context=" ".join(cleaned[start:end].split()),
                target=target,
            )
        )
    return out


def scan_message_citations(
    cache_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[MessageCitation]:
    """Walk threads/ and issues/, resolving every archive-URL citation
    against the gathered messages. Returns the flat citation list in
    stable order (by source file, then chunk)."""
    resolver = build_resolver(cache_dir)
    bridge = ArchiveUrlBridge(resolver)
    out: List[MessageCitation] = []
    n_files = 0
    for path, relpath in iter_thread_issue_md_files(cache_dir):
        n_files += 1
        out.extend(_scan_text(_read(path), relpath, resolver, bridge))
    out.sort(key=lambda c: (c.src_file, c.src_chunk_idx, c.url))
    n_resolved = sum(1 for c in out if c.target)
    log(
        f"Scanned {n_files} thread / issue file(s); found {len(out)} "
        f"message citation(s) ({n_resolved} resolved, "
        f"{len(out) - n_resolved} external)",
        verbose,
        level=LogLevel.STATUS,
    )
    return out


def _list_hint(url: str) -> str:
    """`(gather `<list>`?)` hint for an unresolved mailarchive URL, or ""
    when the list can't be read off the URL (e.g. a w3.org/mid link)."""
    match = _LIST_FROM_URL_RE.search(url)
    return f"  (gather `{match.group(1)}`?)" if match else ""


def write_message_citations_digest(
    cache_dir: str,
    citations: List[MessageCitation],
    verbose: Verbosity = Verbosity.STATUS,
) -> Optional[str]:
    """Render `digests/message_citations.md`, grouped by cited target
    (the reverse "who references this message" index) plus an External
    section for URLs not gathered in this corpus. Returns the path, or
    None if there were no citations.

    On empty, drop any digest left by an earlier gather (see
    `remove_stale_digest`) so `find_message_citations` reports "no
    digest" rather than stale citation edges.
    """
    if not citations:
        remove_stale_digest(cache_dir, "message_citations")
        return None

    by_target: Dict[Tuple[str, int], List[MessageCitation]] = {}
    targets: Dict[Tuple[str, int], MessageRef] = {}
    external: Dict[str, List[MessageCitation]] = {}
    for cit in citations:
        if cit.target is not None:
            key = (cit.target.file, cit.target.chunk_idx)
            by_target.setdefault(key, []).append(cit)
            targets[key] = cit.target
        else:
            external.setdefault(cit.url, []).append(cit)

    out_path = digest_path(cache_dir, "message_citations")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with atomic_open(out_path) as fh:
        fh.write("# Message citations\n\n")
        fh.write(
            f"_{len(by_target)} gathered message(s) referenced by other "
            f"messages, and {len(external)} reference(s) to messages not "
            "gathered in this corpus. Each entry maps an archive permalink "
            "cited in a body back to the message it points at — useful for "
            "walking the reference graph of a discussion (appeals, split "
            "threads, replies-by-link) instead of treating each thread file "
            "as an island. Quoted blocks and a message's own Archived-At "
            "line are excluded._\n\n"
        )
        if by_target:
            fh.write("## Resolved (target gathered here)\n\n")
            for key in sorted(by_target):
                ref = targets[key]
                subject = f' — "{ref.subject}"' if ref.subject else ""
                fh.write(
                    f"### `{ref.file}` [chunk {ref.chunk_idx}] — "
                    f"{ref.sender}, {ref.date}{subject}\n\n"
                )
                fh.write("cited by:\n\n")
                for cit in sorted(
                    by_target[key], key=lambda c: (c.src_file, c.src_chunk_idx)
                ):
                    fh.write(
                        f"- `{cit.src_file}` [chunk {cit.src_chunk_idx}] "
                        f"— _{cit.context}_\n"
                    )
                fh.write("\n")
        if external:
            fh.write("## External (not gathered in this corpus)\n\n")
            for url in sorted(external):
                fh.write(f"### {url}{_list_hint(url)}\n\n")
                fh.write("cited by:\n\n")
                for cit in sorted(
                    external[url], key=lambda c: (c.src_file, c.src_chunk_idx)
                ):
                    fh.write(
                        f"- `{cit.src_file}` [chunk {cit.src_chunk_idx}] "
                        f"— _{cit.context}_\n"
                    )
                fh.write("\n")
    log(
        f"Wrote message-citations digest: {len(by_target)} resolved "
        f"target(s), {len(external)} external",
        verbose,
        level=LogLevel.STATUS,
    )
    return out_path


def build_message_citations(
    cache_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
) -> Optional[str]:
    """Scan the corpus and render `digests/message_citations.md` in one
    call (the gather entry point). Returns the digest path, or None when
    no archive-URL citations were found."""
    return write_message_citations_digest(
        cache_dir, scan_message_citations(cache_dir, verbose=verbose), verbose=verbose
    )


def thread_openings(threads: Dict[str, str]) -> Dict[str, str]:
    """`opening_citations` over thread files given as `{relpath: text}`, for
    the gather to write into their headers before they reach disk. Issue and
    PR files are left out: no opener is one, and only threads are cited."""
    resolver: Dict[str, MessageRef] = {}
    for relpath in sorted(threads):
        _index_thread(relpath, threads[relpath], resolver)
    bridge = ArchiveUrlBridge(resolver)
    edges = [
        CitationEdge(c.src_file, c.src_chunk_idx, c.target.file if c.target else None)
        for relpath, text in threads.items()
        for c in _scan_text(text, relpath, resolver, bridge)
    ]
    return opening_citations(
        edges, lambda relpath: opens_with_reply(threads[relpath].splitlines())
    )

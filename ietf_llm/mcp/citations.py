"""Citation tools: find_citations, find_message_citations."""

from __future__ import annotations

import fnmatch
import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..config.service import gather_suggestion
from ..formats.citations import normalize_draft_name
from ..paths import digest_path
from .annotations import offline_read
from .banners import with_freshness
from .drafts import MAX_WINDOW_CHARS, fitting_globs, partial_notice
from .guards import corpus_files_dir, requires_corpus
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover


_SOURCE_ORDER = ("issues", "pulls", "threads")


@requires_corpus
def tool_find_citations(
    wg: str, draft_name: str, file_pattern: Optional[str] = None
) -> str:
    """Find every mailing-list thread, GitHub issue or pull request in
    an IETF/IRTF effort that cites a given Internet-Draft.

    The gather step scans per-thread, per-issue and per-PR markdown
    files for `draft-...` references and records them in
    `digests/citations.md`. This tool reads that digest for the
    given draft name and returns each citing file plus the
    chunk_idx and a short context excerpt.

    Use when:
      - Reading a draft and wanting the surrounding list discussion
        ("what threads engage with this draft?").
      - Reading a thread that mentions a draft and wanting to find
        the *other* threads that engage the same draft.
      - Triaging "is this draft actually being discussed in the WG"
        from a count alone (overview's Documents section shows the
        count inline; this tool drills into the locations).

    `draft_name` accepts any of `draft-foo-bar`, `draft-foo-bar-07`,
    `draft-foo-bar.txt` — version suffix stripped before lookup.

    `file_pattern` is a glob over the citing file's path (`issues/*`,
    `pulls/*`, `threads/2025-*`). A heavily cited draft can have
    hundreds of citations: a reply over 40,000 characters gives issues,
    pulls and threads an equal share, newest kept, says `PARTIAL RESULT`
    at both ends with how many of each were shown, and names
    `file_pattern` globs that reach the rest and fit the budget.
    """
    # Reads `digests/citations.md`, built at gather time by
    # `gather.sources.citations.scan_citations`. A citation is one distinct
    # source (thread, issue or PR), however often it names the draft, and the
    # name is normalised as the scanner does (lowercase, version stripped).
    cache = corpus_files_dir(wg)
    citations_md = digest_path(cache, "citations")
    if not os.path.isfile(citations_md):
        return with_freshness(
            wg,
            f"No citations digest for {wg}. Either no thread / issue "
            "files reference any drafts, or this corpus was gathered with "
            f"an older version — {gather_suggestion(wg, purpose='to rebuild', force=True)}.",
        )
    normalised = normalize_draft_name(draft_name)
    try:
        with open(citations_md, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return f"Couldn't read citations digest for {wg}."
    # Find the section for this draft. Sections are
    # `## `<draft>` (N citation(s))` followed by bullet lines.
    section_re = re.compile(
        rf"^## `{re.escape(normalised)}` \([^)]+\)\s*\n+" r"(?P<body>(?:^- .*\n?)*)",
        re.MULTILINE,
    )
    match = section_re.search(text)
    if match is None:
        return with_freshness(
            wg,
            f"No citations recorded for `{normalised}` in {wg}. "
            "(The scanner only sees draft references in cached thread "
            'and issue files; check `list_files("'
            f'{wg}", pattern="drafts/{normalised}*")` to confirm '
            "the draft itself is in the corpus.)",
        )
    bullets = match.group("body").strip().split("\n")
    if file_pattern is not None:
        bullets = [b for b in bullets if _bullet_matches(b, file_pattern)]
        if not bullets:
            return with_freshness(
                wg,
                f"No citations of `{normalised}` in {wg} from a file matching "
                f"`{file_pattern}`. Paths start `issues/`, `pulls/` or `threads/`.",
            )
    title = f"# Citations for `{normalised}` in {wg}\n"
    body = "\n".join(bullets)
    if len(title) + 1 + len(body) > MAX_WINDOW_CHARS:
        return with_freshness(wg, _cap_citations(title, bullets))
    return with_freshness(wg, f"{title}\n{body}")


def _bullet_file(bullet: str) -> str:
    """The file named in a `- `<file>` [chunk N] ...` bullet."""
    return bullet.split("`", 2)[1] if bullet.count("`") >= 2 else ""


def _natural_key(path: str) -> List[Any]:
    """Sort key putting `issues/r/159.md` before `issues/r/1014.md`; the
    scanner sorts by path string. Thread files start with their date, so they
    come out oldest first too."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path)]


def _cap_citations(title: str, bullets: List[str]) -> str:
    """The bullets cut to the character budget, with the budget shared evenly
    between sources (issues, pulls, threads) so one cannot crowd out the rest;
    a source that needs less than its share releases the remainder. Each
    source keeps its newest bullets, whole lines only."""
    by_source: Dict[str, List[str]] = {}
    for bullet in sorted(bullets, key=lambda b: _natural_key(_bullet_file(b))):
        by_source.setdefault(_bullet_file(bullet).split("/", 1)[0], []).append(bullet)
    names = sorted(
        by_source,
        key=lambda n: (_SOURCE_ORDER.index(n) if n in _SOURCE_ORDER else 9, n),
    )
    globs = {
        name: fitting_globs([(_bullet_file(b), len(b) + 1) for b in by_source[name]])
        for name in names
    }

    def notice(kept: Dict[str, int]) -> str:
        parts = [f"{name} {kept[name]:,} of {len(by_source[name]):,}" for name in names]
        examples: List[str] = []
        for name in names:
            omitted = {
                _bullet_file(b)
                for b in by_source[name][: len(by_source[name]) - kept[name]]
            }
            examples += [
                f'`file_pattern="{glob}"`'
                for glob, _count, _size in globs[name]
                if any(fnmatch.fnmatchcase(f, glob) for f in omitted)
            ][:2]
        return partial_notice(
            f"citations shown per source, newest kept ({', '.join(parts)})",
            "Reach the rest by passing one of "
            + (", ".join(examples) or "`file_pattern=`")
            + "; each fits the budget.",
        )

    # The banner is sized for the case where nothing is kept, its longest form.
    reserve = 2 * len(notice({name: 0 for name in names})) + len(title) + 6
    remaining = MAX_WINDOW_CHARS - reserve
    kept_lines: Dict[str, int] = {}
    pending = sorted(names, key=lambda n: sum(len(b) + 1 for b in by_source[n]))
    for position, name in enumerate(pending):
        share = remaining // (len(pending) - position)
        used = 0
        count = 0
        for bullet in reversed(by_source[name]):
            if used + len(bullet) + 1 > share:
                break
            used += len(bullet) + 1
            count += 1
        kept_lines[name] = count
        remaining -= used
    banner = notice(kept_lines)
    shown = [
        bullet
        for name in names
        for bullet in by_source[name][len(by_source[name]) - kept_lines[name] :]
    ]
    return f"{title}\n{banner}\n\n" + "\n".join(shown) + f"\n\n{banner}"


def _bullet_matches(bullet: str, pattern: str) -> bool:
    return fnmatch.fnmatch(_bullet_file(bullet), pattern)


# digests/message_citations.md structure (gather.sources.message_citations):
#   ## Resolved (target gathered here)
#   ### `threads/<file>.md` [chunk N] — Sender, DATE — "Subject"
#   cited by:
#   - `threads/<src>.md` [chunk M] — _context_
#   ## External (not gathered in this corpus)
#   ### https://... (gather `list`?)
#   cited by:
#   - `threads/<src>.md` [chunk M] — _context_
_MC_RESOLVED_HDR_RE = re.compile(
    r"^### `(?P<f>[^`]+)` \[chunk (?P<n>\d+)\] — (?P<rest>.*)$"
)


_MC_EXTERNAL_HDR_RE = re.compile(r"^### (?P<url>https?://\S+)(?P<hint>.*)$")


_MC_BULLET_RE = re.compile(
    r"^- `(?P<sf>[^`]+)` \[chunk (?P<m>\d+)\] — _(?P<ctx>.*)_\s*$"
)


def _parse_message_citations(
    text: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse message_citations.md into (resolved_edges, external_edges).

    resolved edge: {tgt_file, tgt_chunk, tgt_rest, src_file, src_chunk, ctx}
    external edge: {url, hint, src_file, src_chunk, ctx}
    """
    resolved: List[Dict[str, Any]] = []
    external: List[Dict[str, Any]] = []
    section = ""  # "resolved" | "external"
    cur: Optional[Dict[str, Any]] = None
    for line in text.splitlines():
        if line.startswith("## Resolved"):
            section, cur = "resolved", None
            continue
        if line.startswith("## External"):
            section, cur = "external", None
            continue
        res_hdr = _MC_RESOLVED_HDR_RE.match(line)
        if res_hdr and section == "resolved":
            cur = {
                "tgt_file": res_hdr.group("f"),
                "tgt_chunk": int(res_hdr.group("n")),
                "tgt_rest": res_hdr.group("rest").strip(),
            }
            continue
        ext_hdr = _MC_EXTERNAL_HDR_RE.match(line)
        if ext_hdr and section == "external":
            cur = {
                "url": ext_hdr.group("url"),
                "hint": ext_hdr.group("hint").strip(),
            }
            continue
        bullet = _MC_BULLET_RE.match(line)
        if bullet and cur is not None:
            edge = {
                "src_file": bullet.group("sf"),
                "src_chunk": int(bullet.group("m")),
                "ctx": bullet.group("ctx").strip(),
            }
            if section == "resolved":
                resolved.append({**cur, **edge})
            else:
                external.append({**cur, **edge})
    return resolved, external


_THREAD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_REPLY_SUBJECT_RE = re.compile(r"^(?:\[[^\]]*\]\s*)*re\s*:", re.IGNORECASE)
# A thread series (a recurring subject, one file per posting) that is the
# only thread cited by this many openers is a stock footnote -- the chairs'
# monthly list-procedures reminder on tls -- not where those threads began.
_REFERENCE_OPENERS = 3


def _thread_series(path: str) -> str:
    return _THREAD_DATE_RE.sub("", os.path.basename(path))


def _opening_citations(
    resolved: List[Dict[str, Any]], external: List[Dict[str, Any]]
) -> Dict[str, List[Dict[str, Any]]]:
    """Map each thread file to the edges from its first gathered message,
    when every message that opener cites lies in one other thread here.

    An opener citing ungathered messages or several threads is usually
    listing evidence (a moderation notice, a complaint), so it gets none;
    a reference-series target is dropped before that test."""
    openers: Dict[str, List[Dict[str, Any]]] = {}
    for e in resolved:
        src = e["src_file"]
        if src.startswith("threads/") and e["src_chunk"] == 1 and e["tgt_file"] != src:
            openers.setdefault(src, []).append(e)
    for e in external:
        if e["src_chunk"] == 1:
            openers.pop(e["src_file"], None)
    sole: Dict[str, int] = {}
    for edges in openers.values():
        series = {_thread_series(e["tgt_file"]) for e in edges}
        if len(series) == 1:
            name = series.pop()
            sole[name] = sole.get(name, 0) + 1
    references = {name for name, n in sole.items() if n >= _REFERENCE_OPENERS}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for src, edges in openers.items():
        kept = [e for e in edges if _thread_series(e["tgt_file"]) not in references]
        if len({e["tgt_file"] for e in kept}) == 1:
            out[src] = kept
    return out


def _opens_with_reply(cache: str, path: str) -> bool:
    """Whether the thread's first gathered message is a reply, its root
    outside the window or on another list; then it is no thread's opener."""
    try:
        with open(os.path.join(cache, path), "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("_Subject:_"):
                    subject = line[len("_Subject:_") :].strip()
                    return bool(_REPLY_SUBJECT_RE.match(subject))
    except OSError:
        pass
    return False


@requires_corpus
def tool_find_message_citations(
    wg: str, file: str, chunk_idx: Optional[int] = None
) -> str:
    """Walk the message reference graph for a thread / issue / PR file —
    which messages cite it, and which archive links it cites.

    Messages cite *other messages* by archive permalink constantly:
    an appeal links the message being appealed, a split thread links the
    message it forked from, a reply footnotes the one it answers. The
    gather step resolves those links into `digests/message_citations.md`;
    this reads the graph for one file.

    Returns **Inbound** (other messages that cite this file — the
    reverse index `get_by_url` can't give you) and **Outbound** (the
    archive links this file cites, each resolved to a local
    `file` / `chunk_idx` to pivot on, or flagged external — a message
    not gathered here, often another list to gather and retry).
    For a thread, **Opens by citing** names the one other thread its
    first gathered message cites, when it cites no other message, and
    **Threads that open by citing this** gives the reverse. Often a split
    or follow-on; a reply opener or a stock footnote shows neither.

    Use when:
      - Reading a message whose body footnotes an archive URL and you
        want the message behind it (or `get_by_url` for one URL).
      - Tracing a dispute / appeal / split thread back to its origin.
      - Asking "who else referenced this message or decision?".

    `file` is corpus-relative (`threads/<file>.md`, `issues/<repo>/<n>.md`,
    `pulls/<repo>/<n>.md`); pass `chunk_idx` to scope to a single message. Within-scheme
    resolution only (a `mailarchive` token is not bridged to a
    `w3.org/mid` Message-ID), so real targets can show as external on
    a list that stamps the opposite scheme from what bodies cite.
    """
    cache = corpus_files_dir(wg)
    md = digest_path(cache, "message_citations")
    if not os.path.isfile(md):
        return with_freshness(
            wg,
            f"No message-citations digest for {wg}. Either no thread / "
            "issue files cite an archive permalink, or this corpus was "
            "gathered with an older version — "
            f"{gather_suggestion(wg, purpose='to rebuild', force=True)}.",
        )
    try:
        with open(md, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return f"Couldn't read message-citations digest for {wg}."
    target = file.strip().strip("`").lstrip("./")
    resolved, external = _parse_message_citations(text)

    def _match(path: str, chunk: int) -> bool:
        return path == target and (chunk_idx is None or chunk == chunk_idx)

    inbound = [e for e in resolved if _match(e["tgt_file"], e["tgt_chunk"])]
    out_resolved = [e for e in resolved if _match(e["src_file"], e["src_chunk"])]
    out_external = [e for e in external if _match(e["src_file"], e["src_chunk"])]
    opening = _opening_citations(resolved, external)
    follows = [e for e in opening.get(target, []) if _match(e["src_file"], 1)]
    if follows and _opens_with_reply(cache, target):
        follows.clear()
    followed_by: Dict[str, List[int]] = {}
    for src, edges in sorted(opening.items()):
        chunks = [
            e["tgt_chunk"] for e in edges if _match(e["tgt_file"], e["tgt_chunk"])
        ]
        if chunks and not _opens_with_reply(cache, src):
            followed_by[src] = sorted(chunks)

    if not inbound and not out_resolved and not out_external:
        scope = f" [chunk {chunk_idx}]" if chunk_idx is not None else ""
        return with_freshness(
            wg,
            f"No message citations recorded for `{target}`{scope} in {wg} "
            "— it neither cites an archive permalink nor is cited by one "
            "that resolves here. (The graph only covers archive-URL links "
            "between cached messages.)",
        )

    scope = f" [chunk {chunk_idx}]" if chunk_idx is not None else ""
    lines = [f"# Message citations for `{target}`{scope} in {wg}\n"]
    if follows:
        lines.append("## Opens by citing\n")
        lines.append(
            "_The thread's first message cites only this other thread -- "
            "often a split or follow-on._\n"
        )
        for edge in sorted(follows, key=lambda x: x["tgt_chunk"]):
            lines.append(
                f"- `{edge['tgt_file']}` [chunk {edge['tgt_chunk']}] "
                f"({edge['tgt_rest']})"
            )
        lines.append("")
    if followed_by:
        lines.append("## Threads that open by citing this\n")
        lines.append(
            "_Their first message cites only this thread -- often a split or "
            "follow-on._\n"
        )
        for src, chunks in followed_by.items():
            cites = (
                ""
                if chunk_idx is not None
                else " → cites " + ", ".join(f"[chunk {n}]" for n in chunks)
            )
            lines.append(f"- `{src}`{cites}")
        lines.append("")
    if inbound:
        lines.append("## Inbound — messages that cite this\n")
        for edge in sorted(inbound, key=lambda x: (x["src_file"], x["src_chunk"])):
            tgt = (
                "" if chunk_idx is not None else f" → cites [chunk {edge['tgt_chunk']}]"
            )
            lines.append(
                f"- `{edge['src_file']}` [chunk {edge['src_chunk']}]{tgt} "
                f"— _{edge['ctx']}_"
            )
        lines.append("")
    if out_resolved or out_external:
        lines.append("## Outbound — archive links this cites\n")
        for edge in sorted(out_resolved, key=lambda x: (x["tgt_file"], x["tgt_chunk"])):
            lines.append(
                f"- → `{edge['tgt_file']}` [chunk {edge['tgt_chunk']}] "
                f"({edge['tgt_rest']}) — _{edge['ctx']}_"
            )
        for edge in sorted(out_external, key=lambda x: x["url"]):
            hint = f" {edge['hint']}" if edge["hint"] else ""
            lines.append(f"- → external {edge['url']}{hint} — _{edge['ctx']}_")
        lines.append("")
    return with_freshness(wg, "\n".join(lines))


def register(server: "MCPServer") -> None:
    register_tool(
        server,
        "find_citations",
        tool_find_citations,
        offline_read("Find draft citations"),
    )
    register_tool(
        server,
        "find_message_citations",
        tool_find_message_citations,
        offline_read("Find message citations"),
    )

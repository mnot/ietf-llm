"""The find_citations tool: citations of a draft, an issue or PR, or the
messages in one file."""

from __future__ import annotations

import fnmatch
import itertools
import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..config.service import gather_suggestion
from ..formats.citations import normalize_draft_name
from ..formats.item_refs import (
    HEADER_LINES,
    ITEM_CITATIONS_DIGEST,
    item_ref,
    parse_item_header,
    parse_item_ref,
    read_item_section,
)
from ..formats.thread_provenance import (
    CitationEdge,
    opened_by,
    opening_citations,
    opens_with_reply,
)
from ..paths import digest_path
from .annotations import offline_read
from .banners import with_freshness
from .drafts import MAX_WINDOW_CHARS, fitting_globs, partial_notice
from .guards import corpus_files_dir, requires_corpus, safe_path
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover


_SOURCE_ORDER = ("issues", "pulls", "threads")
_MESSAGE_DIRS = ("threads/", "issues/", "pulls/")


@requires_corpus
def tool_find_citations(  # noqa: PLR0911
    wg: str,
    target: str,
    file_pattern: Optional[str] = None,
    chunk_idx: Optional[int] = None,
) -> str:
    """Who cites what, in an IETF/IRTF effort. `target` is one of three things:

    **An Internet-Draft** (`draft-foo-bar`, with or without `-07` / `.txt`):
    every mailing-list thread, GitHub issue or pull request that cites it, with
    chunk_idx and a context excerpt. For "what threads engage with this
    draft?" and "is it actually being discussed?".

    **A GitHub issue or PR** (`owner/repo#N` or its URL): the messages citing
    it. A URL names its repo; a bare `#N` in a thread is credited only when one
    gathered repo has that number and the message falls between the item's
    opening and 60 days after its last update (120 days for #20 and up), so a
    citation of an old item by number alone can be missing. A `[subject]` entry
    is a thread whose first subject names the item — what the thread is about.
    Items cited by URL but not gathered are listed too, marked so. Messages
    from bots, such as the weekly repository activity digest, aren't counted.

    **A message file** (`threads/<file>.md`, `issues/<repo>/<n>.md`,
    `pulls/<repo>/<n>.md`; `chunk_idx` scopes to one message): the message
    reference graph, built from archive permalinks. **Inbound** is the messages
    that cite this file (the reverse index `get_by_url` can't give you;
    thread files only, so for who cites an issue or PR pass `owner/repo#N`) and
    **Outbound** the archive links it cites, each resolved to a local `file` /
    `chunk_idx`, or flagged external — not gathered here, often another list.
    A link in either archive form (`mailarchive.ietf.org/arch/msg/…` or
    `w3.org/mid/…`) resolves to a message stored under the other.
    For a thread, **Opens by citing** names the one other thread its first
    gathered message cites, when it cites no other message, and **Threads that
    open by citing this** gives the reverse: often a split or follow-on (a
    reply opener or a stock footnote shows neither). For
    tracing a dispute, appeal or split back to its origin, and "who else
    referenced this message?".

    `file_pattern` (draft and issue / PR targets) is a glob over the citing
    file's path (`issues/*`, `pulls/*`, `threads/2025-*`). A heavily cited
    draft can have hundreds of citations: a reply over 40,000 characters gives
    issues, pulls and threads an equal share, newest kept, says `PARTIAL
    RESULT` at both ends with how many of each were shown, and names
    `file_pattern` globs that reach the rest and fit the budget.
    """
    path = target.strip().strip("`").lstrip("./")
    if path.startswith("drafts/"):
        target = path = os.path.basename(path)
    if path.startswith(_MESSAGE_DIRS) and parse_item_ref(path) is None:
        if not path.endswith(".md"):
            return (
                f"`{target}` looks like a message file but doesn't end `.md`; pass "
                "the whole path, as `search_corpus` or `list_files` gives it."
            )
        if file_pattern is not None:
            return "`file_pattern` doesn't apply to a message file; use `chunk_idx`."
        reply = _message_citations(wg, path, chunk_idx)
        if path.startswith("threads/"):
            return reply
        return f"{_item_form_note(wg, path)}\n\n{reply}"
    if path.endswith(".md") and not path.lower().startswith("draft-"):
        return (
            f"`{target}` isn't a draft name or a message file's whole path "
            "(`threads/…`, `issues/…` or `pulls/…`, as `search_corpus` gives it)."
        )
    if chunk_idx is not None:
        return (
            "`chunk_idx` scopes a message file (`threads/…`, `issues/…`, "
            f"`pulls/…`); `{target}` isn't one."
        )
    # Reads `digests/citations.md`, built at gather time by
    # `gather.sources.citations.scan_citations`. A citation is one distinct
    # source (thread, issue or PR), however often it names the draft, and the
    # name is normalised as the scanner does (lowercase, version stripped).
    item_reply = _item_reply(wg, target, file_pattern)
    if item_reply is not None:
        return item_reply
    cache = corpus_files_dir(wg)
    citations_md = digest_path(cache, "citations")
    if not os.path.isfile(citations_md):
        return with_freshness(
            wg,
            f"No citations digest for {wg}. Either no thread / issue "
            "files reference any drafts, or this corpus was gathered with "
            f"an older version — {gather_suggestion(wg, purpose='to rebuild', force=True)}.",
        )
    normalised = normalize_draft_name(target)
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
    return with_freshness(
        wg, _render_bullets(f"# Citations for `{normalised}` in {wg}\n", bullets)
    )


def _item_form_note(wg: str, path: str) -> str:
    """For an issue or PR file. The message graph only holds links to mail, so
    it can't show who cites the item."""
    ref = "owner/repo#N"
    full = safe_path(wg, path)
    stem = os.path.splitext(os.path.basename(path))[0]
    if full and stem.isdigit():
        with open(full, encoding="utf-8", errors="replace") as fh:
            header = parse_item_header(itertools.islice(fh, HEADER_LINES))
        if header:
            ref = item_ref(header.repo, int(stem))
    return (
        "_This covers links to mail messages only. For who cites the issue or PR "
        f'itself, call `find_citations("{wg}", "{ref}")`._'
    )


def _item_reply(wg: str, text: str, file_pattern: Optional[str]) -> Optional[str]:
    """`find_citations` for an issue or PR, or None when `text` is a draft.
    `#N`, `N` and `repo#N` name no repo, so they get the forms that do."""
    item = parse_item_ref(text)
    if item is not None:
        return _find_item_citations(wg, item[0], item[1], file_pattern)
    text = text.strip().strip("`")
    if text.lower().startswith("draft-") or not (
        "#" in text or "github.com" in text.lower() or text.isdigit()
    ):
        return None
    return (
        f"`{text}` doesn't name a repo. Pass an issue or PR as `owner/repo#N` "
        "or its GitHub URL; `get_issue(corpus, N)` shows which gathered repo "
        "has N."
    )


def _render_bullets(title: str, bullets: List[str]) -> str:
    body = "\n".join(bullets)
    if len(title) + 1 + len(body) > MAX_WINDOW_CHARS:
        return _cap_citations(title, bullets)
    return f"{title}\n{body}"


def _find_item_citations(
    wg: str, repo: str, number: int, file_pattern: Optional[str]
) -> str:
    """`find_citations` for an issue or PR (`owner/repo#N`)."""
    ref = item_ref(repo, number)
    md = digest_path(corpus_files_dir(wg), ITEM_CITATIONS_DIGEST)
    if not os.path.isfile(md):
        return with_freshness(
            wg,
            f"No issue / PR citations digest for {wg}. Either nothing in its "
            "threads, issues or PRs cites a GitHub issue or PR, or this corpus "
            "was gathered with an older version — "
            f"{gather_suggestion(wg, purpose='to rebuild', force=True)}.",
        )
    try:
        with open(md, "r", encoding="utf-8") as fh:
            section = read_item_section(fh.read(), repo, number)
    except OSError:
        return f"Couldn't read the issue / PR citations digest for {wg}."
    if section is None:
        return with_freshness(
            wg,
            f"No citations recorded for `{ref}` in {wg}. (A bare `#{number}` "
            "is credited only when it can mean one gathered item; "
            f'`grep_corpus("{wg}", "#{number}")` finds every mention.)',
        )
    bullets = section.bullets
    if file_pattern is not None:
        bullets = [b for b in bullets if _bullet_matches(b, file_pattern)]
        if not bullets:
            return with_freshness(
                wg,
                f"No citations of `{section.ref}` in {wg} from a file matching "
                f"`{file_pattern}`. Paths start `issues/`, `pulls/` or `threads/`.",
            )
    title = f"# Citations for `{section.ref}` in {wg}\n\n{section.target}\n"
    return with_freshness(wg, _render_bullets(title, bullets))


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


def _opens_with_reply(cache: str, path: str) -> bool:
    try:
        with open(os.path.join(cache, path), "r", encoding="utf-8") as fh:
            return opens_with_reply(fh)
    except OSError:
        return False


def _message_citations(wg: str, target: str, chunk_idx: Optional[int]) -> str:
    """The message reference graph for one file, from
    `digests/message_citations.md`."""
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
    resolved, external = _parse_message_citations(text)

    def _match(path: str, chunk: int) -> bool:
        return path == target and (chunk_idx is None or chunk == chunk_idx)

    inbound = [e for e in resolved if _match(e["tgt_file"], e["tgt_chunk"])]
    out_resolved = [e for e in resolved if _match(e["src_file"], e["src_chunk"])]
    out_external = [e for e in external if _match(e["src_file"], e["src_chunk"])]
    opening = opening_citations(
        [CitationEdge(e["src_file"], e["src_chunk"], e["tgt_file"]) for e in resolved]
        + [CitationEdge(e["src_file"], e["src_chunk"], None) for e in external],
        lambda path: _opens_with_reply(cache, path),
    )

    def _opens(src: str, tgt: str) -> List[Dict[str, Any]]:
        return [
            e
            for e in resolved
            if e["src_file"] == src and e["src_chunk"] == 1 and e["tgt_file"] == tgt
        ]

    follows: List[Dict[str, Any]] = []
    if target in opening and _match(target, 1):
        follows = _opens(target, opening[target])
    followed_by: Dict[str, List[int]] = {}
    for src in opened_by(opening).get(target, []):
        chunks = [
            e["tgt_chunk"]
            for e in _opens(src, target)
            if _match(target, e["tgt_chunk"])
        ]
        if chunks:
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
        server, "find_citations", tool_find_citations, offline_read("Find citations")
    )

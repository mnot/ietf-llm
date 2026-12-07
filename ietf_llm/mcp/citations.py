"""Citation tools: find_citations, find_message_citations."""

from __future__ import annotations

import fnmatch
import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..config.service import gather_suggestion
from ..gather.sources.citations import normalize_draft_name
from ..paths import digest_path
from .annotations import offline_read
from .banners import _with_freshness
from .drafts import _MAX_WINDOW_CHARS, _fitting_globs, _partial_notice
from .guards import _files_dir, _requires_corpus
from .offload import _offload

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover


_SOURCE_ORDER = ("issues", "pulls", "threads")


@_requires_corpus
def tool_find_citations(
    wg: str, draft_name: str, file_pattern: Optional[str] = None
) -> str:
    """Return every thread / issue / PR file that cites the given draft.

    A "citation" is one distinct source (thread, issue or PR) that references
    the draft, de-duplicated per source — a thread mentioning it three
    times counts once. So the `cited in N` figure in `overview` is the
    cumulative count of such sources across the gathered corpus; it is not
    weighted by recency, so read it as accumulated attention, not
    necessarily current activity.

    Reads `digests/citations.md` (built at gather time by
    `gather.sources.citations.scan_citations`). Draft name is normalised the
    same way the scanner normalises matches (lowercase, version
    suffix stripped), so `draft-Foo-Bar-07` and `draft-foo-bar` both
    yield the same result.

    `file_pattern` is a glob over the citing file's path (`issues/*`,
    `threads/2025-*`). A reply over the character budget is cut: each source
    (issues, pulls, threads) gets an equal share, keeping its newest bullets
    (by issue / PR number, or thread date), and the banner says how many of
    each were shown and which globs reach the rest.
    """
    cache = _files_dir(wg)
    citations_md = digest_path(cache, "citations")
    if not os.path.isfile(citations_md):
        return _with_freshness(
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
        return _with_freshness(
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
            return _with_freshness(
                wg,
                f"No citations of `{normalised}` in {wg} from a file matching "
                f"`{file_pattern}`. Paths start `issues/`, `pulls/` or `threads/`.",
            )
    title = f"# Citations for `{normalised}` in {wg}\n"
    body = "\n".join(bullets)
    if len(title) + 1 + len(body) > _MAX_WINDOW_CHARS:
        return _with_freshness(wg, _cap_citations(title, bullets))
    return _with_freshness(wg, f"{title}\n{body}")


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
        name: _fitting_globs([(_bullet_file(b), len(b) + 1) for b in by_source[name]])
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
        return _partial_notice(
            f"citations shown per source, newest kept ({', '.join(parts)})",
            "Reach the rest by passing one of "
            + (", ".join(examples) or "`file_pattern=`")
            + "; each fits the budget.",
        )

    # The banner is sized for the case where nothing is kept, its longest form.
    reserve = 2 * len(notice({name: 0 for name in names})) + len(title) + 6
    remaining = _MAX_WINDOW_CHARS - reserve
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


@_requires_corpus
def tool_find_message_citations(
    wg: str, file: str, chunk_idx: Optional[int] = None
) -> str:
    """Walk the message reference graph for a thread / issue / PR file.

    Mailing-list messages routinely cite *other messages* by archive
    permalink — an appeal links the message being appealed, a split thread
    links the message it forked from, a reply footnotes the one it
    answers. The gather step resolves those links (against the
    `Archived-At:` permalinks on the gathered messages) into
    `digests/message_citations.md`; this tool reads the graph for one
    file and returns:

      - **Inbound** — other messages that cite this file (optionally the
        specific message `chunk_idx`). The reverse index `get_by_url`
        can't give you: "who else references this message / decision?".
      - **Outbound** — the archive links this file cites, each resolved
        to its local `file` / `chunk_idx` (pivot with `read_file_section`
        / `get_chunk_text`) or flagged external (a message not gathered
        here — often another list; gather it and retry).

    `file` is a corpus-relative path like `threads/<file>.md` or
    `issues/<org-repo>/<n>.md`, `pulls/<org-repo>/<n>.md`. Pass `chunk_idx`
    to scope to one message.

    Within-scheme resolution only: a `mailarchive.ietf.org` token is not
    bridged to a stored `www.w3.org/mid` Message-ID, so on a list that
    stamps one scheme while bodies cite the other, real targets can show
    as external. To fetch a single URL directly, use `get_by_url`.
    """
    cache = _files_dir(wg)
    md = digest_path(cache, "message_citations")
    if not os.path.isfile(md):
        return _with_freshness(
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

    if not inbound and not out_resolved and not out_external:
        scope = f" [chunk {chunk_idx}]" if chunk_idx is not None else ""
        return _with_freshness(
            wg,
            f"No message citations recorded for `{target}`{scope} in {wg} "
            "— it neither cites an archive permalink nor is cited by one "
            "that resolves here. (The graph only covers archive-URL links "
            "between cached messages.)",
        )

    scope = f" [chunk {chunk_idx}]" if chunk_idx is not None else ""
    lines = [f"# Message citations for `{target}`{scope} in {wg}\n"]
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
    return _with_freshness(wg, "\n".join(lines))


def register(server: "MCPServer") -> None:
    @server.tool(**offline_read("Find draft citations"))
    async def find_citations(
        corpus: str, draft_name: str, file_pattern: Optional[str] = None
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
        return await _offload(
            tool_find_citations, corpus, draft_name, file_pattern=file_pattern
        )

    @server.tool(**offline_read("Find message citations"))
    async def find_message_citations(
        corpus: str, file: str, chunk_idx: Optional[int] = None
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
        return await _offload(tool_find_message_citations, corpus, file, chunk_idx)

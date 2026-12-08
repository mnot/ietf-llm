"""Chunk + raw-file readers: get_chunk_text, get_chunks_batch,
get_by_url, read_file_section."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..config.service import gather_enabled
from ..embeddings import chunk_counts, find_chunks_by_url, get_chunk
from ..embeddings.chunking import _SESSION_BLOCK_RE
from ..embeddings.storage import _citation_url_variants
from ..paths import digest_kind_from_relpath, meetings_dir
from .annotations import offline_read
from .banners import append_participation_nudge, with_freshness
from .common import MAX_CHUNK_RANGE, MAX_LINES_DEFAULT, MAX_LINES_HARD_CAP
from .drafts import MAX_WINDOW_CHARS, resolve_issue_file, truncation_notice
from .guards import (
    DIGEST_KINDS,
    corpus_files_dir,
    requires_corpus,
    safe_path,
    stale_indexed_files,
)
from .session import regather_call
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover


def _digest_kind_for_file(wg: str, file: str) -> Optional[str]:  # noqa: ARG001
    """If `file` identifies a per-corpus digest (`digests/<kind>.md`),
    return the digest `kind`; otherwise None.

    Used so chunk-fetch / file-section calls on a digest file can
    return a working hint instead of an opaque "not found" — these
    files exist but aren't in the embedding index by design.
    """
    kind = digest_kind_from_relpath(file)
    if kind is not None and kind in DIGEST_KINDS:
        return kind
    return None


# `https://github.com/<owner>/<repo>/issues|pull/<N>`, tolerant of the
# incidental spellings get_by_url already accepts elsewhere (scheme,
# `www.`, trailing slash, `#fragment`). `/pull/` is GitHub's own web
# form; `/pulls/` is accepted too since people mistype it.
_GITHUB_RECORD_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:issues|pulls?)/(?P<number>\d+)",
    re.IGNORECASE,
)


def _github_url_from_file(wg: str, url: str) -> Optional[str]:
    """Resolve a GitHub issue / PR URL straight to its cached file.

    The index-backed path in `tool_get_by_url` cannot see per-PR files —
    they are deliberately not embedded — so without this a `…/pull/N`
    link would report "not in the corpus" for a record sitting on disk.
    Returns the rendered file, or None if the URL isn't a GitHub record
    URL or the record isn't gathered here.
    """
    match = _GITHUB_RECORD_URL_RE.match(url.strip().strip("<>"))
    if match is None:
        return None
    repo = f"{match.group('owner')}/{match.group('repo')}"
    path, _note = resolve_issue_file(corpus_files_dir(wg), match.group("number"), repo)
    if path is None:
        # The corpus may track the repo under a different owner spelling
        # (or not at all); fall back to a number-only search across every
        # gathered repo before giving up.
        path, _note = resolve_issue_file(
            corpus_files_dir(wg), match.group("number"), ""
        )
    if path is None:
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    relpath = os.path.relpath(path, corpus_files_dir(wg))
    return f"# {url}\n_file:_ `{relpath}`  ·  _(read from disk; not indexed)_\n\n{text}"


# A Datatracker minutes / agenda material, the kinds the chunker stamps.
_MATERIALS_URL_RE = re.compile(
    r"datatracker\.ietf\.org/meeting/[^/]+/materials/(minutes|agenda)-",
    re.IGNORECASE,
)

# The `URL:` lines after the first in a session block.
_MORE_URLS_RE = re.compile(r"(?:\nURL: \S+)*")


def _session_block_url(wg: str, url: str) -> Optional[str]:
    """The URL stamped on the minutes / agenda block that lists `url`, or None
    if no gathered block lists it.

    A block shared by several sessions lists each of their URLs but its
    chunks carry only the first, so the others resolve through this.
    """
    match = _MATERIALS_URL_RE.search(url)
    if match is None:
        return None
    wanted = set(_citation_url_variants(url))
    root = meetings_dir(corpus_files_dir(wg))
    try:
        codes = sorted(os.listdir(root))
    except OSError:
        return None
    for code in codes:
        try:
            with open(
                os.path.join(root, code, f"{match.group(1).lower()}.md"),
                encoding="utf-8",
                errors="replace",
            ) as fh:
                text = fh.read()
        except OSError:
            continue
        for block in _SESSION_BLOCK_RE.finditer(text):
            more = _MORE_URLS_RE.match(text, block.end())
            listed = [block.group(1)]
            if more is not None:
                listed += more.group(0).split("\nURL: ")[1:]
            if any(wanted & set(_citation_url_variants(u)) for u in listed):
                return block.group(1)
    return None


@requires_corpus
def tool_get_chunks_batch(wg: str, requests: List[Dict[str, Any]]) -> str:
    """Fetch multiple chunks from a corpus in one call.
    `requests` is a list of dicts, each with:
      - `file` (str): chunk's source file
      - `chunk_idx` (int): first chunk index
      - `end_chunk_idx` (int, optional): last chunk index (inclusive)
        for a range from this file

    Use when search_corpus returned hits across multiple files and
    you want all of them in one round-trip rather than N calls.
    Total chunks across all requests are capped at 20.
    """
    # Defensive against the consumer passing a single dict instead of a
    # list — MCP serialisation can flatten unintentionally.
    if isinstance(requests, dict):
        requests = [requests]
    if not requests:
        return "(no requests)"

    total = 0
    for req in requests:
        if not isinstance(req, dict):
            return f"Each request must be an object; got {req!r}."
        try:
            start = int(req.get("chunk_idx", 0))
            end = req.get("end_chunk_idx")
            span = (int(end) - start + 1) if end is not None else 1
        except (TypeError, ValueError):
            return "chunk_idx and end_chunk_idx must be integers in request " f"{req}."
        if span < 1:
            return (
                f"end_chunk_idx must be >= chunk_idx in request "
                f"{req}; got span {span}."
            )
        total += span
    if total > MAX_CHUNK_RANGE:
        return (
            f"Requested {total} chunks total; max per call is "
            f"{MAX_CHUNK_RANGE}. Split into smaller batches."
        )

    out_parts: List[str] = []
    seen_files: List[str] = []
    stale = stale_indexed_files(wg, [str(r["file"]) for r in requests if r.get("file")])
    for req in requests:
        file = str(req.get("file") or "")
        if not file:
            out_parts.append("_(skipped: missing file)_\n")
            continue
        seen_files.append(file)
        start = int(req.get("chunk_idx", 0))
        end = req.get("end_chunk_idx")
        end_val = int(end) if end is not None else None
        # Suppress the per-chunk footer; emit one for the whole batch below.
        single = tool_get_chunk(
            wg, file, start, end_chunk_idx=end_val, add_nudge=False, stale=stale
        )
        out_parts.append(f"## {file} @ chunk {start}")
        if end_val is not None:
            out_parts[-1] += f"–{end_val}"
        out_parts.append("")
        out_parts.append(single)
        out_parts.append("")
    return append_participation_nudge(
        seen_files, with_freshness(wg, "\n".join(out_parts))
    )


@requires_corpus
def tool_get_by_url(wg: str, url: str) -> str:
    """Resolve a citation URL to its cached content in a corpus.

    Use this whenever you meet an archive permalink in a message body,
    a footnote, or another tool's output and want the gathered record
    behind it; don't conclude "not in the corpus" from a bare URL
    without trying here first.

    Matching tolerates the incidental spelling differences a mail
    client adds (trailing slash, `http`/`https`, leading `www.`,
    `<...>` wrapping, `#fragment`). By URL kind:

    - **Mailing-list `Archived-At:` permalink** matches one message and
      returns that chunk, the same shape as `get_chunk_text`. The stored
      form varies by list: most IETF lists use
      `https://mailarchive.ietf.org/arch/msg/<list>/<token>`, some (e.g.
      httpbis) use `https://www.w3.org/mid/<message-id>`. Both resolve;
      paste whichever form you have.
    - **GitHub issue or pull-request URL** (`.../issues/N`, `.../pull/N`)
      returns the whole per-issue / per-PR file, not just its header.
      Pull-request files are not embedded, so they are read from disk.
    - **Draft or charter URL**: a draft's
      `https://datatracker.ietf.org/doc/<name>/` page or a charter's
      `Source:` URL returns the file's concatenated content. A draft URL
      is stamped on every revision, so only the latest revision is
      rendered and the other revisions' files are listed (read one with
      `get_chunk_text` / `read_file_section`). Output is capped at about
      40,000 characters; a longer file ends in a `PARTIAL READ` banner
      naming the `get_chunk_text` call that continues it.
    - **Minutes or agenda URL**: a
      `https://datatracker.ietf.org/meeting/<n>/materials/<minutes|agenda>-…`
      link returns the windows of the gathered minutes or agenda holding
      that session's document, capped the same way. Sessions that shared
      one document each have a URL, and any of them resolves.

    One gap: a `mailarchive.ietf.org/arch/msg/<token>` link does not
    resolve against a message stored under its `www.w3.org/mid` form
    (or the reverse); the opaque token and the Message-ID cannot be
    converted into each other. Same list, different identifier scheme.
    """
    # Matches the `url` column the chunker stamped at index time. A
    # `mailarchive.ietf.org/arch/msg/<token>` link cannot resolve against a
    # message stored under its `www.w3.org/mid` form (or the reverse): the
    # token and the Message-ID are not convertible.
    matches = find_chunks_by_url(wg, url)
    if not matches and _MATERIALS_URL_RE.search(url):
        stamped = _session_block_url(wg, url)
        if stamped is None:
            return (
                f"No cached chunk for {url}: no minutes or agenda gathered in "
                f"`{wg}` lists it. It may be another group's material or a "
                "meeting outside the gathered window (`list_meetings` shows "
                "what is gathered)."
            )
        matches = find_chunks_by_url(wg, stamped)
    if not matches:
        # Per-PR files are not embedded, so a `…/pull/N` link can never
        # match a stamped chunk URL. Resolve it off the filesystem
        # instead — losing PR links from get_by_url would be a silent
        # side effect of the indexing decision, not a chosen one. Same
        # path also rescues an issue URL in a corpus whose index is
        # missing or stale.
        from_file = _github_url_from_file(wg, url)
        if from_file is not None:
            return with_freshness(wg, from_file)
        reindex = (
            f"re-gather it with {regather_call(wg)}"
            if gather_enabled()
            else f"run `ietf-llm {wg} --rebuild-embeddings`"
        )
        return (
            f"No cached chunk for {url}. get_by_url resolves the URL forms "
            "stamped in the corpus: mailing-list `Archived-At:` permalinks "
            "(either `https://mailarchive.ietf.org/arch/msg/<list>/<token>` "
            "or `https://www.w3.org/mid/<message-id>`, depending on the list), "
            "GitHub issue / pull-request URLs, draft "
            "`datatracker.ietf.org/doc/<name>/` / "
            "charter `Source:` URLs, and minutes / agenda "
            "`datatracker.ietf.org/meeting/<n>/materials/<doc>` URLs. "
            "Matching tolerates trailing-slash, "
            "scheme, and `www.` differences. Two reasons a well-formed "
            "permalink still misses: the message lives in a different corpus "
            "(gather that list and retry), or the link uses the opposite "
            "identifier scheme from the one stored here (a `mailarchive` "
            "token cannot be mapped to a stored `w3.org/mid` Message-ID). If "
            f"you expected a match, the index may predate the `url` column "
            f"({reindex})."
        )
    if len(matches) == 1:
        file, chunk_idx, title, text, start_line, end_line = matches[0]
        where = _line_range(wg, file, start_line, end_line, None)
        header = f"# {title}{where}\n" f"_file:_ `{file}`  ·  _chunk:_ {chunk_idx}\n\n"
        return with_freshness(wg, header + text)
    # Multiple chunks → file-level URL. A draft URL is stamped on every
    # revision's file, so render only the newest and list the rest.
    by_file: Dict[str, List[_UrlChunk]] = {}
    for row in matches:
        by_file.setdefault(row[0], []).append(row)
    ordered = sorted(by_file, key=_revision_sort_key, reverse=True)
    file = ordered[0]
    rows = by_file[file]
    parts: List[str] = [
        f"# {url}\n",
        f"_file:_ `{file}`  ·  _chunks:_ {rows[0][1]}..{rows[-1][1]}\n",
    ]
    if len(ordered) > 1:
        parts.append(_other_revisions_note(ordered[1:]))
    shown: List[str] = []
    used = 0
    for k, (_f, idx, title, text, _s, _e) in enumerate(rows):
        piece = f"## chunk {idx}: {title}\n\n{text}\n"
        if k and used + len(piece) > MAX_WINDOW_CHARS:
            notice = _chunks_truncation_notice(wg, rows, k)
            return with_freshness(
                wg, "\n".join([notice, ""] + parts + shown + [notice, ""])
            )
        shown.append(piece)
        used += len(piece)
    return with_freshness(wg, "\n".join(parts + shown))


_UrlChunk = Tuple[str, int, str, str, Optional[int], Optional[int]]

_REVISION_RE = re.compile(r"-(\d+)\.txt$")


def _revision_sort_key(file: str) -> Tuple[int, str]:
    """Sort key for files stamped with one URL; the greatest is the newest.

    Mirrors `drafts._find_latest_draft_file`: the `-NN` revision number is
    compared as an integer, so `-10` outranks `-09`. A file with no revision
    suffix ranks below any numbered one; ties break on the name.
    """
    match = _REVISION_RE.search(file)
    return (int(match.group(1)) if match else -1, file)


def _other_revisions_note(others: List[str]) -> str:
    listing = "\n".join(f"- `{name}`" for name in others)
    return (
        f"_This URL is stamped on {len(others) + 1} files; the newest is "
        "shown. Not rendered (read one with `get_chunk_text` or "
        f"`read_file_section`):_\n{listing}\n"
    )


def _chunks_truncation_notice(wg: str, rows: List[_UrlChunk], cut: int) -> str:
    """The banner for a file-level render cut after `cut` chunks.

    Not in the document's voice, and emitted at both ends, as
    `drafts.truncation_notice` does for line windows; it names the chunk
    range to fetch next, capped at what one `get_chunk_text` call allows.
    """
    file = rows[0][0]
    first, last = rows[0][1], rows[-1][1]
    next_idx = rows[cut][1]
    end_idx = min(last, next_idx + MAX_CHUNK_RANGE - 1)
    remaining = len(rows) - cut
    more = (
        f" {remaining} chunks remain, more than one call allows, so repeat "
        "from the next unshown chunk."
        if remaining > MAX_CHUNK_RANGE
        else ""
    )
    return (
        f"**PARTIAL READ — chunks {first}–{rows[cut - 1][1]} of {first}–{last} "
        f"of `{file}` ({cut * 100 // len(rows)}% of the file's chunks).** "
        f"Continue with `get_chunk_text(corpus='{wg}', file='{file}', "
        f"chunk_idx={next_idx}, end_chunk_idx={end_idx})`.{more}"
    )


@requires_corpus
def tool_get_chunk(  # noqa: PLR0911
    wg: str,
    file: str,
    chunk_idx: int,
    end_chunk_idx: Optional[int] = None,
    *,
    add_nudge: bool = True,
    stale: Optional["set[str]"] = None,
) -> str:
    """Get full text of a chunk (or a consecutive range) from a
    corpus — typically a single
    mailing list message, an issue comment, or a draft section,
    as returned by `search_corpus`.

    Pass `end_chunk_idx` to fetch a consecutive range in one call
    (e.g. an entire short thread). Range size is capped at
    20 chunks per call.

    Note: per-corpus digests (`digests/*.md`) are not chunked — use
    `read_digest` for those.
    """
    # Digest files aren't chunked — point the caller at read_digest
    # instead of returning the unhelpful "Chunk not found".
    digest_kind = _digest_kind_for_file(wg, file)
    if digest_kind is not None:
        return (
            f"`{file}` is a digest, not a chunked file. "
            f"Call `read_digest(wg='{wg}', kind='{digest_kind}')` "
            "(optionally with filters) instead."
        )

    # Range fetch: return consecutive chunks in one call so consumers
    # don't have to round-trip per chunk for a small thread / issue.
    if end_chunk_idx is not None:
        if end_chunk_idx < chunk_idx:
            return (
                f"end_chunk_idx={end_chunk_idx} is less than " f"chunk_idx={chunk_idx}."
            )
        span = end_chunk_idx - chunk_idx + 1
        if span > MAX_CHUNK_RANGE:
            return (
                f"Requested {span} chunks; max per call is "
                f"{MAX_CHUNK_RANGE}. Fetch in smaller batches."
            )
        parts: List[str] = []
        any_found = False
        for idx in range(chunk_idx, end_chunk_idx + 1):
            result = get_chunk(wg, file, idx)
            if result is None:
                continue
            any_found = True
            title, text, start_line, end_line = result
            if stale is None and start_line is not None:
                stale = stale_indexed_files(wg, [file])
            where = _line_range(wg, file, start_line, end_line, stale)
            parts.append(f"## chunk {idx}: {title}{where}\n\n{text}")
        if not any_found:
            return _chunk_not_found_hint(wg, file, chunk_idx)
        return append_participation_nudge(
            file, "\n\n---\n\n".join(parts), enabled=add_nudge
        )

    result = get_chunk(wg, file, chunk_idx)
    if result is None:
        return _chunk_not_found_hint(wg, file, chunk_idx)
    title, text, start_line, end_line = result
    where = _line_range(wg, file, start_line, end_line, stale)
    return append_participation_nudge(
        file, f"# {title}{where}\n\n{text}", enabled=add_nudge
    )


def _line_range(
    wg: str,
    file: str,
    start: Optional[int],
    end: Optional[int],
    stale: Optional["set[str]"],
) -> str:
    """` (lines a-b)` from the index, or "" when it has none or `file` changed
    since indexing. `stale` is the caller's batched check, or None to check
    `file` here."""
    if start is None:
        return ""
    if file in (stale if stale is not None else stale_indexed_files(wg, [file])):
        return ""
    return f" (lines {start}-{end})"


def _chunk_not_found_hint(wg: str, file: str, chunk_idx: int) -> str:
    """Compose a 'not found' message that tells the caller what's
    actually available, so they don't have to blind-probe.
    """
    if file.lower().startswith("pulls/"):
        # Per-PR files exist on disk but are deliberately not embedded
        # (see `embeddings.chunking._eligible_files`), so a chunk fetch
        # will never succeed here. Say so, and name what does work,
        # rather than leaving the caller to read this as a gather bug.
        return (
            f"`{file}` is a per-PR file: it exists in the corpus but is not "
            "in the embedding index by design (indexing pull requests costs "
            "~31% more chunks for record the catalogue already carries). "
            f"Read it with `get_issue(wg='{wg}', number=…)` or "
            f"`read_file_section(wg='{wg}', file='{file}')`, and use "
            f"`read_digest(wg='{wg}', kind='pulls')` for the catalogue."
        )
    counts = chunk_counts(wg)
    available = counts.get(file)
    if available is None:
        no_index = (
            f"the search index hasn't been built — re-gather it with {regather_call(wg)}"
            if gather_enabled()
            else f"`ietf-llm {wg} --embed` hasn't been run"
        )
        return (
            f"No chunks indexed for `{file}` in {wg}. "
            "Either the file isn't in the embedding index "
            f"(check `list_files('{wg}')`), or {no_index}."
        )
    return (
        f"Chunk {chunk_idx} not found in `{file}`. "
        f"This file has {available} chunks (0..{available - 1})."
    )


@requires_corpus
def tool_read_file_section(
    wg: str,
    file: str,
    start_line: int = 1,
    max_lines: int = MAX_LINES_DEFAULT,
) -> str:
    """Read a bounded section of any file in a corpus's
    ietf-llm cache (per-thread files, per-issue files, drafts,
    slides, transcripts, minutes; RFC bodies only when gathered with
    `--rfcs`; RFC text is otherwise `get_rfc_section`). Default 400 lines
    per call; the caller can raise `max_lines` up to a hard cap of 5000.
    A result is also cut at about 40,000 characters, whichever bound
    comes first, so a thread with a pasted log can't blow the context
    window. A cut read carries a `PARTIAL READ` banner before and after
    the file text, naming the `start_line` to continue from; the banner
    is not part of the file. Prefer `search_corpus` / `get_chunk_text` for very large
    files.
    """
    # Reading a digest file by line range works but is the wrong shape
    # for catalogue queries — nudge towards read_digest with filters.
    digest_kind = _digest_kind_for_file(wg, file)
    if digest_kind is not None and start_line == 1:
        # Only emit the hint on the typical "show me this file" call —
        # if the caller already passed a non-default start_line they
        # know what they're doing.
        path = safe_path(wg, file)
        if path is None:
            return (
                f"`{file}` is a digest. Call "
                f"`read_digest(wg='{wg}', kind='{digest_kind}')` instead."
            )
        # Fall through and serve the file, but prefix the hint.
        hint = (
            f"[hint: for filtered catalogue queries use "
            f"`read_digest(wg='{wg}', kind='{digest_kind}', ...)` — "
            f"it's faster and easier on context]\n\n"
        )
        return hint + _read_section(path, start_line, max_lines)
    path = safe_path(wg, file)
    if not path:
        return f"File not found in {wg} cache: {file}"
    return append_participation_nudge(file, _read_section(path, start_line, max_lines))


def _read_section(path: str, start_line: int, max_lines: int) -> str:
    """A line window of `path`, bounded by `max_lines` *and* the character
    budget `get_draft` / `get_issue` use, whichever binds first.

    The file is streamed to the end even after the cut, only to count lines,
    so the banner can say how much of it the caller has not seen.
    """
    if max_lines > MAX_LINES_HARD_CAP:
        return (
            f"max_lines={max_lines} exceeds hard cap {MAX_LINES_HARD_CAP}. "
            "Use search() or get_chunk() instead of reading huge files."
        )
    start = max(1, int(start_line))
    max_lines = max(1, max_lines)
    out: List[str] = []
    budget = MAX_WINDOW_CHARS
    end = start - 1
    total = 0
    cut = False
    line_cut = False
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for total, line in enumerate(fh, 1):
            if total < start or cut:
                continue
            text = line.rstrip("\n")
            sep = 1 if out else 0  # the join newline, not owed by the first line
            if total >= start + max_lines:
                cut = True
            elif len(text) + sep > budget:
                cut = True
                if not out:
                    # A single line over the whole budget (pasted base64, a
                    # log dump) is cut rather than emitted whole, and marked,
                    # since a silently shortened line is a misquote.
                    out.append(text[:budget] + " …[line truncated]")
                    end = total
                    line_cut = True
            else:
                out.append(text)
                budget -= len(text) + sep
                end = total
    body = "\n".join(out)
    if not cut:
        return body
    if line_cut:
        # The rest of the line is unreachable by `start_line`, so the usual
        # "continue from the next line" banner would misstate what was read.
        notice = (
            f"**PARTIAL READ — line {end} is longer than the "
            f"{MAX_WINDOW_CHARS:,}-character budget and was cut; the rest of "
            "it cannot be reached with `start_line`."
        )
        if end < total:
            notice += f" The lines after it start at `start_line={end + 1}`."
        notice += "**"
    else:
        notice = truncation_notice(start, end, total)
    return f"{notice}\n\n{body}\n\n{notice}"


# --- MCP server wiring -------------------------------------------------------


def register(server: "MCPServer") -> None:
    register_tool(server, "get_chunk_text", tool_get_chunk, offline_read("Read chunk"))
    register_tool(
        server, "get_chunks_batch", tool_get_chunks_batch, offline_read("Read chunks")
    )
    register_tool(
        server,
        "get_by_url",
        tool_get_by_url,
        offline_read("Resolve URL to corpus content"),
    )
    register_tool(
        server,
        "read_file_section",
        tool_read_file_section,
        offline_read("Read file section"),
    )

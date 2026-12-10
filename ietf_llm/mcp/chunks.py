"""Chunk + raw-file readers: get_chunk_text, get_by_url, read_file_section."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Tuple

from ..config.service import gather_enabled
from ..embeddings import chunk_counts, find_chunks_by_url, get_chunk
from ..embeddings.chunking import _SESSION_BLOCK_RE
from ..embeddings.storage import _citation_url_variants, archive_urls
from ..formats.archive_urls import ArchiveUrlBridge, is_archive_url
from ..formats.mail_threads import THREAD_MSG_HEADER_RE
from ..formats.transcripts import (
    load_page,
    page_sessions,
    paragraphs,
    parse_page_url,
    read_text,
)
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
from .topic import render_replies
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


# Characters of a transcript returned after the paragraph a link names.
_TRANSCRIPT_EXCERPT_CHARS = 6000


def _session_label(relpath: str) -> str:
    """`2026-11-18 19:30` from `…/transcripts/202611181930.md`."""
    stamp = os.path.basename(relpath)[:12]
    return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[8:10]}:{stamp[10:12]}"


def _transcript_excerpt(wg: str, url: str, relpath: str, line: int) -> str:
    """The paragraph at `line` of a cached transcript and what follows it,
    up to `_TRANSCRIPT_EXCERPT_CHARS`."""
    lines = (read_text(os.path.join(corpus_files_dir(wg), relpath)) or "").split("\n")
    taken: List[str] = []
    used = 0
    end = line - 1
    while end < len(lines) and (not taken or used < _TRANSCRIPT_EXCERPT_CHARS):
        taken.append(lines[end])
        used += len(lines[end]) + 1
        end += 1
    more = (
        f"\n\n_Continue with `read_file_section(corpus='{wg}', file='{relpath}', "
        f"start_line={end + 1})`._"
        if end < len(lines)
        else ""
    )
    body = "\n".join(taken).rstrip()
    return (
        f"# {url}\n_file:_ `{relpath}`  ·  _line:_ {line}  ·  "
        f"_session:_ {_session_label(relpath)}\n\n{body}{more}"
    )


def _transcript_from_url(wg: str, url: str) -> Optional[str]:
    """Resolve an ietfminutes.org transcript or summary page URL against the
    cached transcripts, or None if `url` is not one.

    A `#:~:text=` directive (ours, or one a browser made) names a paragraph,
    returned with what follows it; otherwise the page's sessions are listed,
    as one page holds every session of the WG at that meeting or interim
    date. The summary page is not gathered, so it lists the transcripts it
    was made from.
    """
    ref = parse_page_url(url)
    if ref is None:
        return None
    if ref.wg != wg.lower():
        return (
            f"{url} is a page for `{ref.wg}`, not `{wg}`; try "
            f"`get_by_url(corpus='{ref.wg}', url=...)`."
        )
    files_dir = corpus_files_dir(wg)
    sessions = page_sessions(files_dir, ref.key)
    if not sessions:
        return (
            f"No cached transcript for {url}: `{wg}` holds none for {ref.key}. "
            "The meeting may be outside the gathered window (`meetings` "
            "shows what is gathered)."
        )
    note = ""
    if ref.directive is not None and ref.transcript:
        found = load_page(files_dir, ref.key).locate(ref.directive)
        if found:
            excerpt = _transcript_excerpt(wg, url, *found[0])
            if len(found) > 1:
                excerpt = (
                    f"_The link's text matches {len(found)} paragraphs; this is "
                    "the earliest in time. A browser takes the first in the "
                    "page's order, which is usually but not always the same._"
                    f"\n\n{excerpt}"
                )
            return with_freshness(wg, excerpt)
        note = (
            "_The link's text directive matches nothing in the cached "
            "transcripts; the page's sessions are listed instead._\n\n"
        )
    elif not ref.transcript:
        note = (
            "_That is ietfminutes.org's AI-generated summary, which is not "
            "gathered; these are the transcripts it summarises._\n\n"
        )
    listing = []
    for relpath in sessions:
        text = read_text(os.path.join(files_dir, relpath)) or ""
        listing.append(
            f"- `{relpath}`: {_session_label(relpath)}, "
            f"{len(paragraphs(text))} paragraphs, {text.count(chr(10)) + 1} lines"
        )
    return with_freshness(
        wg,
        f"# {url}\n\n{note}The page holds {len(sessions)} `{wg}` "
        f"session{'s' if len(sessions) != 1 else ''} for {ref.key}, in time "
        "order (the page may show them in another):\n\n"
        + "\n".join(listing)
        + f"\n\nRead one with `read_file_section(corpus='{wg}', file=...)`. "
        "A link with a `#:~:text=` directive, as search hits carry, resolves "
        "to its paragraph.",
    )


def _get_chunk_batch(wg: str, requests: List[Dict[str, Any]]) -> str:
    """The `requests=` form of `get_chunk_text`. Unguarded: the caller holds the
    corpus's version pin."""
    # Defensive against the consumer passing a single dict instead of a
    # list — MCP serialisation can flatten unintentionally.
    if isinstance(requests, dict):
        requests = [requests]

    total = 0
    for req in requests:
        if not isinstance(req, dict):
            return f"Each request must be an object; got {req!r}."
        if req.get("replies") or req.get("max_messages"):
            return (
                "A request can't ask for replies: call once per message with "
                "`file`, `chunk_idx` and `replies=True`."
            )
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
        single = _get_chunk(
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
def tool_get_by_url(wg: str, url: str) -> str:  # noqa: PLR0911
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
      httpbis) use `https://www.w3.org/mid/<message-id>`. Either form
      finds the message, whichever one the list stamped.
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
    - **Transcript URL**: an
      `https://ietfminutes.org/minutes/<ietfN|YYYY-MM-DD>/<wg>-transcript.html`
      link with a `#:~:text=` directive (as search hits carry, or as a
      browser's "copy link to highlight" makes) returns the transcript
      from the paragraph it names, about 6,000 characters on. Without
      one, or for the `<wg>.html` summary page, it lists the sessions
      on that page, which holds all of the WG's sessions at the meeting
      or interim date.
    """
    # Matches the `url` column the chunker stamped at index time.
    from_transcript = _transcript_from_url(wg, url)
    if from_transcript is not None:
        return from_transcript
    matches = find_chunks_by_url(wg, url)
    if not matches and is_archive_url(url):
        stored = ArchiveUrlBridge(archive_urls(wg)).counterpart(url)
        if stored is not None:
            matches = find_chunks_by_url(wg, stored)
    if not matches and _MATERIALS_URL_RE.search(url):
        stamped = _session_block_url(wg, url)
        if stamped is None:
            return (
                f"No cached chunk for {url}: no minutes or agenda gathered in "
                f"`{wg}` lists it. It may be another group's material or a "
                "meeting outside the gathered window (`meetings` shows "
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
            else f"run `ietf-llm gather {wg} --rebuild-embeddings`"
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
            "scheme, and `www.` differences, and either archive form finds "
            "a message stored under the other. A well-formed permalink still "
            "misses when the message lives in a different corpus (gather "
            "that list and retry). If "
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

    Mirrors `drafts._newest_revision`: the `-NN` revision number is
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
def tool_get_chunk(  # noqa: PLR0911, PLR0913, PLR0917
    wg: str,
    file: Optional[str] = "",
    chunk_idx: Optional[int] = None,
    end_chunk_idx: Optional[int] = None,
    requests: Optional[List[Dict[str, Any]]] = None,
    replies: bool = False,
    max_messages: int = 20,
) -> str:
    """Get the full text of one or more chunks from a corpus — typically a
    mailing list message, an issue comment, or a draft section, as returned by
    `search_corpus`. Also fetches several at once, and the replies to a message.

    In a thread or issue file `chunk_idx` is the message's `[N]` number (0 is
    the file header); in other files chunks count from 0.

    Name them in one of two ways:
      - `file` + `chunk_idx`, adding `end_chunk_idx` for a consecutive range
        (e.g. an entire short thread).
      - `requests`, for hits across several files in one round-trip: a list of
        objects, each with `file`, `chunk_idx` and optionally `end_chunk_idx`.
    `end_chunk_idx` is inclusive, and either way a call takes at most 20 chunks,
    counted across all `requests`.

    `replies=True` (with `file` + `chunk_idx`) returns instead every transitive
    reply to that message, oldest first, with full bodies — for whether a claim
    was challenged, refuted or extended in the same thread. Thread files only;
    issue comments are linear, so read them with `end_chunk_idx`. At most
    `max_messages` replies (default 20); bodies over 4 KB are truncated.
    `read_topic(include_replies=True)` is the form that starts from a query
    rather than a message.

    Note: per-corpus digests (`digests/*.md`) are not chunked — use
    `read_digest` for those.
    """
    if requests:
        if file or chunk_idx is not None or end_chunk_idx is not None or replies:
            return (
                "Pass either `requests` or `file` + `chunk_idx`, not both; "
                "`replies=True` takes `file` + `chunk_idx`."
            )
        return _get_chunk_batch(wg, requests)
    if not file or chunk_idx is None:
        return "Pass `file` and `chunk_idx`, or a `requests` list of them."
    if replies:
        if end_chunk_idx is not None:
            return "`replies=True` starts from one message; leave out `end_chunk_idx`."
        if max_messages < 1:
            return "`max_messages` must be at least 1."
        return render_replies(wg, file, chunk_idx, max_messages)
    return _get_chunk(wg, file, chunk_idx, end_chunk_idx)


def _get_chunk(  # noqa: PLR0911
    wg: str,
    file: str,
    chunk_idx: int,
    end_chunk_idx: Optional[int] = None,
    *,
    add_nudge: bool = True,
    stale: Optional["set[str]"] = None,
) -> str:
    """`tool_get_chunk` without its guard, for a caller that already holds the
    corpus's version pin: a second guard resolves the version again and
    replaces the pin, so a publish mid-call would move the rest of the call."""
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
            else f"`ietf-llm gather {wg} --embed` hasn't been run"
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
    author: Optional[str] = None,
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
    is not part of the file. In a thread, issue or PR file the banner
    also names the message the cut fell in and the messages not yet
    read. Prefer `search_corpus` / `get_chunk_text` for very large
    files.

    `author="<substring>"` (thread, issue and PR files) returns only
    the messages whose sender's name contains it, case-insensitively,
    in full -- "everything Alice said in this thread" -- and names the
    senders it matched. It matches the name only, not the role tag after
    it, and not an email address: the files carry display names (a
    sender without one appears as the address's local part). Like
    `search_corpus(author=)` it matches the **sender**: their messages
    keep the text they quote, and someone else quoting them is not
    matched. `start_line` is still a line of the file; `max_lines` caps
    the lines returned.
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
        return hint + _read_section(path, start_line, max_lines, author)
    path = safe_path(wg, file)
    if not path:
        return f"File not found in {wg} cache: {file}"
    return append_participation_nudge(
        file, _read_section(path, start_line, max_lines, author)
    )


class _Message(NamedTuple):
    line: int
    idx: str
    name: str  # the sender, without the role tag gather appends
    kept: bool  # passes the author filter; True when there is none


# Writer headings that sit between messages but inside the preceding
# message's span (issue / PR files: after the opener, before [2]).
_INTER_MESSAGE_HEADINGS = frozenset({"## Comments", "## Discussion"})
_ROLE_TAG_RE = re.compile(r"\s*\([^()]*\)$")


def _message_header(text: str) -> Optional[Tuple[str, str]]:
    """`(idx, sender)` if `text` is a message section header. Gather escapes
    body lines that would match, so a match is a real boundary."""
    if not text.startswith("### ["):
        return None
    m = THREAD_MSG_HEADER_RE.match(text)
    if m is None:
        return None
    sender = m.group("sender")
    return m.group("idx"), _ROLE_TAG_RE.sub("", sender) or sender


def _message_list(msgs: List[_Message]) -> str:
    nums = [int(m.idx) for m in msgs]
    if len(nums) > 1 and nums == list(range(nums[0], nums[-1] + 1)):
        return f"[{nums[0]}]–[{nums[-1]}]"
    shown = ", ".join(f"[{n}]" for n in nums[:10])
    return shown + (f" and {len(nums) - 10} more" if len(nums) > 10 else "")


def _unread_messages(
    msgs: List[_Message], end: int, cut_inside: bool, line_cut: bool
) -> str:
    """The banner's pointer into the rest of a thread: the message the cut
    fell in, and the (kept) messages after it, so a caller can see what a
    follow-up read would buy without making it."""
    parts: List[str] = []
    current = [m for m in msgs if m.line <= end]
    if cut_inside and current and current[-1].kept:
        where = "" if line_cut else " there"
        parts.append(
            f"message [{current[-1].idx}] is cut short{where} "
            f"(it starts at line {current[-1].line})"
        )
    rest = [m for m in msgs if m.line > end and m.kept]
    if rest:
        verb = "is" if len(rest) == 1 else "are"
        noun = "message" if len(rest) == 1 else "messages"
        parts.append(f"{noun} {_message_list(rest)} {verb} unread")
    return ", and ".join(parts)


def _read_section(  # noqa: PLR0912, PLR0915
    path: str, start_line: int, max_lines: int, author: Optional[str] = None
) -> str:
    """A line window of `path`, bounded by `max_lines` *and* the character
    budget `get_draft` / `get_issue` use, whichever binds first. With
    `author`, only the lines of messages from a matching sender count.

    The file is streamed to the end even after the cut, to count lines and
    find the message headers, so the banner can say how much of it the
    caller has not seen.
    """
    if max_lines > MAX_LINES_HARD_CAP:
        return (
            f"max_lines={max_lines} exceeds hard cap {MAX_LINES_HARD_CAP}. "
            "Use search() or get_chunk() instead of reading huge files."
        )
    start = max(1, int(start_line))
    max_lines = max(1, max_lines)
    needle = (author or "").strip().casefold()
    msgs: List[_Message] = []
    keep = not needle
    out: List[str] = []
    budget = MAX_WINDOW_CHARS
    end = start - 1
    total = 0
    cut = False
    line_cut = False
    cut_inside = False  # the unread remainder of the cut message has text
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for total, line in enumerate(fh, 1):
            text = line.rstrip("\n")
            header = _message_header(text)
            if header is not None:
                kept = not needle or needle in header[1].casefold()
                msgs.append(_Message(total, header[0], header[1], kept))
                keep = kept
            heading = text in _INTER_MESSAGE_HEADINGS
            if not cut:
                if total < start or not keep or (needle and heading):
                    continue
                sep = 1 if out else 0  # the join newline, not owed by the first
                if len(out) < max_lines and len(text) + sep <= budget:
                    out.append(text)
                    budget -= len(text) + sep
                    end = total
                    continue
                cut = True
                if not out:
                    # A single line over the whole budget (pasted base64, a
                    # log dump) is cut rather than emitted whole, and marked,
                    # since a silently shortened line is a misquote.
                    out.append(text[:budget] + " …[line truncated]")
                    end = total
                    line_cut = True
            if msgs and msgs[-1].line <= end and text.strip() and not heading:
                cut_inside = True
    if needle and not out:
        return _no_author_match(msgs, author or "", start)
    body = "\n".join(out)
    if needle:
        body = f"{_filter_summary(msgs, author or '', start)}\n\n{body}"
    if not cut:
        return body
    pointer = _unread_messages(msgs, end, cut_inside, line_cut)
    if line_cut:
        # The rest of the line is unreachable by `start_line`, so the usual
        # "continue from the next line" banner would misstate what was read.
        notice = (
            f"**PARTIAL READ — line {end} is longer than the "
            f"{MAX_WINDOW_CHARS:,}-character budget and was cut; the rest of "
            "it cannot be reached with `start_line`."
        )
        if end < total:
            also = f", author={author!r}" if needle else ""
            notice += f" The lines after it start at `start_line={end + 1}{also}`."
        notice += "**"
        if pointer:
            notice += f" In the thread, {pointer}."
    elif needle:
        # Most lines in the window were filtered out, so the usual
        # "lines a-b (n% of the file)" would overstate what was shown.
        notice = (
            f"**PARTIAL READ — matching messages through line {end} of "
            f"{total}.** Continue with `start_line={end + 1}, "
            f"author={author!r}`{f'; {pointer}' if pointer else ''}."
        )
    else:
        notice = truncation_notice(start, end, total, f"; {pointer}" if pointer else "")
    return f"{notice}\n\n{body}\n\n{notice}"


def _no_author_match(msgs: List[_Message], author: str, start: int) -> str:
    if not msgs:
        return "`author=` filters messages, and this file has no message sections."
    if any(m.kept for m in msgs):
        return f"No message from a sender matching `{author}` at or after line {start}."
    return (
        f"No message in this file is from a sender matching `{author}`. "
        f"Senders: {_names(msgs, 30)}."
    )


def _names(msgs: List[_Message], limit: int) -> str:
    names = list(dict.fromkeys(m.name for m in msgs))
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _filter_summary(msgs: List[_Message], author: str, start: int) -> str:
    """Whom `author` matched, and how many of their messages the read
    covers when `start_line` skips some."""
    kept = [m for m in msgs if m.kept]
    before = [m for m in msgs if m.line <= start]
    in_range = [m for m in kept if m.line > start or (before and m is before[-1])]
    whom = f"{_names(in_range, 10)} (sender matching `{author}`)"
    if len(in_range) == len(kept):
        return (
            f"**Only the {len(kept)} of {len(msgs)} "
            f"{'message' if len(msgs) == 1 else 'messages'} from {whom}; "
            "the rest of the file is left out.**"
        )
    return (
        f"**Only messages from {whom} from line {start} on: {len(in_range)} of "
        f"the {len(kept)} such messages among the file's {len(msgs)}; the rest "
        "is left out.**"
    )


# --- MCP server wiring -------------------------------------------------------


def register(server: "MCPServer") -> None:
    register_tool(server, "get_chunk_text", tool_get_chunk, offline_read("Read chunk"))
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

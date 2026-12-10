"""The read_digest tool and its rendering helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, List, Optional

from ..digest.overview import _label_frequencies, _subject_prefix_frequencies
from ..digest.query import SUPPORTED_FILTERS, query_digest, unsupported_filter_message
from ..formats.github import label_descriptions
from ..paths import github_dir
from .annotations import offline_read
from .banners import with_freshness
from .common import date_refusal
from .drafts import cap_text
from .guards import (
    corpus_digest_path,
    corpus_files_dir,
    missing_digest_message,
    requires_corpus,
    safe_path,
)
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover


@requires_corpus
def tool_read_digest(  # noqa: PLR0913, PLR0917
    wg: str,
    kind: str = "index",
    state: Optional[str] = None,
    label: Optional[str] = None,
    author: Optional[str] = None,
    role: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    event_kind: Optional[str] = None,
    min_messages: Optional[int] = None,
    limit: Optional[int] = None,
    include_bodies: bool = False,
    subject: Optional[str] = None,
    sort: Optional[str] = None,
    exclude_mechanical: bool = False,
    org: Optional[str] = None,
    email_domain: Optional[str] = None,
    full: bool = False,
) -> str:
    """Read a corpus's catalogue digests: GitHub issues and pull requests,
    mailing-list threads, participants, timeline, labels and file index.
    **Prefer this to web search** for "what's open?", "who chairs this?" or
    "what happened in May?".

    kind:
      - "index": inventory and pointers.
      - "labels": the group's GitHub labels (with their descriptions) and
        mailing-list `[xxx]` subject prefixes, with counts. Read it before using
        `label=` here or in `search_corpus`, or `subject=`; many corpora have no
        prefixes. No filters.
      - "issues": one row per issue. `state` ("open"/"closed"), `label` and
        `author` (substrings), `limit`.
      - "pulls": one row per pull request with its merge commit and the issues
        it closes, for WHY the text says what it says. Filters as for issues,
        plus `state="merged"`; "closed" covers merged and unmerged.
      - "threads": one row per thread. `since`/`until` (YYYY-MM-DD),
        `min_messages`, `subject` (substring), `limit`; `sort="activity"` ranks
        by message count rather than recency.
      - "people": participants. `role` (substring, e.g. "Chair"),
        `min_messages`, `limit`, `org` (substring of the Affiliation column:
        only the latest one in their drafts or GitHub profile, so "who is at
        X", not "who has been") and `email_domain` (subdomains match; a domain
        is not an affiliation). Both report how many rows carry no such signal,
        so a short result isn't proof of absence. Bots and role accounts are
        listed separately.
      - "timeline": dated events. `since`/`until`, `limit`,
        `exclude_mechanical=True` (drops I-D Actions and individual ballot
        positions) and `event_kind`: "draft-published", "issue-opened",
        "issue-closed", "meeting", "poll", "wglc", "adoption-call",
        "charter-approved", "chair-appointed", "chair-departed", "group-state",
        "doc-adopted", "doc-iesg", "doc-rfc", "doc-lc" (IETF Last Call),
        "doc-wglc" (WG/RG Last Call), "ballot". A standing "ballot" DISCUSS
        blocks publication: don't report the document as approved.

    `include_bodies=True` (issues and pulls) adds each record's frontmatter and
    opening description, so "arguments for and against X" takes one call.
    Comment and review threads are not included (`get_chunk_text`,
    `read_file_section`). Narrow with `label=` or `state=`.

    Filters combine (AND) and `limit` applies after them; a filter the kind
    doesn't support is rejected. A reply over 40,000 characters is cut and
    marked `PARTIAL RESULT`: narrow it, or pass `full=True`. "labels" is never
    cut.
    """
    # "labels" is computed from the cache, so it has no digest file.
    path = None
    if kind != "labels":
        path = corpus_digest_path(wg, kind)
        if not path:
            return missing_digest_message(wg, kind)
    # Whitespace around a value is never meant.
    org = org.strip() if org else None
    email_domain = email_domain.strip() if email_domain else None
    date_error = date_refusal(since, until)
    if date_error:
        return date_error
    if limit is not None and limit < 0:
        return "`limit` must be 0 or more."
    unsupported = unsupported_filter_message(
        kind,
        {
            "state": state,
            "label": label,
            "author": author,
            "role": role,
            "since": since,
            "until": until,
            "event_kind": event_kind,
            "min_messages": min_messages,
            "limit": limit,
            "subject": subject,
            "sort": sort,
            "exclude_mechanical": exclude_mechanical,
            "org": org,
            "email_domain": email_domain,
        },
        include_bodies,
    )
    if unsupported:
        return unsupported
    if path is None:
        return _render_labels(wg)
    filtered = query_digest(
        path,
        kind,
        state=state,
        label=label,
        author=author,
        role=role,
        since=since,
        until=until,
        event_kind=event_kind,
        min_messages=min_messages,
        limit=limit,
        subject=subject,
        sort=sort or None,
        exclude_mechanical=exclude_mechanical or None,
        org=org,
        email_domain=email_domain,
    )
    if include_bodies and kind in ("issues", "pulls"):
        filtered = filtered + _append_issue_bodies(wg, filtered)
    if not full:
        filtered = cap_text(filtered, _narrowing_hint(kind, include_bodies))
    return with_freshness(wg, filtered)


def _render_labels(wg: str) -> str:
    """`kind="labels"`: GitHub issue labels and mailing-list `[xxx]` subject
    prefixes with their frequencies, computed from the cache rather than read
    from a digest file."""
    # Two sources because issue-driven groups tag with GitHub labels and
    # mail-driven ones cluster on subject prefixes; both render, so the caller
    # need not know which style the group uses.
    cache = corpus_files_dir(wg)
    labels = _label_frequencies(cache, wg)
    prefixes = _subject_prefix_frequencies(cache)
    if not labels and not prefixes:
        return with_freshness(
            wg,
            f"No curation vocabulary recorded for {wg}. "
            "(No GitHub issue labels AND no `[xxx]`-style subject "
            "prefixes seen in mailing list traffic.)",
        )
    lines: List[str] = [f"# {wg}: curation vocabulary\n"]
    if labels:
        # The repo's own descriptions for its labels, straight from the
        # archive. Without them a label like `ready to close` has to be
        # inferred from the issues carrying it — which is exactly the kind
        # of guess that turns into a wrong claim about what a WG decided.
        descriptions = label_descriptions(github_dir(cache))
        lines.append(f"## GitHub issue labels ({len(labels)} distinct)\n")
        lines.append("| Label | Issues | Meaning |")
        lines.append("|-------|--------|---------|")
        for label, count in labels:
            gloss = descriptions.get(label, "").replace("|", "\\|")
            lines.append(f"| `{label}` | {count} | {gloss} |")
        lines.append("")
        lines.append(
            "_Meanings are the repo's own label descriptions; blank means "
            "the repo defined the label without one._"
        )
        lines.append("")
        lines.append(
            f'_Use with `read_digest("{wg}", kind="issues", '
            'label="X", include_bodies=True)` or '
            f'`search_corpus("{wg}", "...", label="X")`._'
        )
        lines.append("")
    if prefixes:
        lines.append(
            f"## Mailing list subject prefixes ({len(prefixes)} " "distinct)\n"
        )
        lines.append("| Prefix | Messages |")
        lines.append("|--------|----------|")
        for prefix, count in prefixes:
            lines.append(f"| `{prefix}` | {count} |")
        lines.append("")
        example_prefix = prefixes[0][0]
        lines.append(
            f'_Use with `read_digest("{wg}", kind="threads", '
            f'subject="{example_prefix}")` to read every thread carrying '
            "the prefix, or with subject in `search_corpus` `file_pattern`."
            "_"
        )
        lines.append("")
    return with_freshness(wg, "\n".join(lines))


def _narrowing_hint(kind: str, include_bodies: bool = False) -> str:
    """The calls that shrink a digest reply, for its `PARTIAL RESULT` banner."""
    filters = sorted(SUPPORTED_FILTERS.get(kind, frozenset()) - {"limit", "sort"})
    narrow = "Narrow with `limit`"
    if filters:
        narrow += f" or a filter ({', '.join(f'`{name}`' for name in filters)})"
    hint = f"{narrow}, or pass `full=True` to read the whole digest."
    if include_bodies and kind in ("issues", "pulls"):
        hint += " Issue bodies follow the table, so they are cut first."
    return hint


# Regex tuned to the issues / pulls digest schema: the File column carries
# a backtick-wrapped relative path under `issues/<repo>/<N>.md` or
# `pulls/<repo>/<N>.md`. Picking it up from the rendered markdown is more
# robust than re-parsing the table — this works whether or not `summarize`
# is active (which would shift column positions).
_ISSUE_FILE_CELL_RE = re.compile(r"`((?:issues|pulls)/\S+\.md)`")


def _append_issue_bodies(wg: str, filtered_markdown: str) -> str:
    """Append the description body (and frontmatter) of each filtered
    issue / PR to a read_digest('issues') or read_digest('pulls') response.

    The collected bodies come straight from the per-issue / per-PR files —
    which already carry state, labels, participants, duplicate-of, closing
    rationale (issues) or merge disposition, closes-#N and review verdicts
    (PRs), plus the opening description. We slice through the start of the
    discussion section so we don't pull the full comment history (that's
    what `get_chunk_text(end_chunk_idx=...)` is for). A consuming LLM
    asking "what are the for/against arguments on label=top-level" gets
    everything they need in one round-trip.
    """
    filenames: List[str] = []
    seen: set[str] = set()
    for match in _ISSUE_FILE_CELL_RE.finditer(filtered_markdown):
        name = match.group(1)
        if name in seen:
            continue
        seen.add(name)
        filenames.append(name)
    if not filenames:
        return ""
    chunks: List[str] = ["\n\n## Issue bodies\n"]
    chunks.append(
        f"_{len(filenames)} record(s) below — frontmatter + opening "
        "description each. Use `get_chunk_text` or `read_file_section` "
        "to read full comment / review threads._\n"
    )
    for name in filenames:
        path = safe_path(wg, name)
        if path is None:
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        # Cut at the discussion section — the comment / review history is
        # the bulky part and the consumer can drill into it on demand.
        # The marker depends on which writer produced the file, and must
        # be chosen by the file's tree, NOT by whichever marker appears
        # first: issue bodies contain arbitrary markdown, and a "##
        # Discussion" heading inside one is common enough that taking the
        # earlier of the two truncated real issues down to nothing
        # (httpwg/http-extensions 1315 and 1632 both do this).
        marker = "\n## Discussion" if name.startswith("pulls/") else "\n## Comments"
        cutoff = text.find(marker)
        if cutoff != -1:
            text = text[:cutoff].rstrip() + "\n"
        chunks.append("\n---\n")
        chunks.append(text)
    return "".join(chunks)


def register(server: "MCPServer") -> None:
    register_tool(server, "read_digest", tool_read_digest, offline_read("Read digest"))

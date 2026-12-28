"""Semantic search over the full text of the RFC series, and section reads.

Two tools over the imported RFC corpus (issue #230), both read-only and
offline:

  `search_rfc_text`   what the documents *say* — semantic, passage-level
  `get_rfc_section`   you already have the citation — read that section

Three shaping decisions worth stating.

**Results are sections, not chunks.** A chunk is an embedding unit, not a
citable one: rows store text trimmed of the chunker's carried-forward
overlap, and 23% of trimmed rows begin mid-sentence. Assembling a section
from its rows restores the original wrapping exactly, so what a caller sees
begins where the section begins.

**Documents are ranked, not passages.** Ordering an RFC by its single best
section lets one that mentions a topic tie one that is about it; see
`singletons.rfc_rank` for the scheme and the numbers.

**Obsoleted RFCs are marked, never hidden.** The corpus is the whole series,
so a caching query surfaces RFC 2616 alongside 9111. Dropping superseded
documents would be wrong — sometimes the old text is what you want — but
letting one be cited as current is worse, so every hit carries its status.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..embeddings.query_model import accepted_query_model, stand_in_note
from ..embeddings.search import embed_query, index_model
from ..embeddings.search import search as _search
from ..embeddings.storage import (
    META_SOURCE_BUILD,
    META_SOURCE_COMMIT,
    read_meta,
    section_outline,
    section_rows,
)
from ..log import Verbosity
from ..singletons.rfc_rank import rank_documents
from ..singletons.rfcs import rfc_num_to_name
from ..store.corpus import store_capabilities
from ..store.singleton import RFC_META, RFC_TEXT, pins_singletons
from .annotations import offline_read
from .common import LooseParam, LooseStr, float_section_note, loose_str
from .offload import offload_tool
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

#: The corpus name the imported RFC series is installed under.
RFC_CORPUS = "rfcs"

#: Chunks retrieved before aggregation. Deep enough that a document with
#: several relevant sections can show them, shallow enough that ranking
#: stays cheap.
_RETRIEVE_CHUNKS = 200

#: Sections shown per RFC in a result list.
_SECTIONS_PER_RFC = 3

_SNIPPET_CHARS = 320

#: Ceilings on the caller-supplied result size. Without them `limit=200,
#: snippet_chars=10**9` renders whole sections for up to 200 RFCs. Matches the
#: `_MAX_SEARCH_K` approach in `mcp/search.py`: clamp, don't refuse.
_MAX_LIMIT = 50
_MAX_SECTIONS_PER_RFC = 10
_MAX_SNIPPET_CHARS = 2000

#: Budget for the whole reply, the figure `get_draft` / `get_issue` /
#: `read_file_section` use, so one search cannot return ten times a document
#: read.
_MAX_REPLY_CHARS = 40_000

#: `Section 7.2`, `§7.2`, `7.2.`, `sec 7.2`, `Appendix A` all mean the label
#: the index stores, which is bare: `7.2`, `A`.
_ASK_RE = re.compile(
    r"^\s*(?:§+\s*|sec(?:tion)?\.?\s+|appendix\s+|annex\s+)?([0-9A-Za-z][0-9A-Za-z.]*?)\.?\s*$",
    re.IGNORECASE,
)


def normalise_section(ask: str) -> Optional[str]:
    """Turn what a caller typed into the label the index stores."""
    match = _ASK_RE.match(ask or "")
    if not match:
        return None
    label = match.group(1)
    # Appendix labels are upper-case in the source; numeric ones are digits
    # and dots, which `upper()` leaves alone.
    return label.upper() if label[:1].isalpha() else label


#: An RFC identifier as the index stores it: digits, and for two chunks in
#: the whole corpus a trailing letter (`17a`). Accepts "9110", "RFC9110",
#: "rfc 9110".
_NUMBER_RE = re.compile(r"^\s*(?:rfc[\s-]*)?(\d+)([a-z])?\s*$", re.IGNORECASE)


def rfc_file(number: str) -> Optional[str]:
    """The corpus filename for an RFC number.

    The suffix is preserved rather than parsed away. `format.py` and the
    importer take care to keep `rfc` a string precisely because of `17a`, and
    coercing to `int` here would send `get_rfc_section("17a")` to `rfc17.txt`
    — undoing that care at the last step, for the only two chunks it exists
    for.
    """
    match = _NUMBER_RE.match(str(number))
    if not match:
        return None
    return f"rfc{int(match.group(1))}{(match.group(2) or '').lower()}.txt"


def status_note(number: str) -> str:
    """`(obsoleted by RFC 9111)` or "" — the citation guard.

    Read from the `_rfc/` metadata mirror, which is a separate singleton from
    the text corpus, so this stays accurate between corpus refreshes.
    """
    from ..singletons.rfcs import _load  # noqa: PLC0415

    data = _load()
    if data is None:
        return ""
    name = rfc_num_to_name(number)
    by = data.obsoleted_by.get(name) or []
    if by:
        return f"  **obsoleted by {', '.join(by)}**"
    return ""


def _title_of(number: str) -> str:
    from ..singletons.rfcs import _load  # noqa: PLC0415

    data = _load()
    if data is None:
        return ""
    return str((data.rfcs.get(rfc_num_to_name(number)) or {}).get("title", ""))


def _citations_of(number: str) -> int:
    from ..singletons.rfcs import _load  # noqa: PLC0415

    data = _load()
    if data is None:
        return 0
    return len(data.inbound_refs(rfc_num_to_name(number), True))


def _number_of(file: str) -> str:
    return file[3:-4] if file.startswith("rfc") and file.endswith(".txt") else file


def model_unavailable(model_id: str) -> str:
    """The reply when the index exists but the query could not be embedded for
    it: an outage of the semantic search, not an empty result."""
    stand_in = accepted_query_model(model_id)
    if stand_in:
        why = (
            f"and this server embeds queries for it with `{stand_in}` "
            "(`IETF_LLM_QUERY_MODEL`): that embedding request failed (see the "
            "server log). "
        )
    else:
        why = (
            "and the query could not be embedded with it: this server cannot "
            "load the model, or the embedding request failed (see the server "
            "log). " + stand_in_note(model_id)
        )
    return (
        "`search_rfc_text` is unavailable, so no search was run "
        '(this is not a "no hits" result). The RFC full-text index was built '
        f"with the embedding model `{model_id}`, {why}"
        '`grep_corpus(corpus="rfcs")` (exact phrases) and `get_rfc_section` '
        "do not embed and still work, as does `search_rfc_index`."
    )


def not_available(what: str) -> str:
    """The reply when the RFC full-text corpus is absent altogether, as distinct
    from a query it has no answer to. Says how it gets here on this backend."""
    if store_capabilities().publishes_remotely:
        how = (
            "it has not been published to this deployment's store; whoever "
            "runs the gathers publishes it with `ietf-llm init` "
            "(about a 285 MB download)"
        )
    else:
        how = (
            "it is not installed on this server; `ietf-llm init` installs it "
            "(about a 285 MB download)"
        )
    return (
        f"The RFC full-text corpus is not available, so {what} cannot run: {how}. "
        "`search_rfc_index` searches titles and keywords either way."
    )


def provenance_line() -> str:
    """One line naming the snapshot this text came from.

    A citation should be pinnable to a version of the source, and this corpus
    is a monthly snapshot of a series that keeps growing: without the build
    id a caller cannot tell an August corpus from a September one, and cannot
    tell "this RFC does not exist" from "this snapshot predates it". The
    build id is also the upstream release tag, so it resolves to the exact
    artifact this was assembled from.
    """
    meta = read_meta(RFC_CORPUS, (META_SOURCE_BUILD, META_SOURCE_COMMIT))
    build = meta.get(META_SOURCE_BUILD)
    if not build:
        return ""
    stamp = build
    if len(build) >= 8 and build[:8].isdigit():
        stamp = f"{build[:4]}-{build[4:6]}-{build[6:8]}"
    commit = meta.get(META_SOURCE_COMMIT, "")
    tail = f", rfc.fyi {commit[:8]}" if commit else ""
    return (
        f"Text from the RFC-series snapshot built {stamp} "
        f"(`index-{build}`{tail}). An RFC published since then is not in it — "
        "`get_rfc_info` is the authority on whether one exists."
    )


def section_text(number: str, section: Optional[str]) -> Optional[str]:
    """Assemble one section from its rows, in document order.

    Rows hold text trimmed of the chunker's overlap, so concatenating them
    reproduces the section as published — which is why this exists rather
    than a caller reading a single chunk.
    """
    file = rfc_file(number)
    if file is None:
        return None
    rows = section_rows(RFC_CORPUS, file, section)
    if not rows:
        return None
    return "\n".join(text for _idx, text in rows).strip()


def matched_passage(
    number: str, section: Optional[str], chunk_idx: int
) -> Optional[str]:
    """The text from the matched chunk to the end of its section, or None.

    What the search matched is one chunk, not the section's opening. A leading
    `…` marks a passage that starts partway through its section.
    """
    file = rfc_file(number)
    if file is None:
        return None
    rows = section_rows(RFC_CORPUS, file, section)
    for pos, (idx, _text) in enumerate(rows):
        if idx == chunk_idx:
            text = "\n".join(t for _i, t in rows[pos:]).strip()
            return f"… {text}" if pos else text
    return None


def _outline(number: str) -> List[Tuple[str, str, int]]:
    """`(section, title, characters)` for every indexed section of an RFC."""
    file = rfc_file(number)
    if file is None:
        return []
    return section_outline(RFC_CORPUS, file)


def _render_outline(number: str, rows: List[Tuple[str, str, int]]) -> str:
    lines = [
        f"## RFC {number} — indexed sections{status_note(number)}",
        "",
        "| Section | Title | Chars |",
        "|---|---|---|",
    ]
    lines += [f"| {sec} | {title} | {size:,} |" for sec, title, size in rows]
    lines.append("")
    lines.append(
        "_Front and back matter (status, copyright, authors' addresses, the "
        "reference list) is not indexed, so a gap here means that section "
        "exists in the document but is not searchable._"
    )
    provenance = provenance_line()
    if provenance:
        lines.append("")
        lines.append(f"_{provenance}_")
    return "\n".join(lines)


def _clamp(name: str, value: Any, hi: int, default: int, notes: List[str]) -> int:
    """`value` as an int in `[1, hi]`; a non-number falls back to `default`.
    Anything changed is recorded in `notes` so the reply can say so."""
    try:
        wanted = int(value)
    except (TypeError, ValueError):
        notes.append(f"{name}={value!r} is not a number; using {default}")
        return default
    clamped = max(1, min(wanted, hi))
    if clamped != wanted:
        notes.append(f"{name} {wanted} clamped to {clamped}")
    return clamped


def _render_results(
    entries: List[Any], sections_per_rfc: int, snippet_chars: int, used: int
) -> Tuple[List[str], int, int]:
    """`(lines, rfcs_shown, sections_skipped)` for the ranked RFCs, stopping
    once the reply would pass `_MAX_REPLY_CHARS`.

    The clamps bound each term but not their product (200 retrieved chunks
    can still render ~400 KB), so the reply carries its own budget. The first
    section is always shown, so a hit is never answered with nothing; skipped
    sections are counted from the section lists without being read.
    """
    out: List[str] = []
    shown = 0
    skipped = 0
    full = False
    for entry in entries:
        number = entry.doc
        title = _title_of(number)
        # The title comes from the `_rfc/` metadata mirror, a separate
        # singleton — on a machine that has the text corpus but has not
        # mirrored the metadata yet, it is empty, and a dangling em-dash is
        # worse than no title at all.
        heading = f"## RFC {number} — {title}" if title else f"## RFC {number}"
        heading += status_note(number)
        seen: Dict[Optional[str], Any] = {}
        for hit in entry.hits:
            if hit.section not in seen:
                seen[hit.section] = hit
            if len(seen) >= sections_per_rfc:
                break
        pending: Optional[str] = heading
        for sec, hit in seen.items():
            if full:
                skipped += 1
                continue
            label = f"§{sec}" if sec else "(unsectioned)"
            body = matched_passage(number, sec, hit.chunk_idx) or hit.snippet
            snippet = " ".join(body.split())[:snippet_chars]
            lines = [
                f"- **{label} {hit.title}** — score {hit.score:.3f}",
                f"  {snippet}…",
            ]
            cost = sum(len(ln) + 1 for ln in lines)
            if pending is not None:
                cost += len(pending) + 1
            if out and used + cost > _MAX_REPLY_CHARS:
                full = True
                skipped += 1
                continue
            if pending is not None:
                out.append(pending)
                pending = None
                shown += 1
            out += lines
            used += cost
        if pending is None:
            out.append("")
            used += 1
    return out, shown, skipped


@pins_singletons(RFC_TEXT, RFC_META)
def tool_search_rfc_text(
    query: str,
    rfc: Optional[LooseParam] = None,
    limit: int = 10,
    sections_per_rfc: int = _SECTIONS_PER_RFC,
    snippet_chars: int = _SNIPPET_CHARS,
) -> str:
    """Search **what RFCs say**, semantically, over the full text of the
    whole series — returning the RFCs that answer the query, each with
    the sections that matched.

    Distinct from its two neighbours, and the difference matters:

      - `search_rfc_index` searches **titles and keywords** only. Reach
        for it to find *which* document something is ("which RFC is
        HTTP caching", "RFCs from the TLS WG"), and to filter by status
        / stream / level / group.
      - `search_corpus` searches **one gathered Working Group's own
        discussion** — mail, issues, drafts. Reach for it for what a
        group said about a topic.
      - This tool searches the **published text of every RFC**. Reach
        for it when the question is what the specifications actually
        say: "when must a cache not store a response", "how does QUIC
        do key update".

    **This is semantic, not literal.** It ranks passages by embedding
    similarity and never matches a string, so it cannot answer "which
    RFCs contain this exact sentence" or support a claim that some
    wording appears nowhere in the series. For either of those use
    `grep_corpus(corpus="rfcs", pattern=…)`, which scans the same text
    literally, matches across the 72-column wrap, and reports the number
    of RFCs it scanned so a zero means something.

    `rfc` narrows to a single document, which turns this into
    search-within-this-RFC — useful when the document is large.

    A reply that says this search is **unavailable** (the query could not
    be embedded with the index's model) ran no search: it is not "no
    hits", and `grep_corpus` and `get_rfc_section` still work.

    Result size is clamped: `limit` to 50 RFCs, `sections_per_rfc` to 10
    and `snippet_chars` to 2000; the reply says when one was clamped.
    The reply as a whole stops at about 40,000 characters, and says how
    many sections it left out.

    Results are **sections**, ranked by document. Each snippet is the
    passage that matched (from the matching chunk onward, up to
    `snippet_chars`), so most hits need no follow-up read; use
    `get_rfc_section` for the rest of a section or before quoting at
    length.

    Obsoleted RFCs are included and **marked**; the series is the whole
    historical record, so check the marker before citing anything as
    current.
    """
    notes: List[str] = []
    limit = _clamp("limit", limit, _MAX_LIMIT, 10, notes)
    sections_per_rfc = _clamp(
        "sections_per_rfc",
        sections_per_rfc,
        _MAX_SECTIONS_PER_RFC,
        _SECTIONS_PER_RFC,
        notes,
    )
    snippet_chars = _clamp(
        "snippet_chars", snippet_chars, _MAX_SNIPPET_CHARS, _SNIPPET_CHARS, notes
    )
    file_pattern = rfc_file(rfc) if rfc else None
    if rfc and file_pattern is None:
        return f"'{rfc}' is not an RFC number."
    model = index_model(RFC_CORPUS)
    if model is None:
        return not_available("semantic search over RFC text")
    q_vec = embed_query(model, query, Verbosity.QUIET, corpus=RFC_CORPUS)
    if q_vec is None:
        return model_unavailable(model)
    hits = _search(
        RFC_CORPUS,
        query,
        k=_RETRIEVE_CHUNKS,
        file_pattern=file_pattern,
        diversify=False,
        q_vec=q_vec,
        q_model=model,
    )
    if not hits:
        return f"No hits for {query!r} in the RFC series text."

    ranked = rank_documents(
        query,
        hits,
        doc_of=lambda h: _number_of(h.file),
        score_of=lambda h: h.score,
        title_of=_title_of,
        citations_of=_citations_of,
    )

    out: List[str] = [f"# RFC full-text search: {query!r}", ""]
    body, shown, skipped = _render_results(
        ranked[:limit], sections_per_rfc, snippet_chars, len(out[0]) + 1
    )
    out += body
    out.append(
        f"_{len(ranked)} RFCs matched; showing {shown}. "
        "Each snippet is the passage that matched, cut at `snippet_chars`; a "
        "leading … means it starts partway through its section. Read the "
        "section with `get_rfc_section` before quoting beyond it._"
    )
    if notes:
        out.append("")
        out.append(f"_Adjusted: {'; '.join(notes)}._")
    provenance = provenance_line()
    if provenance:
        out.append("")
        out.append(f"_{provenance}_")
    if skipped:
        # Banner at both ends, like read_file_section: a client that cuts the
        # reply further eats the tail first, and this must survive that.
        notice = (
            f"**PARTIAL RESULT — reply cut at the {_MAX_REPLY_CHARS:,}-character "
            f"budget; {skipped} more section{'s' if skipped != 1 else ''} not "
            "shown. Narrow the query (`rfc=` limits it to one document), or "
            "lower `limit` / `snippet_chars`.**"
        )
        out = [notice, ""] + out + ["", notice]
    return "\n".join(out)


@pins_singletons(RFC_TEXT, RFC_META)
def tool_get_rfc_section(number: str, section: Optional[str] = None) -> str:
    rows = _outline(number)
    if not rows:
        if index_model(RFC_CORPUS) is None:
            return not_available("reading RFC sections")
        return (
            f"No indexed text for RFC {number}: that RFC is not in the "
            "RFC-series text corpus (a very old RFC may carry no section "
            "headings at all)."
        )
    if not section:
        return _render_outline(number, rows)

    label = normalise_section(section)
    if label is None:
        return f"'{section}' is not a section label."
    wanted = [r for r in rows if r[0] == label or r[0].startswith(label + ".")]
    if not wanted:
        # The caller's citation may be real but unindexed (front/back matter),
        # or simply wrong. Showing what *is* there answers both without
        # guessing which.
        return f"RFC {number} has no indexed section {label}.\n\n" + _render_outline(
            number, rows
        )
    parts = [f"# RFC {number} §{label}{status_note(number)}", ""]
    for sec, title, _size in wanted:
        body = section_text(number, sec)
        if not body:
            continue
        parts.append(f"## {sec}. {title}")
        parts.append("")
        parts.append(body)
        parts.append("")
    provenance = provenance_line()
    if provenance:
        parts.append(f"_{provenance}_")
    return "\n".join(parts)


def register(server: "MCPServer") -> None:
    register_tool(
        server, "search_rfc_text", tool_search_rfc_text, offline_read("Search RFC text")
    )

    @server.tool(**offline_read("Read RFC section"))
    async def get_rfc_section(rfc: LooseStr, section: Optional[LooseStr] = None) -> str:
        """Read one section of an RFC from the local text corpus, offline.

        `rfc` is an RFC number ("9111"). Pass `section` as a **string**: the
        label as cited, `"7.2"`. The `Section ` or `§` prefix is optional, so
        `"7.2"`, `"§7.2"`, `"Section 7.2"` and `"Appendix A"` all work. A
        parent label returns it and everything beneath it, so `section="7"`
        gives §7, §7.1, §7.2…

        A JSON number (`7`, `7.2`) is tolerated, but a number drops trailing
        zeros, so `7.10` arrives as `7.1` and reads the wrong section; the
        reply carries a note when a non-integer number is received.

        With no `section`, returns that RFC's indexed outline: every section
        with its title and size. That is the way to find the citation you
        want, and it is also what a miss returns — so a wrong or unindexed
        label shows you what *is* available instead of a bare negative.

        **Not every section is indexed.** Front and back matter — status of
        this memo, copyright, authors' addresses, the reference list — is
        excluded, so a gap in the numbering means "exists but not
        searchable", not "does not exist".

        This is the document text, so it *is* quotable — unlike `get_rfc_info`,
        which returns catalogue metadata only.
        """
        return float_section_note(section) + await offload_tool(
            tool_get_rfc_section, loose_str(rfc), loose_str(section)
        )

    def _get_rfc_section_sync(rfc: LooseStr, section: Optional[LooseStr] = None) -> str:
        return float_section_note(section) + tool_get_rfc_section(
            loose_str(rfc), loose_str(section)
        )

    get_rfc_section._ietf_sync = (  # pyrefly: ignore[missing-attribute]
        _get_rfc_section_sync
    )

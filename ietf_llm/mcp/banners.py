"""The notes the MCP tools put around a response: the freshness, in-flight
refresh and coverage lines, the timeout and index-rebuild caveats, and the
grounding and participation nudges."""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import coverage
from ..config.service import deployment_mode, gather_suggestion
from ..digest.query import parse_md_tables
from ..embeddings import probe_index
from ..freshness import last_gathered
from ..paths import valid_corpus_name
from ..people.positions import file_supports_tally
from .guards import corpus_digest_path, corpus_files_dir
from .session import stage_phrase, store_is_local

#: Cache older than this prompts the warning. Picked to be long enough
#: that day-to-day reading doesn't constantly nag, but short enough that
#: month-old material gets flagged before a user trusts it.
STALE_AFTER_DAYS = 7


def _humanize_age(age_days: int) -> str:
    """`today` / `1 day ago` / `N days ago`."""
    if age_days <= 0:
        return "today"
    if age_days == 1:
        return "1 day ago"
    return f"{age_days} days ago"


def _stale_warning(wg: str, age_days: int, date: str) -> str:
    """The escalated, stale-cache warning line (with refresh prompt)."""
    return (
        f"⚠ {wg} cache last gathered {age_days} days ago "
        f"({date}); {gather_suggestion(wg, purpose='to refresh')}."
    )


def _staleness_warning_for(
    when: Optional[datetime], wg: str, threshold_days: int
) -> Optional[str]:
    if when is None:
        return None
    age_days = (datetime.now(timezone.utc) - when).days
    if age_days < threshold_days:
        return None
    return _stale_warning(wg, age_days, when.strftime("%Y-%m-%d"))


def staleness_warning(wg: str, threshold_days: int = STALE_AFTER_DAYS) -> Optional[str]:
    """Return a one-line warning if `wg`'s current version (resolved through
    the `CorpusStore` seam) is older than the threshold.

    Returns None when the cache is fresh, or when we have no record of
    when it was last gathered (see module docstring for why we don't
    warn on absence). Single line — callers prepend or print as-is.
    """
    return _staleness_warning_for(last_gathered(wg), wg, threshold_days)


def freshness_line(wg: str, threshold_days: int = STALE_AFTER_DAYS) -> Optional[str]:
    """A one-line freshness note for *every* top-level tool response.

    Always reports when the corpus was gathered, so a consumer knows the
    floor on their view (a question like "what happened today" is shaped
    by it). Escalates to the `staleness_warning` refresh prompt once the
    cache is older than `threshold_days`. Returns None only when there is
    no record of the gather time (absence is silent — see module docstring).
    """
    when = last_gathered(wg)
    if when is None:
        return None
    age_days = (datetime.now(timezone.utc) - when).days
    date = when.strftime("%Y-%m-%d")
    if age_days >= threshold_days:
        return _stale_warning(wg, age_days, date)
    return f"_{wg} corpus gathered {date} ({_humanize_age(age_days)})._"


def index_rebuilding_note(wg: str) -> Optional[str]:
    """Caveat for an empty index-backed read when a gather is running and the
    index cannot be served yet (absent / mid-rebuild), else None.

    With the atomic index swap a re-gather keeps the previous index servable
    throughout, so this is a safety net (e.g. a legacy in-place index that never
    completed): it turns a bare "no results" into "not ready yet"."""
    from ..gather import runner as gather_runner  # noqa: PLC0415

    status = gather_runner.local_inflight(wg)
    if not status or probe_index(wg):
        return None
    phrase = stage_phrase(status) or "in progress"
    return (
        f"the search index for '{wg}' is being rebuilt ({phrase}) and isn't ready "
        f'yet — retry once `gather_status(corpus="{wg}")` reports `done`'
    )


def timeout_inflight_note(
    fn: Callable[..., str], args: "tuple[Any, ...]"
) -> Optional[str]:
    """A clearer read-timeout message when the slow call was a per-corpus read
    and a gather for that corpus is running, else None.

    Names the stage so "still gathering" is distinguishable from "server fell
    over" — the exact ambiguity a client hits when a read stalls mid-gather. The
    gather runs in a subprocess, so the server stays responsive and this
    deadline fires cleanly; the read was slow because it touched the cache
    mid-rebuild."""
    if not args:
        return None
    corpus = args[0]
    if not isinstance(corpus, str) or not corpus.strip():
        return None
    from ..gather import runner as gather_runner  # noqa: PLC0415

    if not valid_corpus_name(corpus):
        return None
    status = gather_runner.local_inflight(corpus)
    if not status:
        return None
    phrase = stage_phrase(status) or "in progress"
    return (
        f"(The read timed out because a gather for '{corpus}' is still running "
        f"({phrase}) — not because the server is unresponsive. "
        f'Retry once `gather_status(corpus="{corpus}")` reports `done`.)'
    )


def _banner_stage(status: Dict[str, Any]) -> str:
    """The stage as the banner shows it, `stage 5/19: mail`. The banner already
    sits in parentheses, so `stage_phrase`'s own `(name)` would nest."""
    idx = status.get("stage_index") or 0
    total = status.get("stage_total")
    stage = status.get("stage")
    if total and idx:
        return f"stage {idx}/{total}" + (f": {stage}" if stage else "")
    if stage:
        return f"stage: {stage}"
    return "in progress"


def _inflight_refresh_note(wg: str) -> Optional[str]:
    """One-line caveat when a gather for `wg` is running in this process *right
    now*, worded for what a reader can actually see on the active backend.

    Local: `LocalCorpusStore.publish` is a no-op and the gather writes into the
    live cache, so files change in place between calls (counts and file lists
    included); only the search index is swapped atomically. Cloud: readers see
    the last *published* version, so the answer is the previous one, whole.

    Network-free: keys off `local_inflight`, the in-process job registry, so it
    adds no control-plane round-trip to the read path. Best-effort, and
    deliberately in-process-scoped: a gather running in a *separate* process (a
    `ietf-llm gather <corpus>` CLI run sharing the same cache, or another cloud host)
    writes a status record that `gather_status` reports, but reading that file
    on every response is not worth flagging the rare case, so it is unflagged
    here.
    """
    from ..gather import runner as gather_runner  # noqa: PLC0415

    status = gather_runner.local_inflight(wg)
    if not status:
        return None
    where = _banner_stage(status)
    poll = f'poll `gather_status(corpus="{wg}")`'
    if store_is_local():
        search = (
            "search uses the previous index until it is swapped"
            if probe_index(wg)
            else "there is no search index until this run builds one"
        )
        return (
            f"⚠ A refresh is running now ({where}) — any gather date shown is "
            "the previous gather's, files are updated in place (counts and file "
            f"lists can change between calls), and {search} "
            f"({poll} for `done`)."
        )
    return (
        f"⚠ A refresh is running now ({where}) — the snapshot above is the "
        f"*previous* gather, not this run, and won't include the new material "
        f"until it reports `done` ({poll})."
    )


def with_freshness(
    wg: str, body: str, *, sources: "coverage.Sources | None" = None
) -> str:
    """Prepend the freshness line (gather date, escalating to a refresh
    warning when stale) plus the coverage window floor to a tool response.

    The coverage line tells a client how far *back* the corpus reaches — the
    floor on its view — so it knows to re-gather deeper rather than treat
    absence of older activity as "it didn't happen". Best-effort: a failure
    resolving the files dir (e.g. a version vanished mid-request) just omits
    the coverage line, like a missing freshness sentinel.

    `sources` lets a caller that has already inventoried the corpus (overview)
    pass it in, so the window line reuses that scan instead of redoing it.

    Top-level tools call this; pivot tools (get_chunk_text,
    read_file_section) skip it because the line has already been seen on
    the call that surfaced the file in the first place.
    """
    try:
        window = coverage.window_line(wg, corpus_files_dir(wg), sources=sources)
    except OSError:
        window = None
    head = "\n".join(
        part
        for part in (freshness_line(wg), _inflight_refresh_note(wg), window)
        if part
    )
    if not head:
        return body
    return f"{head}\n\n{body}"


def thread_sizes(wg: str) -> Dict[str, Tuple[str, str]]:
    """`{file: (msgs, participants)}` from the threads digest, so the
    read_topic thread map can show real thread size, not just how many
    chunks matched the query. Empty when there's no threads digest."""
    path = corpus_digest_path(wg, "threads")
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            sections = parse_md_tables(fh.read())
    except OSError:
        return {}
    out: Dict[str, Tuple[str, str]] = {}
    for section in sections:
        cols = [c.lower() for c in section.columns]
        if "file" not in cols or "msgs" not in cols:
            continue
        i_file, i_msgs = cols.index("file"), cols.index("msgs")
        i_part = cols.index("participants") if "participants" in cols else None
        for row in section.rows:
            if i_file >= len(row):
                continue
            file = row[i_file].strip().strip("`")
            msgs = row[i_msgs] if i_msgs < len(row) else ""
            part = row[i_part] if i_part is not None and i_part < len(row) else ""
            out[file] = (msgs, part)
    return out


# Grounding-frame thresholds — the point past which a thread is too big to
# safely read level-of-support / individual positions off narrative snippets.
# Deliberately low at 20 msgs / 8 participants: a TLS-sized bar (say 40/15)
# clears routinely in a busy group but a quiet WG would never reach it, so
# these lower values are what make the nudge fire across the range of groups
# while still staying quiet on a routine short thread.
_GROUNDING_MIN_MSGS = 20


_GROUNDING_MIN_PARTICIPANTS = 8


def _first_int(cell: str) -> int:
    """First integer in a digest table cell (`"325"`, `"62"`), 0 if none."""
    match = re.search(r"\d+", cell or "")
    return int(match.group()) if match else 0


def _biggest_grounding_thread(
    wg: str, files: List[str]
) -> Optional[Tuple[int, int, str]]:
    """The largest thread among `files` that clears the grounding threshold,
    as `(msgs, participants, file)` — or None. Sizes come from the threads
    digest; only thread/issue files count, deduped, and an unparseable size
    cell reads as 0 (so a malformed digest row fails the threshold rather
    than crashing)."""
    sizes = thread_sizes(wg)
    if not sizes:
        return None
    seen: set[str] = set()
    best: Optional[Tuple[int, int, str]] = None
    best_msgs = -1
    for file in files:
        if file in seen or file not in sizes or not file_supports_tally(file):
            continue
        seen.add(file)
        msgs = _first_int(sizes[file][0])
        parts = _first_int(sizes[file][1])
        if msgs < _GROUNDING_MIN_MSGS and parts < _GROUNDING_MIN_PARTICIPANTS:
            continue
        if msgs > best_msgs:
            best_msgs = msgs
            best = (msgs, parts, file)
    return best


def grounding_frame(wg: str, files: List[str]) -> str:
    """Interpretive frame prepended to narrative / search output when results
    touch a thread big enough to mislead. It states the principle *inline* —
    narrative is what was said, not what was decided; IETF consensus is
    chair-declared, not counted — so the frame is already in context before
    the caller reads the messages, with no separate tool call to skip (the
    skippable pointer was the thing that didn't work). Empty when no
    qualifying thread is present."""
    best = _biggest_grounding_thread(wg, files)
    if best is None:
        return ""
    msgs, parts, file = best
    return (
        "> **Before characterising any decision, position, or level of "
        "support from what follows:** this is *narrative* — what participants "
        "said, not what the group decided. IETF consensus is "
        "**chair-declared, not vote-counted**, so do not infer it from these "
        "messages or from a `+1`/`-1` count (a keyword heuristic, not a "
        "measure of support). Anchor any such claim to the chair's own "
        "words — a consensus call / WGLC / closure (`tally_positions` "
        "surfaces these in its **Chair statements** section), a closed-issue "
        'resolution (`state="closed"`), or '
        f'`search_corpus("{wg}", "...", role="Chair")`. Full procedure: '
        f"`read_ietf_interpretation_norms`. _(Flagged by `{file}` — "
        f"{msgs} msgs, {parts} participants.)_\n"
    )


_nudge_lock = threading.Lock()
_full_nudge_shown = False


def _claim_full_nudge() -> bool:
    """Whether this call should carry the full reminder: the first one in this
    process on stdio, where a process is one client run. The HTTP transport is
    stateless, so no later call can be told from a first, and it gets the short
    form every time. The process can span several conversations, which is why
    later calls still get a one-line pointer rather than nothing."""
    global _full_nudge_shown  # noqa: PLW0603
    if deployment_mode() != "stdio":
        return False
    with _nudge_lock:
        first = not _full_nudge_shown
        _full_nudge_shown = True
        return first


def participation_nudge(files: "str | List[str]") -> str:
    """The write-side mirror of `grounding_frame`.

    The read tools surface quotable raw material — thread / issue messages.
    The instant a caller has that in hand is the moment a drafting decision
    gets made, and the last point inside the server before they leave to
    compose somewhere the always-on instructions no longer reassert
    themselves. So, symmetric to the read-side consensus banner, flag the
    *write-side* gate right here, at the point of material acquisition — not
    only in the server instructions a model has already scrolled past.

    Fires only when the material is `threads/`, `issues/` or `pulls/`
    content (what gets quoted into a reply), never for drafts / RFCs /
    digests. A nudge, not enforcement. Empty when no such file is in view.
    The full wording appears once per stdio process (see `_claim_full_nudge`);
    every other call gets one line. The norms tool and the server
    instructions keep the full text."""
    paths = [files] if isinstance(files, str) else files
    if not any(p.lower().startswith(("threads/", "issues/", "pulls/")) for p in paths):
        return ""
    if not _claim_full_nudge():
        return (
            "> ✍ **About to draft a contribution from this?** Call "
            "`read_ietf_participation_norms` first; the human is accountable and "
            "sends."
        )
    return (
        "> ✍ **About to draft a contribution from this?** Before you write "
        "a mailing-list message, a GitHub issue or comment, or any reply that goes into "
        "the record under a participant's name, you MUST call "
        "`read_ietf_participation_norms` first — the human is accountable and "
        "sends; you only draft. Reading the corpus is not the same as "
        "contributing to it. _(Ignore if you are only querying — this fires "
        "on raw message material, which is what a reply quotes.)_"
    )


def append_participation_nudge(
    files: "str | List[str]", body: str, *, enabled: bool = True
) -> str:
    """Append the write-side nudge as a footer to `body`, when one fires and
    `enabled`. `enabled=False` lets a tool that fans out to another read tool
    (get_chunks_batch → get_chunk) suppress the inner per-chunk footer and emit
    a single one at its own boundary instead."""
    if not enabled:
        return body
    nudge = participation_nudge(files)
    return f"{body}\n\n---\n\n{nudge}" if nudge else body

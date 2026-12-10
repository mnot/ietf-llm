"""Live Datatracker fact lookups for the chair-workflow read tools.

These are among the read tools that reach upstream when gather is enabled
(docs/architecture.md, "Upstream reads follow the gather gate").
`meeting_schedule`, `draft_status`, `review_record` and `posted_drafts` hit
Datatracker *live* because the facts they serve — meeting schedules, IESG
document states, who has reviewed which revision, what was posted this week —
change daily and a gather cache (a 36-month
window, often days stale) is too coarse for an agenda, or for the question of
whether anyone has read the text now on the telechat. They are gated exactly
like the gather tools
(registered only when `config.service.gather_enabled()` is true: on for a local
stdio server, off for the shared read-only HTTP replica) and imported
lazily by `ietf_llm.mcp`, so the default read path never pulls this in.

Unlike the gather layer it keeps only a small TTL cache — in-process, plus a
best-effort cross-process copy on disk (`.live-cache.json` under the cache
root). The disk copy exists so a cold, short-lived process — one that starts
with an empty in-process cache, e.g. an MCP stdio subprocess restarted between
sessions — does not re-hit Datatracker on every call; without it a burst of
cold processes would hammer the API. It writes nothing else: no ETag store, and
never any corpus content. On a read-only cache mount the disk write silently
no-ops. Every result carries the UTC time the underlying data was fetched, so
a caller can see how fresh (or how stale-on-failure) it is; the tool wrappers
render that via `age_stamp`.

The data source is always the Datatracker REST API / agenda JSON, never a
scraped HTML page (see `docs/architecture.md`, "Use the Datatracker API").

Implementation is split across cohesive submodules:

  cache.py     — the TTL-cached fetch seam (`_fetch_json`), the in-process +
                 on-disk cache, shared base URLs / datetime helpers, age_stamp,
                 and the `(body, fetched_at, answered)` result that keeps an
                 outage (`LiveUnavailable`) apart from a 404
  meetings.py  — a group's sessions at a meeting + its upcoming meetings
  drafts.py    — per-draft live status + overview reconciliation
  history.py   — one draft's dated state changes, from its event log
  reviews.py   — per-draft review assignments joined to ballot positions,
                 each keyed by the revision it was cast against
  submissions.py — every draft revision posted in a date range, all groups
  draft_text.py — one draft revision's text from the IETF archive (not
                 Datatracker), for `diff_draft`; immutable, so cached in
                 process with no TTL and never on disk

Every externally-used symbol is re-exported here so callers can keep using
`live_lookup.<name>`. The one exception is the network seam `_fetch_json`:
it is *not* re-exported, so a test stubs it at its real home
(`live_lookup.cache._fetch_json`) — patching the package would silently miss
the intra-`cache` call sites.
"""

from __future__ import annotations

from .cache import (
    LiveUnavailable,
    _cached_json,
    _disk_get,
    _live_cache_path,
    _reset_cache,
    age_stamp,
    unreachable_note,
)
from .drafts import (
    DraftReconciliation,
    DraftStatus,
    _derive_eligibility,
    fetch_draft_status,
    reconcile_active_drafts,
)
from .history import (
    StateChange,
    StateHistory,
    fetch_state_history,
)
from .reviews import (
    PositionRow,
    ReviewRecord,
    ReviewRow,
    fetch_review_record,
)
from .submissions import (
    MAX_SPAN_DAYS,
    PostedDrafts,
    Submission,
    datatracker_today,
    fetch_posted_drafts,
)
from .meetings import (
    MeetingSession,
    UpcomingMeeting,
    fetch_meeting_sessions,
    fetch_upcoming_meetings,
    is_interim_number,
    meeting_id_label,
)

__all__ = [
    # Meetings
    "MeetingSession",
    "UpcomingMeeting",
    "fetch_meeting_sessions",
    "fetch_upcoming_meetings",
    "is_interim_number",
    "meeting_id_label",
    # Drafts
    "DraftStatus",
    "DraftReconciliation",
    "fetch_draft_status",
    "reconcile_active_drafts",
    # State history
    "StateChange",
    "StateHistory",
    "fetch_state_history",
    # Reviews + ballot
    "ReviewRecord",
    "ReviewRow",
    "PositionRow",
    "fetch_review_record",
    # Posted revisions
    "MAX_SPAN_DAYS",
    "PostedDrafts",
    "Submission",
    "datatracker_today",
    "fetch_posted_drafts",
    # Cache / rendering
    "LiveUnavailable",
    "age_stamp",
    "unreachable_note",
    # Re-exported for tests
    "_cached_json",
    "_disk_get",
    "_live_cache_path",
    "_reset_cache",
    "_derive_eligibility",
]

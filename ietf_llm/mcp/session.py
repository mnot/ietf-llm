"""How the server describes itself and a running gather: the session block of
the MCP `instructions`, the deployment and capability phrases, and the stage,
elapsed-time and polling phrases the gather messages use."""

from __future__ import annotations

import datetime
from typing import Any, Dict, Optional

from ..config.service import deployment_mode, gather_enabled
from ..store.corpus import store_capabilities
from .env import gather_max_wait


def regather_call(wg: str) -> str:
    """The in-session re-gather call used in index / rebuild hints: `force`,
    since the corpus is already cached and a fresh gather rebuilds the search
    index in its final stages. Distinct from `gather_suggestion`'s shell form,
    which names the index-specific CLI flag the in-session path doesn't have."""
    return f'`start_gather(corpus="{wg}", force=True)`'


def stage_phrase(status: Optional[Dict[str, Any]]) -> Optional[str]:
    """`stage N/M (name)` for a running gather status, or None before any stage
    is entered. Shared by the still-running / timeout / refusal messages so they
    all name the same point in the pipeline (`stage_index` starts at 0)."""
    if not status:
        return None
    idx = status.get("stage_index") or 0
    total = status.get("stage_total")
    stage = status.get("stage")
    if total and idx:
        return f"stage {idx}/{total}" + (f" ({stage})" if stage else "")
    if stage:
        return f"stage: {stage}"
    return None


def store_is_local() -> bool:
    """True on the default filesystem backend, where a gather writes straight
    into the live cache; False on the cloud backend, where readers see the last
    published version until a gather publishes."""
    return not store_capabilities().publishes_remotely


def _regather_read_clause() -> str:
    """What a reader sees while a *re*-gather runs, for the backend in use.
    Shared by the session instructions and mirrored in the `start_gather`
    docstring, so the two cannot disagree."""
    if store_is_local():
        return (
            "files are updated in place, so counts and file lists can change "
            "between calls, while search uses the previous index until it is "
            "swapped"
        )
    return "readers keep seeing the last published version until the gather publishes"


def deployment_phrase() -> str:
    """One clause stating this server's topology (only) — fixed for its lifetime.
    The gather-cost implication lives in `_gather_cost_clause`, since it only
    applies when gather is actually available (a read-only server has no cost to
    weigh). Shared by the session block and the `list_corpora` footer."""
    if deployment_mode() == "http":
        return "a shared HTTP server (may be multi-user)"
    return "a local, single-user stdio server"


def _gather_cost_clause() -> str:
    """The cost caution for a gather, scoped to the topology — rendered only when
    gather is available, so read-only mode never claims a gather is 'free'."""
    if deployment_mode() == "http":
        return (
            "a wide gather fan-out can cost other users, so gather deliberately "
            "(only the efforts that dominate the question)"
        )
    return "a gather costs only you, so gather freely, no permission needed"


def _capability_phrase() -> str:
    """One terse clause stating whether in-session gather + live Datatracker
    lookups are available here (they share one gate). The how-to lives in the
    guidance paragraph of `session_section`, mode-composed so a read-only
    server never names `start_gather` and a stdio server never names cloud."""
    if gather_enabled():
        return "in-session gather and live Datatracker lookups are available here"
    return "read-only (in-session gather and live Datatracker lookups are off)"


def gather_brief() -> str:
    """The gather half of `_capability_phrase`, trimmed for the `list_corpora`
    footer (which only needs the add-a-corpus decision, not the live-tool
    detail); carries the topology-scoped cost only when gather is available."""
    if gather_enabled():
        return (
            'in-session gather is available (`start_gather(corpus="<name>")`; '
            f"tool-search for it if your client has not loaded it) — "
            f"{_gather_cost_clause()}"
        )
    return (
        "read-only — no `start_gather`; to add a corpus have the user run "
        "`ietf-llm gather <name>` locally"
    )


def session_section() -> str:
    """The whole mode-specific region of the `instructions` field, injected at
    `{{SESSION}}` and composed once at startup. States deployment + capability as
    facts, then a single guidance paragraph written for the actual mode — so a
    read-only server never mentions `start_gather` anywhere and a stdio server
    never mentions cloud/shared operation. The (mode-neutral) tool descriptions
    below carry none of this, so nothing forces the client to infer its mode."""
    facts = (
        "Fixed for this server's lifetime — read these here, don't infer them "
        "from the tool descriptions below:\n\n"
        f"- **Deployment:** {deployment_phrase()}.\n"
        f"- **Capability:** {_capability_phrase()}."
    )
    if gather_enabled():
        cap = gather_max_wait()
        blocks = (
            f"the call itself blocks for a bounded wait, up to ~{max(1, int(cap))}s, "
            "before it even returns"
            if cap > 0
            else "the call returns immediately — this server does not block on a "
            "gather"
        )
        guidance = (
            "To add or refresh a corpus, `start_gather(corpus=…)` — "
            f"{_gather_cost_clause()}. To extend a corpus that already exists, "
            "re-call it with just the new `draft` / `mailing_list` / `github` "
            "source: sources accumulate (set-union), so pass only the addition "
            "and it runs without `force`. **Set the user's expectations up front, "
            "as you announce the gather:** a first gather is often a minute or "
            "two, and several minutes for a very active group — say so, rather "
            f"than announcing it and going quiet ({blocks}). It returns naming "
            "the stage and elapsed time; the corpus is queryable once "
            "`gather_status` reports `done`, and reads refuse until then (a "
            f"re-gather stays readable: {_regather_read_clause()}); poll "
            f"{gather_status_call('…')} and keep the user posted rather than "
            "going silent. For live, daily-changing facts use `draft_status` / "
            "`meeting_schedule` / `posted_drafts`; otherwise the offline "
            "`list_drafts` / `list_meetings` / `read_minutes`."
        )
    else:
        guidance = (
            "This server can't gather, and has no live Datatracker lookups. To "
            "add a corpus `list_corpora` doesn't show, tell the user to run "
            "`ietf-llm gather <name>` locally, then query it here; for draft and meeting "
            "facts use the offline `list_drafts` / `list_meetings` / "
            "`read_minutes`."
        )
    return f"{facts}\n\n{guidance}"


def gather_status_call(corpus: str) -> str:
    """The `gather_status(...)` call to suggest for polling, carrying a `wait=`
    that matches the current cap — or no `wait` at all when blocking is disabled
    (`IETF_LLM_GATHER_MAX_WAIT=0`), so we never nudge the model toward a wait the
    server will ignore. Used wherever a message tells the client how to poll."""
    cap = gather_max_wait()
    if cap <= 0:
        return f'`gather_status(corpus="{corpus}")`'
    return f'`gather_status(corpus="{corpus}", wait={max(1, int(cap))})`'


def _parse_iso(value: Any) -> "Optional[datetime.datetime]":
    """Parse a trailing-Z ISO 8601 timestamp, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def gather_elapsed(status: Dict[str, Any]) -> str:
    """`45s` / `3m12s` between start and finish (or now, if running)."""
    started = _parse_iso(status.get("started"))
    if started is None:
        return ""
    end = _parse_iso(status.get("finished")) or datetime.datetime.now(
        datetime.timezone.utc
    )
    secs = int((end - started).total_seconds())
    if secs < 0:
        return ""
    if secs < 120:
        return f"{secs}s"
    return f"{secs // 60}m{secs % 60:02d}s"

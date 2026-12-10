"""Live per-draft status and overview reconciliation from Datatracker.

`fetch_draft_status` resolves one draft's live draft / stream (WG) / IESG
state into an agenda-eligibility signal (backs the `draft_status` read tool);
`reconcile_active_drafts` cross-checks a gather cache's active-draft list
against live Datatracker in both directions (advanced past the WG / revived).
Both share the state-URI resolution and eligibility derivation here, and go
through the write-free `cache._cached_json`.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..formats.citations import normalize_draft_name
from ..net.datatracker import API_BASE, SITE
from .cache import (
    LiveUnavailable,
    _cached_json,
    _now_utc,
    _parse_utc,
    document_url,
    listing,
)


@dataclass
class DraftStatus:
    """Live Datatracker status for one draft, with a derived agenda signal."""

    name: str
    found: bool
    rev: Optional[str]
    draft_state: Optional[str]  # Active / Expired / Replaced / RFC
    iesg_state: Optional[str]  # I-D Exists / AD Evaluation / RFC Ed Queue / …
    expires: Optional[str]
    intended_status: Optional[str]
    rfc_number: Optional[str]
    eligibility: str  # in-wg / in-iesg / in-rfc-queue / published / dead / unknown
    stream: Optional[str] = None  # ietf / irtf / iab / ise / editorial
    stream_state: Optional[str] = None  # WG Document / In WG Last Call / …
    stream_state_slug: Optional[str] = None  # wg-doc / wg-lc / sub-pub / …
    note: Optional[str] = None
    rfc_editor_state: Optional[str] = None  # EDIT / Blocked / AUTH48 / …
    rfc_editor_state_slug: Optional[str] = None  # edit / blocked / auth48 / …


def _resolve_name_uri(uri: Any) -> Optional[str]:
    """Resolve a Datatracker `/api/v1/name/...` URI to its `name` field."""
    if not isinstance(uri, str) or not uri.startswith("/"):
        return uri if isinstance(uri, str) and uri else None
    # Cosmetic label only: an unreachable fetch leaves it out rather than
    # failing the whole lookup.
    body, _, _ = _cached_json(f"{SITE}{uri}?format=json")
    if not body:
        return None
    value = body.get("name")
    return value if isinstance(value, str) else None


def _uri_slug(uri: Any) -> Optional[str]:
    """The trailing slug of a Datatracker name URI, without fetching it.

    `/api/v1/name/streamname/ise/` → `ise`. Datatracker's name URIs end in the
    slug itself, so the stream can be read off the doc with no extra request.
    """
    if not isinstance(uri, str) or not uri:
        return None
    parts = [part for part in uri.split("/") if part]
    return parts[-1] if parts else None


def _resolved_json(url: str) -> Optional[Dict[str, Any]]:
    """`_cached_json`'s body, raising `LiveUnavailable` when it could not be
    fetched. For the state lookups the eligibility verdict depends on: a state
    that failed to resolve would otherwise read as "no such state" and yield a
    confident wrong verdict."""
    body, fetched, answered = _cached_json(url)
    if not answered:
        raise LiveUnavailable(fetched)
    return body


def _state_parts(state_uri: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve a doc `states[]` URI to `(type_slug, state_slug, state_name)`.

    The state object's `type` is *itself* a URI that must be resolved to a
    slug — a naive `type == "draft"` comparison silently matches nothing. The
    state's own slug (`wg-lc`, `sub-pub`, …) is the stable key; its `name` is
    display text.
    """
    body = _resolved_json(f"{SITE}{state_uri}?format=json")
    if not body:
        return None, None, None
    state_name = body.get("name")
    state_slug = body.get("slug")
    type_ref = body.get("type")
    slug: Optional[str] = None
    if isinstance(type_ref, str) and type_ref.startswith("/"):
        type_body = _resolved_json(f"{SITE}{type_ref}?format=json")
        if type_body:
            raw_slug = type_body.get("slug")
            slug = raw_slug if isinstance(raw_slug, str) else None
    elif isinstance(type_ref, str):
        slug = type_ref
    return (
        slug,
        (state_slug if isinstance(state_slug, str) else None),
        (state_name if isinstance(state_name, str) else None),
    )


def _is_past(expires: Optional[str]) -> bool:
    """True if an ISO `expires` timestamp is in the past."""
    parsed = _parse_utc(expires or "")
    return parsed is not None and parsed < _now_utc()


def _derive_eligibility(
    draft_state: Optional[str],
    iesg_state: Optional[str],
    expires: Optional[str],
    rfc_number: Optional[str],
    stream_state_slug: Optional[str] = None,
    rfc_editor_state: Optional[str] = None,
) -> str:
    """Collapse the raw states into the agenda-eligibility signal.

    published → past the WG, has an RFC number or a `RFC` draft state.
    dead → expired, replaced, or a Dead WG Document; or a lapsed `expires`
    on a draft not in IESG processing. in-iesg → any IESG processing state
    beyond `I-D Exists`, or a stream state of `sub-pub` (handed to the IESG,
    which has not picked it up yet). in-rfc-queue → with the RFC Editor
    without IESG processing, as other streams' drafts are. in-wg → `I-D
    Exists` or an active draft with no IESG state.
    """
    ds = (draft_state or "").strip().lower()
    iesg = (iesg_state or "").strip().lower()
    stream_slug = (stream_state_slug or "").strip().lower()
    if rfc_number or ds == "rfc":
        return "published"
    if ds in ("expired", "replaced", "repl") or iesg == "dead" or stream_slug == "dead":
        return "dead"
    if (iesg and iesg != "i-d exists") or stream_slug == "sub-pub":
        return "in-iesg"
    if rfc_editor_state or stream_slug == "rfc-edit":
        return "in-rfc-queue"
    # After the IESG test: Datatracker suspends expiry once a draft is past
    # `I-D Exists` but leaves `expires` in the past, so a lapsed date only means
    # dead for a draft still in (or never past) the WG.
    if _is_past(expires):
        return "dead"
    return "in-wg" if iesg == "i-d exists" or ds == "active" else "unknown"


@dataclass
class DocStates:
    """One doc's resolved `states[]`, split by state type."""

    draft: Optional[str] = None  # Active / Expired / Replaced / RFC
    iesg: Optional[str] = None  # I-D Exists / AD Evaluation / …
    stream: Optional[str] = None  # ietf / irtf / iab / ise / editorial
    stream_state: Optional[str] = None  # WG Document / In WG Last Call / …
    stream_state_slug: Optional[str] = None  # wg-doc / wg-lc / sub-pub / …
    rfc_editor: Optional[str] = None  # EDIT / Blocked / AUTH48 / …
    rfc_editor_slug: Optional[str] = None
    raw: List[str] = field(default_factory=list)


def _classify_states(doc: Dict[str, Any]) -> DocStates:
    """Resolve a doc's `states` URIs into a `DocStates`.

    Shared by `fetch_draft_status` and `reconcile_active_drafts`. The state
    *objects* (e.g. the one "Active" draft-state) are shared across every
    draft, so the TTL cache makes this nearly free after the first resolve.

    The `draft-rfceditor` type is the RFC Editor's queue state, which
    Datatracker drops once the RFC is published.

    Three other state types matter, not two: alongside `draft` and `draft-iesg`
    there is a per-stream type (`draft-stream-ietf`, `draft-stream-irtf`, …)
    carrying the state the WG itself drives — `WG Document`, `In WG Last
    Call`, `WG Consensus: Waiting for Write-Up`. A draft in WGLC still sits at
    `I-D Exists` on the IESG side, so ignoring the stream state loses exactly
    the transitions a WG participant tracks.

    A document can carry states for *two* streams — `draft-eastlake-fnv` holds
    both a `draft-stream-ietf` and a `draft-stream-ise` state — so the doc's
    own `stream` field picks the authoritative one; `states[]` order is not a
    contract, and last-one-wins would report the abandoned stream's state.
    """
    states = [uri for uri in (doc.get("states") or []) if isinstance(uri, str)]
    out = DocStates(raw=states)
    by_stream: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for uri in states:
        type_slug, state_slug, state_name = _state_parts(uri)
        if type_slug == "draft":
            out.draft = state_name
        elif type_slug == "draft-iesg":
            out.iesg = state_name
        elif type_slug == "draft-rfceditor":
            out.rfc_editor_slug, out.rfc_editor = state_slug, state_name
        elif type_slug and type_slug.startswith("draft-stream-"):
            by_stream[type_slug[len("draft-stream-") :]] = (state_slug, state_name)
    if by_stream:
        doc_stream = _uri_slug(doc.get("stream"))
        chosen = doc_stream if doc_stream in by_stream else list(by_stream)[-1]
        out.stream = chosen
        out.stream_state_slug, out.stream_state = by_stream[chosen]
    return out


def fetch_draft_status(name: str) -> Tuple[Optional[DraftStatus], datetime.datetime]:
    """Live status for one draft. `(None, fetched_at)` if Datatracker says the
    doc is unknown (a 404). Raises `LiveUnavailable` if it could not be asked:
    an outage is never reported as an unknown document.

    Honours two Datatracker gotchas: a state's `type` is a URI to resolve to
    a slug, and the `states` list is occasionally returned empty by a flaky
    serialiser — so an empty `states` is *not* treated as authoritative; the
    `expires`/`rfc_number` fields corroborate and a note flags the gap.
    """
    canonical = normalize_draft_name(name)
    url = document_url(canonical)
    if url is None:
        return None, _now_utc()
    doc, fetched, answered = _cached_json(url)
    if not answered:
        raise LiveUnavailable(fetched)
    if doc is None or not doc.get("name"):
        return None, fetched

    rev = doc.get("rev")
    expires = doc.get("expires")
    rfc_number = doc.get("rfc_number")
    intended = _resolve_name_uri(doc.get("intended_std_level"))
    states = _classify_states(doc)

    note: Optional[str] = None
    if not states.raw:
        note = (
            "Datatracker returned no states for this draft (its serialiser is "
            "occasionally flaky here); status is corroborated from the expiry "
            "date and RFC number. Re-run to confirm."
        )

    rfc_str = str(rfc_number) if rfc_number else None
    return (
        DraftStatus(
            name=canonical,
            found=True,
            rev=(str(rev) if rev not in (None, "") else None),
            draft_state=states.draft,
            iesg_state=states.iesg,
            expires=(expires if isinstance(expires, str) else None),
            intended_status=intended,
            rfc_number=rfc_str,
            eligibility=_derive_eligibility(
                states.draft,
                states.iesg,
                expires,
                rfc_str,
                states.stream_state_slug,
                states.rfc_editor,
            ),
            stream=states.stream,
            stream_state=states.stream_state,
            stream_state_slug=states.stream_state_slug,
            note=note,
            rfc_editor_state=states.rfc_editor,
            rfc_editor_state_slug=states.rfc_editor_slug,
        ),
        fetched,
    )


#: Draft states that *explain* an eligibility verdict rather than restate it —
#: the half a process state alone leaves out ("WG Document" + why it is dead).
_EXPLANATORY_DRAFT_STATES = ("Expired", "Replaced")


def _advanced_label(states: DocStates, eligibility: str) -> str:
    """Label a draft that has moved past the WG, for the reconcile report.

    Pairs the process state the group drove it to with the draft state that
    accounts for the verdict, because either alone misleads: `I-D Exists`
    says nothing, and a bare `WG Document (dead)` reads as a contradiction
    when `Replaced` is the part that made it dead. `Active` is dropped (it
    explains nothing) and so is a draft state the verdict already carries.
    """
    process = states.iesg if (states.iesg or "").lower() != "i-d exists" else None
    process = process or states.stream_state
    draft = states.draft
    if draft in ("Active", None) or (
        process and draft not in _EXPLANATORY_DRAFT_STATES
    ):
        draft = None
    label = " / ".join(part for part in (process, draft) if part) or eligibility
    return f"{label} ({eligibility})"


@dataclass
class DraftReconciliation:
    """How the gather cache's active-draft list diverges from Datatracker."""

    advanced: List[Tuple[str, str]]  # listed active here, but past the WG live
    revived: List[Tuple[str, str]]  # active adopted draft live, absent here
    checked: int  # how many of the cache's active drafts were verified


def _iter_group_adopted_drafts(
    wg: str,
) -> Tuple[List[Dict[str, Any]], datetime.datetime]:
    """All `draft-(ietf|irtf)-<wg>-*` documents Datatracker associates with
    the group (`irtf` for a research group's adopted drafts).

    Pages `meta.next` (bounded), keeping only adopted group drafts so the
    individual drafts a group also touches don't leak in. Each object carries
    `name`/`expires` directly, so no per-doc state resolution is needed for
    the active-or-not check the caller makes. Raises `LiveUnavailable` if any
    page could not be fetched: a partial listing would report a clean match.
    """
    prefixes = (f"draft-ietf-{wg}-", f"draft-irtf-{wg}-")
    rows, fetched, answered = listing(
        f"{API_BASE}/doc/document/?group__acronym={quote(wg, safe='')}"
        "&type=draft&limit=200&format=json",
        max_pages=20,
    )
    if not answered:
        raise LiveUnavailable(fetched)
    objects = [obj for obj in rows if str(obj.get("name") or "").startswith(prefixes)]
    return objects, fetched


def reconcile_active_drafts(
    wg: str, active_names: List[str]
) -> Tuple[DraftReconciliation, datetime.datetime]:
    """Cross-check the cache's active-draft list against live Datatracker.

    Two divergences, in both directions:

    - **advanced** — a draft the cache still lists active that Datatracker has
      moved past the WG (IESG processing), published, or expired/replaced.
    - **revived** — an adopted WG draft genuinely still **in the WG** on
      Datatracker (`in-wg`) that the cache's active list omits (typically a
      draft whose cached snapshot expired and was then revived).

    Both directions are derived from a single paged listing of the group's
    adopted drafts — whose objects already carry `states`/`expires`/`rfc_number`
    — so eligibility comes from the listing, not a doc fetch per draft (the
    state objects are shared across drafts and TTL-cached). The revived check
    requires genuine `in-wg` eligibility, not just a future `expires`: an
    adopted draft that aged out of the cache but has *advanced past the WG*
    must read as "drop it", never as a revived draft to agenda.

    Raises `LiveUnavailable` when Datatracker could not be asked, so an outage
    never reads as "no divergence".
    """
    active_set = {normalize_draft_name(name) for name in active_names}
    drafts, fetched = _iter_group_adopted_drafts(wg)

    advanced: List[Tuple[str, str]] = []
    revived: List[Tuple[str, str]] = []
    for obj in drafts:
        name = normalize_draft_name(str(obj.get("name") or ""))
        states = _classify_states(obj)
        rfc_number = obj.get("rfc_number")
        rfc_str = str(rfc_number) if rfc_number else None
        eligibility = _derive_eligibility(
            states.draft,
            states.iesg,
            obj.get("expires"),
            rfc_str,
            states.stream_state_slug,
            states.rfc_editor,
        )
        if name in active_set:
            if eligibility in ("in-iesg", "in-rfc-queue", "published", "dead"):
                advanced.append((name, f"{_advanced_label(states, eligibility)}"))
        elif eligibility == "in-wg":
            expires = obj.get("expires")
            when = expires[:10] if isinstance(expires, str) else "?"
            revived.append((name, when))

    return (
        DraftReconciliation(
            advanced=sorted(set(advanced)),
            revived=sorted(set(revived)),
            checked=len(active_set),
        ),
        fetched,
    )

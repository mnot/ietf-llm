"""Chartered-group tools: get_group_info, search_groups, list_milestones,
and the charter-aware find_efforts.

Thin wrappers over `singletons.groups` (the mirror) plus the one thing that
reader keeps out, semantic search over the charter index. All read-only and
offline.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional

from ..config.registry import env_get
from ..embeddings.query_model import accepted_query_model, stand_in_note
from ..embeddings.search import embed_query, index_model
from ..embeddings.search import search as _search
from ..log import LogLevel, Verbosity, log
from ..singletons import groups as mirror
from ..singletons.catalog import render_efforts
from ..store.singleton import CATALOG, GROUPS, pins_singletons
from .annotations import offline_read
from .common import LooseParam
from .wire import register_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

#: Chunks retrieved before collapsing to one score per group. A charter is one
#: to a few chunks, so this is a few dozen distinct groups.
_RETRIEVE_CHUNKS = 120

#: Cosine floor below which a charter is not a topical match. A query with no
#: real answer still has nearest neighbours, and charter scores sit in a narrow
#: band, so a spread-based cutoff cannot tell them apart; an absolute floor
#: can. Calibrated for the default embedding model: nonsense queries top out
#: near 0.61 and real topics start near 0.67. Another model shifts the scale,
#: hence the override (as with the corpus router's floor).
_BUILTIN_FLOOR = 0.62


def _env_floor() -> float:
    raw = env_get("IETF_LLM_GROUPS_MIN_SCORE", "").strip()
    try:
        return float(raw) if raw else _BUILTIN_FLOOR
    except ValueError:
        return _BUILTIN_FLOOR


SEMANTIC_FLOOR = _env_floor()

#: For `find_efforts`, keep only hits this close to the best one, so a
#: confident match is not padded with the tail of the band.
_FIND_WINDOW = 0.10

#: Searchable state slugs as the index stores them.
_STATE_SLUGS = {
    "active": "active",
    "bof": "bof",
    "concluded": "conclude",
    "conclude": "conclude",
    "dormant": "dormant",
    "proposed": "proposed",
}


def index_installed() -> bool:
    return index_model(mirror.GROUPS_CORPUS) is not None


def _fallback_note() -> str:
    """Why the keyword ranking is standing in for the charter search, when the
    index is there but the query could not be embedded for it."""
    model_id = index_model(mirror.GROUPS_CORPUS)
    if model_id is None:
        return ""
    stand_in = accepted_query_model(model_id)
    why = (
        f"the query could not be embedded with `{stand_in}`, which stands in "
        "for it (the embedding request failed)"
        if stand_in
        else "the query could not be embedded with it (this server cannot load "
        "the model, or the embedding request failed)"
    )
    note = stand_in_note(model_id).strip()
    return (
        f"_Keyword match only: the charter index was built with `{model_id}`, "
        f"and {why}, so no semantic search was run."
        + (f" {note}" if note else "")
        + "_"
    )


def _area_label(area: Optional[str]) -> Optional[str]:
    """`area:<acronym>` for an area given as acronym or full name."""
    if not area:
        return None
    wanted = area.strip().lower()
    for group in mirror.load_groups() or []:
        if wanted in {
            str(group.get("area", "")).lower(),
            str(group.get("area_name", "")).lower(),
        }:
            return f"area:{str(group['area']).lower()}"
    return f"area:{wanted}"


def semantic_ranking(
    query: str,
    *,
    state: Optional[str] = None,
    area: Optional[str] = None,
    kind: Optional[str] = None,
    window: Optional[float] = None,
) -> Optional[Dict[str, float]]:
    """Best chunk score per group for `query`, best first. Empty when the
    charter index is not installed or nothing clears the floor; None when the
    query could not be embedded. `window` additionally drops groups scoring
    that far below the best."""
    model = index_model(mirror.GROUPS_CORPUS) if query.strip() else None
    if model is None:
        return {}
    labels = [
        lab
        for lab in (_area_label(area), f"type:{kind.lower()}" if kind else None)
        if lab
    ]
    slug = _STATE_SLUGS.get((state or "").lower())
    try:
        q_vec = embed_query(model, query, Verbosity.QUIET, corpus=mirror.GROUPS_CORPUS)
        if q_vec is None:
            return None
        hits = _search(
            mirror.GROUPS_CORPUS,
            query,
            k=_RETRIEVE_CHUNKS,
            label=labels[0] if labels else None,
            state=slug,
            diversify=False,
            q_vec=q_vec,
            q_model=model,
        )
    except Exception as err:  # noqa: BLE001
        # An unreachable embedding backend must not take `find_efforts` down
        # with it: the keyword ranking still answers.
        log(f"Group charter search unavailable: {err}", level=LogLevel.WARN)
        return {}
    scores: Dict[str, float] = {}
    for hit in hits:
        acronym = hit.file.rsplit("/", 1)[-1].removesuffix(".md")
        if hit.score >= SEMANTIC_FLOOR and acronym not in scores:
            scores[acronym] = hit.score
    if window is not None and scores:
        best = next(iter(scores.values()))
        scores = {a: v for a, v in scores.items() if v >= best - window}
    if len(labels) > 1:
        wanted = labels[1]
        types = {
            g["acronym"]: f"type:{g.get('type')}" for g in mirror.load_groups() or []
        }
        scores = {a: s for a, s in scores.items() if types.get(a) == wanted}
    return scores


@pins_singletons(GROUPS)
def tool_search_groups(
    query: str,
    area: Optional[str] = None,
    state: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 15,
) -> str:
    """**Semantic search over the charters of every chartered group** —
    active and concluded Working Groups and Research Groups. Finds the
    groups whose charter is about a subject, even when the wording
    differs from the group's name.

    Reach for this for "which groups work on X", "has the IETF ever
    chartered a group for X", or "what did the old X working group do".
    For "what is the IETF doing about X *now*", `find_efforts` is the
    better entry point: it ranks the same groups but favours active ones
    and tells you which are already gathered. This tool is for searching
    the charters themselves, including concluded groups.

    Filters:
      - `area`: an area acronym or name (`wit`, `sec`, "Applications and
        Real-Time"). Research groups have area `irtf`.
      - `state`: `active`, `concluded`, `bof`, `dormant`, `proposed`, or
        `closed` (any group that is over).
      - `kind`: `wg` or `rg`.
      - `limit`: max results (default 15).

    Falls back to keyword matching over names and descriptions, and says
    so, when the charter index is not installed. Follow a hit with
    `get_group_info`.
    """
    groups = mirror.load_groups()
    if groups is None:
        return mirror.not_gathered()
    by_acronym = {g["acronym"]: g for g in groups}
    ranking = semantic_ranking(query, state=state, area=area, kind=kind)
    scores = ranking or {}
    note = ""
    if scores:
        ranked = [
            by_acronym[a]
            for a in scores
            if a in by_acronym
            and mirror.passes_filters(by_acronym[a], state=state, area=area, kind=kind)
        ]
    else:
        ranked = mirror.keyword_search(query, state=state, area=area, kind=kind)
        note = (_fallback_note() if ranking is None else "") or (
            "_Keyword match over names and descriptions: the charter index is "
            "not installed here, or nothing in it was close._"
            if not index_installed()
            else "_Nothing in the charters was a close semantic match; showing "
            "keyword matches over names and descriptions._"
        )
    if not ranked:
        return f"No chartered groups match `{query}` with those filters."
    shown = ranked[: max(0, limit)]
    lines = [f"**{len(ranked)} group{'s' if len(ranked) != 1 else ''}** for `{query}`"]
    if len(shown) < len(ranked):
        lines[0] += f" (showing {len(shown)})"
    lines.append("")
    lines += mirror.render_group_rows(shown, scores)
    lines.append("")
    if note:
        lines += [note, ""]
    lines.append(
        "_Concluded groups are included and labelled; their charters describe "
        "work that is over. Read one with `get_group_info`._"
    )
    return "\n".join(lines)


@pins_singletons(GROUPS, CATALOG)
def tool_find_efforts(query: str, limit: int = 15) -> str:
    """Find IETF/IRTF efforts by **topic** — the entry point
    for "what is the IETF doing around X?" when no working group is
    named. Returns a ranked markdown list of working/research groups,
    each tagged with whether it is **already gathered here** (`✓
    cached`); prefer those.

    Each row carries the effort's Datatracker **state**: a `bof` row,
    shown as **BoF — pre-WG, not chartered**, is *not* a Working Group —
    don't read it (or a stray agenda / draft) as one.

    This is the topic→effort discovery step the corpus-first tools
    lack. Reach here when the user gives a *subject* with no obvious
    home — "AI", "post-quantum", "congestion control", "email
    security" — instead of guessing a corpus or crawling Datatracker /
    the web. It ranks over the official Datatracker group list
    (acronym, name and description) blended with a semantic search of
    each group's **charter**, mirrored locally. It covers active groups,
    BoFs and **concluded** groups; a concluded group is labelled and
    ranks below an active one that matches equally well. Published work
    won't surface here — use `search_rfc_index` for the RFC series, and
    `list_corpora` to see what is already cached. To search the charters
    themselves, or filter by area or state, use `search_groups`.

    The playbook: `find_efforts(topic)` → present the candidates
    (prefer the cached ones) → gather the **few** efforts that
    dominate the topic (how to add one is in **This session**), not
    all of them, and tell the user what you skipped → query each
    gathered corpus → synthesize. Over-gathering is the failure mode
    to avoid — it is slow and wasteful.

    `limit` caps results (default 15).
    """
    ranking = semantic_ranking(query, window=_FIND_WINDOW)
    out = render_efforts(query, limit, semantic=list(ranking or {}))
    note = _fallback_note() if ranking is None else ""
    return f"{out}\n\n{note}" if note else out


@pins_singletons(GROUPS)
def tool_get_group_info(
    acronym: str, include_charter: bool = True, timeline: Optional[LooseParam] = ""
) -> str:
    """Everything the IETF/IRTF record holds about **one chartered group**,
    active or concluded: type, state, area, current charter text,
    milestones with their status and due dates, and a recent timeline.

    Reach for this for "what is X chartered to do", "what are X's
    milestones", "is X still active", or to read a concluded group's
    charter. It is the group-side twin of `get_rfc_info`. It reads a
    local mirror of the Datatracker, not a gathered corpus: for the
    group's mail, drafts and meetings, gather it (`start_gather`) or use
    the corpus tools if it is already `✓ gathered`.

    The charter is the **current** one only. A concluded group's charter
    is the last it had. Milestone dates are the group's own targets and
    are often stale; `overdue` means open and past due.

    `include_charter=False` omits the charter body for a compact summary.

    **`timeline="all"`** (or a year, `timeline=2024`) returns instead the
    group's dated history, newest first: state changes (chartered, concluded),
    charter revisions and IESG approvals, milestones added, moved, completed or
    dropped, chair changes as far back as the Datatracker's event log goes (a
    group's founding chairs have no event), and the RFCs it published. It does
    **not** cover document adoption or meetings; for a group you have gathered,
    `read_digest(kind="timeline")` is fuller.
    """
    when = (timeline or "").strip().lower()
    if not when:
        return mirror.render_group(acronym, include_charter)
    if when == "all":
        return mirror.render_timeline(acronym, None)
    if not (when.isascii() and when.isdigit()):
        return f'`timeline` takes "all" or a year such as 2024, not `{timeline}`.'
    return mirror.render_timeline(acronym, int(when))


@pins_singletons(GROUPS)
def tool_list_milestones(
    group: Optional[str] = None,
    area: Optional[str] = None,
    status: str = "open",
    due_before: Optional[str] = None,
    due_after: Optional[str] = None,
    include_closed_groups: bool = False,
    limit: int = 50,
) -> str:
    """Charter **milestones across groups**, soonest due first — "what is
    due this quarter", "which milestones are overdue", "what is `httpbis`
    committed to".

    Filters:
      - `group`: one group's acronym (also shows milestones of a concluded
        group).
      - `area`: an area acronym or name.
      - `status`: `open` (default; includes needs-review), `overdue`,
        `done`, or `all`.
      - `due_before` / `due_after`: ISO dates (YYYY-MM-DD).
      - `include_closed_groups`: milestones of concluded groups are
        omitted by default.

    These are the dates the group recorded in the Datatracker. They are
    targets, frequently missed and slow to be updated, so `overdue` is
    not evidence a group is stalled. Dropped milestones are never shown.
    """
    return mirror.render_milestones(
        group=group,
        area=area,
        status=status,
        due_before=due_before,
        due_after=due_after,
        include_closed_groups=include_closed_groups,
        limit=limit,
    )


def register(server: "MCPServer") -> None:
    register_tool(
        server, "get_group_info", tool_get_group_info, offline_read("Group info")
    )
    register_tool(
        server, "search_groups", tool_search_groups, offline_read("Search groups")
    )
    register_tool(
        server, "list_milestones", tool_list_milestones, offline_read("List milestones")
    )


__all__: List[str] = ["register", "semantic_ranking", "tool_find_efforts"]

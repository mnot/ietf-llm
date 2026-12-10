"""Reader for the active-effort catalog mirrored from Datatracker.

A cross-corpus singleton, not a gathered Working Group: the catalog
spans every active IETF/IRTF effort, so it lives at
`~/.cache/ietf-llm/_catalog/` (leading underscore keeps it out of
`list_corpora` / `ietf-llm list`, which enumerate real corpora)
rather than under a corpus name. On the cloud backend it is a published
fleet singleton (`store.singleton`) and a reader gets the current version's
directory from the store instead.

The data is one derived JSON blob — `_catalog/catalog.json`, a slim list
of effort records — synthesised from the Datatracker group collection by
`gather.sources.catalog.ensure_catalog_index` (the only writer):

  [{acronym, name, type, state, area, area_name, description}, ...]

This module is read-only and never touches the network — same boundary
as the rest of the MCP server. It answers the topic-first question
("what is the IETF doing around X?") that the corpus-first tools can't:
rank efforts by a free-text topic and tag each with whether it is
already gathered here, so the model prefers an already-cached corpus
over a fresh gather. We render markdown rather than JSON to match every
other ietf-llm tool and to keep result lists token-cheap.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..corpus import kind_status
from ..paths import get_cache_dir
from ..store import singleton
from ..store.corpus import store_capabilities
from ..store.singleton import CATALOG
from . import groups as group_mirror

#: Cache subdirectory for the effort-catalog singleton.
CATALOG_DIR = CATALOG

#: The derived, reader-facing blob (the writer also keeps raw source
#: mirrors beside it, which this module ignores).
CATALOG_FILE = "catalog.json"

#: A description/name term must be at least this long to match, so a
#: stray "ai" inside "email" / "domain" doesn't flood the ranking. An
#: acronym match is exempt (an effort *is* its short acronym).
PREFIX_LEN = 3

#: Relative weights: an acronym is the strongest topic signal, a name
#: word next, a description word weakest (and capped per term so a long
#: charter abstract can't out-shout a focused name match).
_W_ACRONYM_EXACT = 100
_W_ACRONYM_PREFIX = 40
_W_NAME = 10
_W_DESC = 1

_CLEAN_RE = re.compile(r"""[\]().,?:;"'/]""")


def catalog_index_dir() -> str:
    """The writer's workspace for the catalog (not created here — readers never
    materialise cache; the gatherer owns writes). A reader uses `_catalog_file`,
    which on the cloud backend is the published version's copy."""
    return os.path.join(get_cache_dir(), CATALOG_DIR)


def _catalog_file() -> Optional[str]:
    """`catalog.json` in the current catalog, or None when none is published."""
    return singleton.join(CATALOG, CATALOG_FILE)


def _clean(value: str) -> str:
    """Lowercase and strip punctuation, matching the RFC reader's
    `clean_string` so both indexes tokenize a query the same way."""
    return _CLEAN_RE.sub("", str(value).lower())


def _terms(query: str) -> List[str]:
    return [t for t in _clean(query).split() if t]


# --- Memoised load (mtime-keyed so a re-gather is picked up live) ----------

_CACHE: Optional[Tuple[Tuple[str, float], List[Dict[str, Any]]]] = None


def _load() -> Optional[List[Dict[str, Any]]]:
    """Return the parsed catalog, or None if it hasn't been gathered.

    Memoised on `catalog.json`'s path and mtime so a long-running MCP server
    picks up a re-gather (a new version is a new path) without a restart, while
    warm calls skip the parse.
    """
    global _CACHE  # noqa: PLW0603
    path = _catalog_file()
    if path is None:
        _CACHE = None
        return None
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        _CACHE = None
        return None
    if _CACHE is not None and _CACHE[0] == key:
        return _CACHE[1]
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return None
    efforts = loaded if isinstance(loaded, list) else []
    _CACHE = (key, efforts)
    return efforts


_NOT_GATHERED = (
    "The effort catalog has not been gathered yet. Run `ietf-llm init` "
    "(about a 285 MB download) in a terminal to fetch it, then retry. "
    "Meanwhile `list_corpora` shows what is already cached here."
)

_NOT_PUBLISHED = (
    "The effort catalog is not available: it has not been published to this "
    "deployment's store yet. Whoever runs the gathers publishes it with "
    "`ietf-llm init` (about a 285 MB download). Meanwhile `list_corpora` "
    "shows what is already gathered."
)


def not_gathered() -> str:
    return _NOT_PUBLISHED if store_capabilities().publishes_remotely else _NOT_GATHERED


# --- Ranking ---------------------------------------------------------------


def _word_prefix_hit(text: str, term: str) -> bool:
    """True if any whitespace-split word of `text` starts with `term`."""
    for word in str(text).split():
        if _clean(word).startswith(term):
            return True
    return False


def _score_term(effort: Dict[str, Any], term: str) -> int:
    """Topic relevance of one query term to one effort. Acronym beats
    name beats description; a sub-`PREFIX_LEN` term only ever matches a
    full/prefix acronym (where short tokens like `tls` are meaningful)."""
    acronym = _clean(effort.get("acronym", ""))
    if acronym == term:
        return _W_ACRONYM_EXACT
    if acronym.startswith(term):
        return _W_ACRONYM_PREFIX
    if len(term) < PREFIX_LEN:
        return 0
    score = 0
    if _word_prefix_hit(effort.get("name", ""), term):
        score += _W_NAME
    if _word_prefix_hit(effort.get("description", ""), term):
        score += _W_DESC
    return score


def _rank(efforts: List[Dict[str, Any]], terms: List[str]) -> List[Dict[str, Any]]:
    """Efforts with any term match, best first; ties broken by acronym so
    the order is stable across runs."""
    scored: List[Tuple[int, str, Dict[str, Any]]] = []
    for effort in efforts:
        total = sum(_score_term(effort, term) for term in terms)
        if total > 0:
            scored.append((total, effort.get("acronym", ""), effort))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [effort for _, _, effort in scored]


#: Reciprocal-rank-fusion constant: how fast a list's contribution falls off
#: with rank. 60 is the conventional value and nothing here is sensitive to it.
_RRF_K = 60

#: A concluded group is a weaker answer to "what is the IETF doing", so it
#: loses to an active group that matches equally well.
_CLOSED_FACTOR = 0.6


def _candidates() -> Optional[List[Dict[str, Any]]]:
    """Every effort to rank: the chartered-group mirror (active, BoF and
    concluded) when present, else the active-only catalog."""
    return group_mirror.load_groups() or _load()


def _fuse(
    efforts: List[Dict[str, Any]], terms: List[str], semantic: List[str]
) -> List[Dict[str, Any]]:
    """Blend keyword ranking with charter-embedding ranking.

    Each list contributes by rank rather than raw score, since the two
    scores are not comparable. When the whole query is one group's acronym it
    is pinned first: the user named the group, and no topic score should
    outrank that. (In a longer query a word equal to an acronym is just a
    word, as in "http caching".)
    """
    keyword = _rank(efforts, terms)
    by_acronym = {e.get("acronym", ""): e for e in efforts}
    scores: Dict[str, float] = {}
    for ranking in ([e.get("acronym", "") for e in keyword], semantic):
        for rank, acronym in enumerate(a for a in ranking if a in by_acronym):
            scores[acronym] = scores.get(acronym, 0.0) + 1.0 / (_RRF_K + rank)
    for acronym, effort in by_acronym.items():
        if acronym in scores:
            if group_mirror.is_closed(effort):
                scores[acronym] *= _CLOSED_FACTOR
            if len(terms) == 1 and _clean(acronym) == terms[0]:
                scores[acronym] += 1.0
    ordered = sorted(scores, key=lambda a: (-scores[a], a))
    return [by_acronym[a] for a in ordered]


# --- Cached-tag + rendering ------------------------------------------------


def _is_cached(acronym: str) -> bool:
    """True if this effort has been gathered. Read-only existence check
    (mirrors the MCP server's `corpus_exists`) — never creates a dir, so the
    tag can't materialise a junk cache. Asks the store, not the local cache
    directory, which holds nothing on a cloud replica."""
    return singleton.corpus_published(acronym)


def _cached_tag(acronym: str, cached: bool) -> str:
    """`✓ cached (kind · status)` when gathered, else a gather hint."""
    if not cached:
        return "not gathered"
    if singleton.holds_singletons():
        # A replica holds only what it has fetched, so `kind_status` would read
        # nothing for most corpora and call a chartered group "custom"; the tag
        # must not depend on which corpora this replica happens to have staged.
        return "✓ cached"
    kind, status = kind_status(acronym)
    detail = f"{kind} · {status}" if status else kind
    return f"✓ cached ({detail})"


def _facets(effort: Dict[str, Any]) -> str:
    bits = [effort.get("type"), effort.get("area")]
    return " · ".join(b for b in bits if b)


def _is_bof(effort: Dict[str, Any]) -> bool:
    """True for a pre-WG BoF — the load-bearing distinction the row must
    not blur into 'active Working Group'."""
    return str(effort.get("state") or "").strip().lower() == "bof"


def _state_label(effort: Dict[str, Any]) -> str:
    """Render the catalog's group `state` for a row, self-documenting so a
    reader never has to infer status from a bare row.

    The catalog mirrors the `active` and `bof` Datatracker slices, so a row
    is one or the other. A **BoF is a pre-WG effort** — no chartered group
    exists yet to receive a proposal — and that distinction is load-bearing,
    so it's spelled out inline rather than left as a three-letter tag. An
    empty state (shouldn't occur for catalog efforts) renders nothing rather
    than a misleading marker.
    """
    if _is_bof(effort):
        return "**BoF — pre-WG, not chartered**"
    if group_mirror.is_closed(effort):
        return group_mirror.state_label(effort)
    return str(effort.get("state") or "").strip().lower()


def _truncate(text: str, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def render_efforts(
    query: str,
    limit: int = 15,
    semantic: Optional[List[str]] = None,
    keep: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> str:
    """Rank IETF/IRTF efforts by a free-text topic; return a compact
    markdown list, each tagged with whether it is cached here.

    `semantic` is the acronyms of groups whose charters matched the query
    in the embedding index, best first; the caller supplies it because
    this module stays free of the embedding stack. `keep`, when given,
    limits the efforts ranked to those it accepts.
    """
    catalog = _candidates()
    if catalog is None:
        return not_gathered()
    terms = _terms(query)
    if not terms:
        return 'Give a topic to search for, e.g. `find_efforts("congestion control")`.'
    if keep is not None:
        catalog = [effort for effort in catalog if keep(effort)]
    ranked = _fuse(catalog, terms, semantic or [])
    total = len(ranked)
    shown = ranked[: max(0, limit)]
    if not shown:
        return (
            f"No efforts match `{query}`"
            f"{' with those filters' if keep else ''}. This covers chartered working and "
            "research groups (active and concluded) and BoFs; work done "
            "outside a group, or framed differently, may not surface. Try "
            "`search_rfc_index` for published work, or broaden the topic."
        )
    header = f"**{total} effort{'s' if total != 1 else ''}** for `{query}`"
    if len(shown) < total:
        header += f" (showing {len(shown)})"
    header += " — ✓ = already gathered here, prefer those."
    lines = [header, ""]
    any_uncached = False
    any_bof = False
    for effort in shown:
        acronym = effort.get("acronym", "")
        facets = _facets(effort)
        state = _state_label(effort)
        if _is_bof(effort):
            any_bof = True
        bits = " · ".join(b for b in (facets, state) if b)
        suffix = f" · {bits}" if bits else ""
        cached = _is_cached(acronym)
        tag = _cached_tag(acronym, cached)
        if not cached:
            any_uncached = True
        lines.append(
            f"- **{acronym}** — {effort.get('name', '(unnamed)')}{suffix} · {tag}"
        )
        desc = (
            group_mirror.summary(effort)
            if effort.get("charter_doc") is not None
            else _truncate(effort.get("description", ""))
        )
        if desc:
            lines.append(f"  {desc}")
    if any_bof:
        lines += [
            "",
            "A **BoF** is a pre-WG effort: there is no chartered group yet to "
            "receive a proposal. New proposals go to the area's dispatch venue "
            "(DISPATCH for ART / WIT / SEC, GENDISPATCH for GEN), with the BoF "
            "as a place to build interest — not as a chartered home.",
        ]
    if any_uncached:
        lines += [
            "",
            "Gather the few that dominate the topic with `ietf-llm gather <acronym>` "
            "(or `start_gather`), then query those — don't gather them all.",
        ]
    return "\n".join(lines)

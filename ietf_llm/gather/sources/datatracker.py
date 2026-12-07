"""Gather-side Datatracker reads: a WG's roles and document listings, and the
per-gather ETag store that `_get_json` revalidates against (the client itself
is `net.datatracker`).

Why a real API client and not HTML scraping the WG about page:
the about page's table layout has changed before; the JSON API has
been stable for years and returns canonical IDs we can correlate
with the Registry.
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Generator, Iterable, Iterator, List, Optional, Tuple

from ...log import LogLevel, Verbosity, log
from ...net.datatracker import (
    API_BASE,
    DatatrackerUnavailable,
    get_json,
    iter_objects,
    json_url,
)
from ...paths import get_cache_dir
from .http_cache import HttpCache

# Map Datatracker role slugs to a friendly display label. Anything not
# in this map is included verbatim with a leading uppercase letter.
_ROLE_LABELS = {
    "chair": "Chair",
    "ad": "Area Director",
    "techadv": "Tech Advisor",
    "secr": "Secretary",
    "auth": "Author",
    "editor": "Editor",
    "delegate": "Delegate",
}


@dataclass
class Role:
    """One role assignment for one person on a WG."""

    role: str  # raw Datatracker slug (e.g. "chair", "ad")
    label: str  # human label (e.g. "Chair", "Area Director")
    name: str  # full display name from Datatracker
    email: Optional[str]  # mailbox if extractable


def label_for(role_slug: str) -> str:
    """Human-readable label for a Datatracker role slug."""
    return _ROLE_LABELS.get(role_slug, role_slug.capitalize())


# --- API client ------------------------------------------------------------


_EMAIL_FROM_URL = re.compile(r"/api/v1/person/email/([^/]+)/?$")
_ROLE_NAME_FROM_URL = re.compile(r"/api/v1/name/rolename/([^/]+)/?$")
_PERSON_ID_FROM_URL = re.compile(r"/person/person/(\d+)/?")


# --- Conditional-GET cache -------------------------------------------------
#
# The Datatracker JSON API returns ETags and honours If-None-Match (304); the
# store that persists them (`http_cache.HttpCache`) lets re-gathers revalidate
# cheaply instead of re-downloading. It is machinery: one shared directory at
# ~/.cache/ietf-llm/.http-cache/_shared/, or one per corpus on the cloud backend,
# loaded lazily and flushed atomically.


#: The process-default ETag store: corpus-agnostic, on persistent disk at the
#: cache root. Used by the local CLI and any gather that has not bound a corpus.
#: Lazy so get_cache_dir() is read on first use, not at import.
_DEFAULT_CACHE: Optional[HttpCache] = None
_default_lock = threading.Lock()

#: The active per-corpus ETag store for *this thread*. A gather runs on one
#: thread, and the runner's worker threads are reused, so the binding is
#: per thread and scoped to one gather (`gather_http_cache`). Unset means "use
#: the default store".
_active = threading.local()


def _default_http_cache() -> HttpCache:
    global _DEFAULT_CACHE  # noqa: PLW0603
    with _default_lock:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = HttpCache(
                http_cache_path(), legacy=legacy_http_cache_path()
            )
        return _DEFAULT_CACHE


def active_http_cache() -> HttpCache:
    """This thread's ETag store: a bound per-corpus store if one is set (a
    concurrent gather), else the process-default store."""
    cache = getattr(_active, "cache", None)
    return cache if cache is not None else _default_http_cache()


def http_cache_path(corpus: Optional[str] = None) -> str:
    """Local directory of the conditional-GET/ETag store for `corpus` (or the
    process-default store when None). Public so the cloud gather-cache sync
    (`gather.cache_sync`) can round-trip it to durable storage across a
    scale-to-zero wipe (issue #82). It lives *outside* any corpus workspace (a
    dot-prefixed sibling dir), so it is never published as version content nor
    mistaken for a corpus by the cache lister. Corpus names start with an
    alphanumeric, so `_shared` cannot collide with one."""
    return os.path.join(get_cache_dir(), ".http-cache", corpus or "_shared")


def legacy_http_cache_path(corpus: Optional[str] = None) -> str:
    """Where earlier versions kept the store: a single JSON file holding every
    body. `HttpCache` migrates one it finds there."""
    if corpus:
        return os.path.join(get_cache_dir(), ".http-cache", f"{corpus}.json")
    return os.path.join(get_cache_dir(), ".http-cache.json")


def bind_gather_corpus(corpus: Optional[str]) -> None:
    """Bind this thread's ETag store to `corpus`'s own directory -- a *fresh*
    instance, so it reloads the index on disk rather than carrying stale in-memory
    entries from a prior gather on this reused worker thread. Pass None to unbind
    (back to the process-default store) and release the per-corpus one."""
    _active.cache = (
        HttpCache(
            http_cache_path(corpus),
            persist_at_exit=False,
            legacy=legacy_http_cache_path(corpus),
        )
        if corpus
        else None
    )


def flush_http_cache() -> None:
    """Force this thread's active ETag store to disk now. A per-corpus store
    never flushes at exit, so `gather_http_cache` calls this when its gather ends."""
    active_http_cache().flush()


@contextmanager
def gather_http_cache(corpus: Optional[str]) -> Generator[None, None, None]:
    """Run one gather against `corpus`'s own ETag store, then flush it.

    The cloud gather-cache sync restores `http_cache_path(corpus)` before the
    gather and uploads it after, in a different process when the pipeline runs in
    the gather child. The directory is the only thing they share, so the binding
    belongs here, around the gather itself, in whichever process runs it. `None`
    leaves the process-default store alone: the local backend keeps one shared
    store on persistent disk and syncs nothing."""
    if not corpus:
        yield
        return
    bind_gather_corpus(corpus)
    try:
        yield
    finally:
        try:
            flush_http_cache()
        finally:
            bind_gather_corpus(None)


def _get_json(
    path_or_url: str, timeout: float = 10.0, *, serve_stale: bool = True
) -> Optional[Dict[str, Any]]:
    """GET a Datatracker JSON endpoint, revalidating via this thread's ETag
    store (`get_json`). The decoded body, or None for no answer: a 404, or a
    failure with no stored body to fall back on (`serve_stale=False` never
    falls back, for a caller that would read an out-of-date answer as
    current)."""
    try:
        return get_json(
            json_url(path_or_url),
            store=active_http_cache(),
            serve_stale=serve_stale,
            timeout=timeout,
            warn_absent=True,
        )
    except DatatrackerUnavailable:
        return None


def iter_group_documents(wg_name: str, doc_type: str) -> Iterator[Dict[str, Any]]:
    """Yield every Datatracker document object of `doc_type` (`draft`,
    `rfc`, `polls`, …) whose responsible group is `wg_name`.

    Pages through `meta.next` so a group with hundreds of documents is
    never silently truncated. Yields nothing for a group with no documents
    of that type; raises `DatatrackerUnavailable` when a page cannot be
    read (after yielding the pages before it). Canonical document lister for
    the gather layer (drafts, RFCs, session polls all use it).
    """
    yield from iter_objects(
        f"{API_BASE}/doc/document/?group__acronym={wg_name}"
        f"&type={doc_type}&limit=200",
        _get_json,
    )


def draft_state_slugs() -> Dict[str, str]:
    """Map each draft-type Datatracker state's resource URI to its slug.

    The slugs are `active` / `expired` / `rfc` / `repl` (replaced) /
    `auth-rm` / `ietf-rm`. A document object from `iter_group_documents`
    already carries its state resource URIs inline (the `states` list),
    so this one map lets `get_wg_documents` classify every draft's state
    without a per-draft request. There are only a handful of draft
    states, so the single `limit=100` page covers them all.

    Returns `{}` on API failure; `get_wg_documents` then keeps each draft's
    previously recorded state rather than writing None over it.
    """
    out: Dict[str, str] = {}
    try:
        objects = list(
            iter_objects(
                f"{API_BASE}/doc/state/?type__slug=draft&limit=100",
                _get_json,
                max_pages=1,
            )
        )
    except DatatrackerUnavailable:
        return out
    for obj in objects:
        uri = obj.get("resource_uri")
        slug = obj.get("slug")
        if isinstance(uri, str) and isinstance(slug, str):
            out[uri] = slug
    return out


def iter_active_drafts_by_name(wg_name: str) -> Iterator[Dict[str, Any]]:
    """Yield every currently-active Internet-Draft whose name contains
    `-<wg_name>-`.

    Matches Datatracker's "Related Internet-Drafts and RFCs" section on
    the WG documents page: drafts the WG follows but doesn't own, found
    by name pattern rather than group attribution. Caller is responsible
    for the `draft-<author>-<wg>-` position-2 filter — this query alone
    also returns drafts adopted by other WGs whose names happen to
    contain the substring (e.g. `draft-ietf-mailmaint-oauth-public`).
    Raises `DatatrackerUnavailable` when a page cannot be read.
    """
    yield from iter_objects(
        f"{API_BASE}/doc/document/?type=draft"
        f"&name__contains=-{wg_name}-"
        f"&states__type__slug=draft&states__slug=active&limit=200",
        _get_json,
    )


def fetch_person_names(person_urls: Iterable[str]) -> Dict[str, str]:
    """Resolve many person resource URLs to display names in one (or a
    few) batched requests.

    Datatracker's Tastypie API honours `id__in=`, so N person
    dereferences collapse to ceil(N/100) list queries instead of N
    individual GETs — the bulk of the per-gather person chatter (WG
    roles, IESG balloters). Returns `{person_url: name}` for every input
    URL whose numeric id the API returned; URLs whose id can't be parsed
    or that the API omitted are simply absent, so callers keep their
    existing per-URL fallback (an email local-part or the raw id).
    """
    # Distinct id → the input URL(s) that referenced it (a person may be
    # named by both path and absolute form across call sites).
    id_to_urls: Dict[str, List[str]] = {}
    for url in person_urls:
        match = _PERSON_ID_FROM_URL.search(url or "")
        if match:
            id_to_urls.setdefault(match.group(1), []).append(url)

    out: Dict[str, str] = {}
    ids = list(id_to_urls)
    for start in range(0, len(ids), 100):
        chunk = ids[start : start + 100]
        try:
            objects = list(
                iter_objects(
                    f"{API_BASE}/person/person/?id__in={','.join(chunk)}&limit=100",
                    _get_json,
                    max_pages=1,
                )
            )
        except DatatrackerUnavailable:
            continue
        for obj in objects:
            match = _PERSON_ID_FROM_URL.search(obj.get("resource_uri") or "")
            if not match:
                continue
            name = obj.get("name") or obj.get("ascii") or ""
            for url in id_to_urls.get(match.group(1), []):
                out[url] = name
    return out


def fetch_wg_roles(
    wg: str, verbose: Verbosity = Verbosity.STATUS
) -> Optional[List[Role]]:
    """Return the role assignments for a WG (chairs, ADs, advisors, …).

    Returns None if the role listing can't be read, and an empty list if the
    WG has no roles or isn't recognised. Best-effort: a missing person
    dereference yields a Role with the raw email local-part as the name; we
    never block the gather pipeline on this.
    """
    # Tastypie's default page is 20 rows; follow `meta.next` so a group with
    # more role rows than that keeps them all. A page that fails mid-way is a
    # failure of the whole fetch, not a shorter list of roles.
    try:
        role_rows = list(
            iter_objects(
                f"{API_BASE}/group/role/?group__acronym={wg}&limit=200", _get_json
            )
        )
    except DatatrackerUnavailable:
        log(
            f"Could not fetch Datatracker roles for {wg}; skipping.",
            verbose,
            level=LogLevel.PROGRESS,
        )
        return None

    # First parse every role row, then resolve all the people in one
    # batched query (instead of one GET per person).
    parsed: List[Tuple[str, Optional[str], str]] = []  # (slug, email, person_url)
    for obj in role_rows:
        role_match = _ROLE_NAME_FROM_URL.search(obj.get("name", ""))
        if not role_match:
            continue
        email_match = _EMAIL_FROM_URL.search(obj.get("email", ""))
        email = email_match.group(1) if email_match else None
        parsed.append((role_match.group(1), email, obj.get("person", "")))

    names = fetch_person_names(person_url for _, _, person_url in parsed)

    out: List[Role] = []
    for role_slug, email, person_url in parsed:
        name = names.get(person_url, "")
        if not name and email:
            name = email.split("@", 1)[0]
        out.append(
            Role(
                role=role_slug,
                label=label_for(role_slug),
                name=name,
                email=email,
            )
        )

    log(
        f"Datatracker roles for {wg}: " + ", ".join(f"{r.label} {r.name}" for r in out),
        verbose,
        level=LogLevel.STATUS,
    )
    return out

import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple
from urllib.parse import quote

import requests

from ...atomicio import atomic_open
from ...net import http_metrics
from ...datatracker_api import fetch_group_object, get_group_type
from ...log import LogLevel, Verbosity, log
from ...net import DEFAULT_HEADERS, fetch_resource, governed_get, http_error_detail
from ...paths import drafts_dir
from .datatracker import (
    DatatrackerListingError,
    draft_state_slugs,
    iter_active_drafts_by_name,
    iter_group_documents,
)
from .documents_manifest import (
    DocumentRecord,
    load_workspace_manifest,
    save_documents_manifest,
)

# `draft-foo-bar-07.txt` / `draft-foo-bar-07` / `draft-foo-bar.txt` /
# `draft-foo-bar` all normalise to `draft-foo-bar`. Used by both
# `--draft` argument parsing and by `process_extra_drafts` so callers
# can pass whatever form they have without thinking.
_DRAFT_VERSION_SUFFIX_RE = re.compile(r"-\d{2}(?:\.txt)?$")
_DRAFT_TXT_SUFFIX_RE = re.compile(r"\.txt$")


# Legacy Datatracker names carry uppercase, `_` and `+`, so this excludes only
# what could change the URL's path (`/ ? # \ %`), whitespace and control
# characters; `_lookup_rev` percent-encodes the rest.
_DRAFT_NAME_RE = re.compile(r"draft-[^/?#\\%\s\x00-\x1f\x7f]+")


def valid_draft_name(name: str) -> bool:
    """True for a version-less draft name safe to put in a URL path."""
    return _DRAFT_NAME_RE.fullmatch(name) is not None


def normalize_draft_name(name: str) -> str:
    """Return the version-less base draft name.

    `draft-foo-bar-07.txt` → `draft-foo-bar`
    `draft-foo-bar-07`     → `draft-foo-bar`
    `draft-foo-bar.txt`    → `draft-foo-bar`
    `draft-foo-bar`        → `draft-foo-bar`
    """
    cleaned = name.strip()
    cleaned = _DRAFT_VERSION_SUFFIX_RE.sub("", cleaned)
    cleaned = _DRAFT_TXT_SUFFIX_RE.sub("", cleaned)
    return cleaned


def get_wg_documents(
    wg_name: str,
    verbose: Verbosity = Verbosity.STATUS,
    include_related: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    """List the WG's adopted drafts and published RFCs via the
    Datatracker JSON API (`/api/v1/doc/document/?group__acronym=<wg>`).

    Drafts are filtered to the `draft-<type>-<wg>-` adoption naming
    convention, so individual submissions merely associated with the
    group are skipped (matching what the old documents-page view
    surfaced). RFCs come from the group's `rfc` documents. Returns
    `{"drafts": [...], "rfcs": [...]}` in the shape
    `process_documents` consumes.

    When `include_related` is True, also merges in currently-active
    "related" drafts: individual submissions of the form
    `draft-<author>-<wg>-<topic>` (matching Datatracker's documents-page
    "Related Internet-Drafts and RFCs" section). Off by default — these
    aren't adopted, so the volume can be large for a popular WG.

    Raises `DatatrackerListingError` if the group record or any page of a
    listing cannot be read: a short list is not a safe answer to build the
    manifest from.
    """
    log(f"Finding documents for {wg_name}...", verbose, level=LogLevel.STATUS)
    if fetch_group_object(wg_name) is None:
        # `get_group_type` would default to "ietf" and an IRTF group's drafts
        # would all miss the prefix: an apparently empty listing.
        raise DatatrackerListingError(f"could not read the {wg_name} group record")
    group_type = get_group_type(wg_name)
    prefix = f"draft-{group_type}-{wg_name}-"

    # One lookup of the draft-state URI→slug map (active/expired/rfc/repl/…),
    # used to classify each document below. Empty on API failure; the
    # recorded states are then carried over (see below).
    state_slugs = draft_state_slugs()

    drafts: Dict[str, int] = {}
    expires: Dict[str, str] = {}
    states: Dict[str, Optional[str]] = {}
    for obj in iter_group_documents(wg_name, "draft"):
        name = obj.get("name") or ""
        if not name.startswith(prefix):
            continue
        rev = obj.get("rev")
        if not isinstance(rev, str) or not rev.isdigit():
            continue
        rev_int = int(rev)
        if name not in drafts or rev_int > drafts[name]:
            drafts[name] = rev_int
        # `expires` distinguishes a live draft (future expiry) from an
        # expired / replaced / published one (past); the overview uses
        # it to show active drafts without burying them under finished
        # work. Absent for some docs — left out of the manifest then.
        exp = obj.get("expires")
        if isinstance(exp, str) and exp:
            expires[name] = exp
        states[name] = _resolve_draft_state(obj, state_slugs)

    # Related drafts share the same {name, rev, expires} shape; merging
    # into the same dicts dedupes naturally if a name somehow appears
    # in both queries.
    if include_related and group_type:
        for obj in iter_active_drafts_by_name(wg_name):
            name = obj.get("name") or ""
            # Position-2 check: `draft-<author>-<wg>-<topic>`. Splits
            # out adoptions of other WGs whose name contains -<wg>-
            # (e.g. draft-ietf-mailmaint-oauth-public) and ill-formed
            # names where <wg> isn't the second slug.
            parts = name.split("-")
            if len(parts) < 4 or parts[2] != wg_name:
                continue
            rev = obj.get("rev")
            if not isinstance(rev, str) or not rev.isdigit():
                continue
            rev_int = int(rev)
            if name not in drafts or rev_int > drafts[name]:
                drafts[name] = rev_int
            exp = obj.get("expires")
            if isinstance(exp, str) and exp:
                expires[name] = exp
            states[name] = _resolve_draft_state(obj, state_slugs)

    if not state_slugs:
        # The state lookup failed, so every state above is None. Keep what the
        # last good gather recorded: None would stop `skip_embed_draft_names`
        # skipping `rfc` / `repl` drafts until the next good gather.
        previous = load_workspace_manifest(wg_name)
        for name in states:
            states[name] = (previous.get(name) or {}).get("state")

    rfcs: Dict[str, str] = {}
    for obj in iter_group_documents(wg_name, "rfc"):
        name = obj.get("name") or ""
        match = re.match(r"rfc(\d+)$", name)
        if match:
            rfcs[name] = match.group(1)

    return {
        "drafts": [
            {
                "name": n,
                "max_rev": r,
                "expires": expires.get(n, ""),
                "state": states.get(n),
            }
            for n, r in drafts.items()
        ],
        "rfcs": [{"name": n, "number": num} for n, num in rfcs.items()],
    }


def _resolve_draft_state(
    obj: Dict[str, Any], state_slugs: Dict[str, str]
) -> Optional[str]:
    """Return a draft document's draft-type state slug, or None.

    A document carries several state URIs (draft, IESG, stream, …); only
    one belongs to the `draft` state type, so we return the first of
    `obj["states"]` that appears in `state_slugs` (the draft-type map).
    None when the map is empty (API failure) or no draft-type state is
    present.
    """
    for uri in obj.get("states") or []:
        slug = state_slugs.get(uri)
        if slug is not None:
            return slug
    return None


RevOutcome = Literal["found", "missing", "unavailable"]


def _lookup_rev(draft_name: str) -> Tuple[RevOutcome, Optional[int]]:
    """Resolve a draft's current revision: found, missing, or unavailable.

    `unavailable` covers what suggests Datatracker itself is unwell: a
    transport error, 5xx, 429, or a body that is not JSON. Any other 4xx
    (404, 400, 403, ...) is `missing`, as is a well-formed answer with no
    usable `rev`, so a typo is not kept for want of a clear answer.
    """
    if not valid_draft_name(draft_name):
        return "missing", None
    url = (
        f"https://datatracker.ietf.org/api/v1/doc/document/"
        f"{quote(draft_name, safe='')}/?format=json"
    )
    try:
        res = governed_get(url, headers=dict(DEFAULT_HEADERS), timeout=30)
        if 400 <= res.status_code < 500 and res.status_code != 429:
            return "missing", None
        res.raise_for_status()
        body = res.json()
    except (requests.RequestException, ValueError) as err:
        log(
            f"Error fetching {url}: {http_error_detail(err)}",
            level=LogLevel.ERROR,
        )
        return "unavailable", None
    rev = body.get("rev") if isinstance(body, dict) else None
    if not isinstance(rev, str) or not (rev.isascii() and rev.isdigit()):
        return "missing", None
    return "found", int(rev)


def _check_draft_names(
    names: List[str], verbose: Verbosity, keep_unverified: bool
) -> List[str]:
    valid: List[str] = []
    for raw in names:
        normalised = normalize_draft_name(raw)
        if not valid_draft_name(normalised):
            log(
                f"--draft {raw!r}: doesn't look like a draft name; " "not persisting.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        outcome, _rev = _lookup_rev(normalised)
        if outcome == "missing":
            log(
                f"--draft {raw}: Datatracker doesn't know this "
                "draft; not persisting.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        if outcome == "unavailable":
            log(
                f"--draft {raw}: could not verify (Datatracker unavailable); "
                + ("keeping it." if keep_unverified else "not persisting."),
                verbose,
                level=LogLevel.STATUS,
            )
            if not keep_unverified:
                continue
        valid.append(raw)
    return valid


def validate_draft_names(
    names: List[str], verbose: Verbosity = Verbosity.STATUS
) -> List[str]:
    """Return the subset of `names` that resolve on Datatracker.

    Used by the CLI to drop typo'd `--draft` arguments BEFORE
    `config.merge` writes them to disk: a bad name shouldn't end up
    sticky in `gather.json`, where it would re-fail every subsequent
    run. Only a definitive "no such draft" drops a name; if Datatracker
    is unavailable the name is kept, as `validate_github_repos` does. A
    typo kept this way stays persisted (it is never re-validated) and
    is skipped, with a log line, on each gather until removed.
    Names are normalised (version suffix stripped) before
    lookup; the returned list preserves the user's original casing /
    form so the persisted value matches what they typed.
    """
    return _check_draft_names(names, verbose, keep_unverified=True)


def confirm_draft_names(
    names: List[str], verbose: Verbosity = Verbosity.STATUS
) -> List[str]:
    """Like `validate_draft_names`, but only names Datatracker confirmed.

    For callers fed unvetted candidates (the citation scan's tokens): a name
    that could not be checked is left out, so it is not persisted and the
    next gather checks it again.
    """
    return _check_draft_names(names, verbose, keep_unverified=False)


#: Upper bound on concurrent document fetches. The per-host governor (see
#: `http_governor`) is the real limiter — draft revisions all hit one host,
#: RFCs another — so this just needs to be wide enough to keep both hosts
#: busy at their caps.
_DOWNLOAD_WORKERS = 8


def _is_cached(filepath: str) -> bool:
    """True if a non-empty file is already there. A zero-length one is a
    leftover from an older non-atomic writer, or from an unsynced rename after
    power loss (`atomic_open` does not fsync, so a process kill cannot produce
    one); treating it as absent re-fetches it."""
    try:
        return os.path.getsize(filepath) > 0
    except OSError:
        return False


def _download_one(url: str, filepath: str, verbose: Verbosity) -> Optional[str]:
    """Fetch one document to `filepath`; return the path if written, else None.
    Caller guarantees the file is not already cached."""
    log(
        f"Downloading {os.path.basename(filepath)}...",
        verbose,
        level=LogLevel.PROGRESS,
    )
    res = fetch_resource(url)
    if not res:
        return None
    try:
        text = res.text
        if not text:
            # A 2xx with an empty body is not a document; writing it would
            # leave a zero-length file that `_is_cached` re-fetches every gather.
            return None
        with atomic_open(filepath) as out_fh:
            out_fh.write(text)
    except OSError as err:
        log(f"Error writing {filepath}: {err}", verbose, level=LogLevel.ERROR)
        return None
    return filepath


def _download_files_parallel(
    tasks: List[Tuple[str, str]], verbose: Verbosity
) -> List[str]:
    """Fetch each ``(url, filepath)`` task concurrently; return the paths
    actually written.

    Draft revisions and RFCs are independent, idempotent (skip-if-cached) GETs
    against CDN-fronted hosts, so they parallelise cleanly. The per-host
    governor bounds how many hit any one host at once, so the pool size is just
    an upper bound on in-flight work. Worker threads bind to the parent
    gather's egress accumulator (`set_current`) so their requests are still
    counted in the run's network total."""
    if not tasks:
        return []
    parent = http_metrics.current()

    def _worker(url: str, filepath: str) -> Optional[str]:
        http_metrics.set_current(parent)
        return _download_one(url, filepath, verbose)

    written: List[str] = []
    workers = min(_DOWNLOAD_WORKERS, len(tasks))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(_worker, url, fp) for url, fp in tasks]
        for future in futures:
            path = future.result()
            if path:
                written.append(path)
    finally:
        # Not `with pool:`, whose exit waits for every queued download. A stop
        # (SIGTERM, Ctrl-C) must unwind after the downloads already running, not
        # after the whole revision stack, or the cleanup that follows outlasts a
        # container's grace period. Nothing is pending on the normal path.
        pool.shutdown(wait=False, cancel_futures=True)
    return written


def _revision_tasks(
    draft_name: str, max_rev: int, out_dir: str, latest_only: bool = False
) -> List[Tuple[str, str]]:
    """Build ``(url, filepath)`` tasks for not-yet-cached revisions of one
    draft: only the latest (``latest_only``) or every revision 00..max_rev.

    A WG gather wants just the current revision — the embedding index never
    indexes the older ones anyway, so fetching the whole revision stack was
    download (and disk) spent on history a reader rarely asks for. The
    explicit ``--draft`` add path keeps the full stack (its caller leaves
    ``latest_only`` False)."""
    revs = [max_rev] if latest_only else list(range(max_rev + 1))
    tasks: List[Tuple[str, str]] = []
    for rev in revs:
        rev_str = f"{rev:02d}"
        filepath = os.path.join(out_dir, f"{draft_name}-{rev_str}.txt")
        if _is_cached(filepath):
            continue
        url = f"https://www.ietf.org/archive/id/{draft_name}-{rev_str}.txt"
        tasks.append((url, filepath))
    return tasks


def _download_all_revisions(
    draft_name: str,
    max_rev: int,
    out_dir: str,
    verbose: Verbosity,
) -> List[str]:
    """Pull every revision (00..max_rev) of one draft into out_dir.
    Returns the paths of newly-written files (skips revisions whose
    .txt is already cached)."""
    log(
        f"Processing draft: {draft_name} (revs 00 to {max_rev:02d})",
        verbose,
        level=LogLevel.STATUS,
    )
    return _download_files_parallel(
        _revision_tasks(draft_name, max_rev, out_dir), verbose
    )


def process_extra_drafts(
    draft_names: List[str],
    destination: str,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[str]:
    """Download every revision of each given draft.

    Use for drafts that aren't auto-discovered as WG documents on
    Datatracker — typically `--draft draft-<author>-<wg>-<topic>`
    additions where the WG follows but doesn't own the draft (or
    where the author hasn't yet asked for adoption). Each name is
    version-stripped first, so `draft-foo-bar`, `draft-foo-bar-07`,
    and `draft-foo-bar-07.txt` all yield the same result.

    Resolves the current revision via Datatracker so we know how
    many to fetch. Skips silently for drafts the API can't find —
    a typoed name shouldn't kill the whole gather.
    """
    if not draft_names:
        return []
    updated: List[str] = []
    out_dir = drafts_dir(destination)
    os.makedirs(out_dir, exist_ok=True)
    for raw in draft_names:
        name = normalize_draft_name(raw)
        if not valid_draft_name(name):
            log(
                f"--draft {raw!r}: doesn't look like a draft name; skipping.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        outcome, max_rev = _lookup_rev(name)
        if max_rev is None:
            reason = (
                "Datatracker unavailable; will retry"
                if outcome == "unavailable"
                else "Datatracker doesn't know this draft"
            )
            log(
                f"--draft {name}: {reason}; skipping this gather.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        updated.extend(_download_all_revisions(name, max_rev, out_dir, verbose))
    return updated


def process_documents(
    wg_name: str,
    destination: str,
    verbose: Verbosity = Verbosity.STATUS,
    include_related: bool = False,
    include_rfc_bodies: bool = False,
    note_fn: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """Download the latest revision of each WG draft (and, opt-in, RFC
    bodies) as text.

    Drafts live under `drafts/` in the WG cache. The `destination`
    argument is the WG's `files/` dir; we materialise the `drafts/`
    subdir as needed. Only each draft's current revision is fetched — the
    older revisions are not indexed and are rarely read, so the full stack
    was wasted download. (`--draft <name>` still pulls every revision of a
    specifically named draft.)

    RFC bodies are NOT gathered by default. The published series is a
    global singleton reachable via `search_rfc_index` / `get_rfc_info`, so mirroring
    every WG's RFCs into its corpus (and its embedding index) is wasted
    download, storage, and embed time. Set `include_rfc_bodies` (the
    `--rfcs` flag) to restore the old behaviour. Either way the WG's RFC
    *names* are recorded in the documents manifest, so the overview's
    Published-RFCs section survives without the bodies on disk.

    When `include_related` is True, also pulls active individual
    `draft-<author>-<wg>-<topic>` drafts (see `get_wg_documents`).

    If the Datatracker listing cannot be read in full, the manifest and the
    downloaded files are left as they were and nothing is fetched.
    """
    try:
        docs = get_wg_documents(wg_name, verbose, include_related=include_related)
    except DatatrackerListingError as err:
        # Writing the manifest or fetching from a short listing would drop
        # drafts and RFCs the last good gather found; leave them as they are.
        message = (
            f"Datatracker document listing for {wg_name} failed ({err}); "
            "keeping the existing documents manifest and drafts."
        )
        log(message, verbose, level=LogLevel.WARN)
        if note_fn is not None:
            note_fn(message)
        return []
    out_dir = drafts_dir(destination)
    os.makedirs(out_dir, exist_ok=True)

    # Collect every missing draft revision (and, opt-in, RFC body) as a
    # download task, then fetch them all in one parallel pass. Drafts hit
    # www.ietf.org and RFCs www.rfc-editor.org, so the per-host governor
    # keeps each polite while the fan-out hides the per-file latency that
    # made this stage the slow part of a first gather.
    tasks: List[Tuple[str, str]] = []

    drafts = docs["drafts"]
    rfcs = docs["rfcs"]

    # Documents manifest: every draft (with expiry/state — it drives which
    # revision stacks the embedding index skips, and a concluded draft may
    # carry no expiry) plus the WG's published RFCs as bare `rfc` markers.
    # Recording RFC names here lets the overview list them without their
    # bodies on disk.
    manifest: Dict[str, DocumentRecord] = {
        str(d["name"]): {
            "expires": str(d.get("expires") or ""),
            "state": d.get("state"),
        }
        for d in drafts
    }
    for rfc in rfcs:
        manifest[str(rfc["name"])] = {"expires": "", "state": "rfc"}
    save_documents_manifest(wg_name, manifest)

    # 1. Drafts
    if drafts:
        for draft in drafts:
            name = str(draft["name"])
            max_rev = int(draft["max_rev"])
            tasks.extend(_revision_tasks(name, max_rev, out_dir, latest_only=True))
    else:
        log(f"No drafts found for {wg_name}.", verbose, level=LogLevel.STATUS)

    # 2. RFC bodies — opt-in only (see docstring); the names are already in
    # the manifest above, so the overview lists them regardless.
    if include_rfc_bodies:
        if rfcs:
            for rfc in rfcs:
                r_name = str(rfc["name"])
                r_num = str(rfc["number"])
                filepath = os.path.join(out_dir, f"{r_name}.txt")
                if _is_cached(filepath):
                    continue
                url = f"https://www.rfc-editor.org/rfc/rfc{r_num}.txt"
                tasks.append((url, filepath))
        else:
            log(f"No RFCs found for {wg_name}.", verbose, level=LogLevel.STATUS)

    if tasks:
        log(
            f"Downloading {len(tasks)} document file(s)...",
            verbose,
            level=LogLevel.STATUS,
        )
    return _download_files_parallel(tasks, verbose)

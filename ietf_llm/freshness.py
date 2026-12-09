"""Per-WG cache freshness tracking.

Two per-corpus timestamps (ISO 8601 UTC):

  - `last-gathered` — the most recent successful gather, a sentinel file under
    `~/.cache/ietf-llm/<wg>/`. Written by `gather.sequencer._gather_one`; read by
    `ietf_llm.mcp` (one-line freshness note on top-level tool responses).
  - last access — the most recent read-path use of the corpus. Written
    (coarsely) by `access_stamp.note_access` off the MCP read chokepoint; read by
    the `refresh --used-within` filter so a cron re-gathers only
    corpora that are actually being used. The local backend keeps it in the
    corpus's `access` config scope, not the cache tree, so replacing the tree
    (seed install, `--clear-cache`) leaves it alone.

We deliberately don't warn when `last-gathered` is *missing* (the cache
predates this feature, or the user populated it some other way) —
forcing a re-gather to populate the sentinel would be noisier than
useful. One real gather and we're tracking it from there on.

The `local`-backend `CorpusStore` reaches these through `record_access` /
`local_last_accessed` / `last_gathered`; the `cloud` backend keeps the access
stamp in its control plane instead (a sentinel on ephemeral scratch would not
survive), but `last-gathered` (and the `seed-source` provenance sentinel
below) ride along in the published version like any other corpus-root
artifact, so their *readers* resolve the current version through the
`CorpusStore` seam (`_read_sentinel_path`) rather than composing a path from
the cache root — the same split `documents.json` uses (see
`formats.documents_manifest`). That resolution is deliberately the
*non-fetching* accessor (`materialised_corpus_dir`, not `local_corpus_dir`):
freshness is read from `/health`, `/metrics`, and other per-corpus sweeps
that must never trigger a blob download, so a replica that hasn't already
materialised `wg` reports "not recorded" rather than fetching it just to
answer a UX hint — and the whole resolution is wrapped best-effort, so a
misconfigured or unreachable store degrades the same way, never raises.

A second family of readers — `local_last_gathered` / `local_last_accessed` /
`local_seed_source` — reads the *local* gather workspace directly
(`_sentinel_path`), bypassing the seam entirely regardless of the ambient
`IETF_LLM_STORE_BACKEND`. Any caller that only ever reads or writes the local
cache must not care what backend a shared deployment elsewhere happens to run:
`LocalCorpusStore`'s own accessors, the local-only CLI tool (`cli.list`), the
local gather-entry debounce/seed checks (`debounce_reason`,
`gather.sequencer._maybe_seed`), and the seed-store consumer (`seed.fetch`)
all use the `local_*` readers instead of the seam-routed ones, so "this caller
wants local truth" is a declared, discoverable choice at each call site rather
than a private, easily-missed one. The seed-store producer (`seed.publish`)
uses them too, but refuses to run at all when the cloud backend is configured.

Writers (`record_gather`, `record_seed_source`) always target the local
gather workspace (`_sentinel_path`), which is what `publish` turns into
that version — the same path the `local_*` readers use, so on the local
backend (where the workspace *is* the live cache) reading through either
family gives the identical answer. `iso_now` / `parse_iso` are the shared
timestamp format both backends use.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from . import config
from .atomicio import atomic_open
from .config import fs as config_fs
from .paths import checked_corpus, get_cache_dir

_GATHERED_SENTINEL = "last-gathered"
_ACCESSED_SENTINEL = "last-accessed"  # legacy, in the corpus tree
_ACCESS_SCOPE = "access"


def _sentinel_path(wg: str, name: str = _GATHERED_SENTINEL) -> str:
    """The sentinel path in the local gather *workspace* — `<cache>/<wg>/name`.

    Always the write-side path: a sentinel is stamped mid-gather, before
    publish, into the tree that becomes the new version, never into an
    already-materialised (immutable) one. See `_read_sentinel_path` for the
    read side."""
    return os.path.join(get_cache_dir(), checked_corpus(wg), name)


def _read_sentinel_path(wg: str, name: str = _GATHERED_SENTINEL) -> Optional[str]:
    """The sentinel path for `wg`'s current version *if it is already staged
    on this replica* (`CorpusStore.materialised_corpus_dir`), or None.

    Sentinels live in the corpus root beside `files/`, so — like
    `documents.json` (`formats.documents_manifest`) — they ride along in
    a published version, and composing the path from `get_cache_dir()` finds
    nothing on the cloud backend (issue #223). Deliberately the *non-fetching*
    accessor, not `local_corpus_dir`: freshness is read from `/health`,
    `/metrics`, and other per-corpus sweeps that must never turn into a blob
    download (R18), and the sentinel value is only ever a UX hint, never worth
    materialising a corpus for. A cold replica that hasn't touched `wg` yet
    reports "not recorded" here, same as an absent sentinel always has.

    Never raises: resolving the store (a misconfigured or unrecognised
    `IETF_LLM_STORE_BACKEND`, a control-plane connectivity failure) degrades
    to "not recorded" the same way, since this is read from call sites —
    `/health`, `/metrics`, the per-corpus read-tool guard — that are
    documented to never fail on a freshness lookup that has nothing to do
    with the actual read being served.

    Imports `get_corpus_store` locally: `store.corpus` (and `store.cloud`)
    import this module for `record_access` / `last_accessed` / `gathered_at`,
    so a top-level import here would cycle.
    """
    try:
        from .store.corpus import get_corpus_store  # noqa: PLC0415

        root = get_corpus_store().materialised_corpus_dir(wg)
    except Exception:  # noqa: BLE001
        return None
    return os.path.join(root, name) if root else None


def _read_text_from(path: Optional[str]) -> Optional[str]:
    """Raw text at `path`, or None if `path` is None, absent, unreadable, or
    not valid text. Shared by every sentinel reader below, seam-routed or
    local — never raises."""
    if path is None:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


def _read_sentinel_text(wg: str, name: str) -> Optional[str]:
    """Raw text of `wg`'s `name` sentinel for its *current version*, resolved
    through the `CorpusStore` seam. Shared by `last_gathered`/`last_accessed`
    (parse an ISO timestamp) and `seed_source` (parse JSON)."""
    return _read_text_from(_read_sentinel_path(wg, name))


def _local_sentinel_text(wg: str, name: str) -> Optional[str]:
    """Raw text of `wg`'s `name` sentinel, read straight off the local gather
    workspace (`_sentinel_path`) — regardless of the ambient
    `IETF_LLM_STORE_BACKEND`. See the module docstring for which callers use
    this instead of the seam-routed `_read_sentinel_text`."""
    return _read_text_from(_sentinel_path(wg, name))


def iso_now() -> str:
    """ISO 8601 UTC string with a trailing Z, matching chunk_date format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(raw: str) -> Optional[datetime]:
    """Parse an `iso_now`-style timestamp to a tz-aware UTC datetime, or None
    if blank / malformed. Used by the local sentinels and by the cloud control
    plane, which stores the same string under its `access` key."""
    if not raw:
        return None
    try:
        # Python's fromisoformat accepts the trailing-Z form on 3.11+;
        # normalise older variants by rewriting to +00:00.
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def format_stamp(when: datetime) -> str:
    """`2026-12-08T21:14Z` — the one spelling reader-facing notes use for a UTC
    instant, so a gather time and a live-fetch time read alike. A naive `when`
    is read as UTC, as `parse_iso` does."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def age_phrase(seconds: float) -> str:
    """`just now` / `N min ago` / `N h ago` / `N days ago` — the one spelling
    reader-facing notes use for elapsed time. Hours run to 48 so a day and a
    half reads `36 h ago`, not `1 days ago`. More than a minute negative
    (clock skew) reads `in the future`."""
    secs = int(seconds)
    if secs < -60:
        return "in the future"
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 48 * 3600:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


def stamp_with_age(when: datetime, now: Optional[datetime] = None) -> str:
    """`2026-12-08T21:14Z, 11 h ago` — the instant in UTC plus how long ago it
    was, for a reader-facing note. Elapsed time rather than a calendar label
    ("today"), so it can't disagree with the UTC stamps live lookups carry or
    hide most of a day's staleness. A naive `when` is read as UTC, as
    `parse_iso` does."""
    now = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return f"{format_stamp(when)}, {age_phrase((now - when).total_seconds())}"


def _write_sentinel(wg: str, name: str) -> None:
    """Stamp `wg`'s `name` sentinel with the current UTC time.

    Best-effort: if the WG cache directory doesn't exist yet, or the
    write fails (e.g. a read-only index mount), we don't raise. Freshness
    tracking is a UX/operability hint, not a correctness invariant; a failed
    write just means the next consumer falls back to the "unknown" path.
    """
    path = _sentinel_path(wg, name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(iso_now())
    except OSError:
        pass


def _parse_sentinel_datetime(raw: Optional[str]) -> Optional[datetime]:
    """`raw`'s text as a tz-aware UTC datetime, or None if `raw` is None or
    malformed. Shared by every datetime-shaped sentinel reader."""
    return parse_iso(raw.strip()) if raw is not None else None


def record_gather(wg: str) -> None:
    """Stamp the WG's `last-gathered` sentinel (best-effort; see
    `_write_sentinel`)."""
    _write_sentinel(wg, _GATHERED_SENTINEL)


#: Per-corpus gather config holds `created`, so it follows the corpus on both
#: backends. A gather renews `last-gathered`, so only `created` can say how long
#: a corpus has gone unread.
_CREATED_KEY = "created"
_GATHER_SCOPE = "gather"


def corpus_created(wg: str) -> Optional[datetime]:
    """When `wg`'s first successful gather was recorded, or None for a corpus
    gathered before `created` existed."""
    cfg = config.load(wg, _GATHER_SCOPE)
    return parse_iso(str(cfg.get(_CREATED_KEY) or ""))


def record_created(wg: str) -> None:
    """Stamp `wg`'s `created` time, once (best-effort, like `record_gather`).

    Call it before `record_gather`, which overwrites the earlier stamp this
    reads. A corpus gathered before `created` existed gets the earliest time
    known for it (its previous gather, or last read), so upgrading does not give
    a long-unread corpus a fresh window; a new corpus gets now."""
    try:
        cfg = config.load(wg, _GATHER_SCOPE)
        if parse_iso(str(cfg.get(_CREATED_KEY) or "")) is None:
            known = _earliest_known(wg) or datetime.now(timezone.utc)
            cfg[_CREATED_KEY] = known.strftime("%Y-%m-%dT%H:%M:%SZ")
            config.save(wg, _GATHER_SCOPE, cfg)
    except Exception:  # noqa: BLE001
        pass


def _earliest_known(wg: str) -> Optional[datetime]:
    """The earliest time this host has any record of `wg` being gathered or
    read. A seeded corpus carries the snapshot's gather time, which says nothing
    about when this host took it up, so for one the seed's `fetched` time stands
    in for it."""
    from .store.corpus import get_corpus_store  # noqa: PLC0415

    seed = local_seed_source(wg)
    fetched = parse_iso(str(seed.get("fetched") or "")) if seed else None
    store = get_corpus_store()
    stamps = [fetched or store.gathered_at(wg), store.last_accessed(wg)]
    return min((when for when in stamps if when is not None), default=None)


def last_gathered(wg: str) -> Optional[datetime]:
    """The WG's last-gathered time for its current version, resolved through
    the `CorpusStore` seam, or None if unrecorded / unreadable / the version
    isn't staged on this replica. See the module docstring; callers that must
    ignore the ambient store backend want `local_last_gathered` instead."""
    return _parse_sentinel_datetime(_read_sentinel_text(wg, _GATHERED_SENTINEL))


def local_last_gathered(wg: str) -> Optional[datetime]:
    """The WG's last-gathered time, read straight off the local gather
    workspace regardless of the ambient `IETF_LLM_STORE_BACKEND`. See the
    module docstring for which callers want this over `last_gathered`."""
    return _parse_sentinel_datetime(_local_sentinel_text(wg, _GATHERED_SENTINEL))


def _access_path(wg: str) -> str:
    """Where the local backend keeps `wg`'s read-access stamp: its own config
    scope, outside the corpus tree, so a seed re-install or `--clear-cache`
    (which replace the tree) does not lose it."""
    return config_fs.config_path(checked_corpus(wg), _ACCESS_SCOPE)


def record_access(wg: str) -> None:
    """Stamp the WG's read-access time (best-effort, like `_write_sentinel`).
    The `local` backend's read-path access marker; the cloud backend records the
    same thing in its control plane instead."""
    path = _access_path(wg)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with atomic_open(path) as fh:
            json.dump({"at": iso_now()}, fh)
    except OSError:
        pass


def local_last_accessed(wg: str) -> Optional[datetime]:
    """The WG's last read-path access time on the local backend, regardless of
    the ambient `IETF_LLM_STORE_BACKEND`, or None if never recorded. Also reads
    the `last-accessed` sentinel older versions kept inside the corpus tree."""
    stamps = [_parse_sentinel_datetime(_local_sentinel_text(wg, _ACCESSED_SENTINEL))]
    stamps.append(parse_iso(str(config_fs.load(wg, _ACCESS_SCOPE).get("at") or "")))
    return max((when for when in stamps if when is not None), default=None)


#: Provenance sentinel written when a corpus is (re-)seeded from the seed store
#: (issue #182): a small JSON record `{url, version, gathered, fetched,
#: index_seeded}`. Kept here — a read-safe leaf — so the read tools
#: (`list_corpora`) can surface "this corpus was seeded" without importing the
#: gather-path seed consumer.
_SEED_SOURCE_SENTINEL = "seed-source"


def record_seed_source(
    wg: str, *, url: str, version: str, gathered: str, index_seeded: bool = True
) -> None:
    """Stamp `wg`'s seed provenance (best-effort). `gathered` is the snapshot's
    gather time; `fetched` is stamped now. `index_seeded` is False when only the
    text and manifests were taken (the embedding model differed), so the index
    is one this host built."""
    path = _sentinel_path(wg, _SEED_SOURCE_SENTINEL)
    payload = {
        "url": url,
        "version": version,
        "gathered": gathered,
        "fetched": iso_now(),
        "index_seeded": index_seeded,
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
    except OSError:
        pass


def _parse_seed_source(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def seed_source(wg: str) -> Optional[Dict[str, Any]]:
    """`wg`'s seed provenance record for its current version, resolved
    through the `CorpusStore` seam, or None if it was never seeded / not
    staged on this replica. Callers that must ignore the ambient store
    backend (`seed.fetch`) want `local_seed_source` instead."""
    return _parse_seed_source(_read_sentinel_text(wg, _SEED_SOURCE_SENTINEL))


def local_seed_source(wg: str) -> Optional[Dict[str, Any]]:
    """`wg`'s seed provenance record, read straight off the local gather
    workspace regardless of the ambient `IETF_LLM_STORE_BACKEND`."""
    return _parse_seed_source(_local_sentinel_text(wg, _SEED_SOURCE_SENTINEL))

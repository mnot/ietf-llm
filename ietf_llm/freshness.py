"""Per-WG cache freshness tracking.

Two per-corpus timestamps (ISO 8601 UTC):

  - `last-gathered` — the most recent successful gather, a sentinel file under
    `~/.cache/ietf-llm/<wg>/`. Written by `gather.sequencer._gather_one`; read by
    `ietf_llm.mcp` (one-line freshness note on top-level tool responses).
  - last access — the most recent read-path use of the corpus. Written
    (coarsely) by `access.note_access` off the MCP read chokepoint; read by
    the `--all --used-within` refresh filter so a cron re-gathers only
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
`gather.sources.documents_manifest`). That resolution is deliberately the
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
`gather.sequencer._maybe_seed`), and the seed-store producer/consumer
(`seed.publish`, `seed.fetch`) all use the `local_*` readers instead of the
seam-routed ones, so "this caller wants local truth" is a declared,
discoverable choice at each call site rather than a private, easily-missed
one.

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
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from . import config
from .atomicio import atomic_open
from .config import fs as config_fs
from .config.store import ConfigStore
from .paths import checked_corpus, get_cache_dir, readable_corpus_name

#: Cache older than this prompts the warning. Picked to be long enough
#: that day-to-day reading doesn't constantly nag, but short enough that
#: month-old material gets flagged before a user trusts it.
STALE_AFTER_DAYS = 7

#: Default freshness-debounce window for re-gathers, in hours. A re-gather
#: of a corpus last gathered within this window is skipped at the gather
#: entry point (the CLI and `start_gather`) unless forced. On a shared
#: server this collapses several clients' near-simultaneous "looks stale,
#: refresh it" decisions into one gather; locally it turns an accidental
#: immediate re-run into a no-op. Override with `IETF_LLM_GATHER_MIN_INTERVAL`
#: (float hours; 0 disables the debounce).
GATHER_MIN_INTERVAL_DEFAULT_HOURS = 6.0

#: Debounce window, in hours, after a gather that hit an upstream outage (see
#: `record_degraded`), so what it missed is retried soon. It doubles with each
#: consecutive degraded gather, up to the normal window: a blip is retried after
#: 30 minutes, but a six-hour Datatracker or GitHub outage costs three retries
#: rather than twelve, and each retry is mostly ETag revalidations.
DEGRADED_MIN_INTERVAL_HOURS = 0.5

_GATHERED_SENTINEL = "last-gathered"
_ACCESSED_SENTINEL = "last-accessed"  # legacy, in the corpus tree
_ACCESS_SCOPE = "access"
_MIN_INTERVAL_ENV = "IETF_LLM_GATHER_MIN_INTERVAL"


#: Fallback for `gather_enabled()` when `IETF_LLM_ENABLE_GATHER` is unset.
#: The MCP server sets this once at startup from the resolved transport
#: (stdio -> True, http -> False, via `set_gather_default`); every other
#: context (the CLI's freshness hints, import time) leaves it at the
#: conservative off. Kept here, beside `gather_enabled`, so the tool
#: registration gate and the user-facing "go gather" hints read one
#: resolved value and can't drift apart.
_GATHER_DEFAULT = False

_GATHER_TRUTHY = ("1", "true", "yes", "on")
_GATHER_FALSY = ("0", "false", "no", "off")


def set_gather_default(enabled: bool) -> None:
    """Set the fallback `gather_enabled()` uses when `IETF_LLM_ENABLE_GATHER`
    is unset.

    Called once at MCP-server startup with the resolved transport so a local
    stdio server defaults in-session gather on and a shared HTTP server
    defaults it off. An explicit env value still overrides either way, so
    this only moves the *default* — it is not a second on-switch.
    """
    global _GATHER_DEFAULT  # noqa: PLW0603
    _GATHER_DEFAULT = enabled


#: The MCP transport this server runs, set once at startup via
#: `set_deployment_mode`: 'stdio' (local, single-user) or 'http' (possibly
#: shared / hosted). Defaults to 'stdio' — the local single-user case, and the
#: one that must NOT trigger shared-cost hedging; the HTTP entry point sets it
#: explicitly. Read so the server can state its topology authoritatively, rather
#: than leaving a client to infer it from transport-flavoured tool wording.
_DEPLOYMENT_MODE = "stdio"


def set_deployment_mode(mode: str) -> None:
    """Record the resolved MCP transport ('stdio' or 'http') at server startup,
    so tool output can state whether the deployment is local single-user or
    possibly shared (which is what scopes the 'a wide gather costs everyone'
    cautions). Anything but 'http' normalises to 'stdio'."""
    global _DEPLOYMENT_MODE  # noqa: PLW0603
    _DEPLOYMENT_MODE = "http" if mode == "http" else "stdio"


def deployment_mode() -> str:
    """The resolved MCP transport: 'stdio' (local, single-user) or 'http'."""
    return _DEPLOYMENT_MODE


def _gather_env_override() -> Optional[bool]:
    """The explicit `IETF_LLM_ENABLE_GATHER` setting as a bool, or None when
    unset (or unrecognised) so the caller falls back to `_GATHER_DEFAULT`."""
    raw = os.environ.get("IETF_LLM_ENABLE_GATHER", "").strip().lower()
    if raw in _GATHER_TRUTHY:
        return True
    if raw in _GATHER_FALSY:
        return False
    return None


def gather_enabled() -> bool:
    """True when in-session gather (the `start_gather` MCP tool) is enabled.

    `IETF_LLM_ENABLE_GATHER` is an explicit override in *both* directions: a
    truthy value (`1`/`true`/`yes`/`on`) forces gather on, a falsy value
    (`0`/`false`/`no`/`off`) forces it off. When unset (or unrecognised) the
    result is `_GATHER_DEFAULT` — which the MCP server sets from the transport
    (stdio on, http off) via `set_gather_default`, and which every other
    context leaves at the conservative off.

    Lives here, not only in `ietf_llm.mcp`, so any module that emits a
    "go gather this" hint can name the gather path the caller actually has:
    an MCP client can call `start_gather` but cannot run a shell command, so
    pointing it at `ietf-llm` is a dead end. `mcp.common._gather_enabled`
    delegates here to keep one source of truth.
    """
    override = _gather_env_override()
    return _GATHER_DEFAULT if override is None else override


def gather_suggestion(corpus: str, *, purpose: str = "", force: bool = False) -> str:
    """One imperative clause telling the caller how to (re-)gather `corpus`,
    phrased for the environment.

    With in-session gather enabled it names the `start_gather` tool;
    otherwise the `ietf-llm <corpus>` shell command. `purpose` is an
    optional trailing clause (`"to refresh"`, `"to gather it"`); `force=True`
    adds the `force` argument for a deliberate re-gather of an already-cached
    corpus (no-op on the shell form, where the bare command re-gathers).
    """
    if gather_enabled():
        arg = ", force=True" if force else ""
        cmd = f'call `start_gather(corpus="{corpus}"{arg})`'
    else:
        cmd = f"run `ietf-llm {corpus}`"
    return f"{cmd} {purpose}".rstrip() if purpose else cmd


def unknown_corpus_message(corpus: str) -> str:
    """What a read tool says for a corpus that is not cached, or whose name
    could not be one (no gather command is suggested for that: it would not
    run)."""
    if not readable_corpus_name(corpus):
        return (
            f"{corpus[:80]!r} is not a valid corpus name: it must be a single "
            "plain name, not a path. Call `list_corpora` to see what is available."
        )
    return (
        f"Unknown corpus '{corpus}'. Nothing is cached under that name — "
        f"{gather_suggestion(corpus, purpose='to gather it')}, or call "
        "`list_corpora` to see what is available."
    )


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
    `documents.json` (`gather.sources.documents_manifest`) — they ride along in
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


def corpus_created(
    wg: str, config_store: Optional[ConfigStore] = None
) -> Optional[datetime]:
    """When `wg`'s first successful gather was recorded, or None for a corpus
    gathered before `created` existed. A caller checking many corpora passes one
    `config_store`, since the cloud one is built per `get_config_store()` call."""
    cfg = (config_store or config.get_config_store()).load(wg, _GATHER_SCOPE)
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


#: Consecutive gathers, ending with the current one, that hit an upstream
#: outage; absent after a clean gather.
_DEGRADED_KEY = "degraded"


def _degraded_count(cfg: Dict[str, Any]) -> int:
    value = cfg.get(_DEGRADED_KEY)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def record_degraded(wg: str, degraded: bool) -> int:
    """Record whether the gather just stamped hit an upstream outage, and
    return how many consecutive gathers have (0 after a clean one).

    Kept in the gather config beside `created`, so on the cloud backend it is a
    control-plane key the gather lease already serialises, and the debounce
    reads it without fetching a version. Best-effort, like `record_created`."""
    try:
        cfg = config.load(wg, _GATHER_SCOPE)
        before = _degraded_count(cfg)
        cap = _degraded_cap(gather_min_interval_hours())
        after = min(before + 1, cap) if degraded else 0
        if after != before:
            if after:
                cfg[_DEGRADED_KEY] = after
            else:
                cfg.pop(_DEGRADED_KEY, None)
            config.save(wg, _GATHER_SCOPE, cfg)
        return after
    except Exception:  # noqa: BLE001
        return int(degraded)


def degraded_window_hours(count: int, hours: float) -> float:
    """The debounce window after `count` consecutive degraded gathers, given
    the normal window `hours`."""
    if count <= 0:
        return hours
    return min(hours, DEGRADED_MIN_INTERVAL_HOURS * 2 ** min(count - 1, 16))


def _degraded_cap(hours: float) -> int:
    """The count at which the window is back to the normal `hours`; counting
    further would change nothing."""
    count = 1
    while count <= 16 and degraded_window_hours(count, hours) < hours:
        count += 1
    return count


def _degraded_window(wg: str, hours: float) -> float:
    """`wg`'s debounce window: `hours`, shortened if its last gather was
    degraded. A config that cannot be read keeps the normal window, the
    direction that spares the upstreams."""
    try:
        count = _degraded_count(config.load(wg, _GATHER_SCOPE))
    except Exception:  # noqa: BLE001
        return hours
    return degraded_window_hours(count, hours)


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


def gather_min_interval_hours() -> float:
    """Resolve the gather debounce window (in hours) from the environment.

    `IETF_LLM_GATHER_MIN_INTERVAL` overrides `GATHER_MIN_INTERVAL_DEFAULT_HOURS`:
    a non-negative float, in hours, where 0 disables the debounce. A
    malformed or negative value falls back to the default rather than
    failing — the debounce is a guard, not something worth aborting a
    gather over.
    """
    raw = os.environ.get(_MIN_INTERVAL_ENV, "").strip()
    if not raw:
        return GATHER_MIN_INTERVAL_DEFAULT_HOURS
    try:
        hours = float(raw)
    except ValueError:
        return GATHER_MIN_INTERVAL_DEFAULT_HOURS
    return hours if hours >= 0 else GATHER_MIN_INTERVAL_DEFAULT_HOURS


def _humanize_delta(delta: timedelta) -> str:
    """Compact `Nh Nm` / `Nh` / `Nm` / `<1m` for a positive duration."""
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "<1m"
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


def _format_hours(hours: float) -> str:
    """`6h` / `0.5h` — trim a trailing `.0` from a whole-number window."""
    return f"{hours:g}h"


#: Where a debounce reads a corpus's last-gathered time: `local_last_gathered`
#: by default, or a `CorpusStore.gathered_at` for a caller that decides before
#: the workspace is seeded and so has no local sentinel yet.
GatheredAt = Callable[[str], Optional[datetime]]


def debounce_reason(
    wg: str,
    *,
    min_interval_hours: Optional[float] = None,
    gathered_at: Optional[GatheredAt] = None,
) -> Optional[str]:
    """One-line 'fresh, skipped' note if `wg` was gathered within the
    debounce window, else None.

    Returns None — i.e. *go ahead and gather* — when there is no sentinel
    (a first gather is never debounced), when the window is disabled
    (`<= 0`), or when the cache is already older than the window.
    `--force` / `force=True` bypass the debounce by simply not calling
    this. A returned string is a success state, not an error: the existing
    snapshot is fresh enough to query as-is. After a gather that hit an
    upstream outage the window is shorter (`DEGRADED_MIN_INTERVAL_HOURS`).

    By default local-only: it guards a gather about to write the local
    workspace, so it reads what's actually there regardless of the ambient
    `IETF_LLM_STORE_BACKEND` — a plain local `ietf-llm <wg>` run must not
    depend on cloud store config it has nothing to do with. A caller that
    decides *before* the workspace is seeded (the CLI pre-flight) passes the
    store's `gathered_at`, which on the cloud backend answers from the
    published version without downloading it.
    """
    hours = (
        gather_min_interval_hours()
        if min_interval_hours is None
        else min_interval_hours
    )
    if hours <= 0:
        return None
    when = (gathered_at or local_last_gathered)(wg)
    if when is None:
        return None
    age = datetime.now(timezone.utc) - when
    if age >= timedelta(hours=hours):
        return None
    window = _degraded_window(wg, hours)
    if age >= timedelta(hours=window):
        return None
    shortened = (
        " (shortened: that gather hit upstream errors)" if window < hours else ""
    )
    return (
        f"{wg} was gathered {_humanize_delta(age)} ago "
        f"({when.strftime('%Y-%m-%d %H:%M UTC')}), within the "
        f"{_format_hours(window)} freshness window{shortened} — skipped. Query "
        "the existing snapshot, or force a re-gather to override."
    )


#: CLI gather flags whose presence makes a run more than a plain refresh —
#: a source/scope change, or an explicit rebuild — so it bypasses the
#: debounce. `--months` is intentionally excluded: it has a default and a
#: bare re-run still carries it, so it can't signal intent here.
_SOURCE_CHANGE_FLAGS = (
    "draft",
    "mailing_list",
    "github",
    "github_label",
    "exclude_github_label",
    "author",
    "new_drafts",
    "add_mentioned_drafts",
    "include_related_drafts",
    "clear_cache",
    "clear_config",
    "rebuild_embeddings",
)


def cli_debounce_skip(
    args: Any, *, gathered_at: Optional[GatheredAt] = None
) -> Optional[str]:
    """The freshness-debounce skip message for a CLI gather `args` namespace,
    or None to go ahead and gather.

    Bypassed (None) by `--force` and by any flag that makes the run more
    than a plain refresh (`_SOURCE_CHANGE_FLAGS`); `debounce_reason` then
    decides the rest (never-gathered, disabled window, and stale caches all
    return None). Lives here, with the rest of the debounce policy, rather
    than in the CLI module.
    """
    if getattr(args, "force", False):
        return None
    if any(getattr(args, name, None) for name in _SOURCE_CHANGE_FLAGS):
        return None
    return debounce_reason(args.wg, gathered_at=gathered_at)

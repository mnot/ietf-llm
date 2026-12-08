"""The gather debounce: a re-gather of a corpus gathered within the freshness
window is skipped unless forced, and the window is shortened after a gather
that hit an upstream outage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from .. import config
from ..config.registry import env_get
from ..freshness import _GATHER_SCOPE, local_last_gathered
from .options import GatherOptions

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

_MIN_INTERVAL_ENV = "IETF_LLM_GATHER_MIN_INTERVAL"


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


def gather_min_interval_hours() -> float:
    """Resolve the gather debounce window (in hours) from the environment.

    `IETF_LLM_GATHER_MIN_INTERVAL` overrides `GATHER_MIN_INTERVAL_DEFAULT_HOURS`:
    a non-negative float, in hours, where 0 disables the debounce. A
    malformed or negative value falls back to the default rather than
    failing — the debounce is a guard, not something worth aborting a
    gather over.
    """
    raw = env_get(_MIN_INTERVAL_ENV, "").strip()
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
    `IETF_LLM_STORE_BACKEND` — a plain local `ietf-llm gather <wg>` run must not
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
    "author",
    "new_drafts",
    "add_mentioned_drafts",
    "include_related_drafts",
    "clear_cache",
    "clear_config",
    "rebuild_embeddings",
)


def cli_debounce_skip(
    args: GatherOptions, *, gathered_at: Optional[GatheredAt] = None
) -> Optional[str]:
    """The freshness-debounce skip message for CLI gather `args`,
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

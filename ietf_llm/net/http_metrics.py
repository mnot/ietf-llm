"""Per-gather HTTP egress metrics — the gather/write side only.

`gather` is the only part of ietf-llm that touches the network, and a
single `ietf-llm gather <wg>` fans out into dozens of requests to datatracker
(drafts / RFCs / ballots / charter / meetings / people), mailarchive,
GitHub, and draft hosts. This module gives us visibility into how much
upstream load we generate: a passive accumulator that `governed_get` in
`net/transport.py` — the one GET chokepoint, which every `fetch_resource`,
Datatracker, GitHub, mailarchive and draft-host fetch goes through — records
every call into (once per call, not per adapter retry or redirect hop), so
callers never record themselves. It counts requests split
by outcome (real transfer / 304 revalidation / error), total bytes
pulled down, a per-host breakdown, and a top-N of URL patterns to spot
hot loops.

The current accumulator is **thread-local**: the MCP gather runner runs
each corpus in its own daemon thread and can gather two corpora at once,
so a process-global counter would cross-contaminate. The sequential
`ietf-llm refresh` path resets per corpus in the one thread. The CLI
prints `summary_line()` at the end of a run and `persist()` stashes the
same numbers in `<wg>/gather-metrics.json` (next to the `last-gathered`
sentinel, one level above `files/`, so it's neither indexed nor
exported) for cross-run comparison.

Zero new dependencies; measurement first. Once we have a baseline we can
decide whether throttling or longer cache TTLs are warranted.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict
from urllib.parse import urlsplit

from ..atomicio import atomic_open
from .http_governor import host_of

#: How many URL patterns to surface in the summary / persisted file.
_TOP_N = 8

#: Distinct URL patterns tracked per accumulator. Patterns fold digits and drop
#: query values but not path words, so a long-lived reader thread (live
#: Datatracker lookups) could otherwise grow the table by one entry per draft
#: name; past the cap new patterns share `_OTHER`.
_MAX_PATTERNS = 500
_OTHER = "(other)"

_METRICS_NAME = "gather-metrics.json"

_DIGITS = re.compile(r"\d+")

#: The hosts a corpus is built from: Datatracker, draft text on www.ietf.org,
#: GitHub (API, site, and Pages archives) and the IETF mail archive. See
#: `HttpMetrics.corpus_outages`.
_CORPUS_HOSTS = frozenset(
    {
        "datatracker.ietf.org",
        "www.ietf.org",
        "api.github.com",
        "github.com",
        "mailarchive.ietf.org",
    }
)


def _corpus_host(host: str) -> bool:
    return host in _CORPUS_HOSTS or host.endswith(".github.io")


def url_pattern(url: str) -> str:
    """Collapse a URL to a coarse pattern for hot-loop detection.

    Host + path with runs of digits collapsed to `#`, plus the sorted
    query-parameter *names* (values dropped). So every paginated
    `.../doc/document/?group__acronym=X&limit=200&type=draft` request
    folds onto one pattern regardless of which group or page offset, and
    a ballooning per-document walk shows up as a single high-count line.
    """
    parts = urlsplit(url)
    path = _DIGITS.sub("#", parts.path)
    keys = sorted({kv.split("=", 1)[0] for kv in parts.query.split("&") if kv})
    base = f"{parts.netloc}{path}"
    return f"{base}?{'&'.join(keys)}" if keys else base


@dataclass
class HttpMetrics:
    """Accumulated egress for one gather run."""

    ok: int = 0  # 2xx with a real body transfer
    revalidated: int = 0  # 304 Not Modified (ETag cache hit)
    errors: int = 0  # non-2xx response or transport failure
    #: Per host: the errors that say the host was unwell rather than that the
    #: resource is missing (see `transport._unavailable`).
    unavailable: "Counter[str]" = field(default_factory=Counter)
    bytes_received: int = 0
    host_requests: "Counter[str]" = field(default_factory=Counter)
    host_bytes: "Counter[str]" = field(default_factory=Counter)
    patterns: "Counter[str]" = field(default_factory=Counter)
    #: Per host: requests refused without being sent because the host was
    #: cooling down, and how many times a cool-down began. Not counted in
    #: `total`: nothing went over the wire.
    skipped: "Counter[str]" = field(default_factory=Counter)
    cooldowns: "Counter[str]" = field(default_factory=Counter)
    #: Guards `record` so a parallel download fan-out (whose worker threads
    #: all bind to the parent gather's accumulator via `set_current`) can
    #: record concurrently without losing updates. Uncontended on the serial
    #: path. Excluded from equality/repr so it stays a pure implementation
    #: detail.
    _lock: "threading.Lock" = field(
        default_factory=threading.Lock, compare=False, repr=False
    )

    @property
    def total(self) -> int:
        return self.ok + self.revalidated + self.errors

    def record(
        self,
        url: str,
        status_code: int,
        n_bytes: int,
        *,
        error: bool = False,
        unavailable: bool = False,
    ) -> None:
        """Record one HTTP attempt. `error=True` marks a transport failure
        or non-2xx, and `unavailable=True` an error that is an outage rather
        than a definitive answer; otherwise `status_code` 304 counts as a
        revalidation and anything else as a real transfer. Thread-safe: workers
        in a parallel fan-out may record into one accumulator at once."""
        host = urlsplit(url).netloc or "?"
        n_bytes = max(0, int(n_bytes or 0))
        with self._lock:
            self.host_requests[host] += 1
            if error:
                self.errors += 1
                if unavailable:
                    self.unavailable[host_of(url)] += 1
            elif status_code == 304:
                self.revalidated += 1
            else:
                self.ok += 1
            self.bytes_received += n_bytes
            self.host_bytes[host] += n_bytes
            pattern = url_pattern(url)
            if pattern not in self.patterns and len(self.patterns) >= _MAX_PATTERNS:
                pattern = _OTHER
            self.patterns[pattern] += 1

    @property
    def cooldown_events(self) -> int:
        """Blocks begun plus requests refused during one; a stage that sees this
        grow ran against a host that asked for a long wait."""
        return sum(self.cooldowns.values()) + sum(self.skipped.values())

    def corpus_outages(self) -> int:
        """Requests to a host a corpus is built from that failed as an outage
        or were skipped while it cooled down. A gather that saw any is
        incomplete and gets a shorter freshness window; other hosts (an
        extra-input URL, rfc-editor) do not count, so one flaky third party
        cannot have Datatracker and GitHub re-gathered every half hour."""
        with self._lock:
            hosts = set(self.unavailable) | set(self.skipped)
            return sum(
                self.unavailable[host] + self.skipped[host]
                for host in hosts
                if _corpus_host(host)
            )

    def record_cooldown(self, host: str) -> None:
        with self._lock:
            self.cooldowns[host] += 1

    def record_skipped(self, url: str) -> None:
        host = host_of(url)
        with self._lock:
            self.skipped[host] += 1

    def to_dict(self) -> Dict[str, Any]:
        """JSON-serialisable snapshot for `<wg>/gather-metrics.json`."""
        doc: Dict[str, Any] = {
            "requests": self.total,
            "ok": self.ok,
            "revalidated": self.revalidated,
            "errors": self.errors,
            "unavailable": dict(sorted(self.unavailable.items())),
            "corpus_outages": self.corpus_outages(),
            "bytes_received": self.bytes_received,
            "by_host": {
                host: {
                    "requests": count,
                    "bytes": self.host_bytes.get(host, 0),
                }
                for host, count in self.host_requests.most_common()
            },
            "top_patterns": [
                {"pattern": pat, "requests": count}
                for pat, count in self.patterns.most_common(_TOP_N)
            ],
        }
        if self.cooldown_events:
            doc["cooled_down"] = {
                host: {
                    "cooldowns": self.cooldowns.get(host, 0),
                    "requests_skipped": self.skipped.get(host, 0),
                }
                for host in sorted(set(self.cooldowns) | set(self.skipped))
            }
        return doc

    def summary_line(self) -> str:
        """One-line human summary for the end of a gather run."""
        if self.total == 0:
            return "Network: no upstream requests." + self._cooldown_note()
        hosts = ", ".join(
            f"{host} {count}" for host, count in self.host_requests.most_common()
        )
        return (
            f"Network: {self.total} requests "
            f"({self.ok} transferred, {self.revalidated} revalidated, "
            f"{self.errors} errors), {_humanize_bytes(self.bytes_received)} "
            f"received [{hosts}]." + self._cooldown_note()
        )

    def _cooldown_note(self) -> str:
        if not self.cooldown_events:
            return ""
        hosts = ", ".join(sorted(set(self.cooldowns) | set(self.skipped)))
        skipped = sum(self.skipped.values())
        return f" Cooled down [{hosts}]: {skipped} requests skipped."


def _humanize_bytes(num_bytes: int) -> str:
    """`512 B` / `4.0 KB` / `1.8 MB` — base-1000, matching curl/wget."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000 or unit == "GB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} GB"  # pragma: no cover - unreachable, loop returns first


# --- Thread-local current accumulator --------------------------------------

_state = threading.local()


def reset() -> HttpMetrics:
    """Start a fresh accumulator for the current thread and return it.

    Called at the top of each gather so `refresh` (sequential, one thread)
    reports per-corpus numbers rather than a running total."""
    metrics = HttpMetrics()
    _state.metrics = metrics
    return metrics


def current() -> HttpMetrics:
    """The current thread's accumulator, lazily created.

    A request recorded outside an explicit `reset()` (e.g. a stray
    metadata lookup before the pipeline starts) still lands somewhere
    rather than raising."""
    metrics = getattr(_state, "metrics", None)
    if metrics is None:
        metrics = HttpMetrics()
        _state.metrics = metrics
    return metrics


def set_current(metrics: HttpMetrics) -> None:
    """Bind `metrics` as the calling thread's accumulator.

    The accumulator is thread-local so concurrent gathers stay isolated, but a
    parallel download fan-out within one gather wants its worker threads to
    record into the parent gather's accumulator, not their own. A worker calls
    this with the parent's `current()` before issuing requests; `record` is
    locked, so several workers sharing one accumulator is safe."""
    _state.metrics = metrics


def record(
    url: str,
    status_code: int,
    n_bytes: int,
    *,
    error: bool = False,
    unavailable: bool = False,
) -> None:
    """Record one HTTP attempt into the current thread's accumulator."""
    current().record(url, status_code, n_bytes, error=error, unavailable=unavailable)


def record_cooldown(host: str) -> None:
    """Note that a cool-down on `host` began, in the current accumulator."""
    current().record_cooldown(host)


def record_skipped(url: str) -> None:
    """Note a request refused because its host is cooling down."""
    current().record_skipped(url)


def persist(wg_cache_dir: str) -> None:
    """Write the current accumulator to `<wg_cache_dir>/gather-metrics.json`.

    The caller passes the corpus directory (`<cache>/<wg>/`) so this module
    needs nothing from the rest of the package; `net` imports us back (it hosts
    the `governed_get` chokepoint). Best-effort, like the freshness sentinel it
    sits beside: a failed write just means there's no baseline to compare next run."""
    path = os.path.join(wg_cache_dir, _METRICS_NAME)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with atomic_open(path) as fh:
            json.dump(current().to_dict(), fh, indent=2)
    except OSError:
        pass

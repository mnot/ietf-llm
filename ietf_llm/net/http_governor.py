"""Per-host concurrency governor for gather HTTP egress.

`gather` is the only part of ietf-llm that touches the network, and a single
run fans out across a handful of hosts: datatracker (the JSON metadata API),
the draft / RFC text hosts (`www.ietf.org`, `www.rfc-editor.org`), GitHub, and
the RFC / catalog mirrors. Historically the pipeline was strictly serial, so
upstream load was self-limiting — the implicit rate limit was "one request at a
time, and at most `gather_max_inflight` gathers at once". The moment any stage
fans out concurrently (the document-text downloads do) that guarantee is gone,
and several gathers already share one process (see `gather_runner`).

This module restores the bound *explicitly* and independently of how the
pipeline is structured: every governed request holds one of a small per-host
pool of slots, so no matter how wide a fan-out or how many gathers share the
process, a given host sees at most N requests in flight at once. `datatracker`
gets the tightest budget on purpose — it is a shared community service backed
by a database, where the draft / RFC text hosts are CDN-fronted static files
that tolerate more. The caps are the keystone that lets the document stage
parallelise (fast) while keeping datatracker polite (safe).

Deliberately stdlib-only — it imports nothing from the rest of the package.
`net` (whose `governed_get` wraps the governor) and `utils` both sit *below*
`config` in the import graph, so nothing they import must reach the `config`
package (including `config.service`), or it forms a cycle. The two caps are therefore read straight
from the environment here rather than through `config.service`:

  - ``IETF_LLM_HTTP_MAX_PER_HOST`` (default 6) — the general per-host cap.
  - ``IETF_LLM_HTTP_MAX_DATATRACKER`` (default 2) — the tighter datatracker cap.

Both are operational knobs (env only; no config.json layer). IMAP is not
governed here: it is a single persistent connection per list, already naturally
serial.

The governor also holds two per-host back-offs. A *block* is for a host that
asked for a long wait (a long `Retry-After`): the transport refuses requests to
it until the deadline. A *pause* is for a host that keeps answering 429: the
transport sleeps out the (short) remainder before sending. Both are
process-local and per host (`www.ietf.org` and `datatracker.ietf.org` are
separate limiters), so concurrent gathers in one process back off together and a
fresh process starts clean.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Dict, Generator, Tuple
from urllib.parse import urlsplit

#: Hosts that get the tighter, datatracker-tier cap, matched by exact netloc.
#: Everything else (CDN-fronted static text, GitHub, mirrors) uses the general
#: cap, which is looser.
_TIGHT_HOSTS = frozenset({"datatracker.ietf.org"})

_ENV_MAX_PER_HOST = "IETF_LLM_HTTP_MAX_PER_HOST"
_ENV_MAX_DATATRACKER = "IETF_LLM_HTTP_MAX_DATATRACKER"
_DEFAULT_MAX_PER_HOST = 6
_DEFAULT_MAX_DATATRACKER = 2

#: Longest cool-down `block` will record. A gather is a background job, not a
#: vigil: a host that asks for more than this is retried at the next gather.
COOLDOWN_MAX = 900.0

#: Longest pause `pause` will record: the one wait a request sleeps through.
PAUSE_MAX = 30.0

_lock = threading.Lock()
_sems: Dict[str, threading.BoundedSemaphore] = {}
_blocked_until: Dict[str, float] = {}
_paused_until: Dict[str, float] = {}
_runs_of_429: Dict[str, Tuple[int, float]] = {}

#: A 429 older than this does not count towards a run of consecutive ones.
RUN_WINDOW = 60.0


def _now() -> float:
    return time.monotonic()


_DEFAULT_PORTS = {"http": 80, "https": 443}


def host_of(url: str) -> str:
    """The governor's key for `url`: lowercase host, plus the port unless it is
    the scheme's default, so `Example.org:443` and `example.org` share a pool."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    host = parts.hostname
    if not host:
        return "?"
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme):
        return f"{host}:{port}"
    return host


def _env_cap(name: str, default: int) -> int:
    """Read a positive-int cap from the environment, falling back to `default`
    for unset, non-numeric, or sub-1 values."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value >= 1 else default


def _cap_for(host: str) -> int:
    """Per-host concurrency cap, read from the environment (see module
    docstring for why this does not go through `service_config`)."""
    if host in _TIGHT_HOSTS:
        return _env_cap(_ENV_MAX_DATATRACKER, _DEFAULT_MAX_DATATRACKER)
    return _env_cap(_ENV_MAX_PER_HOST, _DEFAULT_MAX_PER_HOST)


def _sem_for(host: str) -> threading.BoundedSemaphore:
    """The shared semaphore for `host`, created once with that host's cap.

    The cap is fixed for the life of the process (config is read once, when
    the host is first seen); `reset()` clears the table for tests that vary
    it."""
    with _lock:
        sem = _sems.get(host)
        if sem is None:
            sem = threading.BoundedSemaphore(_cap_for(host))
            _sems[host] = sem
        return sem


@contextmanager
def host_slot(url: str) -> "Generator[None, None, None]":
    """Hold a per-host concurrency slot for the body, blocking until one is
    free. Keyed on the URL's netloc, so all gather egress to one host shares a
    single pool regardless of which stage or gather thread issued it."""
    sem = _sem_for(host_of(url))
    sem.acquire()
    try:
        yield
    finally:
        sem.release()


def _extend(table: Dict[str, float], host: str, seconds: float, cap: float) -> float:
    until = _now() + min(max(seconds, 0.0), cap)
    with _lock:
        until = max(until, table.get(host, 0.0))
        table[host] = until
    return until - _now()


def _left(table: Dict[str, float], host: str) -> float:
    with _lock:
        until = table.get(host)
        if until is None:
            return 0.0
        left = until - _now()
        if left <= 0:
            del table[host]
            return 0.0
        return left


def block(host: str, seconds: float) -> float:
    """Refuse requests to `host` for `seconds` (capped at `COOLDOWN_MAX`),
    extending but never shortening an existing block. Returns the seconds now
    remaining."""
    return _extend(_blocked_until, host, seconds, COOLDOWN_MAX)


def remaining(host: str) -> float:
    """Seconds left on `host`'s block; 0 when it is not blocked."""
    return _left(_blocked_until, host)


def pause(host: str, seconds: float) -> float:
    """Ask requests to `host` to wait `seconds` (capped at `PAUSE_MAX`) before
    sending. Returns the seconds now remaining."""
    return _extend(_paused_until, host, seconds, PAUSE_MAX)


def pause_remaining(host: str) -> float:
    """Seconds left on `host`'s pause; 0 when it is not paused."""
    return _left(_paused_until, host)


def count_429s(host: str, throttled: bool) -> int:
    """Length of the run of consecutive 429 answers from `host` including this
    one (`throttled`), or 0 for any other answer, which ends the run. A run
    that has been idle for `RUN_WINDOW` starts again."""
    with _lock:
        if not throttled:
            _runs_of_429.pop(host, None)
            return 0
        now = _now()
        run, stamp = _runs_of_429.get(host, (0, now))
        run = run + 1 if now - stamp <= RUN_WINDOW else 1
        _runs_of_429[host] = (run, now)
        return run


def clear_cooldowns() -> None:
    """Forget every block, pause and 429 run: a new unit of work (the next
    corpus in a sweep) should not inherit another's refusals."""
    with _lock:
        _blocked_until.clear()
        _paused_until.clear()
        _runs_of_429.clear()


def reset() -> None:
    """Drop the cached per-host semaphores so the next `host_slot` rebuilds
    them from current config, and clear every cool-down. For tests that vary
    the caps; not needed in normal operation, where config is constant for the
    process lifetime."""
    with _lock:
        _sems.clear()
    clear_cooldowns()

"""HTTP transport, /health, /metrics, and serve-time config validation."""

from __future__ import annotations

import datetime
import importlib.util
import os
import shutil
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import anyio
from anyio.lowlevel import RunVar
from typing_extensions import override

from .. import __version__, config, serve_metrics
from ..config import service as service_config
from ..embeddings import (
    DEFAULT_EMBED_MODEL,
    any_indexed_wg,
    is_remote_embed_model,
    probe_index,
)
from ..freshness import last_gathered
from ..last_run import CLOCK_SKEW, COUNTS, ended_at
from ..log import LogLevel, log
from ..paths import get_index_dir
from . import debug_log, shutdown
from .common import (
    _gather_enabled,
    _gathered_times,
    _last_run,
    _list_wgs,
    _log_verbosity,
    _resolve_current,
)

#: How long a freshness sweep is reused. Probes arrive every few seconds from
#: each load balancer and scraper; on the cloud backend an uncached sweep is an S3
#: LIST (see `CloudCorpusStore.list_corpora`), so the sweep is shared rather than
#: repeated.
_SWEEP_TTL = 5.0

#: How long a failed sweep is remembered. Without it every probe queued behind a
#: failing store would re-run the whole (retrying) sweep in turn.
_SWEEP_FAILURE_TTL = 2.0

#: How long the `--all` sweep record is reused. It changes once per scheduled
#: sweep and its age is worked out afresh on every probe, so a minute's reuse
#: costs an alert nothing and keeps the store read off most probes.
_LAST_RUN_TTL = 60.0

#: How long uvicorn waits for open connections once it is stopping, when gather is
#: on, before it cancels them and runs the lifespan shutdown (where the gathers are
#: released). With `gather.runner.SHUTDOWN_WAIT_S` it stays inside the 10 seconds
#: `docker stop` allows by default.
DRAIN_TIMEOUT_S = 3

#: What `uvicorn.run` exits with when the server never started.
_UVICORN_STARTUP_FAILURE = 3

#: `(corpus count, [(corpus, last-gathered)] for those with a known time, one
#: corpus name to probe the store with or None)`.
_Sweep = Tuple[int, List[Tuple[str, datetime.datetime]], Optional[str]]

_state_lock = threading.Lock()
_refresh_lock = threading.Lock()
#: At most one `(monotonic time, sweep)`; kept after it expires so a probe that
#: finds a refresh in flight, or a failing store, can serve it stale.
_SWEEP_CACHE: "List[Tuple[float, _Sweep]]" = []
#: At most one `(monotonic time, error)` from the latest failed refresh.
_SWEEP_FAILURE: "List[Tuple[float, Exception]]" = []
#: At most one `(monotonic time, sweep record or None)`.
_LAST_RUN_CACHE: "List[Tuple[float, Optional[Dict[str, Any]]]]" = []
#: Failure kinds currently being reported, so a store outage logs once when it
#: starts rather than on every refresh.
_FAILING: "set[str]" = set()

#: Worker slots for the probes, one limiter per event loop. A stalled store
#: must not be able to drain the default pool the MCP tool calls draw from.
_PROBE_SLOTS = 4
_probe_limiter_var: "RunVar[anyio.CapacityLimiter]" = RunVar("ietf_llm_probe_limiter")


def _probe_limiter() -> anyio.CapacityLimiter:
    try:
        return _probe_limiter_var.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(_PROBE_SLOTS)
        _probe_limiter_var.set(limiter)
        return limiter


def _reset_sweep_cache() -> None:
    with _state_lock:
        _SWEEP_CACHE.clear()
        _SWEEP_FAILURE.clear()
        _LAST_RUN_CACHE.clear()
        _FAILING.clear()


def _note_failure(kind: str, err: Exception) -> None:
    """Log `err` when `kind` starts failing, not again until `_note_ok(kind)`."""
    with _state_lock:
        first = kind not in _FAILING
        _FAILING.add(kind)
    if first:
        log(f"{kind} failed: {err!r}", level=LogLevel.WARN)


def _note_ok(kind: str) -> None:
    with _state_lock:
        _FAILING.discard(kind)


def _peek_sweep() -> "Tuple[Optional[_Sweep], Optional[_Sweep]]":
    """`(usable, stale)`: `usable` is a sweep to serve without refreshing (fresh,
    or the previous one while a failure is remembered), `stale` the previous
    sweep whatever its age. Raises the remembered error when there is nothing
    to serve in its place."""
    with _state_lock:
        now = time.monotonic()
        stale = _SWEEP_CACHE[0][1] if _SWEEP_CACHE else None
        if _SWEEP_CACHE and now - _SWEEP_CACHE[0][0] < _SWEEP_TTL:
            return stale, stale
        if _SWEEP_FAILURE and now - _SWEEP_FAILURE[0][0] < _SWEEP_FAILURE_TTL:
            if stale is None:
                raise _SWEEP_FAILURE[0][1]
            return stale, stale
        return None, stale


def _refresh_sweep(stale: "Optional[_Sweep]") -> _Sweep:
    """Run the sweep (holding `_refresh_lock`); on failure remember the error and
    serve `stale` if there is one."""
    try:
        times = _gathered_times()
        if times is None:
            wgs = _list_wgs()
            tracked = serve_metrics.timed_store(
                "freshness_sweep",
                lambda: [
                    (wg, when) for wg in wgs if (when := last_gathered(wg)) is not None
                ],
            )
            sweep: _Sweep = (len(wgs), tracked, wgs[0] if wgs else None)
        else:
            sweep = (
                len(times),
                [(wg, when) for wg, when in times.items() if when is not None],
                next(iter(times), None),
            )
    except Exception as err:
        _note_failure("freshness sweep", err)
        with _state_lock:
            _SWEEP_FAILURE[:] = [(time.monotonic(), err)]
        if stale is None:
            raise
        return stale
    _note_ok("freshness sweep")
    with _state_lock:
        _SWEEP_CACHE[:] = [(time.monotonic(), sweep)]
        _SWEEP_FAILURE.clear()
    return sweep


def _freshness_sweep() -> _Sweep:
    """The `_Sweep` for the corpora carrying a
    sentinel, reused for `_SWEEP_TTL` seconds. Callers run it on a worker thread.

    One probe refreshes at a time. A probe that finds a refresh in flight serves
    the previous sweep, however old, rather than queueing behind it; only the
    very first probe has nothing to serve and waits. A failed refresh is
    remembered for `_SWEEP_FAILURE_TTL`: probes serve the previous sweep, or
    re-raise the error when there is none.
    """
    while True:
        usable, stale = _peek_sweep()
        if usable is not None:
            return usable
        if _refresh_lock.acquire(blocking=False):
            try:
                return _refresh_sweep(stale)
            finally:
                _refresh_lock.release()
        if stale is not None:
            return stale
        with _refresh_lock:  # the first sweep is running; wait for its outcome
            pass


def _corpora_freshness() -> "dict[str, Any]":
    """Bounded freshness summary across all cached corpora (R18).

    Reads only the per-corpus `last-gathered` sentinels -- no upstream
    call -- so a replica can report how stale the data it serves is
    without touching the network. `count` is every cached corpus;
    `tracked` is the subset carrying a sentinel (caches predating
    freshness tracking, or populated out of band, have none, so they
    count but aren't tracked). `oldest` / `newest` bound the staleness
    window without a per-corpus row, keeping the payload small on a box
    serving many corpora -- the per-corpus breakdown is the /metrics
    scrape's job. Both are null when nothing is tracked.
    """
    return _summarise(_freshness_sweep())


def _summarise(sweep: _Sweep) -> "dict[str, Any]":
    now = datetime.datetime.now(datetime.timezone.utc)
    count, tracked, _ = sweep

    def _entry(item: "tuple[str, datetime.datetime]") -> "dict[str, Any]":
        wg, when = item
        return {
            "corpus": wg,
            "last_gathered": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "age_seconds": max(0, int((now - when).total_seconds())),
        }

    summary: "dict[str, Any]" = {
        "count": count,
        "tracked": len(tracked),
        "oldest": None,
        "newest": None,
    }
    if tracked:
        summary["oldest"] = _entry(min(tracked, key=lambda it: it[1]))
        summary["newest"] = _entry(max(tracked, key=lambda it: it[1]))
    return summary


def _last_run_record() -> "Optional[Dict[str, Any]]":
    """The latest `--all` sweep record, reused for `_LAST_RUN_TTL`. A failed
    read serves the previous record, whose age stays true; the store outage
    itself shows on the store error counters."""
    with _state_lock:
        cached = _LAST_RUN_CACHE[0] if _LAST_RUN_CACHE else None
    if cached is not None and time.monotonic() - cached[0] < _LAST_RUN_TTL:
        return cached[1]
    try:
        record = _last_run()
    except Exception as err:  # noqa: BLE001
        _note_failure("sweep record read", err)
        record = cached[1] if cached is not None else None
    else:
        _note_ok("sweep record read")
    with _state_lock:
        _LAST_RUN_CACHE[:] = [(time.monotonic(), record)]
    return record


def _last_run_summary() -> "Optional[Dict[str, Any]]":
    """The sweep record with its age, for /health and /metrics; None when no
    sweep has been recorded. The sweep's host is left out of this
    unauthenticated view.

    An `ended_at` up to `CLOCK_SKEW` ahead of this host reads as age 0. Further
    ahead, the age is reported negative, and /metrics leaves the age gauge out,
    so an alert on its absence fires instead of a fast clock reading "just
    ran". A count that is not an integer is dropped, and logged."""
    record = _last_run_record()
    ended = ended_at(record)
    if record is None or ended is None:
        return None
    age = int((datetime.datetime.now(datetime.timezone.utc) - ended).total_seconds())
    if age < 0 and -age <= CLOCK_SKEW.total_seconds():
        age = 0
    bad = [k for k in COUNTS if k in record and not _is_count(record[k])]
    if bad:
        _note_failure("sweep record", ValueError(f"non-integer {', '.join(bad)}"))
    else:
        _note_ok("sweep record")
    summary = {k: v for k, v in record.items() if k != "host" and k not in bad}
    summary["age_seconds"] = age
    return summary


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _scratch_status() -> "tuple[bool, Optional[int]]":
    """`(usable, free bytes)` for the cloud backend's scratch dir. Usable means
    creatable and writable, since a version is staged there before it can be
    read; created here if absent, as the first read would. Free space is
    reported, not judged: any floor would be a guess at corpus size."""
    path = service_config.scratch_dir()
    if not path:
        return False, None
    try:
        os.makedirs(path, exist_ok=True)
        usable = os.access(path, os.W_OK | os.X_OK)
        return usable, shutil.disk_usage(path).free
    except OSError:
        return False, None


def _cloud_probe(sample: "Optional[str]") -> str:
    """`index_probe` for the cloud backend, where an index travels inside the
    version staged in scratch, so the local index dir says nothing. One pointer
    read of `sample` proves the store answers with the current credentials,
    which the sweep alone cannot: it serves the previous sweep when a refresh
    fails."""
    if sample is None:
        return "no-corpora"
    try:
        _resolve_current(sample)
    except Exception as err:  # noqa: BLE001
        _note_failure("readiness pointer read", err)
        return "failed"
    _note_ok("readiness pointer read")
    return "ok"


def _readiness() -> "tuple[bool, dict[str, Any]]":
    """Readiness for the container.

    Local backend, computed WITHOUT any upstream call (R18): ready when the
    index dir is mounted AND a real corpus index actually opens. Probing one
    index (not just stat-ing the dir) catches an index that is present but
    unservable -- e.g. a WAL-mode DB on a read-only mount without
    IETF_LLM_INDEX_IMMUTABLE, or a truncated file -- which a bare directory
    check would false-green. An empty server (no corpora gathered yet) is still
    ready: the dir is fine and there is nothing to open. The embedding endpoint
    is reported as configured-or-not but its reachability is deliberately NOT
    probed: a slow / unreachable upstream must not flap readiness, and R18
    forbids gating liveness on an embed.

    Cloud backend: the index dir is empty by design, so ready means the
    scratch dir is writable and one pointer read of the store succeeds. That
    read is the one store call readiness makes. A listing that fails reports
    `store: unreachable` but leaves readiness alone: /health is also the
    container health check, and a bucket outage must not recycle replicas that
    can still serve what they have staged. Free scratch space is reported only.
    """
    cloud = service_config.store_backend() == "cloud"
    base: "dict[str, Any]" = {"version": __version__}
    tail: "dict[str, Any]" = {
        "embed_endpoint_configured": bool(
            os.environ.get("IETF_LLM_EMBED_BASE_URL", "").strip()
        ),
        # In-session gathers running now. A stable JSON field so a fronting
        # proxy can decide whether to keep an idle-timing-out container alive
        # past its window (a background gather publishes nothing until it
        # finishes) without scraping/parsing the `/metrics` text format.
        "gathers_inflight": serve_metrics.gathers_inflight(),
        # Reported, never judged: a stopped sweep leaves what is staged servable.
        "last_run": _last_run_summary(),
    }
    try:
        sweep = _freshness_sweep()
    except Exception:  # noqa: BLE001 -- the sweep logged it
        if not cloud:
            raise
        writable, free = _scratch_status()
        return writable, {
            **base,
            "store": "unreachable",
            "index_dir_usable": writable,
            "index_probe": "skipped",
            "scratch_free_bytes": free,
            **tail,
        }
    corpora = _summarise(sweep)
    extra: "dict[str, Any]" = {}
    if cloud:
        index_ok, free = _scratch_status()
        probe = _cloud_probe(sweep[2])
        extra["scratch_free_bytes"] = free
    else:
        index_dir = get_index_dir()
        index_ok = os.path.isdir(index_dir) and os.access(index_dir, os.R_OK)
        probe = "skipped"
        if index_ok:
            wg = any_indexed_wg()
            if wg is None:
                probe = "no-corpora"
            else:
                probe = "ok" if probe_index(wg) else "failed"
    ready = index_ok and probe != "failed"
    return ready, {
        **base,
        "index_dir_usable": index_ok,
        "index_probe": probe,
        **extra,
        **tail,
        "corpora": corpora,
    }


async def _health_endpoint(_request: Any) -> Any:
    from starlette.responses import JSONResponse  # noqa: PLC0415

    # Blocking filesystem and (on the cloud backend) S3 reads: keep them off the
    # event loop so a probe cannot stall in-flight MCP sessions.
    ready, detail = await anyio.to_thread.run_sync(_readiness, limiter=_probe_limiter())
    return JSONResponse(
        {"status": "ok" if ready else "unavailable", **detail},
        status_code=200 if ready else 503,
    )


def _corpus_ages() -> "List[Tuple[str, int]]":
    """Per-corpus `last-gathered` age in seconds, for the freshness gauge.

    Reads only the per-corpus sentinels (no upstream call; R18). Untracked
    corpora -- those without a sentinel -- are omitted, leaving the gauge
    to carry only ages it can actually report. This is the per-corpus
    breakdown /health deliberately summarises rather than enumerates.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    _, tracked, _ = _freshness_sweep()
    return [(wg, max(0, int((now - when).total_seconds()))) for wg, when in tracked]


def _scrape_inputs() -> (
    "Tuple[Optional[List[Tuple[str, int]]], Optional[Dict[str, Any]]]"
):
    """The store-derived inputs to a scrape. A store that cannot be swept
    leaves the age gauge out; the rest of the scrape, including the store
    error counters, still goes out."""
    try:
        ages: "Optional[List[Tuple[str, int]]]" = _corpus_ages()
    except Exception:  # noqa: BLE001 -- the sweep logged it
        ages = None
    return ages, _last_run_summary()


async def _metrics_endpoint(_request: Any) -> Any:
    from starlette.responses import PlainTextResponse  # noqa: PLC0415

    ages, last_run = await anyio.to_thread.run_sync(
        _scrape_inputs, limiter=_probe_limiter()
    )
    body = serve_metrics.render(ages, version=__version__, last_run=last_run)
    # Prometheus text exposition format v0.0.4.
    return PlainTextResponse(
        body, media_type="text/plain; version=0.0.4; charset=utf-8"
    )


def _http_app(server: Any) -> Any:
    """The Streamable HTTP ASGI app with GET /health and /metrics added.

    Both sit beside the MCP endpoint (/mcp) on the same app, so they
    share the app lifespan -- no wrapper, no lifespan propagation gotcha.
    /health is the human-glance readiness view (R18); /metrics is the
    Prometheus scrape view (issue #40). Neither makes an upstream call.
    """
    security = _transport_security_settings()
    app = server.streamable_http_app(
        stateless_http=_stateless_http_enabled(),
        transport_security=security,
    )
    app.add_route("/health", _health_endpoint, methods=["GET"])
    app.add_route("/metrics", _metrics_endpoint, methods=["GET"])
    app.add_middleware(_RefusalLog)
    if security.enable_dns_rebinding_protection and _resolve_bind()[1] == 0:
        app.add_middleware(_PinBoundPort, security=security)
    if _gather_enabled():
        # In-session gathers hold a lease and a slot a stopped server must give
        # back; without gather there is nothing to release and nothing changes.
        shutdown.stop_gathers_on_shutdown(app)
    return app


def _resolve_bind() -> "Tuple[str, int]":
    """Resolve the HTTP bind host:port from the environment (defaults
    127.0.0.1:8000). A non-integer port falls back to 8000."""
    host = os.environ.get("IETF_LLM_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("IETF_LLM_MCP_PORT", "8000"))
    except ValueError:
        port = 8000
    return host, port


def _csv_env(name: str) -> "List[str]":
    """A comma-separated env var as a list of stripped, non-empty items."""
    return [
        item.strip() for item in os.environ.get(name, "").split(",") if item.strip()
    ]


def _stateless_http_enabled() -> bool:
    """Whether the HTTP transport runs stateless (no per-client session).

    Default **on**: a stateless server keeps no `Mcp-Session-Id` state between
    requests, so any replica behind a load balancer can answer any request with
    no session affinity — the right shape for this read-mostly server, and what
    a horizontally-scaled deployment wants. Set `IETF_LLM_MCP_STATELESS=0`
    (or false/no/off) to restore stateful sessions for 2025-era clients;
    2026-07-28 clients are stateless regardless. stdio ignores this.
    """
    raw = os.environ.get("IETF_LLM_MCP_STATELESS", "").strip().lower()
    if not raw:
        return True
    return raw in ("1", "true", "yes", "on")


#: The `IETF_LLM_MCP_ALLOWED_HOSTS` entry that stands for the loopback names.
_LOOPBACK_KEYWORD = "loopback"

#: The `Host` names `_LOOPBACK_KEYWORD` expands to.
_LOOPBACK_NAMES = ("localhost", "127.0.0.1", "[::1]")


def _host_origin_allow_lists(
    host: str, port: int
) -> "Optional[Tuple[List[str], List[str]]]":
    """The (Host, Origin) allow-lists for a bind, or None for no checking.

    None when `IETF_LLM_MCP_ALLOWED_HOSTS` is unset: a proxy in front owns
    `Host` (#41). Otherwise its entries, with a `loopback` entry expanded to
    the loopback names (and a loopback bind address) at the bound port, which
    keeps a web page from reaching a workstation server by DNS rebinding
    (#410). Origins are `IETF_LLM_MCP_ALLOWED_ORIGINS`, defaulting to the
    `http://` loopback origins on any port when `loopback` is listed, so a
    local browser client such as the MCP Inspector works. Each configured list
    replaces its default rather than adding to it.
    """
    allowed_hosts = _csv_env("IETF_LLM_MCP_ALLOWED_HOSTS")
    allowed_origins = _csv_env("IETF_LLM_MCP_ALLOWED_ORIGINS")
    if not allowed_hosts:
        return None
    if _LOOPBACK_KEYWORD not in (h.lower() for h in allowed_hosts):
        return allowed_hosts, allowed_origins
    names = list(_LOOPBACK_NAMES)
    bound = f"[{host}]" if ":" in host else host.lower()
    if _is_loopback_host(host) and bound not in names:
        names.append(bound)
    # A client omits the default port from Host (RFC 9110, 7.2).
    hosts = [h for h in allowed_hosts if h.lower() != _LOOPBACK_KEYWORD]
    hosts += [f"{name}:{port}" for name in names] + (names if port == 80 else [])
    origins = allowed_origins or [
        f"http://{name}{port_glob}" for name in names for port_glob in (":*", "")
    ]
    return hosts, origins


def _transport_security_settings() -> "Any":
    """DNS-rebinding (Host/Origin) protection settings for the HTTP transport.

    See `_host_origin_allow_lists` for what is accepted. Where it returns None
    this is an **explicit** disable, not an omission: the MCP library otherwise
    applies its own loopback-only allow-list, which answers a fronted
    public-hostname deployment with `421 Invalid Host header`. Allow-list
    entries are an exact `host` / `host:port`, or `host:*` for any port.
    """
    from mcp.server.transport_security import (  # noqa: PLC0415
        TransportSecuritySettings,
    )

    lists = _host_origin_allow_lists(*_resolve_bind())
    if lists is None:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=lists[0],
        allowed_origins=lists[1],
    )


class _RefusalLog:
    """ASGI middleware logging the MCP library's Host / Origin refusals.

    The library answers a disallowed `Host` with 421 and a disallowed `Origin`
    with 403 (nothing else on this app returns either), and says why only on
    an unconfigured stdlib logger. This puts the refusal, and the setting that
    would allow it, on the structured stream.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_logged(message: Any) -> None:
            if message["type"] == "http.response.start" and message["status"] in (
                403,
                421,
            ):
                _log_refusal(scope, message["status"])
            await send(message)

        await self.app(scope, receive, send_logged)


class _PinBoundPort:
    """ASGI middleware giving a port-0 bind's allow-lists the port it got.

    The lists are built before uvicorn binds, so an ephemeral bind would
    otherwise allow only `:0`. Every request's `scope["server"]` carries the
    listening port, which uvicorn reads from the accepted socket's
    `getsockname()`, not from any header; the first request rebuilds the lists
    in place on the settings object the MCP library checks against.
    """

    def __init__(self, app: Any, security: Any) -> None:
        self.app = app
        self.security = security
        self.pinned = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        server = scope.get("server")
        if not self.pinned and scope["type"] == "http" and server:
            lists = _host_origin_allow_lists(_resolve_bind()[0], int(server[1]))
            if lists is not None:
                self.security.allowed_hosts, self.security.allowed_origins = lists
            self.pinned = True
        await self.app(scope, receive, send)


def _log_refusal(scope: Any, status: int) -> None:
    header = "host" if status == 421 else "origin"
    value = ""
    for name, raw in scope.get("headers", []):
        if name == header.encode():
            value = raw.decode("latin-1")[:200]
            break
    setting = f"IETF_LLM_MCP_ALLOWED_{header.upper()}S"
    keep = (
        "keep `loopback` for local clients"
        if header == "host"
        else "keep the http:// loopback origins local clients use"
    )
    log(
        f"refused {scope.get('path', '')} with {status}: {header.title()} "
        f"{value!r} is not allowed. {setting} replaces the whole list, so to "
        f"allow it list it with every other value clients use ({keep}).",
        _log_verbosity(),
        level=LogLevel.WARN,
        fields={
            "event": "request_refused",
            "status": status,
            "header": header,
            "value": value,
            "setting": setting,
        },
    )


def _effective_embed_model() -> str:
    """The embedding model the serve/gather paths would actually use.

    Mirrors `config.merge_global`'s precedence with no CLI in play and no
    persistence side effect: env > global-persisted > default. Read-only,
    so it is safe to call at boot to validate the embed config."""
    env = os.environ.get("IETF_LLM_EMBED_MODEL", "").strip()
    if env:
        return env
    persisted = config.load_global().get("embed_model")
    if isinstance(persisted, str) and persisted.strip():
        return persisted.strip()
    return DEFAULT_EMBED_MODEL


def _effective_no_embed() -> bool:
    """Whether gather would skip embedding (env > global-persisted)."""
    env = os.environ.get("IETF_LLM_NO_EMBED", "").strip()
    if env:
        return env.lower() in ("1", "true", "yes", "on")
    return bool(config.load_global().get("no_embed", False))


def _index_immutable_enabled() -> bool:
    """Whether IETF_LLM_INDEX_IMMUTABLE is set (matches storage's predicate)."""
    return os.environ.get("IETF_LLM_INDEX_IMMUTABLE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


#: Prefix marking a local, torch-backed embedding model (mirrors
#: embeddings.models._ST_PREFIX). A gather that embeds with one of these
#: on a torch-free image crashes deep in the pipeline.
_LOCAL_EMBED_PREFIX = "sentence-transformers/"


def _torch_importable() -> bool:
    """True if `torch` can be imported, without importing it.

    `find_spec` only inspects the import system, so a torch-free serve
    image pays nothing and a present-but-heavy torch isn't loaded just to
    answer the question."""
    try:
        return importlib.util.find_spec("torch") is not None
    except (ImportError, ValueError):
        return False


def _is_loopback_host(host: str) -> bool:
    """Heuristic: is `host` a loopback bind (not externally reachable)?

    String-based on the common cases rather than resolving DNS at boot
    (slow, and a resolver hiccup must not gate startup). `0.0.0.0` / `::`
    (bind-all) and any routable address or unrecognised hostname are
    treated as non-loopback -- the safe default is to assume reachable
    and warn."""
    lowered = host.strip().lower()
    return lowered in ("localhost", "::1") or lowered.startswith("127.")


def _serve_posture(host: str, port: int) -> "Dict[str, str]":
    """The always-logged boot posture: what this process is actually doing."""
    model = _effective_embed_model()
    backend = "remote" if is_remote_embed_model(model) else "local"
    lists = _host_origin_allow_lists(host, port)
    return {
        "transport": "http",
        "bind": f"{host}:{port}",
        "stateless": "yes" if _stateless_http_enabled() else "no",
        "gather": "on" if _gather_enabled() else "off",
        "embed_backend": backend,
        "embed_model": model,
        "no_embed": "yes" if _effective_no_embed() else "no",
        "index_dir": get_index_dir(),
        "index_immutable": "yes" if _index_immutable_enabled() else "no",
        "store_backend": service_config.store_backend(),
        "host_allowlist": ",".join(lists[0]) if lists else "off",
        "log_level": _log_verbosity().name.lower(),
    }


def _serve_config_problems(host: str) -> "Tuple[List[str], List[str]]":
    """Cross-knob consistency check for the HTTP serve path (issue #46).

    Returns (hard_errors, warnings). Transport is not the thing to gate
    on: HTTP + in-session gather is a supported, trusted-box shape (#41).
    We refuse only configs that cannot work, and warn (not refuse) on
    exposure -- the operator owns that boundary.
    """
    errors: "List[str]" = []
    warnings: "List[str]" = []

    gather = _gather_enabled()
    model = _effective_embed_model()
    remote = is_remote_embed_model(model)

    # 1a. gather must write the index; immutable says the mount is read-only.
    if gather and _index_immutable_enabled():
        errors.append(
            "IETF_LLM_ENABLE_GATHER=1 and IETF_LLM_INDEX_IMMUTABLE=1 "
            "contradict: gather must write the index, but immutable marks "
            "the mount read-only. Unset one."
        )

    # 1b. gather-on-torch-free with a local (torch-backed) embed model would
    # crash deep in the embed step. Hard refuse (a gather-enabled server that
    # cannot gather is a misconfiguration worth surfacing now).
    if (
        gather
        and not _effective_no_embed()
        and model.startswith(_LOCAL_EMBED_PREFIX)
        and not _torch_importable()
    ):
        errors.append(
            f"IETF_LLM_ENABLE_GATHER=1 with a local embedding model "
            f"({model}) but torch is not importable: gather's embed step "
            f"would crash mid-pipeline. Set an 'openai-embed/<model>' id "
            f"(IETF_LLM_EMBED_MODEL) with IETF_LLM_EMBED_BASE_URL, install "
            f"the 'local-embeddings' extra, or set IETF_LLM_NO_EMBED=1."
        )

    # 1c. Remote embed model but no endpoint: search_corpus (the read path
    # everyone uses) would fail confusingly at request time. Independent of
    # gather.
    if remote and not os.environ.get("IETF_LLM_EMBED_BASE_URL", "").strip():
        errors.append(
            f"Embedding model {model} is remote but IETF_LLM_EMBED_BASE_URL "
            f"is not set: search_corpus would fail at request time. Set the "
            f"endpoint base URL (e.g. https://host/v1)."
        )

    # 2. Exposure without auth: warn loudly, never block. Binding wide
    # behind a proxy is the intended production shape (#41).
    if not _is_loopback_host(host):
        msg = (
            f"binding to {host} (non-loopback): the server has no "
            f"authentication or rate limiting and assumes a trust boundary "
            f"(proxy / firewall) in front (#41)."
        )
        if gather:
            msg += (
                " gather is enabled, so an unauthenticated caller could "
                "trigger cache writes and network egress."
            )
        warnings.append(msg)
    if _csv_env("IETF_LLM_MCP_ALLOWED_ORIGINS") and not _csv_env(
        "IETF_LLM_MCP_ALLOWED_HOSTS"
    ):
        warnings.append(
            "IETF_LLM_MCP_ALLOWED_ORIGINS is ignored: Host and Origin are "
            "checked only when IETF_LLM_MCP_ALLOWED_HOSTS is set."
        )

    # 2b. The telemetry file keeps raw exception text, argv and paths; it is
    # written here even though `get_session_log` is not offered on HTTP.
    if debug_log._is_enabled_env():
        warnings.append(
            "IETF_LLM_DEBUG_LOG is set: the telemetry file under the cache "
            "_debug/ directory holds unredacted exception text and server "
            "paths, and is never rotated."
        )

    # 3. Cloud corpus store selected but under-configured: reads (and any
    # gather publish) would fail at request time. Validate the required knobs
    # are present, upfront.
    backend = service_config.store_backend()
    if backend == "cloud":
        if not service_config.store_url():
            errors.append(
                "IETF_LLM_STORE_BACKEND=cloud but the corpus store is "
                "under-configured: missing IETF_LLM_STORE_URL."
            )
        scratch_problem = service_config.scratch_dir_problem()
        if scratch_problem:
            errors.append(f"IETF_LLM_STORE_BACKEND=cloud but {scratch_problem}")
    elif backend != "local":
        errors.append(
            f"IETF_LLM_STORE_BACKEND={backend!r} is not recognised "
            "(expected 'local' or 'cloud')."
        )
    ignored = service_config.store_url_ignored_warning()
    if ignored:
        warnings.append(ignored)

    return errors, warnings


def _validate_serve_config(host: str, port: int) -> None:
    """Log the boot posture, surface warnings, and refuse on hard errors.

    Called before binding so a contradictory or under-provisioned config
    fails fast at boot rather than minutes into a gather or on the first
    search_corpus (project preference: upfront validation over
    wait-then-fail). Raises SystemExit(1) on any hard error.
    """
    posture = _serve_posture(host, port)
    log(
        "serve posture: " + " ".join(f"{k}={v}" for k, v in posture.items()),
        level=LogLevel.STATUS,
    )
    if _is_loopback_host(host) and posture["host_allowlist"] == "off":
        log(
            "any Host is accepted, so a web page can reach this server by DNS "
            "rebinding; IETF_LLM_MCP_ALLOWED_HOSTS=loopback restricts it to "
            "loopback names.",
            level=LogLevel.STATUS,
        )
    errors, warnings = _serve_config_problems(host)
    for warning in warnings:
        log(f"WARNING: {warning}", level=LogLevel.STATUS)
    if errors:
        for error in errors:
            log(f"Refusing to start: {error}", level=LogLevel.ERROR)
        raise SystemExit(1)


def _releasing_server_class() -> Any:
    """`uvicorn.Server` that releases the in-session gathers at the end of its own
    `shutdown`, whichever way that ends."""
    import uvicorn  # noqa: PLC0415

    class ReleasingServer(uvicorn.Server):
        @override
        async def shutdown(self, sockets: Any = None) -> None:
            try:
                await super().shutdown(sockets)
            finally:
                # The lifespan shutdown released the gathers, and this is then a
                # no-op. A second Ctrl-C makes uvicorn skip the lifespan shutdown,
                # and uvicorn then re-raises the signals it captured, which for
                # SIGTERM kills the process, so this is the last point to release
                # before that.
                await shutdown.stop_gathers_in_loop()

    return ReleasingServer


def _serve_and_release(app: Any, host: str, port: int) -> None:
    """Run `app` under uvicorn with gather on, releasing the gathers however it
    stops: by a signal (the server's `shutdown`), or by an exception out of
    uvicorn's main loop, which skips `shutdown` altogether (the `finally`)."""
    import uvicorn  # noqa: PLC0415

    # uvicorn waits for open connections before it runs the lifespan shutdown, with
    # no limit by default, so one stalled client (a half-sent request) would keep
    # the gathers from being released until the runtime's SIGKILL.
    uv_config = uvicorn.Config(
        app, host=host, port=port, timeout_graceful_shutdown=DRAIN_TIMEOUT_S
    )
    instance = _releasing_server_class()(uv_config)
    try:
        instance.run()
    except KeyboardInterrupt:
        pass
    finally:
        # Runs once: a no-op when `shutdown` already released.
        shutdown.stop_gathers_guarded()
    if not instance.started:
        sys.exit(_UVICORN_STARTUP_FAILURE)


def _run_http(server: Any) -> None:
    """Serve the MCP server over Streamable HTTP (R8).

    Binds to IETF_LLM_MCP_HOST / IETF_LLM_MCP_PORT (defaults
    127.0.0.1:8000). MCPServer's streamable_http_app() is a standard
    MCP-spec Streamable HTTP ASGI app, so a fronting proxy can be
    near-transparent. uvicorn ships transitively with `mcp`. The custom
    threaded-writer transport is stdio-specific and does not apply here.
    """
    import uvicorn  # noqa: PLC0415

    host, port = _resolve_bind()
    # Boot-time config validation + posture banner (issue #46): fail fast
    # on contradictory / under-provisioned configs, warn on exposure.
    _validate_serve_config(host, port)
    # Startup preamble: version + freshness floor, mirroring what /health
    # reports, so a rolling-deploy log shows which build a replica is on
    # and how stale its caches are at boot. Under IETF_LLM_LOG_FORMAT=json
    # this is a one-line structured record a collector can ingest.
    fresh = _corpora_freshness()
    oldest = fresh["oldest"]
    floor = (
        f"oldest {oldest['corpus']} {oldest['age_seconds'] // 86400}d"
        if oldest
        else "none tracked"
    )
    log(
        f"ietf-llm {__version__} serving HTTP on {host}:{port}; "
        f"{fresh['count']} corpora ({fresh['tracked']} tracked, {floor})",
        level=LogLevel.STATUS,
    )
    if not _gather_enabled():
        uvicorn.run(_http_app(server), host=host, port=port)
        return
    _serve_and_release(_http_app(server), host, port)

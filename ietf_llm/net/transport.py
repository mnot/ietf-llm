"""HTTP transport for gather-side fetches.

A process-wide pooled, retrying `requests.Session`; the per-host-governed,
metered GET (`governed_get`), `fetch_resource`, and HTML→text cleaning
(`clean_html`). Sits low in the import graph: it depends only on
`http_governor` (the per-host concurrency slot), `http_metrics` (egress
accounting), and `log` for logging — nothing that reaches `config`.

The gather sources and the live-lookup read path fetch through here; the
offline read path imports none of this.
"""

from __future__ import annotations

import re
import threading
import time
from types import TracebackType
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

import requests
from bs4 import BeautifulSoup
from typing_extensions import override
from urllib3.connectionpool import ConnectionPool
from urllib3.exceptions import InvalidHeader, MaxRetryError, ResponseError
from urllib3.util.retry import Retry

from .. import __version__
from ..log import LogLevel, log
from ..tls import trust_store_adapter
from . import http_metrics
from .http_governor import (
    block,
    count_429s,
    host_of,
    host_slot,
    pause,
    pause_remaining,
    remaining,
)

if TYPE_CHECKING:
    from urllib3.response import BaseHTTPResponse
    from typing_extensions import Self

#: Longest `Retry-After` (seconds) the gather transport will sit out. A larger
#: one is not slept on: the response is returned as it stands (a 429 / 503), so
#: the calling stage's own error handling runs instead of the thread holding a
#: per-host slot for however long upstream asked.
RETRY_AFTER_MAX = 60

#: Back-off for a host that answers 429 to this many calls in a row (each
#: already retried by the adapter, so it is refusing, not blipping): the next
#: request waits `COOLDOWN_SHORT` seconds before it is sent. A longer ask (a
#: `Retry-After` over `RETRY_AFTER_MAX`) is a block instead, which refuses.
COOLDOWN_AFTER_429S = 2
COOLDOWN_SHORT = 30.0


class HostCoolingDown(requests.ConnectionError):
    """A request was refused without being sent: the host asked for a long wait
    (a `Retry-After` over `RETRY_AFTER_MAX`) and it has not passed.

    A `ConnectionError`, so every caller's existing outage handling covers it.
    """

    def __init__(self, host: str, seconds: float) -> None:
        super().__init__(f"{host} is cooling down for {seconds:.0f}s more; not sent")
        self.host = host
        self.seconds = seconds


# Identify the client and give upstream operators a contact path. A shared
# community service (datatracker especially) would rather reach the tool's
# author than blind-block a misbehaving User-Agent; the repo URL is that path.
DEFAULT_HEADERS = {
    "User-Agent": f"ietf-llm/{__version__} (+https://github.com/mnot/ietf-llm)"
}

_SESSION: Optional[requests.Session] = None
_NO_RETRY_SESSION: Optional[requests.Session] = None
_SESSION_LOCK = threading.Lock()


class _BoundedRetry(Retry):
    """`Retry` that gives up, rather than sleeps, on a `Retry-After` beyond
    `RETRY_AFTER_MAX`.

    urllib3 only clamps an oversized header (to 6 h by default), which would
    still pin a host slot; raising `MaxRetryError` from `increment` makes
    `raise_on_status=False` hand the 429 / 5xx back to the caller instead.
    """

    @override
    def increment(
        self,
        method: Optional[str] = None,
        url: Optional[str] = None,
        response: Optional[BaseHTTPResponse] = None,
        error: Optional[Exception] = None,
        _pool: Optional[ConnectionPool] = None,
        _stacktrace: Optional[TracebackType] = None,
    ) -> "Self":
        if response is not None and self.respect_retry_after_header:
            wait = _retry_after_wait(response.headers.get("Retry-After"))
            if wait > RETRY_AFTER_MAX:
                log(
                    f"{url}: upstream asked for a {wait:.0f}s wait "
                    f"(limit {RETRY_AFTER_MAX}s); not retrying",
                    level=LogLevel.WARN,
                )
                raise MaxRetryError(
                    cast(ConnectionPool, _pool),
                    url or "",
                    ResponseError(f"Retry-After {wait:.0f}s exceeds limit"),
                )
        return super().increment(method, url, response, error, _pool, _stacktrace)


def _retry_after_wait(raw: Optional[str]) -> float:
    """Seconds a `Retry-After` value asks for; 0 when absent or unparseable."""
    if raw is None:
        return 0.0
    try:
        return float(_BoundedRetry().parse_retry_after(raw))
    except InvalidHeader:
        return 0.0


def _build_session(retry: Any) -> requests.Session:
    session = requests.Session()
    # Verifies through the OS trust store where that is available -- see
    # `tls.py` for why it is scoped here rather than injected into `ssl`.
    adapter = trust_store_adapter(pool_connections=8, pool_maxsize=8, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def http_session(*, retrying: bool = True) -> requests.Session:
    """Return a process-wide pooled `requests.Session`.

    Lazily built under a lock (the MCP runner can gather two corpora in
    separate threads); urllib3's underlying pool is thread-safe for the
    concurrent GETs the pipeline issues.

    `retrying=True` (the default, and what every gather fetch wants) mounts
    the retrying adapter: a gather is a background job, so riding out a blip
    beats failing a stage. `retrying=False` returns a separate session whose
    adapter never retries — for a caller who is *waiting* on the result and
    has a correct answer to fall back on. See `governed_get`.
    """
    global _SESSION, _NO_RETRY_SESSION  # noqa: PLW0603
    if retrying:
        if _SESSION is None:
            with _SESSION_LOCK:
                if _SESSION is None:
                    _SESSION = _build_session(
                        _BoundedRetry(
                            total=3,
                            backoff_factor=0.5,
                            status_forcelist=(429, 500, 502, 503, 504),
                            allowed_methods=frozenset({"GET", "HEAD"}),
                            respect_retry_after_header=True,
                            raise_on_status=False,
                        )
                    )
        return _SESSION
    if _NO_RETRY_SESSION is None:
        with _SESSION_LOCK:
            if _NO_RETRY_SESSION is None:
                _NO_RETRY_SESSION = _build_session(0)
    return _NO_RETRY_SESSION


def governed_get(
    url: str, *, retrying: bool = True, **kwargs: Any
) -> requests.Response:
    """GET `url` through the shared session while holding a per-host
    concurrency slot (see `http_governor`), and meter it.

    Every network GET in the package routes through here — `fetch_resource`
    and the direct call sites in `gather/*` and `live_lookup` — so the per-host
    budget bounds a wide fan-out or several concurrent gathers, datatracker
    especially, and `http_metrics` (`gather-metrics.json`) sees every call
    once: status and body size on a response, an error on a transport failure.
    That is one entry per call, not per wire request: the adapter's own
    retries and redirect hops are not counted separately. Callers handle
    status exactly as for a bare session GET and must not record again. The
    GET is non-streaming unless the caller asks, so the
    slot normally covers the body transfer too, which is what bounds
    concurrency through large draft / RFC downloads; a `stream=True` caller
    gets the slot only for the headers and is metered by `Content-Length`
    (reading `.content` here would defeat the streaming).

    **`timeout` is not a deadline.** requests applies it per connect and per
    read, and the default adapter retries (`total=3`), so a host answering
    `429 Retry-After: 30` makes a `timeout=5` call take ~90s of server-dictated
    sleep (a `Retry-After` over `RETRY_AFTER_MAX` is not slept on at all). That
    is fine for a gather and wrong for a read with someone waiting on it, which
    is what `retrying=False` is for: it selects the non-retrying session, so
    the call is bounded by the connect + read timeouts (plus any wait for the
    per-host slot). Pass it when a failed fetch has a correct fallback and
    latency matters more than riding out a blip.
    """
    with host_slot(url):
        await_cooldown(url)
        try:
            response = http_session(retrying=retrying).get(url, **kwargs)
        except requests.RequestException:
            http_metrics.record(url, 0, 0, error=True, unavailable=True)
            raise
    if kwargs.get("stream"):
        n_bytes = _declared_length(response)
    else:
        n_bytes = len(response.content)
    http_metrics.record(
        url,
        response.status_code,
        n_bytes,
        error=response.status_code >= 400,
        unavailable=_unavailable(response),
    )
    note_response(url, response)
    return response


def rate_limited(response: Any) -> bool:
    """Whether `response` is a throttle: a 429, or GitHub's 403 for a spent
    primary limit (`X-RateLimit-Remaining: 0`) or a secondary one
    (`Retry-After`)."""
    status = response.status_code
    if status == 429:
        return True
    headers = getattr(response, "headers", None) or {}
    return status == 403 and (
        "Retry-After" in headers or headers.get("X-RateLimit-Remaining") == "0"
    )


def _unavailable(response: requests.Response) -> bool:
    """Whether a response says the host is unwell (5xx or a throttle) rather
    than answering about the resource, as a 404 does."""
    return response.status_code >= 500 or rate_limited(response)


def await_cooldown(url: str) -> None:
    """Hold a request back while `url`'s host is backing us off. Raises
    `HostCoolingDown`, sending nothing, while it is blocked; sleeps out a short
    pause (at most `COOLDOWN_SHORT`). Call it with the host slot held, so a
    caller that queued for a slot behind the 429 is held back too."""
    host = host_of(url)
    left = remaining(host)
    if left > 0:
        http_metrics.record_skipped(url)
        raise HostCoolingDown(host, left)
    wait = pause_remaining(host)
    if wait > 0:
        time.sleep(wait)


def note_response(url: str, response: requests.Response) -> None:
    """Start a back-off for `url`'s host if `response` says it is refusing us.

    A 429 / 503 whose `Retry-After` exceeds `RETRY_AFTER_MAX` blocks the host
    (waited out by nobody, so the wait is remembered instead). Other statuses
    carrying a `Retry-After` (403, 500) start nothing: only 429 and 503 are
    defined as asking for one. `COOLDOWN_AFTER_429S` calls in a row ending in
    429 pause the host briefly."""
    host = host_of(url)
    status = response.status_code
    if status in (429, 503):
        wait = _retry_after_wait(response.headers.get("Retry-After"))
        if wait > RETRY_AFTER_MAX:
            count_429s(host, False)
            _start_block(host, wait)
            return
    if count_429s(host, status == 429) >= COOLDOWN_AFTER_429S:
        count_429s(host, False)
        _start_pause(host)


def _start_block(host: str, seconds: float) -> None:
    already = remaining(host) > 0
    left = block(host, seconds)
    if already:
        return
    http_metrics.record_cooldown(host)
    log(
        f"{host}: upstream is refusing requests; sending none for {left:.0f}s",
        level=LogLevel.WARN,
    )


def _start_pause(host: str) -> None:
    if pause_remaining(host) > 0:
        return
    pause(host, COOLDOWN_SHORT)
    log(
        f"{host}: repeated 429s; holding requests for {COOLDOWN_SHORT:.0f}s",
        level=LogLevel.WARN,
    )


def meter_stream(url: str, response: requests.Response) -> None:
    """Meter a streamed response by its declared length, and feed it to the
    cool-down logic. For the one caller that holds the host slot itself across
    the whole transfer, and so cannot go through `governed_get`
    (`meetings._download_if_pdf`), which must also call `await_cooldown`
    before its request."""
    http_metrics.record(
        url,
        response.status_code,
        _declared_length(response),
        error=response.status_code >= 400,
        unavailable=_unavailable(response),
    )
    note_response(url, response)


def _declared_length(response: requests.Response) -> int:
    try:
        return max(0, int(response.headers.get("Content-Length", 0)))
    except (TypeError, ValueError):
        return 0


def http_error_detail(err: Exception) -> str:
    """`str(err)`, plus the Cloudflare Ray ID when the response carries one.

    IETF properties (datatracker especially) sit behind Cloudflare, whose bot
    protection sometimes blocks a fetch; their support needs the `cf-ray`
    header value to trace a specific block. Safe on any exception — no
    response (or no header) means no suffix.
    """
    headers = getattr(getattr(err, "response", None), "headers", None)
    ray_id = headers.get("cf-ray") if headers is not None else None
    return f"{err} (Cloudflare Ray ID: {ray_id})" if ray_id else str(err)


def fetch_resource(
    url: str, headers: Optional[Dict[str, str]] = None
) -> Optional[requests.Response]:
    """Fetch a resource and return the response object."""
    combined_headers = DEFAULT_HEADERS.copy()
    if headers:
        combined_headers.update(headers)
    try:
        res = governed_get(url, headers=combined_headers, timeout=30)
        res.raise_for_status()
        return res
    except requests.RequestException as err:
        log(f"Error fetching {url}: {http_error_detail(err)}", level=LogLevel.ERROR)
        return None


def clean_html(html_content: str) -> str:
    """Simple HTML to text conversion using BeautifulSoup with aggressive cleaning."""
    if not html_content:
        return ""
    bs_soup = BeautifulSoup(html_content, "html.parser")

    # Remove common navigation and header/footer tags
    for element in bs_soup(["script", "style", "nav", "header", "footer", "aside"]):
        element.decompose()

    # Strip specific navigation and alert components
    for cls_name in ["navbar", "alert", "modal", "visually-hidden"]:

        def match_class(cls_val: Optional[str], target: str = cls_name) -> bool:
            return bool(
                cls_val and any(val.startswith(target) for val in cls_val.split())
            )

        for element in bs_soup.find_all(class_=match_class):
            if element.name not in ["body", "html", "main"]:
                element.decompose()

    # Specifically remove the "Skip to main content" links
    for skip_link in bs_soup.find_all("a"):
        skip_text = skip_link.get_text(strip=True).lower()
        if "skip to" in skip_text:
            skip_link.decompose()

    # Get text
    text = bs_soup.get_text()

    # Break into lines and remove leading and trailing space on each
    lines = (line.strip() for line in text.splitlines())

    # Prohibited patterns (mostly IETF boilerplate/footer links)
    prohibited = [
        r"^Privacy Statement$",
        r"^About IETF Datatracker$",
        r"^Version \d",
        r"^System Status$",
        r"^Report a bug$",
        r"^IETF LLC$",
        r"^IETF Trust$",
        r"^RFC Editor$",
        r"^IANA$",
        r"^NomComs$",
        r"^Downref registry$",
        r"^Liaison statements$",
    ]
    prohibited_regex = re.compile("|".join(prohibited), re.I)

    # Filter out lines that match prohibited patterns or are empty
    filtered_lines = []
    for line in lines:
        if not line:
            continue
        if prohibited_regex.match(line):
            continue
        filtered_lines.append(line)

    # Reassemble and drop blank lines
    text = "\n".join(filtered_lines)

    return text.strip()

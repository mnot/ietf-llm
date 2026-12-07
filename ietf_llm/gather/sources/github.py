import json
import os
import shutil
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
)
from urllib.parse import urljoin, urlsplit

import requests

from ... import paths
from ...atomicio import atomic_open
from ...log import LogLevel, Verbosity, log
from ...net import DEFAULT_HEADERS, governed_get, http_error_detail
from ...net.transport import RETRY_AFTER_MAX
from .datatracker import active_http_cache
from .github_schema import load_archive, normalise_archive, valid_repo

if TYPE_CHECKING:
    from ...people import Registry


def iter_issue_archives(archives_dir: str) -> "Iterator[Dict[str, Any]]":
    """Yield each parsed `<repo>.json` issue archive under `archives_dir`.

    Skips non-JSON files and any archive that fails to read / parse, and
    yields each in the normalised shape (see `github_schema`). Shared by the
    people registry and the timeline builder so they don't each re-implement
    the walk-and-load loop.
    """
    if not os.path.isdir(archives_dir):
        return
    for name in sorted(os.listdir(archives_dir)):
        if not name.endswith(".json"):
            continue
        data = load_archive(os.path.join(archives_dir, name), level=LogLevel.WARN)
        if data is not None:
            yield data


def label_descriptions(archives_dir: str) -> Dict[str, str]:
    """Map every defined GitHub label name to its description.

    The i-d-template archive carries a repo-level `labels` array
    (`{name, description, color}`) alongside `issues` and `pulls`. Issues
    and PRs record only the bare label *names*, so this is the only place
    the meaning of a tag like `ready to close` is written down. Colours
    are dropped — nothing here renders them.

    Labels with no description are included with an empty string, so a
    caller can distinguish "defined but undescribed" from "not defined
    here" (a label deleted from the repo after being applied still shows
    up on old issues). Later archives win on a name collision across
    repos; the descriptions are conventional enough across a WG's repos
    that picking one is better than rendering both.
    """
    out: Dict[str, str] = {}
    for data in iter_issue_archives(archives_dir):
        for label in data.get("labels") or []:
            if not isinstance(label, dict):
                continue
            name = label.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = label.get("description")
            out[name] = description.strip() if isinstance(description, str) else ""
    return out


def format_date(iso_date: Optional[str]) -> str:
    """Convert ISO date to a more readable format."""
    if not iso_date:
        return "(Unknown Date)"
    try:
        dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except (ValueError, TypeError):
        return iso_date


def process_github_issues(
    input_file: str,
    output_file: str,
    include_labels: Optional[List[str]] = None,
    exclude_labels: Optional[List[str]] = None,
    verbose: Verbosity = Verbosity.STATUS,
    registry: "Optional[Registry]" = None,
) -> List[str]:
    """Process a GitHub issues JSON archive and write cleaned text to output_file.

    If `registry` is supplied (an `ietf_llm.people.Registry`), the
    Author / Comment-by lines are written using canonical names —
    so the agent reading this file sees "Mark Nottingham" instead
    of the raw `mnot` GitHub login.
    """

    def _canon(login: str) -> str:
        if registry is None or not login:
            return login
        resolved = registry.canonical_for_github(login)
        return resolved or login

    log(f"Opening {input_file}...", verbose, level=LogLevel.PROGRESS)
    try:
        with open(input_file, "r", encoding="utf-8") as json_fh:
            data = json.load(json_fh)
    except (ValueError, RecursionError, OSError) as err:
        log(f"Error parsing GitHub JSON: {err}", verbose, level=LogLevel.ERROR)
        return []
    # Only displayed here (no path is built from it), so keep what it claims.
    claimed = data.get("repo") if isinstance(data, dict) else None
    repo_name = claimed if isinstance(claimed, str) else "Unknown Repo"
    data = normalise_archive(data, repo_name, os.path.basename(input_file), verbose)
    if data is None:
        return []

    issues = data.get("issues", [])

    processed_count = 0
    filtered_count = 0

    with atomic_open(output_file) as out_fh:
        out_fh.write(f"Repository: {repo_name}\n")
        out_fh.write(f"Archive Export Date: {format_date(data.get('timestamp'))}\n")
        out_fh.write("=" * 80 + "\n\n")

        for issue in issues:
            title = issue.get("title", "(No Title)")
            number = issue.get("number", "?")
            state = issue.get("state", "(Unknown State)")
            author = issue.get("author") or "(Unknown Author)"
            created_at = format_date(issue.get("createdAt"))
            # A third-party gh-pages archive is ingested verbatim; coerce
            # labels to a list of strings so a malformed shape (objects, a
            # dict) degrades to no labels rather than raising on join/membership.
            issue_labels = [
                lbl for lbl in (issue.get("labels") or []) if isinstance(lbl, str)
            ]
            labels_str = ", ".join(issue_labels)
            body = (issue.get("body") or "").strip()

            # Inclusion filter: at least one label must match if include_labels is provided
            if include_labels:
                if not any(label in issue_labels for label in include_labels):
                    filtered_count += 1
                    continue

            # Exclusion filter: no label must match if exclude_labels is provided
            if exclude_labels:
                if any(label in issue_labels for label in exclude_labels):
                    filtered_count += 1
                    continue

            out_fh.write(f"Issue #{number}: {title}\n")
            out_fh.write(f"State: {state}\n")
            out_fh.write(f"Date: {created_at}\n")
            out_fh.write(f"Author: {_canon(author)}\n")
            if labels_str:
                out_fh.write(f"Labels: {labels_str}\n")
            out_fh.write("\n")

            out_fh.write((body or "(No description provided)") + "\n")

            comments = issue.get("comments", [])
            if comments:
                out_fh.write("\n" + "-" * 40 + "\n")
                out_fh.write(f"Comments ({len(comments)}):\n\n")
                for comment in comments:
                    c_author = comment.get("author") or "(Unknown)"
                    c_date = format_date(comment.get("createdAt"))
                    c_body = (comment.get("body") or "").strip()

                    out_fh.write(f"--- Comment by {_canon(c_author)} on {c_date} ---\n")
                    out_fh.write(c_body + "\n\n")

            out_fh.write("=" * 80 + "\n\n")
            processed_count += 1

    msg = f"Done! Extracted {processed_count} issues to {output_file}."
    if filtered_count > 0:
        msg += f" ({filtered_count} issues filtered out by labels)"
    log(msg, verbose, level=LogLevel.STATUS)
    return [output_file]


def normalize_repo_short(value: str) -> str:
    """Reduce a `--github` value to its bare ``owner/repo`` short form.

    Accepts either a short name (``owner/repo``) or a full GitHub URL
    (``https://github.com/owner/repo[/...]``) and returns the last two
    path segments. A trailing slash or ``.git`` suffix is stripped. The
    URL test matches a real scheme, not any string starting with
    ``http`` — otherwise an owner like ``httpwg`` is mistaken for a URL.
    """
    cleaned = value.strip().rstrip("/")
    if cleaned.lower().startswith(("http://", "https://")):
        cleaned = "/".join(cleaned.split("/")[-2:])
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned


def validate_github_repos(
    values: List[str],
    verbose: Verbosity = Verbosity.STATUS,
    token: Optional[str] = None,
) -> List[str]:
    """Return the subset of `--github` `values` that name a real repo.

    Used by the CLI to drop typo'd `--github` values BEFORE
    `config.merge` persists them, mirroring `validate_draft_names` /
    `validate_list_names`. Each value is normalised to ``owner/repo``
    and probed against the GitHub repo API. Only a definitive 404 drops
    a value; an ambiguous failure (rate limit, network error) keeps it,
    so a transient outage does not discard working config. Values are
    returned in the user's original form so the persisted value matches
    what they typed.
    """
    valid: List[str] = []
    headers = {**DEFAULT_HEADERS, "Accept": "application/vnd.github.v3+json"}
    github_token = token or os.environ.get("GITHUB_TOKEN")
    if github_token:
        headers["Authorization"] = f"token {github_token}"
    for raw in values:
        short = normalize_repo_short(raw)
        if not valid_repo(short):
            log(
                f"--github {raw!r}: not an 'owner/repo' name; not persisting.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        api_url = f"https://api.github.com/repos/{short}"
        try:
            resp = governed_get(api_url, headers=headers, timeout=30)
        except requests.RequestException:
            valid.append(raw)  # ambiguous — keep rather than discard config
            continue
        if resp.status_code == 404:
            log(
                f"--github {raw}: repository not found on GitHub; not persisting.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        valid.append(raw)
    return valid


#: How far a repo's latest issue/PR activity may run ahead of its archive's export
#: date before the archive counts as stale. The i-d-template workflow runs on a
#: Sunday/Tuesday/Thursday schedule (or when dispatched), so ordinary lag is up to
#: about 3 days and two missed runs reach about a week; a disabled workflow falls
#: behind by far more.
_ARCHIVE_STALE_AFTER = timedelta(days=14)


def _parse_iso(value: object) -> Optional[datetime]:
    """An ISO-8601 timestamp as an aware datetime (naive reads as UTC), else None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _latest_activity(
    owner: str, repo: str, headers: Dict[str, str]
) -> Optional[datetime]:
    """When the repo's most recently updated issue or PR changed, or None if that
    cannot be told. One call: the issues endpoint lists PRs too."""
    try:
        res = governed_get(
            f"https://api.github.com/repos/{owner}/{repo}/issues",
            headers=headers,
            params={
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": 1,
            },
            timeout=30,
        )
        if res.status_code != 200:
            return None
        items = res.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    return _parse_iso(items[0].get("updated_at"))


def _stale_archive_activity(
    archive: Dict[str, Any], owner: str, repo: str, headers: Dict[str, str]
) -> Optional[datetime]:
    """The repo's latest activity if `archive` is stale against it, else None.

    A stopped archive workflow (GitHub disables scheduled workflows after 60
    days of inactivity and does not re-enable them) otherwise freezes the
    corpus at the archive's last run with no sign of it. A check that cannot
    be made counts as not stale: it must never fail the gather.
    """
    exported = _parse_iso(archive.get("timestamp"))
    if exported is None:
        return None
    latest = _latest_activity(owner, repo, headers)
    if latest is None or latest - exported <= _ARCHIVE_STALE_AFTER:
        return None
    return latest


def _behind_message(repo_short: str, archive: Dict[str, Any], latest: datetime) -> str:
    exported = str(archive.get("timestamp"))[:10]
    return (
        f"GitHub {repo_short}: archive.json was last exported {exported} but the "
        f"repo's issues/PRs changed {latest.date().isoformat()}; its archive "
        "workflow may have stopped (GitHub disables scheduled workflows after 60 "
        "days of inactivity)"
    )


def _read_cached(dest_path: str, verbose: Verbosity) -> Optional[Dict[str, Any]]:
    if not os.path.exists(dest_path):
        return None
    return load_archive(dest_path, verbose, level=LogLevel.PROGRESS)


def _stamp(archive: Optional[Dict[str, Any]]) -> Optional[datetime]:
    return _parse_iso(archive.get("timestamp")) if archive else None


def _write_json(dest_path: str, data: Dict[str, Any]) -> None:
    with atomic_open(dest_path) as json_fh:
        json.dump(data, json_fh, indent=2)


def _refresh_stale_archive(
    owner: str,
    repo: str,
    dest_path: str,
    archive: Dict[str, Any],
    latest: datetime,
    headers: Dict[str, str],
    verbose: Verbosity,
    report: Callable[[str], None],
) -> bool:
    """Bring `dest_path` up to date for a stale `archive` using the API (a token
    is in `headers`), keeping the archive's PRs and labels, which the API path
    does not fetch.

    The cached copy is left alone when it is already current (an earlier run's
    refetch, so a dead archive costs one full fetch rather than one per gather),
    and when a refetch fails, since the cache may hold fresher issues than the
    archive. The archive is written then only if it is newer than the cache.
    """
    behind = _behind_message(f"{owner}/{repo}", archive, latest)
    cached = _read_cached(dest_path, verbose)
    stamp = _stamp(cached)
    if cached and stamp and stamp >= latest and not cached.get("partial"):
        report(
            f"{behind}. Issues are as of the API fetch on {stamp.date().isoformat()}, "
            "which is current; PRs are as of the archive."
        )
        return True
    if _fetch_via_api(
        owner, repo, dest_path, headers, verbose, cached, archive, report
    ):
        report(
            f"{behind}. Issues re-fetched via the API; PRs are as of the archive "
            "(the API path does not fetch them)."
        )
        return True
    archive_stamp = _stamp(archive)
    if stamp is None or (archive_stamp is not None and archive_stamp > stamp):
        _write_json(dest_path, archive)
        report(f"{behind}. The API re-fetch failed; kept the archive.")
    else:
        report(
            f"{behind}. The API re-fetch failed; kept the cached copy from "
            f"{stamp.date().isoformat()}."
        )
    return True


#: How far before the cached fetch an incremental request reaches, so an issue
#: updated while that fetch was running is not missed.
_SINCE_OVERLAP = timedelta(days=1)
#: Incremental fetches see only issues GitHub reports as updated, which leaves
#: out a deleted comment or a transferred issue; a full fetch this often
#: picks those up.
_FULL_REFETCH_AFTER = timedelta(days=30)


def _api_window_start(cached: Optional[Dict[str, Any]]) -> Optional[datetime]:
    """Where an update to `cached` should reach back to, or None if `cached` is not
    a copy an API fetch wrote (`apiFullFetchAt`; an archive's `timestamp` means
    something else) or is due a full refetch."""
    full = _parse_iso((cached or {}).get("apiFullFetchAt"))
    stamp = _stamp(cached)
    now = datetime.now(timezone.utc)
    if full is None or stamp is None or now - full > _FULL_REFETCH_AFTER:
        return None
    return min(stamp, now) - _SINCE_OVERLAP


def _incremental_since(cached: Optional[Dict[str, Any]]) -> Optional[str]:
    """The `since` for an incremental fetch on top of the complete copy `cached`,
    or None for a full fetch."""
    start = None if (cached or {}).get("partial") else _api_window_start(cached)
    if start is None:
        return None
    return start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resume_plan(
    cached: Optional[Dict[str, Any]],
) -> Optional["tuple[datetime, set[Any]]"]:
    """For a partial API copy, the cutoff and the issues still at stale copies: a
    fetch resuming from it asks again only for those and for issues updated since
    the cutoff, so a throttled repo converges over several gathers."""
    stale = (cached or {}).get("staleIssues")
    start = _api_window_start(cached)
    if not (cached or {}).get("partial") or start is None:
        return None
    if not isinstance(stale, list) or not all(isinstance(n, int) for n in stale):
        return None
    return start, set(stale)


def _fetch_via_api(
    owner: str,
    repo: str,
    dest_path: str,
    headers: Dict[str, str],
    verbose: Verbosity,
    cached: Optional[Dict[str, Any]],
    base: Optional[Dict[str, Any]] = None,
    report: Optional[Callable[[str], None]] = None,
) -> bool:
    """Write `dest_path` from the issues API (plus `base`'s other keys, when given);
    False, writing nothing, if the fetch fails. `cached` supplies the fallback copy
    of an issue whose comments cannot be fetched, and the issues an incremental
    fetch (see `_incremental_since`) does not ask for again. `report` receives
    the note that some issues are not refreshed (default: the log)."""
    log(
        f"Fetching GitHub issues via API for {owner}/{repo}...",
        verbose,
        level=LogLevel.STATUS,
    )
    previous = {i["number"]: i for i in (cached or {}).get("issues", [])}
    since = _incremental_since(cached)
    resume = None if since else _resume_plan(cached)
    stale = _StaleReport()
    try:
        all_issues = _fetch_all_issues(
            owner,
            repo,
            headers,
            verbose,
            previous=previous,
            report=stale,
            since=since,
            resume=resume,
        )
        if stale.stale:
            summary = stale.summary(f"{owner}/{repo}")
            if report is not None:
                report(summary)
            else:
                log(summary, verbose, level=LogLevel.WARN)
        export_data: Dict[str, Any] = {
            **(base or {}),
            "repo": f"{owner}/{repo}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "apiFullFetchAt": (
                (cached or {})["apiFullFetchAt"]
                if since or resume
                else datetime.now(timezone.utc).isoformat()
            ),
            "issues": all_issues,
        }
        if stale.stale and since:
            # The cached copies are still consistent: keep the old stamp so the
            # next gather retries the same window.
            export_data["timestamp"] = (cached or {})["timestamp"]
        elif stale.stale:
            # Some issues are at their cached copies: not a complete fetch, so a
            # later gather must not treat this file as current, and resumes from
            # these.
            export_data["partial"] = True
            export_data["staleIssues"] = stale.stale
        _write_json(dest_path, export_data)
        return True
    except (requests.RequestException, OSError) as err:
        log(f"Error fetching GitHub issues: {err}", verbose, level=LogLevel.ERROR)
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


#: How long a copy written from the archive is kept while Pages is unavailable,
#: before the issues are refreshed through the API instead.
_ARCHIVE_KEEP_FOR = timedelta(days=7)

ArchiveState = Literal["ok", "missing", "unavailable"]

#: Largest `archive.json` read, decoded. The largest seen (2026-12) is
#: quicwg/base-drafts at 27 MB; httpwg/http-extensions is 13 MB.
_ARCHIVE_MAX_BYTES = 64 * 1024 * 1024

_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class _ArchiveRefused(requests.RequestException):
    """An archive answer not followed or not read: a disallowed redirect or an
    oversized body."""


def _pages_redirect_target(response: requests.Response, url: str) -> Optional[str]:
    """The target of the `owner.github.io` redirect in `response`, if it may be
    followed.

    Pages redirects a site with a custom domain (httpwg.org, tlswg.org, ...) to
    that domain, and only to the one its owner configured, so that hop is
    followed. It must be https, so certificate verification stops a request
    reaching an internal host the name happens to resolve to, and on the default
    port, which is all Pages uses. A host that is an address in any spelling, or
    not a dotted name, is refused (see `_is_dns_name`).
    """
    location = response.headers.get("Location")
    parts = urlsplit(urljoin(url, location) if location else "")
    try:
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").removesuffix(".")
    if parts.scheme != "https" or port not in (None, 443) or not _is_dns_name(host):
        return None
    return parts.geturl()


def _is_dns_name(host: str) -> bool:
    """False for a dotless name, a `.localhost` one, or an address however
    spelt: `inet_aton` accepts the shorthand forms `ipaddress` rejects (`127.1`,
    `0x7f.1`), and a final label of digits is never a real TLD. An IPv6 literal
    has no dot or ends in a label of digits."""
    labels = host.split(".")
    if len(labels) < 2 or labels[-1].isdigit() or labels[-1] == "localhost":
        return False
    try:
        socket.inet_aton(host)
    except OSError:
        return True
    return False


def _get_archive(url: str, headers: Dict[str, str]) -> requests.Response:
    """GET the archive at `url` (an `owner.github.io` URL), streamed, following
    at most the one redirect `_pages_redirect_target` allows; raises
    `_ArchiveRefused` for any other. The caller closes the response.

    requests reads a redirect's whole body, unbounded, even when not following
    it. That is accepted from GitHub; the custom domain's answer goes through
    `_drop_redirect` first."""
    response = governed_get(
        url, headers=headers, timeout=30, stream=True, allow_redirects=False
    )
    if response.status_code not in _REDIRECT_STATUSES:
        return response
    response.close()
    target = _pages_redirect_target(response, url)
    if target is None:
        raise _ArchiveRefused(f"redirect to {response.headers.get('Location')} refused")
    response = governed_get(
        target,
        headers=headers,
        timeout=30,
        stream=True,
        allow_redirects=False,
        hooks={"response": _drop_redirect},
    )
    if response.status_code in _REDIRECT_STATUSES:
        response.close()
        raise _ArchiveRefused(f"further redirect from {target} refused")
    return response


def _drop_redirect(response: requests.Response, *_args: Any, **_kwargs: Any) -> None:
    """requests response hook: close a redirect unread and drop its `Location`,
    so requests does not then read the body itself."""
    if response.is_redirect:
        response.close()
        del response.headers["Location"]


def _read_capped(response: requests.Response) -> bytes:
    """The decoded body; raises `_ArchiveRefused` once it passes
    `_ARCHIVE_MAX_BYTES`. Content-Length is absent or compressed, so the bytes
    are counted."""
    chunks: List[bytes] = []
    size = 0
    for chunk in response.iter_content(chunk_size=65536):
        size += len(chunk)
        if size > _ARCHIVE_MAX_BYTES:
            raise _ArchiveRefused(
                f"body over {_ARCHIVE_MAX_BYTES // (1024 * 1024)} MB not read"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_archive(
    url: str, verbose: Verbosity, revalidate: bool = True
) -> "tuple[ArchiveState, Any]":
    """Request the repo's published `archive.json`, revalidating a stored copy by
    ETag so an unchanged archive is not downloaded again.

    Returns `("ok", decoded JSON)`, `("missing", None)` for 404/410 -- the only
    answers that mean the repo publishes no archive -- or `("unavailable", None)`
    for anything else (5xx, 429, a timeout, a body that is not JSON, a refused
    redirect, a body over `_ARCHIVE_MAX_BYTES`), none of which says anything
    about whether an archive exists.
    """
    cache = active_http_cache()
    entry = cache.get(url) if revalidate else None
    headers = dict(DEFAULT_HEADERS)
    if entry:
        headers["If-None-Match"] = entry["etag"]
    try:
        response = _get_archive(url, headers)
        try:
            status = response.status_code
            body = _read_capped(response) if status == 200 else b""
        finally:
            response.close()
    except (requests.RequestException, OSError) as err:
        log(
            f"Error checking gh-pages archive: {http_error_detail(err)}",
            verbose,
            level=LogLevel.STATUS,
        )
        return "unavailable", None
    if status in (404, 410):
        return "missing", None
    if status == 304 and entry:
        try:
            data = json.loads(cache.body(url) or "")
        except (ValueError, RecursionError):
            # The stored body is gone, unreadable or not JSON: drop it and ask
            # again unconditionally.
            cache.discard(url)
            return _fetch_archive(url, verbose, revalidate=False)
    elif status != 200:
        log(
            f"gh-pages archive request returned {status}",
            verbose,
            level=LogLevel.STATUS,
        )
        return "unavailable", None
    else:
        try:
            text = body.decode("utf-8")
            data = json.loads(text)
        except (ValueError, RecursionError) as err:
            log(f"Error parsing archive JSON: {err}", verbose, level=LogLevel.STATUS)
            return "unavailable", None
        etag = response.headers.get("ETag")
        if etag:
            cache.store(url, etag, text)
    return "ok", data


def _archive_unavailable(
    owner: str,
    repo: str,
    dest_path: str,
    headers: Dict[str, str],
    verbose: Verbosity,
    report: Callable[[str], None],
) -> bool:
    """Handle an archive request that failed for a reason other than "no archive".

    True when `dest_path` is dealt with: a copy written from the archive is kept
    while its `archiveConfirmedAt` is within `_ARCHIVE_KEEP_FOR`, then refreshed
    through the API with its PRs and labels carried over, falling back to the old
    copy if that fails. False for a copy written by the API, one without a usable
    stamp, or none: the caller fetches through the API as it would for a repo with
    no archive. The stamp is in the file, not its mtime, because a cloud gather
    seeds its workspace by downloading the file, which resets the mtime.
    """
    name = f"{owner}/{repo}"
    cached = _read_cached(dest_path, verbose)
    confirmed = _parse_iso((cached or {}).get("archiveConfirmedAt"))
    if cached is None or confirmed is None:
        return False
    if datetime.now(timezone.utc) - confirmed < _ARCHIVE_KEEP_FOR:
        report(f"{name}: archive temporarily unavailable; kept the cached copy.")
        return True
    # The API fetch sets its own completeness keys; the old copy's must not outlive it.
    base = {k: v for k, v in cached.items() if k not in ("partial", "staleIssues")}
    base["archiveConfirmedAt"] = _now_iso()
    if _fetch_via_api(owner, repo, dest_path, headers, verbose, cached, base):
        report(
            f"{name}: archive unavailable for over {_ARCHIVE_KEEP_FOR.days} days; "
            "issues re-fetched via the API, PRs are as of the archive."
        )
    else:
        report(f"{name}: archive unavailable and the API failed; kept the cached copy.")
    return True


def download_github_issues(
    repo_short: str,
    dest_path: str,
    token: Optional[str] = None,
    verbose: Verbosity = Verbosity.STATUS,
    note_fn: Optional[Callable[[str], None]] = None,
) -> bool:
    """Download GitHub issues JSON for an 'owner/repo' short name: the repo's gh-pages
    `archive.json` if it publishes one (normalised, see `github_schema`), else the API.

    A published archive that has fallen well behind the repo's latest activity is
    reported (log and `note_fn`). With a token it is replaced by an API fetch of the
    issues, keeping the archive's PRs and labels, which the API path does not
    fetch; without one the archive is kept as it is.
    """
    # Expecting owner/repo
    if not valid_repo(repo_short):
        log(
            f"Invalid GitHub short name: {repo_short}. Expected 'owner/repo'.",
            verbose,
            level=LogLevel.ERROR,
        )
        return False
    owner, repo = repo_short.split("/", 1)
    archive_url = f"https://{owner}.github.io/{repo}/archive.json"
    headers = {**DEFAULT_HEADERS, "Accept": "application/vnd.github.v3+json"}
    github_token = token or os.environ.get("GITHUB_TOKEN")
    if github_token:
        headers["Authorization"] = f"token {github_token}"

    def report(message: str) -> None:
        log(message, verbose, level=LogLevel.WARN)
        if note_fn is not None:
            note_fn(message)

    log(
        f"Checking for GitHub archive at {archive_url}...",
        verbose,
        level=LogLevel.STATUS,
    )
    try:
        state, archive_data = _fetch_archive(archive_url, verbose)
        if state == "unavailable" and _archive_unavailable(
            owner, repo, dest_path, headers, verbose, report
        ):
            return True
        if state == "ok":
            log("Archive found; downloading...", verbose, level=LogLevel.STATUS)
            try:
                # Ensure it's in our expected format (dict with 'issues' key)
                if isinstance(archive_data, list):
                    archive_data = {
                        "repo": f"{owner}/{repo}",
                        "timestamp": datetime.now().isoformat(),
                        "issues": archive_data,
                    }
                elif isinstance(archive_data, dict) and "issues" not in archive_data:
                    # If it's a dict but missing 'issues', we might still want to wrap it
                    # or handle it differently. For now, assume it might be a single issue
                    # or some other format and wrap if it's not our expected schema.
                    archive_data = {
                        "repo": f"{owner}/{repo}",
                        "timestamp": datetime.now().isoformat(),
                        "issues": [archive_data],
                    }
                archive_data = normalise_archive(
                    archive_data, repo_short, archive_url, verbose
                )
                if archive_data is not None:
                    # Ours alone: a published archive must not pass as an API fetch.
                    archive_data.pop("apiFullFetchAt", None)
                    archive_data.pop("staleIssues", None)
                    archive_data["archiveConfirmedAt"] = _now_iso()
                    latest = _stale_archive_activity(archive_data, owner, repo, headers)
                    if latest is not None and github_token:
                        return _refresh_stale_archive(
                            owner,
                            repo,
                            dest_path,
                            archive_data,
                            latest,
                            headers,
                            verbose,
                            report,
                        )
                    if latest is not None:
                        report(
                            f"{_behind_message(repo_short, archive_data, latest)}. "
                            "Issues and PRs since then are missing; set GITHUB_TOKEN "
                            "to have them fetched via the API."
                        )
                    _write_json(dest_path, archive_data)
                    return True
            except (ValueError, TypeError, RecursionError) as err:
                log(
                    f"Error parsing archive JSON: {err}",
                    Verbosity.VERBOSE,
                    level=LogLevel.STATUS,
                )
        if state != "unavailable":
            log("No archive found on gh-pages.", verbose, level=LogLevel.PROGRESS)
    except (requests.RequestException, OSError) as err:
        log(
            f"Error checking gh-pages archive: {http_error_detail(err)}",
            verbose,
            level=LogLevel.STATUS,
        )

    return _fetch_via_api(
        owner,
        repo,
        dest_path,
        headers,
        verbose,
        _read_cached(dest_path, verbose),
        report=report,
    )


def download_github_archives(
    repos: "Optional[List[str]]",
    cache_dir: str,
    verbosity: Verbosity,
    suppress_raw: bool = False,
    note_fn: Optional[Callable[[str], None]] = None,
) -> "List[tuple[str, str]]":
    """Download each configured repo's issue archive JSON. Returns
    `[(json_path, raw_txt_path)]` for the ones that downloaded, deferred
    so the .txt is rendered after the registry exists (canonical names).
    The `github/<repo>.json` archive (used by the issues digest) is always
    written; under `suppress_raw` the regenerable `raw/github-<repo>.txt`
    dump is not, so those entries drop from the returned list — and any
    such dump an earlier non-suppressed gather left behind is swept.

    Finally, any archive / raw dump / per-issue / per-PR dir belonging to a
    repo *not* in `repos` is pruned, so a corpus that drops a repo (or
    inherited files an older / leaked gather wrote for one it never tracked)
    heals on the next gather — symmetric with the thread and ballot stages.
    """
    pending: List[tuple[str, str]] = []
    normalized = [_normalize_repo(r) for r in repos or []]
    if normalized:
        os.makedirs(paths.github_dir(cache_dir), exist_ok=True)
        if not suppress_raw:
            os.makedirs(paths.raw_dir(cache_dir), exist_ok=True)
    for repo_short in normalized:
        gh_json = paths.github_archive_path(cache_dir, repo_short)
        gh_txt = paths.raw_github_text_path(cache_dir, repo_short)
        if suppress_raw and os.path.exists(gh_txt):
            # Sweep a dump an earlier non-suppressed gather left behind
            # so a cache migrated to the cloud backend doesn't carry
            # stale raw/ bulk forward (mirrors the .pdf sweep).
            _remove_quietly(gh_txt)
        if download_github_issues(
            repo_short, gh_json, verbose=verbosity, note_fn=note_fn
        ):
            if not suppress_raw:  # raw/ text dump only; the JSON is kept
                pending.append((gh_json, gh_txt))
    _prune_github_orphans(normalized, cache_dir, verbosity)
    return pending


def _normalize_repo(repo: str) -> str:
    """`owner/repo` as-is; a full URL → its last two path segments."""
    if repo.startswith(("http://", "https://")):
        return "/".join(repo.rstrip("/").split("/")[-2:])
    return repo


def _remove_quietly(path: str) -> None:
    """Best-effort file removal; a missing file is fine."""
    try:
        os.remove(path)
    except OSError:
        pass


def _prune_github_orphans(
    repos: "List[str]", cache_dir: str, verbose: Verbosity
) -> None:
    """Remove archive JSONs, raw dumps, and per-issue / per-PR dirs for repos
    this corpus no longer tracks. Keyed off the tracked `repos` set (already
    URL-normalised). An empty `repos` is a valid "track nothing": persisted
    repos survive config.merge and a throttled discovery never clears them,
    so an empty set means genuinely none (see autotrack_github), not an
    outage that would make this delete live data.
    """
    keep_json = {
        os.path.basename(paths.github_archive_path(cache_dir, r)) for r in repos
    }
    keep_raw = {
        os.path.basename(paths.raw_github_text_path(cache_dir, r)) for r in repos
    }
    keep_issue_dir = {
        os.path.basename(paths.issue_repo_dir(cache_dir, r)) for r in repos
    }
    keep_pull_dir = {os.path.basename(paths.pull_repo_dir(cache_dir, r)) for r in repos}
    removed = 0
    gh_dir = paths.github_dir(cache_dir)
    if os.path.isdir(gh_dir):
        for name in os.listdir(gh_dir):
            if name.endswith(".json") and name not in keep_json:
                _remove_quietly(os.path.join(gh_dir, name))
                removed += 1
    raw = paths.raw_dir(cache_dir)
    if os.path.isdir(raw):
        for name in os.listdir(raw):
            if (
                name.startswith("github-")
                and name.endswith(".txt")
                and name not in keep_raw
            ):
                _remove_quietly(os.path.join(raw, name))
                removed += 1
    for root, keep_dirs in (
        (paths.issues_dir(cache_dir), keep_issue_dir),
        (paths.pulls_dir(cache_dir), keep_pull_dir),
    ):
        if not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            sub = os.path.join(root, name)
            if os.path.isdir(sub) and name not in keep_dirs:
                shutil.rmtree(sub, ignore_errors=True)
                removed += 1
    if removed:
        log(
            f"Pruned {removed} orphaned GitHub artifact(s) for untracked repos.",
            verbose,
            level=LogLevel.STATUS,
        )


#: Consecutive comment-fetch failures after which a repo is given up on for
#: this gather: a host that is down fails every issue the same way, slowly.
_MAX_CONSECUTIVE_COMMENT_FAILURES = 3


class _CommentsUnavailable(Exception):
    """An issue's comments could not be fetched completely (a non-200 page or a
    transport error). `rate_limited` means the whole repo is throttled, so
    asking for other issues would only be refused too."""

    def __init__(self, reason: str, rate_limited: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rate_limited = rate_limited


@dataclass
class _StaleReport:
    """Issues whose comments could not be fetched this gather, and why. Each is
    left at its previously cached copy (or omitted if there is none) rather
    than written with a truncated comment list."""

    stale: List[Any] = field(default_factory=list)
    omitted: int = 0
    reasons: Dict[str, int] = field(default_factory=dict)
    halted: Optional[str] = None

    def add(self, number: Any, reason: str, kept: bool) -> None:
        self.stale.append(number)
        if not kept:
            self.omitted += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def summary(self, repo: str) -> str:
        why = "; ".join(
            f"{reason} x{count}" if count > 1 else reason
            for reason, count in self.reasons.items()
        )
        kept = len(self.stale) - self.omitted
        detail = f"{kept} kept at their cached copy"
        if self.omitted:
            detail += f", {self.omitted} never cached so skipped"
        text = (
            f"GitHub {repo}: {len(self.stale)} issue(s) not refreshed ({detail}); "
            f"comments could not be fetched: {why}"
        )
        if self.halted:
            text += f"; stopped fetching this repo ({self.halted})"
        return text + "; they will be retried on the next gather."


def _comments_failure(res: Any) -> _CommentsUnavailable:
    """Classify a non-200 comments response; a throttle names its Retry-After."""
    status = res.status_code
    headers = getattr(res, "headers", None) or {}
    retry_after = headers.get("Retry-After")
    limited = status == 429 or (
        status == 403
        and (retry_after is not None or headers.get("X-RateLimit-Remaining") == "0")
    )
    if not limited:
        return _CommentsUnavailable(f"HTTP {status}")
    reason = f"rate limited (HTTP {status}"
    if retry_after is not None:
        reason += f", Retry-After {retry_after}s"
        try:
            if float(retry_after) > RETRY_AFTER_MAX:
                reason += f", over the {RETRY_AFTER_MAX}s limit"
        except ValueError:
            pass
    return _CommentsUnavailable(reason + ")", rate_limited=True)


def _fetch_all_issues(
    owner: str,
    repo_name: str,
    headers: Dict[str, str],
    verbose: Verbosity,
    previous: Optional[Dict[Any, Dict[str, Any]]] = None,
    report: Optional[_StaleReport] = None,
    since: Optional[str] = None,
    resume: "Optional[tuple[datetime, set[Any]]]" = None,
) -> List[Dict[str, Any]]:
    """Fetch all issues and their comments from GitHub API.

    With `since` (an ISO timestamp), only issues updated at or after it are
    fetched, and every other `previous` issue is carried over unchanged. With
    `resume` (see `_resume_plan`) the whole listing is read but a `previous`
    issue is not fetched again unless it is stale or was updated since the cutoff.

    An issue whose comments cannot be fetched completely is not written with a
    partial list: its `previous` cached copy is kept (an issue never cached is
    omitted) and it is recorded in `report`; the other issues carry on. A
    throttle on the repo, or repeated failures, stop the fetch there, keeping
    the cached copy of every issue not yet reached.
    """
    previous = previous or {}
    report = report if report is not None else _StaleReport()
    all_issues: List[Dict[str, Any]] = []
    seen: "set[Any]" = set()
    failures = 0
    page = 1
    while report.halted is None:
        api_url = (
            f"https://api.github.com/repos/{owner}/{repo_name}/issues"
            f"?state=all&page={page}&per_page=100"
        )
        if since:
            api_url += f"&since={since}"
        res = governed_get(api_url, headers=headers, timeout=60)
        res.raise_for_status()
        issues = res.json()
        if not issues:
            break

        for issue in issues:
            # GitHub API returns both issues and PRs (PRs have a 'pull_request' key)
            if "pull_request" in issue:
                continue

            number = issue.get("number")
            if resume and number in previous and number not in resume[1]:
                updated = _parse_iso(issue.get("updated_at"))
                if updated is not None and updated < resume[0]:
                    all_issues.append(previous[number])
                    seen.add(number)
                    continue
            issue_data = {
                "number": number,
                "title": issue.get("title"),
                "state": issue.get("state"),
                "author": _login(issue),
                "createdAt": issue.get("created_at"),
                "labels": [lb.get("name") for lb in issue.get("labels", [])],
                "body": issue.get("body"),
                "comments": [],
            }
            if issue.get("comments", 0) > 0:
                if report.halted is not None:
                    # Not asked for: the repo is throttled or down.
                    report.add(number, report.halted, number in previous)
                    if number in previous:
                        all_issues.append(previous[number])
                        seen.add(number)
                    continue
                try:
                    issue_data["comments"] = _fetch_issue_comments(
                        issue.get("comments_url"), headers
                    )
                    failures = 0
                except _CommentsUnavailable as err:
                    failures += 1
                    report.add(number, err.reason, number in previous)
                    if err.rate_limited:
                        report.halted = err.reason
                    elif failures >= _MAX_CONSECUTIVE_COMMENT_FAILURES:
                        report.halted = f"{failures} failures in a row"
                    # Keep the cached copy; never the truncated one.
                    if number in previous:
                        all_issues.append(previous[number])
                        seen.add(number)
                    continue

            all_issues.append(issue_data)
            seen.add(number)

        page += 1
        if len(issues) < 100:
            break
    if since:
        # Newest first, as a full fetch lists them.
        merged = {**previous, **{i["number"]: i for i in all_issues}}
        return sorted(merged.values(), key=lambda i: i["number"], reverse=True)
    if report.halted is not None:
        # Issues beyond the point we stopped keep their cached copies.
        for number, cached in previous.items():
            if number not in seen:
                all_issues.append(cached)
                report.add(number, report.halted, True)
    return all_issues


def _login(record: Dict[str, Any]) -> Optional[str]:
    """The author's login, or None: `user` is null for a deleted account."""
    user = record.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else None


def _fetch_issue_comments(
    comments_url: str, headers: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Fetch every comment for a specific issue, paging the API.

    GitHub's issue-comments endpoint defaults to 30 per page; without paging,
    an active issue's later comments were silently dropped — including the
    actual closing comment that downstream rendering uses as the resolution.
    Raises `_CommentsUnavailable` if any page is not a 200 or the request
    fails: a truncated list must not be mistaken for the whole discussion.
    """
    out: List[Dict[str, Any]] = []
    page = 1
    while True:
        try:
            c_res = governed_get(
                comments_url,
                headers=headers,
                params={"per_page": 100, "page": page},
                timeout=30,
            )
        except requests.RequestException as err:
            raise _CommentsUnavailable(f"{type(err).__name__}") from err
        if c_res.status_code != 200:
            raise _comments_failure(c_res)
        comments = c_res.json()
        if not comments:
            break
        out.extend(
            {
                "author": _login(comment),
                "createdAt": comment.get("created_at"),
                "body": comment.get("body"),
            }
            for comment in comments
        )
        if len(comments) < 100:
            break
        page += 1
    return out

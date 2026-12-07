import filecmp
import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from ...atomicio import atomic_open, atomic_open_binary, write_if_changed
from ...log import LogLevel, Verbosity, log
from ...months import window_start
from ...net import (
    DEFAULT_HEADERS,
    clean_html,
    fetch_resource,
    http_metrics,
    http_session,
)
from ...net.datatracker import (
    API_BASE,
    API_PATH,
    DatatrackerUnavailable,
    iter_objects,
)
from ...net.http_governor import host_slot
from ...net.transport import meter_stream, await_cooldown
from ...paths import (
    ORPHAN_MEETING_CODE,
    agenda_path,
    attendance_data_path,
    attendance_path,
    meeting_dir,
    meetings_dir,
    minutes_path,
    slides_dir,
)
from .datatracker import _get_json, iter_group_documents
from .materials_manifest import load_manifest, save_manifest
from .session_polls import process_session_polls


def format_filename(name: str) -> str:
    """Format a string to be a safe filename."""
    return re.sub(r"[^\w\s-]", "", name).strip().lower().replace(" ", "_")


# Material kinds we rev-gate (re-fetch content only when the document
# revision changes). Slides are large and rarely revised, polls are
# immutable — both stay skip-if-exists, so we don't pay to list their
# (numerous) revisions every gather.
_REV_GATED_KINDS = ("minutes", "agenda")

#: Layout version of the minutes / agenda aggregates, recorded per file in
#: the materials manifest. Bump it to regenerate every already-gathered
#: aggregate once, since `_needs_rebuild` otherwise fires only on a
#: document revision change. 2: sessions sharing an identical body are
#: written once under a merged heading.
_AGGREGATE_FORMAT = "2"


def _format_key(code: str, kind: str) -> str:
    """Manifest key recording the layout version of one aggregate. The
    colon keeps it clear of document names, which share the manifest."""
    return f"format:{code}/{kind}"


@dataclass
class _Block:
    """One distinct body in an aggregate, with every session and URL that
    carried it."""

    body: str
    sessions: List[Tuple[str, str]] = field(default_factory=list)  # (date, number)
    urls: List[str] = field(default_factory=list)

    def add(self, date: str, number: str, url: str) -> None:
        if (date, number) not in self.sessions:
            self.sessions.append((date, number))
        if url not in self.urls:
            self.urls.append(url)


def _block_heading(sessions: List[Tuple[str, str]]) -> str:
    """`## Session <date> (<number>)` for one session; for several, one
    `## Sessions` heading naming each, grouped by date."""
    if len(sessions) == 1:
        date, number = sessions[0]
        return f"## Session {date} ({number})\n"
    by_date: Dict[str, List[str]] = {}
    for date, number in sessions:
        numbers = by_date.setdefault(date, [])
        if number not in numbers:
            numbers.append(number)
    groups = "; ".join(f"{date} ({', '.join(nums)})" for date, nums in by_date.items())
    return f"## Sessions {groups}\n"


def _render_block(block: _Block) -> str:
    urls = "".join(f"URL: {url}\n" for url in block.urls)
    return f"{_block_heading(block.sessions)}{urls}\n{block.body}\n\n---\n\n"


@dataclass
class MeetingCluster:
    """One logical meeting, possibly spanning several Datatracker rows.

    Datatracker lists each interim *session* as its own row. A
    multi-day interim event (or several sessions on one day) is one
    meeting; we cluster contiguous-date interim rows into a single
    `MeetingCluster` with one canonical `code` (`interim<YYYYMMDD>` of
    the earliest session's date) and a date span. Numbered IETF meetings are never
    clustered — each is already one event, in its own singleton
    cluster.

    `start` / `end` are date-level (time stripped) so transcript
    matching can ask "does this transcript's date fall in the span?".
    """

    code: str  # canonical safe-code, e.g. "interim20260414"
    start: datetime
    end: datetime
    sessions: List[Dict[str, Any]] = field(default_factory=list)

    def covers(self, when: datetime) -> bool:
        """True if `when`'s date falls within [start, end] inclusive."""
        return self.start.date() <= when.date() <= self.end.date()


#: Directory name of a clustered interim (`cluster_meetings`).
_DATED_INTERIM_RE = re.compile(r"^interim\d{8}$")

#: Subdirs and files `process_meetings` / `process_attendance` write into a
#: meeting dir; a dir holding anything else is never removed as stale.
_MEETING_SUBDIRS = ("slides", "polls", "transcripts")
_MEETING_FILES = ("agenda.md", "minutes.md", "attendance.md", "attendance.json")

#: The heading `_block_heading` writes: one or more `<date> (<numbers>)` groups.
_SESSION_HEADING_RE = re.compile(
    r"^## Sessions? \d{4}-\d{2}-\d{2} \([^()]*\)(; \d{4}-\d{2}-\d{2} \([^()]*\))*$"
)


def _safe_meeting_code(number: str) -> str:
    """Datatracker meeting number → filesystem-safe code.
    `IETF 125` → `ietf125`; `interim-2026-aipref-05` →
    `interim2026aipref05`."""
    return format_filename(number).replace("_", "").replace("-", "")


def _is_interim(number: str) -> bool:
    return "interim" in number.lower()


# Datatracker doc-name prefixes we ingest as meeting materials. Other
# prefixes (recording, chatlog, bluesheets) are skipped; polls are
# gathered separately via the polls doctype (see session_polls).
_MATERIAL_KINDS = ("minutes", "agenda", "slides")

_SESSION_API = API_BASE + "/meeting/session/?group__acronym={wg}&limit=100"


def _material_kind(docname: str) -> Optional[str]:
    """Map a Datatracker material doc name to the kind we ingest, or None.

    Doc names are `<kind>-<meeting>-<wg>[-…]`, so the leading token is
    the material kind (`agenda-125-httpbis`, `slides-125-httpbis-…`)."""
    head = docname.split("-", 1)[0].lower()
    return head if head in _MATERIAL_KINDS else None


def _material_url(meeting_number: str, docname: str) -> str:
    """Direct content URL for a material doc. Resolves to the latest
    rendered file (markdown / text / PDF) — no revision or extension
    needed, Datatracker redirects to the current version."""
    return (
        "https://datatracker.ietf.org/meeting/" f"{meeting_number}/materials/{docname}"
    )


def _uri_id(uri: str) -> str:
    """Trailing numeric id of an API resource URI (`/…/meeting/4278/` → `4278`)."""
    return uri.rstrip("/").rsplit("/", maxsplit=1)[-1]


def _batch_fetch_meetings(
    meeting_ids: "set[str]",
) -> Optional[Dict[str, Tuple[str, str, str]]]:
    """Resolve many meetings at once → `{id: (display, raw, date)}`, or
    None if any batch fails (its meetings would vanish from the result).

    Uses the `id__in` filter so a WG's ~dozens of meetings come back in
    a couple of requests instead of one GET per session's meeting URI.
    `raw` ("125" / "interim-2026-httpbis-01") builds content URLs;
    `display` ("IETF 125" / the raw interim) is what the clustering /
    label / date helpers consume downstream.
    """
    out: Dict[str, Tuple[str, str, str]] = {}
    ordered = sorted(meeting_ids)
    for start in range(0, len(ordered), 100):
        chunk = ordered[start : start + 100]
        try:
            meetings = list(
                iter_objects(
                    f"{API_BASE}/meeting/meeting/"
                    f"?id__in={','.join(chunk)}&limit=100",
                    _get_json,
                    max_pages=1,
                )
            )
        except DatatrackerUnavailable:
            return None
        for meeting in meetings:
            number = meeting.get("number")
            if number is None:
                continue
            raw = str(number)
            mtype = (meeting.get("type") or "").rstrip("/")
            display = f"IETF {raw}" if mtype.endswith("/ietf") else raw
            out[_uri_id(meeting.get("resource_uri") or "")] = (
                display,
                raw,
                str(meeting.get("date") or ""),
            )
    return out


def get_meeting_links(
    wg_name: str, verbose: Verbosity = Verbosity.STATUS
) -> Optional[List[Dict[str, Any]]]:
    """List a WG's meetings and their materials via the Datatracker API.

    Walks `/api/v1/meeting/session/?group__acronym=<wg>`, batch-resolves
    the referenced meetings (number, date), and returns one entry per
    meeting:

        {"number": "IETF 125" | "interim-…",
         "date": "YYYY-MM-DD",
         "links": [{"type": "minutes"|"agenda"|"slides", "url": <content>}]}

    Content URLs are built from the document name and resolve to the
    latest rendered file — no HTML scraping. Meetings are merged across
    their sessions so a multi-session meeting is one entry.

    None if any page of the session or meeting walks fails: a meeting missing
    some of its sessions would rewrite its minutes without them, and a missing
    interim can move a cluster's start date and so its code.
    """
    log(
        f"Fetching meetings for {wg_name} via Datatracker API...",
        verbose,
        level=LogLevel.STATUS,
    )
    # Pass 1: page through sessions, collecting (meeting id, materials).
    sessions: List[Tuple[str, List[str]]] = []
    meeting_ids: set[str] = set()
    try:
        for sess in iter_objects(_SESSION_API.format(wg=wg_name), _get_json):
            meeting_uri = sess.get("meeting")
            if not meeting_uri:
                continue
            mid = _uri_id(meeting_uri)
            meeting_ids.add(mid)
            sessions.append((mid, sess.get("materials") or []))
    except DatatrackerUnavailable:
        return None

    # One batched lookup for every referenced meeting.
    meta = _batch_fetch_meetings(meeting_ids)
    if meta is None:
        return None

    # Pass 2: assemble per-meeting entries from the resolved metadata.
    meetings_by_num: Dict[str, Dict[str, Any]] = {}
    for mid, materials in sessions:
        info = meta.get(mid)
        if not info:
            continue
        display, raw, date_str = info
        entry = meetings_by_num.setdefault(
            display, {"number": display, "date": date_str, "links": []}
        )
        for muri in materials:
            docname = _uri_id(str(muri))
            kind = _material_kind(docname)
            if kind is None:
                continue
            entry["links"].append(
                {
                    "type": kind,
                    "url": _material_url(raw, docname),
                    "docname": docname,
                }
            )

    return [m for m in meetings_by_num.values() if m["links"]]


def _material_revs(wg_name: str) -> Dict[str, str]:
    """Map `<doc-name> → rev` for the rev-gated material kinds, read from
    the document API (a few paginated calls, ETag-cached). Used to decide
    whether a cached minutes / agenda file needs re-fetching. A kind whose listing
    cannot be read in full contributes the revs read before the failure: a doc without one falls
    back to the file-exists check (see `_needs_rebuild`)."""
    revs: Dict[str, str] = {}
    for kind in _REV_GATED_KINDS:
        try:
            for doc in iter_group_documents(wg_name, kind):
                name = doc.get("name")
                rev = doc.get("rev")
                if name and rev is not None:
                    revs[name] = str(rev)
        except DatatrackerUnavailable:
            continue
    return revs


def cluster_meetings(meetings: List[Dict[str, Any]]) -> List[MeetingCluster]:
    """Group Datatracker meeting rows into logical meetings.

    Numbered IETF meetings (and interims with no parseable date)
    become singleton clusters keyed by their Datatracker number.
    Interims with dates are sorted and greedily merged whenever
    consecutive dates are ≤ 1 day apart, so a multi-day interim — or
    several sessions on one day — collapses into one cluster. Each
    dated-interim cluster is keyed by its **start date**
    (`interim<YYYYMMDD>`), which is stable and meaningful regardless
    of how Datatracker numbers the underlying sessions. (The WG is
    implicit in the cache path, so it's not repeated in the code.)
    """
    singletons: List[MeetingCluster] = []
    dated_interims: List[tuple[Dict[str, Any], datetime]] = []
    for meeting in meetings:
        when = _parse_meeting_date(meeting["date"])
        if _is_interim(meeting["number"]) and when is not None:
            dated_interims.append((meeting, when))
        else:
            # Numbered IETF meeting, or an interim we couldn't date —
            # either way it stands alone. Use `now` as a placeholder
            # span for the undated case; it won't match transcripts.
            span = when or datetime.now()
            singletons.append(
                MeetingCluster(
                    code=_safe_meeting_code(meeting["number"]),
                    start=span,
                    end=span,
                    sessions=[meeting],
                )
            )

    # Sort by date, then number for a deterministic earliest-first
    # order, then sweep merging contiguous (≤ 1 day) neighbours.
    dated_interims.sort(key=lambda md: (md[1], md[0]["number"]))
    clustered: List[MeetingCluster] = []
    run: List[tuple[Dict[str, Any], datetime]] = []
    for meeting, when in dated_interims:
        if run and (when.date() - run[-1][1].date()).days <= 1:
            run.append((meeting, when))
        else:
            if run:
                clustered.append(_cluster_from_run(run))
            run = [(meeting, when)]
    if run:
        clustered.append(_cluster_from_run(run))

    return singletons + clustered


def _cluster_from_run(
    run: List[tuple[Dict[str, Any], datetime]],
) -> MeetingCluster:
    sessions = [m for m, _ in run]
    dates = [d for _, d in run]
    start = min(dates)
    # Key the clustered interim by its start date — stable and
    # meaningful, vs. the arbitrary Datatracker session sequence.
    # WG is implicit in the cache path, so it's not in the code.
    code = _safe_meeting_code(f"interim-{start.strftime('%Y%m%d')}")
    return MeetingCluster(
        code=code,
        start=start,
        end=max(dates),
        sessions=sessions,
    )


def _collision_free_path(path: str) -> str:
    """Return `path`, or `path` with a `-2`/`-3`/… suffix before the
    extension if it already exists. Used when absorbing one meeting
    dir's files into another so a same-named slide isn't clobbered."""
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    idx = 2
    while os.path.exists(f"{root}-{idx}{ext}"):
        idx += 1
    return f"{root}-{idx}{ext}"


def _absorb_meeting_dir(src_dir: str, dst_dir: str, remove_src: bool = True) -> None:
    """Move slides / polls / transcripts from `src_dir` into `dst_dir`,
    then remove `src_dir` (unless `remove_src` is False).

    A file already in `dst_dir` with identical bytes is dropped from
    `src_dir`. A differing one is renamed (`-2`, `-3`, ...) when `src_dir`
    is being removed, and otherwise left in `src_dir`.

    Migration path: a prior gather wrote each interim session to its
    own dir (`interim…06/`, `…07/`); clustering now folds them into
    the canonical dir. Moving (not re-downloading) keeps it lossless
    even when the canonical minutes already exist and the network
    re-fetch is skipped.
    """
    if not os.path.isdir(src_dir) or os.path.realpath(src_dir) == os.path.realpath(
        dst_dir
    ):
        return
    for sub in ("slides", "polls", "transcripts"):
        src_sub = os.path.join(src_dir, sub)
        if not os.path.isdir(src_sub):
            continue
        dst_sub = os.path.join(dst_dir, sub)
        os.makedirs(dst_sub, exist_ok=True)
        for name in sorted(os.listdir(src_sub)):
            src_file = os.path.join(src_sub, name)
            dst_file = os.path.join(dst_sub, name)
            if (
                os.path.isfile(src_file)
                and os.path.isfile(dst_file)
                and filecmp.cmp(src_file, dst_file, shallow=False)
            ):
                os.remove(src_file)
            elif os.path.exists(dst_file) and not remove_src:
                continue
            else:
                shutil.move(src_file, _collision_free_path(dst_file))
    if remove_src:
        shutil.rmtree(src_dir, ignore_errors=True)


def process_meetings(
    wg_name: str,
    destination: str,
    verbose: Verbosity = Verbosity.STATUS,
    months: Optional[int] = None,
) -> List[MeetingCluster]:
    """Fetch meeting minutes and materials and write to destination.

    Returns the meeting clusters (so the caller can hand date-spans
    to `process_transcripts` for matching interim transcripts).
    """
    meetings = get_meeting_links(wg_name, verbose)
    if meetings is None:
        log(
            f"Could not read the meeting list for {wg_name} from Datatracker; "
            "leaving the saved meetings as they are.",
            verbose,
            level=LogLevel.WARN,
        )
        return []
    if not meetings:
        log(
            f"No meeting materials found for {wg_name}.", verbose, level=LogLevel.STATUS
        )
        return []

    # Filter meetings by date when the window is bounded (months=0 keeps all).
    cutoff_date = window_start(months, datetime.now())
    if cutoff_date is not None:
        filtered = []
        for meeting in meetings:
            m_date = _parse_meeting_date(meeting["date"])
            if m_date and m_date >= cutoff_date:
                filtered.append(meeting)
        meetings = filtered

    clusters = cluster_meetings(meetings)
    canonical_codes = {c.code for c in clusters}

    # Before any download, so decks already held under the old date are not
    # fetched again.
    rescheduled = _absorb_rescheduled_dirs(
        destination, clusters, canonical_codes, verbose
    )

    # Rev-gating: current revisions from the API vs. what we last wrote.
    revs = _material_revs(wg_name)
    manifest = load_manifest(wg_name)
    for cluster in clusters:
        _process_cluster(cluster, wg_name, destination, verbose, revs, manifest)
    save_manifest(wg_name, manifest)

    # Session polls are their own Datatracker doctype, gathered directly
    # by group rather than per-meeting (they don't ride the materials
    # walk any more).
    process_session_polls(wg_name, destination, verbose)

    # Migration / cleanup: an interim dir from a previous (un-clustered)
    # gather whose code was absorbed into a canonical cluster is folded
    # in and removed. Numbered-meeting and orphan dirs are left alone.
    _cleanup_absorbed_dirs(destination, clusters, canonical_codes)
    _remove_rescheduled_dirs(destination, rescheduled)

    log(
        f"Done! {len(clusters)} meeting(s) processed into {destination}.",
        verbose,
        level=LogLevel.STATUS,
    )
    return clusters


def _needs_rebuild(
    out_file: str,
    links: List[Dict[str, Any]],
    revs: Dict[str, str],
    manifest: Dict[str, str],
    format_key: str,
) -> bool:
    """Whether a minutes / agenda aggregate must be re-fetched & rebuilt.

    True if the output file is missing, was written under an older
    layout (`format_key` not stamped at `_AGGREGATE_FORMAT`), or any
    constituent document's current revision differs from what we last
    wrote (manifest)."""
    if not os.path.isfile(out_file):
        return True
    if manifest.get(format_key) != _AGGREGATE_FORMAT:
        return True
    for link in links:
        docname = link["docname"]
        # Only docs with a known current rev gate freshness; a doc we
        # can't get a rev for (e.g. a cross-group joint-session material)
        # falls back to the file-exists check rather than rebuilding
        # forever.
        if docname in revs and revs[docname] != manifest.get(docname):
            return True
    return False


def _process_cluster(
    cluster: MeetingCluster,
    wg_name: str,
    destination: str,
    verbose: Verbosity,
    revs: Dict[str, str],
    manifest: Dict[str, str],
) -> None:
    """Download a cluster's materials into its canonical dir.

    Minutes / agenda are rev-gated: rebuilt only when a constituent
    document's revision changed (or the file is missing), so revised
    minutes get picked up while unchanged ones aren't re-fetched.
    Slides download per-file (skip-if-exists)."""
    code = cluster.code
    canonical = meeting_dir(destination, code)
    os.makedirs(canonical, exist_ok=True)

    # Fold in any pre-existing per-session dirs (migration from the
    # old one-dir-per-row layout). Every session's: the canonical code is
    # date-based, so even the first session's old dir is a different one.
    for session in cluster.sessions:
        _absorb_meeting_dir(
            meeting_dir(destination, _safe_meeting_code(session["number"])),
            canonical,
        )

    # Slides: download each deck once (skip-if-exists).
    slides_out = slides_dir(destination, code)
    for session in cluster.sessions:
        for link in session["links"]:
            if link["type"] == "slides":
                _download_slide(link["url"], slides_out, verbose, manifest)

    span = (
        cluster.start.strftime("%Y-%m-%d")
        if cluster.start.date() == cluster.end.date()
        else f"{cluster.start.strftime('%Y-%m-%d')} → {cluster.end.strftime('%Y-%m-%d')}"
    )

    def _header(title: str) -> List[str]:
        return [
            f"# {title}: {code} ({wg_name})\n",
            f"Date: {span}\n",
            f"Sessions: {len(cluster.sessions)}\n\n",
        ]

    # "Meeting Materials" is the historical minutes-file title; keep it
    # verbatim so existing minutes.md files don't churn / re-embed.
    for kind, out_file, title in (
        ("minutes", minutes_path(destination, code), "Meeting Materials"),
        ("agenda", agenda_path(destination, code), "Meeting Agenda"),
    ):
        links = [
            link
            for session in cluster.sessions
            for link in session["links"]
            if link["type"] == kind
        ]
        if not links:
            continue
        fmt_key = _format_key(code, kind)
        # A lone link renders as one block in every layout so far, so an
        # existing file needs no refetch to be current; just stamp it.
        # Revisit when bumping _AGGREGATE_FORMAT.
        if len(links) == 1 and os.path.isfile(out_file):
            manifest[fmt_key] = _AGGREGATE_FORMAT
        if not _needs_rebuild(out_file, links, revs, manifest, fmt_key):
            log(
                f"Skipping {code} {kind}: unchanged.",
                verbose,
                level=LogLevel.PROGRESS,
            )
            continue

        parts: List[str] = _header(title)
        fetched: List[Dict[str, Any]] = []
        # Sessions often point at one shared document (or re-upload the
        # same text), so a body already written for this cluster is not
        # repeated: its session joins the earlier block instead.
        blocks: List[_Block] = []
        by_digest: Dict[str, _Block] = {}
        texts: Dict[str, Optional[str]] = {}
        for session in cluster.sessions:
            session_date = session.get("date", "")
            for link in session["links"]:
                if link["type"] != kind:
                    continue
                url = link["url"]
                # A document attached to several sessions is listed once
                # per session; fetch it once.
                if url not in texts:
                    texts[url] = _fetch_text(url, verbose)
                content = texts[url]
                if content:
                    body = content.strip()
                    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                    block = by_digest.get(digest)
                    if block is None:
                        block = by_digest[digest] = _Block(body)
                        blocks.append(block)
                    block.add(session_date, session["number"], url)
                    fetched.append(link)
        parts.extend(_render_block(block) for block in blocks)

        # A partial fetch must not replace a complete file: the sessions that
        # failed would be dropped, and their revs (unchanged, so already in
        # the manifest) would stop anything retrying them. Keep the old file
        # and change nothing, so the next gather retries the whole cluster.
        incomplete = len(fetched) < len(links)
        if incomplete and os.path.isfile(out_file):
            log(
                f"Keeping {out_file}: not every {kind} fetched.",
                verbose,
                level=LogLevel.PROGRESS,
            )
            continue

        # Only write if a session actually contributed content (the header
        # alone is ~3 short lines); otherwise the meeting has no agenda /
        # no minutes yet and we leave the file absent.
        text = "".join(parts)
        if len(text.strip()) > 150:
            if write_if_changed(out_file, text):
                log(f"Wrote {out_file}", verbose, level=LogLevel.PROGRESS)
            # Record the revs we successfully captured so a future gather
            # skips them; docs whose content failed stay stale and retry.
            for link in fetched:
                docname = link["docname"]
                if docname in revs:
                    manifest[docname] = revs[docname]
            # A partial file (first write, nothing to lose) stays unstamped,
            # so the next gather rebuilds it.
            if not incomplete:
                manifest[fmt_key] = _AGGREGATE_FORMAT


def _cleanup_absorbed_dirs(
    destination: str,
    clusters: List[MeetingCluster],
    canonical_codes: "set[str]",
) -> None:
    """Remove interim meeting dirs that were absorbed into a cluster
    (any prior-gather interim dir whose code isn't a canonical code).
    """
    absorbed = {
        _safe_meeting_code(s["number"]) for c in clusters for s in c.sessions
    } - canonical_codes
    root = meetings_dir(destination)
    if not os.path.isdir(root):
        return
    for name in os.listdir(root):
        full = os.path.join(root, name)
        if not os.path.isdir(full) or name == ORPHAN_MEETING_CODE:
            continue
        if name in absorbed:
            shutil.rmtree(full, ignore_errors=True)


def _file_session_numbers(path: str) -> Optional[Tuple["set[str]", int]]:
    """Session numbers named in one agenda / minutes file's headings, and the
    `Sessions: N` count from its header. Only the headings `_block_heading`
    emits count (each followed by a `URL:` line, which body text does not
    imitate). Empty for a missing file; None for an unreadable one."""
    if not os.path.isfile(path):
        return set(), 0
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    numbers: "set[str]" = set()
    expected = 0
    for line, following in zip(lines, lines[1:] + [""], strict=True):
        count = re.fullmatch(r"Sessions: (\d+)", line)
        if count:
            expected = int(count.group(1))
        elif _SESSION_HEADING_RE.match(line) and following.startswith("URL: "):
            for group in re.findall(r"\(([^()]*)\)", line):
                numbers.update(n.strip() for n in group.split(","))
    return numbers, expected


def _dir_session_numbers(path: str) -> "set[str]":
    """Session numbers a meeting dir's agenda / minutes were written for.
    Empty unless every session the files' `Sessions: N` header counts is
    accounted for, so a partly readable dir is never taken for a fully
    known one."""
    numbers: "set[str]" = set()
    expected = 0
    for name in ("agenda.md", "minutes.md"):
        parsed = _file_session_numbers(os.path.join(path, name))
        if parsed is None:
            return set()
        numbers |= parsed[0]
        expected = max(expected, parsed[1])
    return numbers if expected and len(numbers) >= expected else set()


def _only_known_entries(path: str) -> bool:
    """True if `path` holds just what the gather writes: the known files, and
    the known subdirs containing plain files."""
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if name in _MEETING_SUBDIRS:
            if not os.path.isdir(full) or not all(
                os.path.isfile(os.path.join(full, f)) for f in os.listdir(full)
            ):
                return False
        elif name not in _MEETING_FILES or not os.path.isfile(full):
            return False
    return True


def _absorb_rescheduled_dirs(
    destination: str,
    clusters: List[MeetingCluster],
    canonical_codes: "set[str]",
    verbose: Verbosity,
) -> List[Tuple[str, MeetingCluster]]:
    """Find date-keyed interim dirs left by a rescheduled session and move
    their slides / polls / transcripts into the new date's dir.

    Returns the `(old dir, cluster)` pairs to remove once the new dir is
    written (`_remove_rescheduled_dirs`). A dir qualifies only when every
    session its files name is in the current listing, all in one cluster:
    a session missing from a failed or short listing, a split across
    clusters, an unreadable file or any unknown entry leaves it alone.
    """
    by_number = {s["number"]: c for c in clusters for s in c.sessions}
    root = meetings_dir(destination)
    if not os.path.isdir(root):
        return []
    found: List[Tuple[str, MeetingCluster]] = []
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        if (
            not _DATED_INTERIM_RE.match(name)
            or name in canonical_codes
            or not os.path.isdir(full)
        ):
            continue
        numbers = _dir_session_numbers(full)
        targets = {by_number[n].code for n in numbers if n in by_number}
        if not numbers or len(targets) != 1 or not numbers <= by_number.keys():
            continue
        if not _only_known_entries(full):
            log(
                f"Keeping {full}: it holds files the gather did not write.",
                verbose,
                level=LogLevel.STATUS,
            )
            continue
        cluster = by_number[min(numbers)]
        dst = meeting_dir(destination, cluster.code)
        _absorb_meeting_dir(full, dst, remove_src=False)
        for fname in ("attendance.md", "attendance.json"):
            if os.path.isfile(os.path.join(full, fname)) and not os.path.exists(
                os.path.join(dst, fname)
            ):
                os.makedirs(dst, exist_ok=True)
                shutil.move(os.path.join(full, fname), os.path.join(dst, fname))
        found.append((full, cluster))
    return found


def _remove_rescheduled_dirs(
    destination: str, rescheduled: List[Tuple[str, MeetingCluster]]
) -> None:
    """Remove each old dir only when all of these hold: the new dir exists;
    for each of agenda / minutes the old dir has, the new dir's file exists
    and names every session the old one did; nothing is left in the old
    dir's slides / polls / transcripts; and any attendance file both dirs
    hold is identical (a differing roster keeps the old dir)."""
    for old, cluster in rescheduled:
        new = meeting_dir(destination, cluster.code)
        if not os.path.isdir(new):
            continue
        # Per file: a first-write agenda or minutes missing a session's block
        # must not stand in for the complete old one.
        complete = True
        for name in ("agenda.md", "minutes.md"):
            if not os.path.isfile(os.path.join(old, name)):
                continue
            was = _file_session_numbers(os.path.join(old, name))
            now = _file_session_numbers(os.path.join(new, name))
            if (
                was is None
                or now is None
                or not os.path.isfile(os.path.join(new, name))
                or not was[0] <= now[0]
            ):
                complete = False
        unmoved = any(
            os.listdir(os.path.join(old, sub))
            for sub in _MEETING_SUBDIRS
            if os.path.isdir(os.path.join(old, sub))
        )
        stale_roster = any(
            os.path.isfile(os.path.join(old, name))
            and os.path.isfile(os.path.join(new, name))
            and not filecmp.cmp(
                os.path.join(old, name), os.path.join(new, name), shallow=False
            )
            for name in ("attendance.md", "attendance.json")
        )
        if complete and not unmoved and not stale_roster:
            shutil.rmtree(old, ignore_errors=True)


#: How long a deck the server said it does not have as a PDF (a PPTX upload, a
#: 404) is left unrequested. Bounded so a deck later re-uploaded as a PDF is
#: still picked up.
NEGATIVE_TTL_DAYS = 30

#: Statuses that say the deck is not there, as opposed to the server being
#: unwell (5xx, 429), which must be retried next gather.
_GONE_STATUSES = (404, 410)


class _Fetch(Enum):
    WRITTEN = "written"
    #: Definitive: the server answered and has no PDF at this URL.
    ABSENT = "absent"
    #: Transient, or past a size / time bound; ask again next gather.
    FAILED = "failed"


def _skip_key(pdf_name: str) -> str:
    """Manifest key recording that a deck is not a downloadable PDF. The
    colon keeps it clear of document names, which share the manifest."""
    return f"skip:slides/{pdf_name}"


def _skip_is_live(recorded: Optional[str]) -> bool:
    """True if a recorded `YYYY-MM-DD` is no more than `NEGATIVE_TTL_DAYS`
    old; an unreadable or future-dated value (a skewed clock on another
    host) counts as expired."""
    try:
        when = date.fromisoformat(recorded or "")
    except ValueError:
        return False
    return timedelta(0) <= date.today() - when < timedelta(days=NEGATIVE_TTL_DAYS)


def _download_slide(
    url: str,
    out_dir: str,
    verbose: Verbosity,
    manifest: Optional[Dict[str, str]] = None,
) -> bool:
    """Download one slide deck (a material content URL that resolves to
    a PDF) into the meeting's slides/ subdir. The doc name is the
    filename; existing files are left alone so re-gathers are cheap.

    A deck the server has no PDF for is recorded in `manifest` and not asked
    for again until `NEGATIVE_TTL_DAYS` pass. It goes in the manifest, not a
    stub `.pdf.txt`, which the chunker would index as a document."""
    os.makedirs(out_dir, exist_ok=True)
    base = url.rstrip("/").rsplit("/", maxsplit=1)[-1]
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    pdf_dest = os.path.join(out_dir, base)
    # Skip if the .pdf is already present (local mode) OR its extracted
    # .pdf.txt is (suppressed mode dropped the .pdf, so the .txt is the
    # idempotency token — don't re-download a deck we've already extracted).
    if os.path.exists(pdf_dest) or os.path.exists(pdf_dest + ".txt"):
        return False
    key = _skip_key(base)
    if manifest is not None and _skip_is_live(manifest.get(key)):
        return False
    outcome = _download_if_pdf(url, pdf_dest, verbose)
    if manifest is not None:
        if outcome is _Fetch.ABSENT:
            manifest[key] = date.today().isoformat()
        else:
            manifest.pop(key, None)
    return outcome is _Fetch.WRITTEN


#: Largest slide deck we will download. Decks are normally a few MB; this
#: only stops a pathological upload from filling the cache.
MAX_PDF_BYTES = 50 * 1024 * 1024

#: Wall-clock budget for one slide download. The per-host slot is held for the
#: whole transfer and `timeout` only bounds each read, so a server that
#: trickles bytes could otherwise pin one of datatracker's slots indefinitely.
MAX_PDF_SECONDS = 120.0


class _Abandon(Exception):
    """A download that exceeded a bound; `oversize` marks a size breach."""

    def __init__(self, oversize: bool) -> None:
        super().__init__()
        self.oversize = oversize


def _download_if_pdf(url: str, dest_path: str, verbose: Verbosity) -> _Fetch:
    """Download `url` to `dest_path` if it serves a PDF within `MAX_PDF_BYTES`
    and `MAX_PDF_SECONDS`. `ABSENT` means the server answered that there is no
    PDF (a 200 with another Content-Type, a 404 or 410); anything else that
    stops a write is `FAILED`.

    The body is streamed so it can be bounded, which means the per-host slot
    (normally held by `governed_get` only until it returns) is held here
    across the transfer instead. A deck over the size cap leaves a stub
    `.pdf.txt` so later gathers do not request it again."""
    deadline = time.monotonic() + MAX_PDF_SECONDS
    try:
        with host_slot(url):
            await_cooldown(url)
            try:
                res = http_session().get(
                    url, timeout=60, stream=True, headers=DEFAULT_HEADERS
                )
            except requests.RequestException:
                http_metrics.record(url, 0, 0, error=True, unavailable=True)
                raise
            meter_stream(url, res)
            try:
                if res.status_code in _GONE_STATUSES:
                    return _Fetch.ABSENT
                res.raise_for_status()
                c_type = res.headers.get("Content-Type", "").lower()
                if "application/pdf" not in c_type:
                    # A missing Content-Type says nothing about the deck.
                    return _Fetch.ABSENT if c_type else _Fetch.FAILED
                if _too_big(res.headers.get("Content-Length")):
                    raise _Abandon(oversize=True)
                log(
                    f"Downloading PDF: {dest_path}...",
                    verbose,
                    level=LogLevel.PROGRESS,
                )
                _write_bounded(res, dest_path, deadline)
                return _Fetch.WRITTEN
            finally:
                res.close()
    except _Abandon as bound:
        log(
            f"Skipping {'oversized' if bound.oversize else 'too slow'} PDF: {url}",
            verbose,
            level=LogLevel.PROGRESS,
        )
        if bound.oversize:
            _mark_oversize(dest_path, url)
        return _Fetch.FAILED
    except (requests.RequestException, OSError):
        return _Fetch.FAILED


def _too_big(content_length: Optional[str]) -> bool:
    try:
        return int(content_length or 0) > MAX_PDF_BYTES
    except ValueError:
        return False


def _write_bounded(res: requests.Response, dest_path: str, deadline: float) -> None:
    """Stream `res` to `dest_path`; raises `_Abandon` (leaving nothing under
    the final name) past `MAX_PDF_BYTES` or `deadline`. Content-Length may be
    absent or wrong, so the bytes are counted as they arrive."""
    written = 0
    with atomic_open_binary(dest_path) as pdf_fh:
        for chunk in res.iter_content(chunk_size=8192):
            written += len(chunk)
            if written > MAX_PDF_BYTES:
                raise _Abandon(oversize=True)
            if time.monotonic() > deadline:
                raise _Abandon(oversize=False)
            pdf_fh.write(chunk)


def _mark_oversize(pdf_path: str, url: str) -> None:
    """Write the `.pdf.txt` stub that stands in for a deck that was too large
    to fetch; `_download_slide` treats it as already handled."""
    name = os.path.basename(pdf_path)
    try:
        with atomic_open(pdf_path + ".txt") as fh:
            fh.write(
                f"# {name}\n\n\n_Deck not downloaded: larger than "
                f"{MAX_PDF_BYTES // (1024 * 1024)} MB. Source: {url}_\n"
            )
    except OSError:
        pass


def _fetch_text(url: str, verbose: Verbosity) -> Optional[str]:
    """Fetch a minutes / agenda material and return its body as text.

    The materials endpoint serves markdown when we ask for it
    (`Accept: text/markdown`) for recent docs and plain text for some
    older ones — both pass through untouched. Without the header it
    would serve the HTML doc-viewer page; a few older minutes are also
    authored directly in HTML even with the header. We clean any HTML
    response down to readable text so the corpus stays LLM-friendly.
    Anything that is not `text/*` (a PDF-uploaded agenda) becomes a
    one-line pointer rather than decoded binary."""
    log(f"Fetching {url}...", verbose, level=LogLevel.PROGRESS)
    res = fetch_resource(url, headers={"Accept": "text/markdown"})
    if not res:
        return None
    ctype = res.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if ctype and not ctype.startswith("text/"):
        # A PDF (or other binary) upload would decode to mojibake; say what it
        # is. The block header already carries the URL.
        return f"[Non-text material ({ctype}); text not extracted.]"
    if ctype == "text/html":
        cleaned = clean_html(res.text)
        return cleaned or None
    return res.text


def _parse_meeting_date(date_str: str) -> Optional[datetime]:
    """Parse a meeting's `YYYY-MM-DD` date (the API always supplies one).

    The date may carry a trailing time / timezone (`2026-03-20
    12:00-14:00 AEDT`); we keep only the date. Returns None if absent
    or unparseable."""
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str.split(" ", 1)[0], "%Y-%m-%d")
    except (ValueError, IndexError):
        return None


# --- Attendance rosters ----------------------------------------------------
#
# The Datatracker `attended` API records who was present at each *session*,
# each row referencing a person id (not a name) — so attendance links to the
# people registry by id, collision-free. We gather it per meeting cluster
# into `attendance.json` (the machine sidecar the registry reads back to link
# attendees) and `attendance.md` (a human roster beside `minutes.md`). This is
# the "who was in the room" record; the registry's link-only enrichment then
# attaches it to people already known from mail / drafts / GitHub. Best-effort:
# any network failure leaves existing rosters untouched.

#: Sessions per `attended` request (session__in filter, one page).
_ATTENDED_CHUNK = 40
#: Person ids per `person` batch resolve.
_PERSON_CHUNK = 100


def _session_meeting_ids(wg_name: str) -> Optional[Dict[str, str]]:
    """Walk the WG's sessions → `{session_id: meeting_id}` (all history).

    Mirrors `get_meeting_links`' pass 1 but keeps the *session* id (which
    the attendance API keys on) rather than the materials. None if any page
    fails: a partial session list would write short rosters."""
    out: Dict[str, str] = {}
    try:
        for sess in iter_objects(_SESSION_API.format(wg=wg_name), _get_json):
            meeting_uri = sess.get("meeting")
            sess_uri = sess.get("resource_uri")
            if meeting_uri and sess_uri:
                out[_uri_id(str(sess_uri))] = _uri_id(str(meeting_uri))
    except DatatrackerUnavailable:
        return None
    return out


def _fetch_attendance(session_ids: List[str]) -> Optional[Dict[str, Set[str]]]:
    """`{session_id: {person_uri, …}}` from `/meeting/attended/`, or None if
    any page fails."""
    out: Dict[str, Set[str]] = {}
    ordered = sorted(session_ids)
    try:
        for start in range(0, len(ordered), _ATTENDED_CHUNK):
            chunk = ",".join(ordered[start : start + _ATTENDED_CHUNK])
            for att in iter_objects(
                f"{API_PATH}/meeting/attended/?session__in={chunk}&limit=500",
                _get_json,
            ):
                sess = att.get("session")
                person = att.get("person")
                if sess and person:
                    out.setdefault(_uri_id(str(sess)), set()).add(
                        str(person).rstrip("/")
                    )
    except DatatrackerUnavailable:
        return None
    return out


def _resolve_person_names(person_uris: Set[str]) -> Optional[Dict[str, str]]:
    """`{person_uri: display_name}` via batched `/person/person/?id__in=`,
    or None if any batch fails (a roster would lose names to bare URIs)."""
    out: Dict[str, str] = {}
    ids = sorted({_uri_id(u) for u in person_uris})
    try:
        for start in range(0, len(ids), _PERSON_CHUNK):
            chunk = ",".join(ids[start : start + _PERSON_CHUNK])
            for person in iter_objects(
                f"{API_PATH}/person/person/?id__in={chunk}&limit=100",
                _get_json,
                max_pages=1,
            ):
                uri = str(person.get("resource_uri") or "").rstrip("/")
                name = person.get("name") or person.get("ascii") or ""
                if uri and name:
                    out[uri] = str(name)
    except DatatrackerUnavailable:
        return None
    return out


def _write_roster(
    destination: str,
    code: str,
    person_uris: Set[str],
    names: Dict[str, str],
    when: datetime,
) -> None:
    """Write `attendance.json` + `attendance.md` for one meeting code.

    The JSON is the registry's read-back source (name + person uri). The
    markdown is the human roster. Both are write-if-changed so an unchanged
    roster doesn't churn the cache (or re-embed)."""
    rows = sorted(
        ({"name": names.get(u, ""), "person": u} for u in person_uris),
        key=lambda r: ((r["name"] or "~").lower(), r["person"]),
    )
    os.makedirs(meeting_dir(destination, code), exist_ok=True)
    write_if_changed(
        attendance_data_path(destination, code),
        json.dumps(rows, indent=1, ensure_ascii=False) + "\n",
    )
    lines = [
        f"# Attendance — {code}",
        "",
        f"_{len(rows)} recorded attendees ({when.strftime('%Y-%m-%d')}), from "
        "the Datatracker attendance record. Presence in the room — NOT a "
        "position on any question; the chair declares consensus (see "
        "`read_ietf_interpretation_norms`)._",
        "",
    ]
    for row in rows:
        lines.append(f"- {row['name'] or row['person']}")
    lines.append("")
    write_if_changed(attendance_path(destination, code), "\n".join(lines))


def process_attendance(
    wg_name: str,
    destination: str,
    clusters: List[MeetingCluster],
    verbose: Verbosity = Verbosity.STATUS,
) -> None:
    """Fetch per-session attendance and write per-meeting rosters.

    `clusters` (from `process_meetings`) supplies the meeting→code mapping
    and bounds the work to the gathered window: attendance is written only
    for meetings that already have a cache dir. All or nothing: a failed
    Datatracker page anywhere returns before writing, leaving every existing
    roster in place."""
    if not clusters:
        return
    # meeting display ("IETF 125" / interim raw) → canonical cache code.
    display_to_code = {
        str(sess["number"]): cluster.code
        for cluster in clusters
        for sess in cluster.sessions
    }
    sessions = _session_meeting_ids(wg_name)
    meta = _batch_fetch_meetings(set(sessions.values())) if sessions else None
    if not sessions or meta is None:
        return
    # session id → code, dropping sessions outside the gathered window.
    session_code: Dict[str, str] = {}
    for sess_id, meeting_id in sessions.items():
        info = meta.get(meeting_id)
        if not info:
            continue
        code = display_to_code.get(info[0])
        if code:
            session_code[sess_id] = code
    if not session_code:
        return

    attendance = _fetch_attendance(list(session_code))
    if attendance is None:
        return
    by_code: Dict[str, Set[str]] = {}
    for sess_id, person_uris in attendance.items():
        code = session_code.get(sess_id)
        if code:
            by_code.setdefault(code, set()).update(person_uris)
    if not by_code:
        return

    all_uris: Set[str] = set().union(*by_code.values())
    names = _resolve_person_names(all_uris)
    if names is None:
        return
    code_when = {cluster.code: cluster.start for cluster in clusters}
    for code, person_uris in by_code.items():
        _write_roster(
            destination, code, person_uris, names, code_when.get(code, datetime.now())
        )
    log(
        f"Attendance: {len(by_code)} meeting roster(s), "
        f"{len(all_uris)} distinct attendees.",
        verbose,
        level=LogLevel.STATUS,
    )

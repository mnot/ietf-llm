import io
import os
import re
import shutil
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional

from dulwich import porcelain

from ...atomicio import atomic_open, file_lock
from ...log import LogLevel, Verbosity, log
from ...months import window_start
from ...paths import get_cache_dir, transcript_path, transcripts_dir
from .transcript_context import strip_context_header

if TYPE_CHECKING:
    from .meetings import MeetingCluster

# Transcripts live on the `cache` branch of this data repo, one flat markdown
# file per session under `transcripts/`. We sync it with dulwich (a pure-Python
# git client) rather than shelling out to a `git` binary or using the GitHub
# REST API: gather stays a single `pip install` with no external tools (the
# cloud deployment has no git), and the smart-HTTP git protocol dulwich speaks
# is not subject to the REST API's 60/hr rate limit.
_TRANSCRIPTS_REPO_URL = "https://github.com/ietf-minutes/ietf-minutes-data.git"
_TRANSCRIPTS_BRANCH = b"cache"


def _clone_transcripts_repo(repo_dir: str, verbose: Verbosity) -> bool:
    """Shallow-clone the transcripts data repo. Returns True on success; on
    failure logs and drops any partial checkout so the next attempt is clean."""
    log(
        f"Cloning {_TRANSCRIPTS_REPO_URL} "
        f"(branch {_TRANSCRIPTS_BRANCH.decode()})...",
        verbose,
        level=LogLevel.STATUS,
    )
    try:
        porcelain.clone(
            _TRANSCRIPTS_REPO_URL,
            repo_dir,
            branch=_TRANSCRIPTS_BRANCH,
            depth=1,
            errstream=io.BytesIO(),
        ).close()
        return True
    except Exception as err:  # noqa: BLE001
        log(f"Error cloning transcripts repo: {err}", level=LogLevel.ERROR)
        # Drop any partial checkout so the next gather re-clones clean.
        shutil.rmtree(repo_dir, ignore_errors=True)
        return False


def _sync_transcripts_repo(repo_dir: str, verbose: Verbosity) -> bool:
    """Clone or update the transcripts data repo in place, in pure Python.

    A shallow (`depth=1`) clone the first time, then a forward-only pull:
    git advertises our existing tip, so the server sends only the objects
    new since it and a routine re-gather is cheap (the pull itself is not
    re-bounded by depth — dulwich's `porcelain.pull` has no depth knob — but
    the local tip already bounds the fetch). Returns True if a usable
    `transcripts/` checkout is present afterwards. Transcripts are optional,
    so any failure degrades to "no transcripts" (or the existing cached copy)
    rather than aborting the whole gather — hence the guarded broad excepts:
    dulwich surfaces network trouble as several unrelated exception types
    (protocol, urllib3, socket).
    """
    # The clone is shared across all WGs, so serialise clone/pull across
    # concurrent gathers — two writers in one working tree race on refs.
    with file_lock(f"{repo_dir}.lock"):
        if not os.path.exists(repo_dir):
            if not _clone_transcripts_repo(repo_dir, verbose):
                return False
        else:
            log("Updating transcripts repo...", verbose, level=LogLevel.PROGRESS)
            try:
                porcelain.pull(
                    repo_dir,
                    _TRANSCRIPTS_REPO_URL,
                    refspecs=[b"refs/heads/" + _TRANSCRIPTS_BRANCH],
                    errstream=io.BytesIO(),
                )
            except porcelain.DivergedBranches:
                # The remote `cache` branch was rewound/rebuilt, so a
                # fast-forward pull can never succeed again. Discard the stale
                # checkout and re-clone — otherwise transcripts would freeze at
                # the old tip on every future gather, with no path to recover.
                log(
                    "Transcripts branch diverged from remote; re-cloning...",
                    verbose,
                    level=LogLevel.STATUS,
                )
                shutil.rmtree(repo_dir, ignore_errors=True)
                if not _clone_transcripts_repo(repo_dir, verbose):
                    return False
            except Exception as err:  # noqa: BLE001
                # Transient (network) failure: keep the cached copy — it is
                # usually still usable — and try again on the next gather.
                log(f"Error updating transcripts repo: {err}", level=LogLevel.ERROR)

    return os.path.isdir(os.path.join(repo_dir, "transcripts"))


def process_transcripts(
    wg_name: str,
    destination: str,
    verbose: Verbosity = Verbosity.STATUS,
    months: Optional[int] = None,
    meeting_clusters: "Optional[List[MeetingCluster]]" = None,
) -> List[str]:
    """
    Fetch transcripts for a WG from the ietf-minutes-data repo and write to destination.
    """
    repo_dir = os.path.join(get_cache_dir(), "transcripts-repo")
    if not _sync_transcripts_repo(repo_dir, verbose):
        log("No transcripts available.", verbose, level=LogLevel.STATUS)
        return []

    # Find transcripts for the WG. The repo layout is flat:
    # transcripts/IETF{num}-{WG}-{date}-{time}.md
    updated_files = []
    transcripts_path = os.path.join(repo_dir, "transcripts")

    # The clone is third-party content and dulwich checks out git symlinks as
    # real ones, so a link must never lead a read outside the clone.
    if os.path.realpath(transcripts_path) != os.path.join(
        os.path.realpath(repo_dir), "transcripts"
    ):
        log(
            "Transcripts directory is not inside the clone; skipping.",
            level=LogLevel.WARN,
        )
        return []

    # WG name in the filename is uppercase in the repo (e.g., AIPREF)
    wg_upper = wg_name.upper()
    cutoff_date = window_start(months, datetime.now())

    # Source filenames look like `IETF125-AIPREF-20260316-0330.md` (a
    # numbered IETF meeting) or `IETF-AIPREF-20260415-1315.md` (an
    # interim — no meeting number). The destination layout puts each
    # transcript under `meetings/<code>/transcripts/<datetime>.md`,
    # using the meeting number as the code when present and the
    # `_orphans` directory when not. (Meetings.py and transcript_context
    # both handle the orphan case downstream.)
    src_pattern = re.compile(
        r"^IETF(?P<meeting_num>\d+)?-"
        + re.escape(wg_upper)
        + r"-(?P<date>\d{8})-(?P<time>\d{4})\.md$",
        re.IGNORECASE,
    )
    for file in os.listdir(transcripts_path):
        match = src_pattern.match(file)
        if not match:
            continue
        meeting_num = match.group("meeting_num")
        date_str = match.group("date")
        time_str = match.group("time")
        # Filtering by date if requested
        if cutoff_date:
            try:
                file_date = datetime.strptime(date_str, "%Y%m%d")
            except ValueError:
                # Undatable file under an explicit date window: exclude it
                # (fail-safe) rather than slipping it past the cutoff.
                continue
            if file_date < cutoff_date:
                continue

        src_path = os.path.join(transcripts_path, file)
        if os.path.islink(src_path) or not os.path.isfile(src_path):
            log(f"Skipping non-regular transcript entry {file}.", level=LogLevel.WARN)
            continue
        # Numbered meetings map straight to `ietf<N>`. Interim
        # transcripts carry no number; match them to a meeting cluster
        # whose date span contains the transcript's date, so they land
        # under the (clustered) interim's dir instead of `_orphans`.
        if meeting_num:
            code: Optional[str] = f"ietf{meeting_num}"
        else:
            code = _match_interim_cluster(date_str, meeting_clusters)
        datetime_token = f"{date_str}{time_str}"
        out_dir = transcripts_dir(destination, code)
        os.makedirs(out_dir, exist_ok=True)
        dest_path = transcript_path(destination, code, datetime_token)

        # Migration: if this transcript previously orphaned (no
        # cluster match before) and now resolves to a real meeting
        # code, drop the stale `_orphans/` copy so it isn't duplicated.
        if code is not None:
            orphan_copy = transcript_path(destination, None, datetime_token)
            if orphan_copy != dest_path and os.path.exists(orphan_copy):
                try:
                    os.remove(orphan_copy)
                except OSError:
                    pass

        try:
            # O_NOFOLLOW closes the window between the link check above
            # and this open (absent on Windows, where the check stands).
            fd = os.open(src_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8") as f_in:
                content = f_in.read()
        except (OSError, UnicodeDecodeError) as err:
            log(f"Error copying transcript {file}: {err}", level=LogLevel.ERROR)
            continue
        # Upstream corrects transcripts after publishing them, so a cached
        # copy is replaced whenever its text differs from the clone's.
        cached = _cached_text(dest_path)
        if cached == content:
            continue
        log(
            f"{'Copying' if cached is None else 'Refreshing'} transcript: "
            f"{os.path.relpath(dest_path, destination)}...",
            verbose,
            level=LogLevel.PROGRESS,
        )
        try:
            with atomic_open(dest_path) as f_out:
                f_out.write(content)
            updated_files.append(dest_path)
        except OSError as err:
            log(f"Error copying transcript {file}: {err}", level=LogLevel.ERROR)

    if not updated_files:
        log(
            f"No transcripts found for {wg_name} in the data repo.",
            verbose,
            level=LogLevel.STATUS,
        )

    return updated_files


def _cached_text(path: str) -> Optional[str]:
    """The upstream text of a cached transcript, without the context header
    `enrich_transcripts` adds; None if there is no readable copy."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return strip_context_header(fh.read())
    except (OSError, UnicodeDecodeError):
        return None


def _match_interim_cluster(
    date_str: str,
    clusters: "Optional[List[MeetingCluster]]",
) -> Optional[str]:
    """Return the canonical code of the meeting cluster whose date span
    contains `date_str` (YYYYMMDD), or None if there's no cluster /
    no match — in which case the transcript orphans as before.
    """
    if not clusters:
        return None
    try:
        when = datetime.strptime(date_str, "%Y%m%d")
    except ValueError:
        return None
    for cluster in clusters:
        if cluster.covers(when):
            return cluster.code
    return None

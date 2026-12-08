"""Cache directory layout helpers.

Single source of truth for where files live under a WG's cache. The
new layout (since the flat-layout reorg) groups by artefact kind and
drops the `<wg>-` prefix everywhere because we're already inside the
WG's cache directory.

  <wg>/files/
    charter.txt
    digests/                       (was <wg>-_*.md)
      index.md issues.md threads.md people.md timeline.md
    drafts/
      draft-*.txt, rfc*.txt
    meetings/
      <code>/
        minutes.md                 (was <code>-minutes.md)
        slides/
          <slug>.pdf, <slug>.pdf.txt
        transcripts/
          <YYYYMMDDHHmm>.md        (was <code>-<wg>-<dt>-transcript.md)
        polls/
          <YYYYMMDDHHmm>.md        (was <wg>-polls-<code>-<dt>.md)
      _orphans/                    (transcripts without a meeting code)
        transcripts/
          <YYYYMMDDHHmm>.md
    threads/
      <date>-<slug>.md             (was <wg>-thread-<date>-<slug>.md)
    issues/
      <repo-slug>/
        <N>.md                     (was <wg>-issue-<repo-slug>-<N>.md)
    pulls/
      <repo-slug>/
        <N>.md                     (pull requests; GitHub numbers issues
                                    and PRs in one sequence, so a given N
                                    appears under exactly one of the two)
    github/
      <repo-slug>.json             (raw archive)
    ballots/
      <draft-name>.md              (IESG ballot positions per draft)

Embeddings DB and the `last-gathered` sentinel live at <wg>/ (one
level above files/) — they're machinery, not corpus.

Relative paths from `files/` are what the chunker stores in
`chunks.file` and what consumers pass to `read_file_section` /
`get_chunk_text`. Subdirectories are part of the path, e.g.
`meetings/ietf125/minutes.md`.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Iterator, List, Optional, Tuple

from .config.registry import env_get

#: Filenames that live at `<wg>/` (beside `files/`, one level up) and are
#: index machinery, not corpus content: the embeddings DB (`embeddings/
#: storage.py`), its SQLite WAL/SHM sidecars, and the topic-routing sidecar
#: (`embeddings/topics.py`). This is the one place both directions of the
#: split-index round trip name the set — `gather.lifecycle.index_extra_files`
#: (write: what a split `IETF_LLM_INDEX_DIR` uploads to a published version's
#: root), `store.cloud.CloudCorpusStore.seed_workspace` (read: what to
#: relocate back out of a freshly staged version into the index dir), and
#: `seed.format`'s bundle assembly / seed-install relocation (the same split,
#: for the public seed store) — so they cannot drift apart (issue #224): a
#: version/bundle root also carries `documents.json`, `materials.json` and
#: the freshness sentinels, indistinguishable from index files once staged
#: unless every consumer of the split names the identical set.
INDEX_FILE_NAMES = frozenset(
    {"embeddings.db", "embeddings.db-wal", "embeddings.db-shm", "topics.json"}
)

#: A gather's status record, at the root of `<cache>/<corpus>/`. It describes
#: one host's gather, not the corpus, so neither a published cloud version nor
#: a seed bundle carries it, and seeding a workspace keeps the host's own.
GATHER_STATUS_NAME = "gather-status.json"

#: At the root of a cloud gather workspace: the published version it held when
#: last seeded or published, with a digest of its files then, so a host that
#: kept its disk need not download that version again (issue #543). Never
#: published, nor shipped in a seed bundle.
HELD_VERSION_NAME = ".held-version.json"


def get_config_dir() -> str:
    """Return the configuration directory, creating it if necessary.

    Honours ``IETF_LLM_CONFIG_DIR`` (env > default) so a deployment can
    point per-WG config at a mounted location; defaults to
    ``~/.config/ietf-llm`` for the local CLI.
    """
    config_dir = env_get("IETF_LLM_CONFIG_DIR", "").strip()
    if not config_dir:
        config_dir = os.path.expanduser("~/.config/ietf-llm")
    if not os.path.exists(config_dir):
        os.makedirs(config_dir, exist_ok=True)
    return config_dir


def get_cache_dir() -> str:
    """Return the cache directory, creating it if necessary.

    Honours ``IETF_LLM_CACHE_DIR`` (env > default) so a deployment can
    point the corpus root at the synced / mounted location; defaults to
    ``~/.cache/ietf-llm`` for the local CLI. The tree is relocatable
    (chunk paths are relative to the cache root), so an absolute override
    here moves the whole corpus.
    """
    cache_dir = env_get("IETF_LLM_CACHE_DIR", "").strip()
    if not cache_dir:
        cache_dir = os.path.expanduser("~/.cache/ietf-llm")
    if not os.path.exists(cache_dir):
        os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def get_index_dir() -> str:
    """Return the directory tree holding per-WG embedding index databases.

    Honours ``IETF_LLM_INDEX_DIR`` (env > default) so a deployment can put
    the hot, frequently-read ``<wg>/embeddings.db`` files on fast or
    RAM-backed storage (tmpfs) separately from the corpus files. Defaults
    to the cache root, so the local layout
    (``<cache>/<wg>/embeddings.db``) is unchanged.
    """
    index_dir = env_get("IETF_LLM_INDEX_DIR", "").strip()
    if not index_dir:
        index_dir = get_cache_dir()
    if not os.path.exists(index_dir):
        os.makedirs(index_dir, exist_ok=True)
    return index_dir


def seed_index_cache_path() -> str:
    """Local mirror of the seed store's `index.json` (a cross-corpus singleton,
    `<cache>/_seed/index.json`). Written on the gather path when a seed index is
    fetched, and read offline by `list_corpora` so it can show what is available
    to fast-start without touching the network. The leading underscore keeps it
    out of the corpus enumerations (like `_rfc/` and `_catalog/`)."""
    return os.path.join(get_cache_dir(), "_seed", "index.json")


def get_wg_file_cache_dir(wg_name: str) -> str:
    """Get the local file cache directory for a Working Group, creating it.

    For the gather path only, which builds the corpus. A reader (MCP tools)
    must resolve through `CorpusStore.local_cache_dir`, which never
    creates: here a mistyped corpus name becomes a junk corpus."""
    cache_dir = os.path.join(get_cache_dir(), wg_name, "files")
    if not os.path.exists(cache_dir):
        os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def cached_wg_names() -> List[str]:
    """Shortnames of every gathered WG / corpus — directories with a
    `files/` subdir under the cache root, sorted. Skips dot- and
    underscore-prefixed entries (machinery like `_github-users.json`).

    Shared by `ietf-llm refresh` / `--list` and the shell-completion
    completer for the `wg` positional, so they can't drift.
    """
    root = get_cache_dir()
    if not os.path.isdir(root):
        return []
    out: List[str] = []
    for name in sorted(os.listdir(root)):
        if name.startswith(".") or name.startswith("_"):
            continue
        if os.path.isdir(os.path.join(root, name, "files")):
            out.append(name)
    return out


def is_synthetic_wg(name: str) -> bool:
    """True for synthetic / non-WG corpora (the `x-` prefix convention).

    Some collections of drafts and mailing lists predate (or sit
    parallel to) any formal WG, but it's still useful to gather them
    into the same corpus shape so the MCP server and search tools
    can answer questions about them. The `x-` prefix opts out of
    every Datatracker / WG-page lookup (no charter, no leadership,
    no auto-discovered drafts or mailing list, no transcripts) while
    leaving everything else — mail thread reconstruction, GitHub
    issue gathering, the explicit `--draft` / `--mailing-list`
    additions, indexing — working as normal.

    Naming convention chosen for brevity and zero risk of colliding
    with a real IETF WG shortname (none start with `x-`).
    """
    return name.startswith("x-")


# Gathering is strict about corpus names: one safe path segment of letters,
# digits, `.`, `-` and `_`, starting with an alphanumeric. Real corpus names (WG
# shortnames, list names, `x-` synthetics) all satisfy it. Reading is looser
# (`readable_corpus_name`), so a corpus the CLI gathered under an unusual label
# stays readable.
_VALID_CORPUS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_MAX_CORPUS_LEN = 128


def valid_corpus_name(name: str) -> bool:
    """True if `name` is a safe single path segment usable as a cache dir."""
    return (
        bool(name)
        and len(name) <= _MAX_CORPUS_LEN
        and _VALID_CORPUS.fullmatch(name) is not None
    )


def readable_corpus_name(name: str) -> bool:
    """True if `name` may be looked up as a corpus by a read tool: one plain
    path segment (see `is_plain_segment`) that is not hidden and has no control
    characters. Looser than `valid_corpus_name`, which gathering requires, so
    that a corpus the CLI gathered under a custom label is still readable;
    every name it refuses is one that could leave the cache or is not a name."""
    return (
        len(name) <= _MAX_CORPUS_LEN
        and is_plain_segment(name)
        and not name.startswith(".")
        and name.isprintable()
    )


def is_plain_segment(name: str) -> bool:
    """True if `name` is one path component that cannot leave its parent: not
    empty, not `.`/`..`, no separator of either flavour, no NUL. The
    store-level check, looser still than `readable_corpus_name`."""
    return (
        bool(name)
        and name not in (".", "..")
        and not any(c in name for c in ("/", "\\", "\0"))
    )


def checked_corpus(corpus: str) -> str:
    """`corpus` unchanged, or ValueError if it could not be one path component.

    The stores, the freshness sentinels, the control-plane keys and the index
    path all build paths or keys from a corpus name, and `os.path.join` discards
    everything before an absolute component. The MCP boundary rejects bad names
    first; this keeps a caller that forgot to from reading or writing outside
    the cache."""
    if not is_plain_segment(corpus):
        raise ValueError(f"not a valid corpus name: {corpus!r}")
    return corpus


# Top-level subdirectories under <wg>/files/.
DIR_DIGESTS = "digests"
DIR_DRAFTS = "drafts"
DIR_MEETINGS = "meetings"
DIR_THREADS = "threads"
DIR_ISSUES = "issues"
DIR_PULLS = "pulls"
DIR_GITHUB = "github"
#: Text dumps older gathers wrote. A gather now deletes it; until every cache
#: has been re-gathered, readers skip it so a leftover copy is never indexed,
#: bundled into a seed or grepped twice.
DIR_RAW = "raw"
DIR_BALLOTS = "ballots"

# Per-meeting subdirs.
SUBDIR_SLIDES = "slides"
SUBDIR_TRANSCRIPTS = "transcripts"
SUBDIR_POLLS = "polls"

# Pseudo meeting code for transcripts that don't match any meeting
# code or minutes file by date. Sits alongside real meeting dirs.
ORPHAN_MEETING_CODE = "_orphans"


# --- Path constructors --------------------------------------------------


def charter_path(cache_dir: str) -> str:
    return os.path.join(cache_dir, "charter.txt")


def group_path(cache_dir: str) -> str:
    """WG-level metadata (status, area, Additional Resources)."""
    return os.path.join(cache_dir, "group.md")


def roles_data_path(wg_name: str) -> str:
    """The WG's Datatracker roles from the last good fetch, reused when a
    later fetch fails. At the corpus root beside `materials.json`, outside
    `files/`, so it is published and seeded but the read tools never see it."""
    return os.path.join(get_cache_dir(), wg_name, "roles.json")


def digest_path(cache_dir: str, kind: str) -> str:
    """Path to a digest file. `kind` is `index`, `issues`, etc."""
    return os.path.join(cache_dir, DIR_DIGESTS, f"{kind}.md")


def digest_fingerprint(text: str) -> str:
    """Hash of a digest's text, recorded in its sidecar so a reader can tell the
    sidecar still describes the file beside it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_kinds_path(digest_file: str) -> str:
    """Sidecar beside a digest file that lists the kind of each of its rows."""
    return os.path.splitext(digest_file)[0] + ".kinds.json"


def remove_stale_digest(cache_dir: str, kind: str) -> None:
    """Delete a pre-existing digest when a re-gather produced no entries.

    Gather overwrites digests file-by-file — there is no `digests/` wipe
    at gather start — so a writer that returns early without writing
    would leave the previous run's file in place. A corpus re-gathered
    with a narrower window (e.g. a shorter `--months`, or GitHub repos
    removed) would then keep serving a stale digest. Every digest writer
    that can legitimately produce nothing calls this on its empty path so
    the reader reports "no digest" instead of stale data. Single-writer
    under the gather lease, so the existence check has no race.
    """
    path = digest_path(cache_dir, kind)
    for stale in (path, digest_kinds_path(path)):
        if os.path.exists(stale):
            os.remove(stale)


def drafts_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_DRAFTS)


def threads_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_THREADS)


def thread_path(cache_dir: str, slug: str) -> str:
    """Per-thread file. `slug` is the date-prefixed slug, e.g.
    `2026-05-15-introduction`."""
    return os.path.join(cache_dir, DIR_THREADS, f"{slug}.md")


def issues_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_ISSUES)


def issue_repo_dir(cache_dir: str, repo: str) -> str:
    """Per-issue files for a repo live under issues/<repo-slug>/."""
    return os.path.join(cache_dir, DIR_ISSUES, _repo_slug(repo))


def issue_path(cache_dir: str, repo: str, number: Any) -> str:
    return os.path.join(issue_repo_dir(cache_dir, repo), f"{number}.md")


def pulls_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_PULLS)


def pull_repo_dir(cache_dir: str, repo: str) -> str:
    """Per-PR files for a repo live under pulls/<repo-slug>/."""
    return os.path.join(cache_dir, DIR_PULLS, _repo_slug(repo))


def pull_path(cache_dir: str, repo: str, number: Any) -> str:
    return os.path.join(pull_repo_dir(cache_dir, repo), f"{number}.md")


def iter_thread_issue_md_files(cache_dir: str) -> Iterator[Tuple[str, str]]:
    """Yield `(abs_path, relpath)` for every `.md` under `threads/`,
    `issues/` and `pulls/`, in stable (sorted) order. The shared walk behind the
    body-scanning passes (`gather.sources.citations`, `gather.sources.message_citations`)
    so they don't each reimplement it."""
    roots = (threads_dir(cache_dir), issues_dir(cache_dir), pulls_dir(cache_dir))
    for root_dir in roots:
        if not os.path.isdir(root_dir):
            continue
        for dirpath, _dirnames, filenames in os.walk(root_dir):
            for name in sorted(filenames):
                if not name.endswith(".md"):
                    continue
                path = os.path.join(dirpath, name)
                yield path, os.path.relpath(path, cache_dir)


def meetings_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_MEETINGS)


def meeting_dir(cache_dir: str, code: str) -> str:
    return os.path.join(cache_dir, DIR_MEETINGS, code)


def minutes_path(cache_dir: str, code: str) -> str:
    return os.path.join(meeting_dir(cache_dir, code), "minutes.md")


def agenda_path(cache_dir: str, code: str) -> str:
    return os.path.join(meeting_dir(cache_dir, code), "agenda.md")


def attendance_path(cache_dir: str, code: str) -> str:
    """Human-readable per-meeting attendance roster (from the Datatracker
    `attended` API). Sits beside `minutes.md`."""
    return os.path.join(meeting_dir(cache_dir, code), "attendance.md")


def attendance_data_path(cache_dir: str, code: str) -> str:
    """Machine-readable sidecar for `attendance_path`: a JSON list of
    `{"name", "person"}` rows the registry reads back to link attendees to
    known participants by Datatracker person id."""
    return os.path.join(meeting_dir(cache_dir, code), "attendance.json")


def plenary_attendance_path(files_dir: str) -> str:
    """The IETF plenary attendance record in the `_attendance` singleton's
    `files/` directory (`singletons.attendance`)."""
    return os.path.join(files_dir, "plenary.json")


def registration_path(files_dir: str) -> str:
    """The IETF meeting registration record in the `_attendance` singleton's
    `files/` directory (`singletons.attendance`)."""
    return os.path.join(files_dir, "registration.json")


def slides_dir(cache_dir: str, code: str) -> str:
    return os.path.join(meeting_dir(cache_dir, code), SUBDIR_SLIDES)


def transcripts_dir(cache_dir: str, code: Optional[str]) -> str:
    """Where transcripts for a meeting live. None / empty `code`
    routes to the `_orphans/transcripts/` dir."""
    real_code = code or ORPHAN_MEETING_CODE
    return os.path.join(meeting_dir(cache_dir, real_code), SUBDIR_TRANSCRIPTS)


def transcript_path(cache_dir: str, code: Optional[str], datetime_token: str) -> str:
    """Per-session transcript. `datetime_token` is the
    `YYYYMMDDHHmm` form from the source filename."""
    return os.path.join(transcripts_dir(cache_dir, code), f"{datetime_token}.md")


def polls_dir(cache_dir: str, code: str) -> str:
    return os.path.join(meeting_dir(cache_dir, code), SUBDIR_POLLS)


def poll_path(cache_dir: str, code: str, datetime_token: str) -> str:
    return os.path.join(polls_dir(cache_dir, code), f"{datetime_token}.md")


def ballots_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_BALLOTS)


def ballot_path(cache_dir: str, doc_name: str) -> str:
    """Per-draft IESG ballot file. `doc_name` is the canonical draft
    basename without revision suffix (e.g. `draft-ietf-tls-rfc8446bis`)."""
    return os.path.join(cache_dir, DIR_BALLOTS, f"{doc_name}.md")


def github_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, DIR_GITHUB)


def github_archive_path(cache_dir: str, repo: str) -> str:
    return os.path.join(github_dir(cache_dir), f"{_repo_slug(repo)}.json")


# --- Predicates -----------------------------------------------------------


def is_digest_relpath(relpath: str) -> bool:
    """True if a relative path identifies one of our digest files."""
    return relpath.startswith(f"{DIR_DIGESTS}/") and relpath.endswith(".md")


def digest_kind_from_relpath(relpath: str) -> Optional[str]:
    """Extract `kind` from `digests/<kind>.md`, or None."""
    if not is_digest_relpath(relpath):
        return None
    return relpath[len(DIR_DIGESTS) + 1 : -len(".md")] or None


def is_transcript_relpath(relpath: str) -> bool:
    """Transcripts live in any `meetings/<code>/transcripts/<dt>.md`."""
    return (
        relpath.startswith(f"{DIR_MEETINGS}/")
        and f"/{SUBDIR_TRANSCRIPTS}/" in relpath
        and relpath.endswith(".md")
    )


# --- Helpers --------------------------------------------------------------


def _repo_slug(repo: str) -> str:
    """`owner/repo` → `owner-repo`, lowercased. Used for both issue
    subdir names and the raw github archive filename."""
    return repo.replace("/", "-").lower()


def meeting_code_for_relpath(relpath: str) -> Optional[str]:
    """Extract `<code>` from any `meetings/<code>/…` relative path."""
    if not relpath.startswith(f"{DIR_MEETINGS}/"):
        return None
    rest = relpath[len(DIR_MEETINGS) + 1 :]
    if "/" not in rest:
        return rest if rest else None
    return rest.split("/", 1)[0]


# Meeting-code label parsers, shared by slide / transcript context
# headers. Three recognised shapes:
#   ietf<N>             → "IETF N meeting"
#   interim<YYYYMMDD>   → "Interim YYYY-MM-DD"   (clustered interims,
#                         coded by start date; WG is implicit in path)
#   interim<year>…<seq> → "Interim <year> #<seq>"  (legacy per-session
#                         codes in older caches)
# Anything else is returned verbatim. The date branch is tried before
# the legacy one — `interim20260414` is 8 pure digits and matches the
# date shape; `interim2026aipref05` has letters and falls through.
_LABEL_IETF_RE = re.compile(r"^ietf(\d+)$", re.IGNORECASE)
_LABEL_INTERIM_DATE_RE = re.compile(r"^interim(\d{8})$", re.IGNORECASE)
_LABEL_INTERIM_SEQ_RE = re.compile(r"^interim(\d{4})\w*?(\d+)$", re.IGNORECASE)


def meeting_label(code: str) -> str:
    """Human-readable label for a meeting `<code>` (for context headers)."""
    match = _LABEL_IETF_RE.match(code)
    if match:
        return f"IETF {match.group(1)} meeting"
    match = _LABEL_INTERIM_DATE_RE.match(code)
    if match:
        ymd = match.group(1)
        return f"Interim {ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
    match = _LABEL_INTERIM_SEQ_RE.match(code)
    if match:
        return f"Interim {match.group(1)} #{match.group(2)}"
    return code

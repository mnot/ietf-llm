"""Install and refresh the RFC full-text corpus from the seed store.

The ordinary seed path is keyed to the corpus being gathered: `ietf-llm
httpbis` seeds `httpbis`. That never reaches this corpus, because there is
no gather for it — nobody types `ietf-llm rfcs`, and if they did there would
be nothing to run. So it gets the trigger the RFC *metadata* mirror already
uses: once per invocation, from tail housekeeping, whatever corpus the user
was actually working on (issue #230).

That placement is deliberate. This is a foundational capability rather than
one effort's record — anything you ask about a working group is likely to
touch the RFCs it produced — and the project already fetches ~130 MB of seed
bundle on a first gather without being asked, so an automatic pull here is a
difference of degree. It is opt-out on the same switch as everything else:
`--no-seed` / `IETF_LLM_SEED_ENABLED=off` covers it.

**It has its own store**, a sibling of the gathered one rather than a member
of it — see `seed.generation.RFC_SEGMENT`. A store carries one compatibility
tuple and this corpus's chunker is not ours, so the two can never share.

**Refresh keys on the upstream build, not on time gathered.** This corpus has
no gather time; what distinguishes one snapshot from another is which
upstream artifact it was assembled from, which both the local index and the
store entry record. The staleness margin is shared with the ordinary seed
path, for a different reason: there it stops a client re-downloading a delta
it would re-embed for free, here there is no incremental path at all and the
margin is purely a bandwidth guard — ~270 MiB for a month's worth of new
RFCs is not worth it, two months' worth is. The local copy therefore runs a
month or two behind, which every RFC tool discloses in its output.

**On the cloud backend** the installed index is published to the store as the
`rfcs` singleton, which is where every replica reads it. The published build id
is what "installed" means there: a host with wiped scratch compares the store's
build against the seed store's instead of downloading ~285 MB to find out.

Best-effort throughout: any failure logs and leaves what is already
installed, exactly like the metadata mirror beside it.
"""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from ...config import service as service_config
from ...log import LogLevel, Verbosity, log
from ...paths import get_index_dir
from ...store import singleton
from ...store.singleton import RFC_TEXT
from ...tls import certificate_hint
from . import singleton_sync

if TYPE_CHECKING:
    from ...seed.format import IndexEntry  # pragma: no cover

#: The corpus name the RFC series installs under. Defined here rather than
#: imported from `mcp` so the gather path does not pull the MCP surface in.
RFC_CORPUS = "rfcs"

#: `meta` key recording which upstream build the local corpus came from.
_BUILD_KEY = "rfc_index_build"

#: Build ids are `YYYYMMDDTHHMMSSZ` — a legal git ref, and parseable.
_BUILD_FORMAT = "%Y%m%dT%H%M%SZ"

#: Don't ask the store for its index more often than this. Upstream
#: republishes about monthly and the staleness margin means a re-seed lands
#: about every second month, so checking once an hour is already far more
#: often than anything can change — and this runs on *every* `ietf-llm`
#: invocation, where an unthrottled fetch would be a request per run for a
#: document that moves six times a year. Mirrors the throttle
#: `ensure_rfc_index` uses beside it.
_CHECK_INTERVAL = 3600.0

#: Touched after each check; its mtime is the throttle.
_STAMP = "last-checked"


def _db_path() -> str:
    return os.path.join(get_index_dir(), RFC_CORPUS, "embeddings.db")


def _stamp_path() -> str:
    return os.path.join(get_index_dir(), RFC_CORPUS, _STAMP)


def _checked_recently(interval: float) -> bool:
    try:
        return (time.time() - os.path.getmtime(_stamp_path())) < interval
    except OSError:
        return False


def _touch_stamp() -> None:
    path = _stamp_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8"):
            os.utime(path, None)
    except OSError:
        pass  # best-effort: a missing stamp only costs an extra check


def local_build() -> Optional[str]:
    """The upstream build id of the installed corpus, or None if absent."""
    path = _db_path()
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (_BUILD_KEY,)
        ).fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def installed_build() -> Optional[str]:
    """The upstream build id readers see, or None if there is none: the
    published version's where the store holds singletons, else the local index's.

    A published version with no build recorded counts as none, so the next
    install replaces it with one that names its build."""
    if singleton.holds_singletons():
        check = singleton.checked(RFC_TEXT)
        build = check.info.get("build") if check is not None else None
        return str(build) if build else None
    return local_build()


def _parse_build(build: str) -> Optional[datetime]:
    """The upstream timestamp out of a version, ignoring the assembly suffix."""
    head = str(build).split("+", 1)[0]
    try:
        return datetime.strptime(head, _BUILD_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _should_install(have: Optional[str], offered: str, margin_days: float) -> bool:
    """Whether `offered` is worth the download over `have`.

    An unparseable build id on either side falls through to installing: the
    ids are ours to produce, so a shape we cannot read means something has
    changed and the fresher artifact is the safer answer.
    """
    if have is None:
        return True  # cold
    if have == offered:
        return False
    mine, theirs = _parse_build(have), _parse_build(offered)
    if mine is None or theirs is None:
        return True
    if theirs == mine:
        # Same upstream index, assembled differently — a fix to our own build.
        # No bandwidth guard applies: the content is not fresher, it is more
        # correct, and the whole point of bumping the assembly is that a
        # client takes it.
        return True
    if theirs < mine:
        return False  # the store is behind us; keep what we have
    return (theirs - mine).total_seconds() > margin_days * 86400.0


def ensure_rfc_corpus(  # noqa: PLR0911
    verbosity: Verbosity = Verbosity.STATUS,
    margin_days: Optional[float] = None,
    interval: float = _CHECK_INTERVAL,
    seeding: Optional[bool] = None,
) -> Optional[str]:
    """Install or refresh the RFC full-text corpus, best-effort. `seeding` is
    this run's `--seed` / `--no-seed`, if given.

    Returns None when the corpus is installed and current, and otherwise a
    short reason why it is not. Every way this can decline is quiet by design —
    it runs as housekeeping after an unrelated gather, where a store that is
    disabled or unreachable is not that gather's problem — but `--init` exists
    precisely to say what state the machine is in, and "not installed" with no
    reason sends the user looking in the wrong place. So the reason is
    *returned* rather than logged: the caller that cares prints it.

    A reason is about the *corpus*, not about this call: a step that declined
    with the corpus already installed and current has nothing to report, so it
    returns None like any other success.
    """
    if not service_config.seeding_enabled(seeding):
        return (
            "seeding is disabled (`--no-seed`, or IETF_LLM_SEED_ENABLED=off); "
            "re-enable it and install in one go with `ietf-llm --init --seed`"
        )
    # Lazy for the same reason as the block below.
    from ...seed import generation as seed_generation  # noqa: PLC0415

    seed_url = seed_generation.rfc_store_url()
    if not seed_url:
        return (
            "no seed store is configured (the seed URL is empty or `off`; "
            "IETF_LLM_SEED_URL overrides it)"
        )
    if _checked_recently(interval):
        if installed_build():
            return None  # current and throttled — nothing to report
        # Named with the stamp, because the case that reaches here with no
        # corpus is a stamp mtime in the future (clock skew, a restored
        # backup), where the file to delete is the whole remedy.
        return (
            f"the seed store was checked within the last {interval:.0f}s "
            f"(delete {_stamp_path()} to force a check)"
        )
    # Lazy: the seed consumer is gather-path only, and this keeps the import
    # off any path that merely reads.
    from ...seed import fetch as seed_fetch  # noqa: PLC0415
    from ..sequencer import _seed_stale_jump_margin  # noqa: PLC0415

    # Stamped on the attempt, not on success: a store that is unreachable or
    # carries no index would otherwise be retried on every single invocation,
    # which is the case the throttle most needs to cover.
    _touch_stamp()
    try:
        index = seed_fetch.read_index(seed_url)
    except Exception as err:  # noqa: BLE001
        # A TLS-inspecting corporate proxy lands here, and the raw OpenSSL
        # message alone reads as "the store is broken" rather than "your
        # machine cannot verify it" — which sends the user to the wrong place.
        return (
            f"cannot read the seed store index at {seed_url}: {err}"
            f"{certificate_hint(err)}"
        )
    entry = index.entry(RFC_CORPUS)
    if entry is None:
        return f"the seed store at {seed_url} carries no `{RFC_CORPUS}` entry"

    if margin_days is None:
        margin_days = _seed_stale_jump_margin().total_seconds() / 86400.0
    have = installed_build()
    if not _should_install(have, entry.version, margin_days):
        return None  # already current, or the store is behind us

    if not singleton.holds_singletons():
        return _install(seed_url, entry, have, verbosity)

    # The lease comes before the download: the host-local stamp above is lost
    # with an ephemeral host's scratch, so without it every overlapping run of a
    # frequent schedule would fetch the same ~285 MB while only one publishes.
    try:
        with singleton_sync.leased(RFC_TEXT, verbosity) as held:
            if held is None:
                return "another host is installing it; leaving it to them"
            # Another host may have published between the check above and the
            # lease (`leased` re-reads the pointer past the resolve cache).
            have = installed_build()
            if not _should_install(have, entry.version, margin_days):
                return None
            # A good copy already on this host means an earlier publish failed
            # (the published build is what said "stale"): publish it rather than
            # download 285 MB again on every run until the publish succeeds.
            local = local_build()
            if local is not None and not _should_install(
                local, entry.version, margin_days
            ):
                build = local
            else:
                reason = _install(seed_url, entry, have, verbosity)
                if reason is not None:
                    return reason
                build = entry.version
            if held.publish_index(os.path.dirname(_db_path()), {"build": build}):
                return None
            return (
                "it is installed on this host but could not be published to the "
                "store, so no replica can read it (see the log above)"
            )
    except Exception as err:  # noqa: BLE001
        # Covers the lease and publish as well as the install, so it does not
        # say which: an unreadable bucket and a full scratch disk both land here,
        # and the tail housekeeping that calls this discards the returned reason.
        log(
            f"{RFC_CORPUS}: install or publish failed: {type(err).__name__}: {err}",
            verbosity,
            level=LogLevel.ERROR,
        )
        return (
            f"the install or publish failed unexpectedly: {type(err).__name__}: {err}"
        )


def _install(
    seed_url: str, entry: "IndexEntry", have: Optional[str], verbosity: Verbosity
) -> Optional[str]:
    """Download and install the seed store's `entry`, returning why it failed, if
    it did."""
    from ...seed import fetch as seed_fetch  # noqa: PLC0415
    from ...seed import format as seed_fmt  # noqa: PLC0415

    try:
        seed_fetch.install(seed_url, entry)
    except (seed_fetch.SeedFetchError, seed_fmt.SeedFormatError) as err:
        log(
            f"{RFC_CORPUS}: seed failed ({err}); RFC full-text search will use "
            "whatever is already installed.",
            verbosity,
            level=LogLevel.STATUS,
        )
        return f"the seed download failed: {err}{certificate_hint(err)}"
    what = "installed" if have is None else f"updated from build {have}"
    log(
        f"{RFC_CORPUS}: RFC full-text corpus {what} (build {entry.version})",
        verbosity,
        level=LogLevel.STATUS,
    )
    return None

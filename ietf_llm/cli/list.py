"""Listing helpers for the `ietf-llm` CLI's `--list` / `--all` modes.

Split out of `__main__` to keep that module within its size budget; these
are self-contained cache-enumeration / table-rendering helpers with no
dependency on the gather pipeline.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from .. import config, corpus
from ..config.store import ConfigStore
from ..freshness import corpus_created, local_last_gathered
from ..paths import cached_wg_names
from ..store.capabilities import VersionReads
from ..store.corpus import get_corpus_store


def discover_gathered_wgs() -> List[str]:
    """Acronyms of every WG with a files/ subdir in the cache.

    Thin alias for `paths.cached_wg_names()` — kept as a named helper
    because `--list` reads naturally with it. Local-only: `--list`'s renderer
    reads each corpus's local cache, so it has nothing to show for a corpus
    that lives only in a remote store.
    """
    return cached_wg_names()


def all_corpora() -> List[str]:
    """Every gathered corpus the configured store knows about, sorted.

    Unlike `discover_gathered_wgs`, this goes through the corpus store, so on
    the cloud backend `--all` enumerates the whole fleet from the control plane
    rather than only what this host has cached locally.
    """
    return get_corpus_store().list_corpora()


def last_used(
    store: VersionReads,
    name: str,
    accessed: Optional[datetime],
    config_store: Optional[ConfigStore] = None,
) -> Optional[datetime]:
    """When `name` was last read (`accessed`), or failing that created (its
    first gather).

    A read counts only inside the window opened by creation, so the latest of
    the two decides. Re-gathering never moves `created`, which is why it, not
    `gathered_at`, is the fallback: a gather renews `gathered_at`, so a corpus
    nobody reads would otherwise be kept for ever. A corpus gathered before
    `created` was recorded falls back to the last read, then `gathered_at`,
    until its next gather writes `created`.
    """
    created = corpus_created(name, config_store)
    if created is None:
        return accessed or store.gathered_at(name)
    return max(accessed, created) if accessed else created


def filter_recently_used(names: List[str], days: int) -> List[str]:
    """Of `names`, those used within the last `days` days (see `last_used`).
    A corpus with no timestamp at all is kept: absence of information is not
    evidence it's unused.

    If no corpus has any recorded read, access recording is not working (it is
    off, or the store rejects the write), so every corpus would look unused and
    be retired. Keep them all and say so instead.
    """
    store = get_corpus_store()
    config_store = config.get_config_store()
    accessed = {name: store.last_accessed(name) for name in names}
    if names and not any(accessed.values()):
        print(
            f"No read of any corpus is recorded, so --used-within {days} is not "
            "retiring any; check that read access is being recorded "
            "(IETF_LLM_RECORD_ACCESS, write access to the store).",
            file=sys.stderr,
        )
        return list(names)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out: List[str] = []
    for name in names:
        when = last_used(store, name, accessed[name], config_store)
        if when is None or when >= cutoff:
            out.append(name)
    return out


def retired_note(names: List[str], kept: List[str], days: int) -> Optional[str]:
    """A one-line account of the `names` that `--used-within` dropped, with when
    each was last read, or the date from which no read is recorded; None if
    none were dropped."""
    store = get_corpus_store()
    config_store = config.get_config_store()
    retired = [name for name in names if name not in kept]
    if not retired:
        return None
    parts = []
    for name in retired:
        accessed = store.last_accessed(name)
        when = last_used(store, name, accessed, config_store)
        date = when.strftime("%Y-%m-%d") if when else "unknown"
        what = (
            "last read"
            if accessed is not None and accessed == when
            else "no read recorded since"
        )
        parts.append(f"{name} ({what} {date})")
    return f"Skipping {len(retired)} corpora not read within {days} days: " + ", ".join(
        parts
    )


def print_cached_wgs() -> int:
    """Print the cached corpora — name, kind, status, last-gathered —
    to stdout. Returns 0 if any were found, 1 if the cache is empty.
    """
    wgs = discover_gathered_wgs()
    if not wgs:
        print(
            "No corpora cached yet. Run `ietf-llm <name>` "
            "(e.g. `ietf-llm httpbis`) to gather one.",
            file=sys.stderr,
        )
        return 1
    rows = []
    for wg in wgs:
        kind, status = corpus.kind_status(wg)
        when = local_last_gathered(wg)
        date_str = when.strftime("%Y-%m-%d") if when is not None else "unknown"
        rows.append(
            (wg, kind, corpus.status_cell(kind, status), date_str, corpus.describe(wg))
        )
    name_w = max(len(r[0]) for r in rows + [("corpus",)])
    kind_w = max(len(r[1]) for r in rows + [("", "kind")])
    status_w = max(len(r[2]) for r in rows + [("", "", "status")])
    header = (
        f"{'corpus'.ljust(name_w)}  {'kind'.ljust(kind_w)}  "
        f"{'status'.ljust(status_w)}  {'last gathered'}  about"
    )
    print(header)
    print("-" * len(header))
    for name, kind, status, date_str, subject in rows:
        line = (
            f"{name.ljust(name_w)}  {kind.ljust(kind_w)}  "
            f"{status.ljust(status_w)}  {date_str}  {subject}"
        )
        print(line.rstrip())
    return 0

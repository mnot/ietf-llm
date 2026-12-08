"""The record of the latest `ietf-llm refresh` sweep: when it ran and what it did.

One small JSON object, written by the sweep at the end of each run and read by
the serve side, so an operator can alert when scheduled sweeps stop (a
dead-man's switch) rather than on per-corpus age, which `--used-within` makes
grow on purpose. The cloud backend keeps it at the control-plane key
`fleet/last-run`; the local backend in `_last-run.json` under the cache root.

    started_at, ended_at   iso_now() strings (UTC, second precision)
    host, version          where the sweep ran, and the package version
    gathered, fresh,       counts of corpora: published a new version, skipped
    busy, retired, failed  as not due, skipped as held by another gatherer,
                           dropped by --used-within, and failed
    busy_corpora,          the names behind the busy and failed counts
    failed_corpora
    exit_status            what `ietf-llm refresh` exited with (1 for an empty
                           store or any failure)
"""

from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import __version__, freshness
from .atomicio import atomic_open
from .paths import get_cache_dir

#: The local backend's copy, beside the corpora (`_` keeps it out of
#: `cached_wg_names`).
LOCAL_FILE = "_last-run.json"

#: How far ahead of this host's clock a record's `ended_at` may be and still be
#: believed. Past it the record came from a fast clock: a write replaces it, and
#: a reader reports its age as negative rather than as "just ran".
CLOCK_SKEW = timedelta(minutes=5)

#: The integer fields of a record, which the serve side exports as gauges.
COUNTS = ("gathered", "fresh", "busy", "retired", "failed", "exit_status")

#: `GatherOutcome` values, by the count they land in. Strings rather than the
#: enum so the store layer can import this module without the gather package.
OUTCOME_COUNT = {
    "gathered": "gathered",
    "skipped": "fresh",
    "unusable": "failed",
    "unavailable": "failed",
}


class SweepTally:
    """Counts one sweep's per-corpus outcomes into a record."""

    def __init__(self) -> None:
        self.started_at = freshness.iso_now()
        self.gathered = 0
        self.fresh = 0
        self.retired = 0
        self.busy: List[str] = []
        self.failed: List[str] = []

    def note(self, corpus: str, outcome: Optional[str]) -> None:
        """Count `corpus` by its `GatherOutcome` value; None is a corpus another
        gatherer held. An outcome missing from `OUTCOME_COUNT` counts as failed
        rather than aborting the sweep."""
        kind = "busy" if outcome is None else OUTCOME_COUNT.get(outcome, "failed")
        if kind == "busy":
            self.busy.append(corpus)
        elif kind == "failed":
            self.failed.append(corpus)
        elif kind == "gathered":
            self.gathered += 1
        else:
            self.fresh += 1

    def finish(self, exit_status: int) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "ended_at": freshness.iso_now(),
            "host": socket.gethostname(),
            "version": __version__,
            "gathered": self.gathered,
            "fresh": self.fresh,
            "busy": len(self.busy),
            "retired": self.retired,
            "failed": len(self.failed),
            "busy_corpora": list(self.busy),
            "failed_corpora": list(self.failed),
            "exit_status": exit_status,
        }


def ended_at(record: Any) -> Optional[datetime]:
    """A record's `ended_at`, or None when the record or the field is unusable."""
    if not isinstance(record, dict):
        return None
    return freshness.parse_iso(str(record.get("ended_at", "")))


def declined(new: Dict[str, Any], held: Any) -> Optional[str]:
    """Why `new` must not replace the stored record `held`, or None if it should.
    It replaces a record that ended no later, so two overlapping sweeps leave the
    later finisher's. An unusable record, or one dated more than `CLOCK_SKEW`
    ahead of now, is replaced too: kept, it would refuse every later sweep."""
    theirs = ended_at(held)
    if theirs is None or theirs > datetime.now(timezone.utc) + CLOCK_SKEW:
        return None
    ours = ended_at(new)
    if ours is not None and ours >= theirs:
        return None
    return f"a sweep that ended later ({held['ended_at']}) is already recorded"


def _local_path() -> str:
    return os.path.join(get_cache_dir(), LOCAL_FILE)


def read_local() -> Optional[Dict[str, Any]]:
    """The local backend's record, or None when absent or unreadable."""
    try:
        with open(_local_path(), encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def write_local(run: Dict[str, Any]) -> Optional[str]:
    """Replace the local record with `run`, or return why not (`declined`).
    Unlocked: two sweeps on one box racing here is the cron overlapping itself,
    and either record is then true."""
    why = declined(run, read_local())
    if why is None:
        with atomic_open(_local_path()) as fh:
            json.dump(run, fh, sort_keys=True)
    return why

"""The record of the latest `ietf-llm --all` sweep: when it ran and what it did.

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
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any, Dict, List, Optional

from . import __version__, freshness
from .atomicio import atomic_open
from .paths import get_cache_dir

#: The local backend's copy, beside the corpora (`_` keeps it out of
#: `cached_wg_names`).
LOCAL_FILE = "_last-run.json"

#: `GatherOutcome` values, by the count they land in. Strings rather than the
#: enum so the store layer can import this module without the gather package.
_OUTCOME_COUNT = {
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
        gatherer held."""
        kind = "busy" if outcome is None else _OUTCOME_COUNT[outcome]
        if kind == "busy":
            self.busy.append(corpus)
        elif kind == "failed":
            self.failed.append(corpus)
        elif kind == "gathered":
            self.gathered += 1
        else:
            self.fresh += 1

    def finish(self) -> Dict[str, Any]:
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
        }


def supersedes(new: Dict[str, Any], held: Any) -> bool:
    """Whether `new` should replace the stored record `held`: it ended no
    earlier, so two overlapping sweeps leave the later finisher's record
    whichever writes last. The fixed-width timestamps compare as strings."""
    if not isinstance(held, dict):
        return True
    return str(new.get("ended_at", "")) >= str(held.get("ended_at", ""))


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


def write_local(run: Dict[str, Any]) -> None:
    """Replace the local record with `run` unless it ended earlier than the one
    there. Unlocked: two sweeps on one box racing here is the cron overlapping
    itself, and either record is then true."""
    if not supersedes(run, read_local()):
        return
    with atomic_open(_local_path()) as fh:
        json.dump(run, fh, sort_keys=True)

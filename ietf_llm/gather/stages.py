"""The shape of a gather stage, and progress tracking across the stages.

The stages themselves, in order, are the table `gather.sequencer.STAGES`;
`StageTracker` drives the progress callback as they run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Generic, List, Optional, TypeVar

from ..net import http_metrics
from .options import GatherOptions

#: What the stages of one gather share, passed to each stage's `run`.
RunT = TypeVar("RunT")

#: A progress callback receives `(stage_name, index, total, detail)`: once as
#: each gather stage begins (1-based index, `detail=None`), and optionally again
#: mid-stage with a human-readable `detail` string for long stages — e.g. the
#: mailing-list download reporting "1240/8000 messages downloaded". The CLI
#: passes None; the MCP gather runner passes a callback that writes the
#: per-corpus status file.
ProgressFn = Callable[[str, int, int, Optional[str]], None]


@dataclass(frozen=True)
class Stage(Generic[RunT]):
    """One gather stage: whether it applies to a corpus, given its options and
    whether it is group-backed, and the work it does. `skipped`, when set, is
    work that still runs when the stage doesn't apply; it reports no
    progress."""

    name: str
    applies: Callable[[GatherOptions, bool], bool]
    run: Callable[[RunT], None]
    skipped: Optional[Callable[[RunT], None]] = None


class HostCoolingDownError(RuntimeError):
    """A stage ran while a host was refusing requests, so it is incomplete.

    The sources treat a failed request as "nothing there", which for a host that
    has said stop is wrong: raising here fails the gather rather than letting
    it publish data with holes.
    """


class StageTracker:
    """Drives the progress callback for a planned list of stages, and fails a
    stage that a host cut short."""

    def __init__(self, plan: List[str], progress: Optional[ProgressFn]) -> None:
        self._plan = plan
        self._progress = progress
        self._i = 0
        self._name: Optional[str] = None
        self._cooldown_events = http_metrics.current().cooldown_events

    def finish_stage(self) -> None:
        """Fail the gather if a host started refusing requests, or had requests
        refused, since the last call. Run at each stage boundary, and once after
        the last stage."""
        metrics = http_metrics.current()
        if metrics.cooldown_events == self._cooldown_events:
            return
        self._cooldown_events = metrics.cooldown_events
        hosts = ", ".join(sorted(set(metrics.cooldowns) | set(metrics.skipped)))
        skipped = sum(metrics.skipped.values())
        raise HostCoolingDownError(
            f"stage {self._name!r} was cut short: {hosts} asked us to back off "
            f"({skipped} requests not sent); re-run once the host has cooled down"
        )

    def begin(self, name: str) -> None:
        if self._name is not None:
            self.finish_stage()
        self._i += 1
        self._name = name
        if self._progress is not None:
            self._progress(name, self._i, len(self._plan), None)

    def detail(self, text: str) -> None:
        """Report mid-stage progress for the stage currently in flight (e.g. a
        download counter on a long stage). A no-op before any stage has begun or
        when there is no progress sink. The reporter coalesces these — see the
        MCP gather runner's `_progress` — so a chatty stage can call it freely."""
        if self._progress is not None and self._name is not None:
            self._progress(self._name, self._i, len(self._plan), text)

"""Reader for the IETF meeting attendance record mirrored from the Datatracker.

A cross-corpus singleton: plenary attendance and meeting registration are about
a person across the IETF, not any one group, so they live at
`~/.cache/ietf-llm/_attendance/` rather than in a corpus. On the cloud backend
the record is a published fleet singleton (`store.singleton`) and a reader gets
the current version's directory from the store.

Two files under `files/`, in the formats `formats.plenary_attendance` and
`formats.meeting_registration` define. `gather.sources.attendance` is the only
writer. This module is read-only and never touches the network.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from ..formats.meeting_registration import RegistrationRecord
from ..formats.meeting_registration import load as load_registration_file
from ..formats.plenary_attendance import PlenaryAttendance
from ..formats.plenary_attendance import load as load_plenary_file
from ..paths import get_cache_dir, plenary_attendance_path, registration_path
from ..store import singleton
from ..store.corpus import store_capabilities
from ..store.singleton import ATTENDANCE

#: Revalidate at most once a day: both records change only around meetings.
ATTENDANCE_TTL_SECONDS = 24 * 60 * 60


_NOT_GATHERED = (
    "The attendance record has not been gathered yet. Run `ietf-llm --init` "
    "(about a 285 MB download) in a terminal to fetch it, then retry."
)

_NOT_PUBLISHED = (
    "The attendance record is not available: it has not been published to this "
    "deployment's store yet. Whoever runs the gathers publishes it with "
    "`ietf-llm --init` (about a 285 MB download)."
)


def not_gathered() -> str:
    return _NOT_PUBLISHED if store_capabilities().publishes_remotely else _NOT_GATHERED


def attendance_dir() -> str:
    """The writer's workspace (not created here: readers never materialise
    cache). Readers go through `_files`, which on the cloud backend is the
    published version."""
    return os.path.join(get_cache_dir(), ATTENDANCE)


def attendance_files_dir() -> str:
    return os.path.join(attendance_dir(), "files")


def _files() -> Optional[str]:
    """`files/` in the current version, or None when none is published."""
    return singleton.join(ATTENDANCE, "files")


def load_plenary() -> Optional[PlenaryAttendance]:
    files = _files()
    return load_plenary_file(plenary_attendance_path(files)) if files else None


def load_registration() -> Optional[RegistrationRecord]:
    files = _files()
    return load_registration_file(registration_path(files)) if files else None


def age_seconds() -> Optional[float]:
    """Seconds since the record was last confirmed current, or None if it's
    absent. From the store's record on the cloud backend, where a materialised
    file's mtime is only when this replica copied it; otherwise from the file."""
    check = singleton.checked(ATTENDANCE)
    if check is not None:
        return max(0.0, time.time() - check.at.timestamp())
    path = singleton.join(ATTENDANCE, singleton.marker(ATTENDANCE))
    try:
        return time.time() - os.path.getmtime(path) if path else None
    except OSError:
        return None

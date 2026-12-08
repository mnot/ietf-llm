"""Refresh the `_attendance` singleton: IETF plenary attendance and meeting
registration (`singletons.attendance` reads it).

Housekeeping, like the other singleton mirrors: it runs after every gather and
for `--init`, whatever corpus was gathered, and does nothing while the record is
younger than `ATTENDANCE_TTL_SECONDS`. A machine with no record yet first
installs the seed store's snapshot, then refreshes on top of it, which fetches
only the meetings and plenaries the snapshot had not settled rather than every
meeting's registrants. On the cloud backend the refresh publishes through
`singleton_sync`, so the fleet shares one record.

Best-effort: a failure logs and leaves the stored record alone.
"""

from __future__ import annotations

import os
from typing import Optional

from ...freshness import record_gather
from ...log import LogLevel, Verbosity, log
from ...singletons import attendance as reader
from ...store.singleton import ATTENDANCE, marker
from . import _mirror, singleton_sync
from .meeting_registration import refresh_meeting_registration
from .plenary_attendance import refresh_plenary_attendance


def ensure_attendance_index(
    verbosity: Verbosity = Verbosity.STATUS,
    force: bool = False,
    seed: bool = True,
    seeding: Optional[bool] = None,
) -> None:
    """Refresh the attendance record if stale. Never raises. `seed=False` skips
    the cold-start seed install (the seed publisher, which must not seed from
    itself); `seeding` is this run's `--seed` / `--no-seed`, if given."""
    singleton_sync.run(
        ATTENDANCE,
        lambda: _refresh(verbosity, force, seed, seeding),
        workspace=reader.attendance_dir(),
        ttl=reader.ATTENDANCE_TTL_SECONDS,
        verbosity=verbosity,
        force=force,
    )


def _refresh(
    verbosity: Verbosity, force: bool, seed: bool, seeding: Optional[bool]
) -> None:
    try:
        files = reader.attendance_files_dir()
        # Touched only by a complete refresh, so its mtime is when the whole
        # record was last confirmed current (the singleton's marker).
        stamp = os.path.join(reader.attendance_dir(), marker(ATTENDANCE))
        seeded = False
        if seed and not os.path.exists(reader.attendance_files_dir()):
            seeded = _mirror.install_seed(ATTENDANCE, "Attendance", verbosity, seeding)
            if seeded:
                # A snapshot of unknown age: never let it pass for a refresh.
                _mirror.unlink(stamp)
        if not (force or seeded) and _mirror.is_fresh(
            stamp, reader.ATTENDANCE_TTL_SECONDS
        ):
            return
        os.makedirs(files, exist_ok=True)
        plenary = refresh_plenary_attendance(files, verbosity)
        registration = refresh_meeting_registration(files, verbosity)
        if plenary and registration:
            with open(stamp, "a", encoding="utf-8"):
                os.utime(stamp, None)
            record_gather(ATTENDANCE)
        else:
            log(
                "Attendance: refresh incomplete; the record is kept and the rest "
                "is retried next run",
                verbosity,
                LogLevel.STATUS,
            )
    except Exception as err:  # noqa: BLE001
        log(f"Attendance: refresh failed: {err}", verbosity, LogLevel.PROGRESS)

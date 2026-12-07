"""The message section header of the per-thread and per-issue files."""

from __future__ import annotations

import re

# The one parse of a message section header, shared by every reader (the
# chunker, the position tally) so `[N]` means the same thing to all of them.
# Writers: `gather.sources.mail_threads` (`### [N] DATE — Sender (reply to [M])`) and, for the
# GitHub record files, `issue_files` / `pull_files`, which add a trailing
# italic annotation (`_(opened issue)_`, `_(opened pull request)_`,
# `_(review: APPROVED)_`) that must stay out of the sender or one person
# splits into several identities. `date` is optional: a message whose
# timestamp rendered empty leaves `### [N]  — Sender`, which must still be a
# section boundary.
THREAD_MSG_HEADER_RE = re.compile(
    r"^### \[(?P<idx>\d+)\] (?P<date>\S+(?:\s+\S+)?)? — (?P<sender>.+?)"
    r"(?P<annotation>\s+_\((?:opened issue|opened pull request|review: [A-Z_]+)\)_)?"
    r"(?: \(reply to \[(?P<reply_to>\d+)\]\))?$",
    re.MULTILINE,
)

"""The people model must load without the gather fetchers.

Readers and renderers import `Registry` only as a type or to resolve names;
the ingestion that needs Datatracker, GitHub and the mail cache lives in
`people.build`. Run in a fresh subprocess, since other tests in the same
process will already have imported gather modules.
"""

from __future__ import annotations

import subprocess
import sys

# `postal` is a pure text parser (stdlib `re` only) that affiliation display
# needs; it lives under gather/sources/ until it moves to a leaf package.
_ALLOWED = {
    "ietf_llm.gather",
    "ietf_llm.gather.sources",
    "ietf_llm.gather.sources.postal",
}

_PROBE = r"""
import sys
import ietf_llm.people.registry
import ietf_llm.people
print("\n".join(sorted(m for m in sys.modules if m.startswith("ietf_llm.gather"))))
"""


def test_people_registry_loads_no_gather_fetchers() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    loaded = set(proc.stdout.split())
    assert loaded <= _ALLOWED, sorted(loaded - _ALLOWED)

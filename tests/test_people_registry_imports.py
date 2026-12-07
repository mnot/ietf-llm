"""The people model must load without the gather fetchers or the network.

Readers and renderers import `Registry` only as a type or to resolve names;
the ingestion that needs Datatracker, GitHub and the mail cache lives in
`people.build`. Run in a fresh subprocess, since other tests in the same
process will already have imported gather modules.
"""

from __future__ import annotations

import subprocess
import sys

# Forbidden packages rather than a pinned module set, so a new leaf helper
# doesn't break the test while gather and net stay out.
_PROBE = r"""
import sys
import ietf_llm.people.registry
import ietf_llm.people
print("\n".join(sorted(
    m for m in sys.modules
    for pkg in ("ietf_llm.gather", "ietf_llm.net")
    if m == pkg or m.startswith(pkg + ".")
)))
"""


def test_people_registry_loads_no_fetch_code() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stdout.split(), proc.stdout

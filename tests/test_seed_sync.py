"""`make sync-seeds` puts every bundle on the host before any manifest, and
every manifest before `index.json` (#510).

rsync renames each file into place as soon as it arrives, in file-list order
(a directory's files before its subdirectories), so a single pass exposes
`tls/manifest.json` before `tls/tls-<v>.tar.gz`, and `index.json` before
either. The target runs real rsync into a local directory
here, recording what the destination holds after each pass.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not (shutil.which("rsync") and shutil.which("make")), reason="needs rsync and make"
)

_WRAPPER = """\
"$@" || exit $?
n=$(( $(cat "$SNAPS/count" 2>/dev/null || echo 0) + 1 ))
echo $n > "$SNAPS/count"
(cd "$DEST" && find . -type f | sort) > "$SNAPS/pass$n"
"""


def _store(root: Path) -> None:
    gen = root / "v11"
    for corpus in ("httpbis", "tls"):
        (gen / corpus).mkdir(parents=True)
        (gen / corpus / f"{corpus}-20261201T000000Z.tar.gz").write_bytes(b"x" * 1024)
        (gen / corpus / "manifest.json").write_text("{}")
    (gen / "index.json").write_text("{}")
    (root / "members.json").write_text("{}")
    (root / ".publish.lock").write_text("")


def test_bundles_then_manifests_then_index(tmp_path: Path) -> None:
    src, dest, snaps = tmp_path / "store", tmp_path / "host", tmp_path / "snaps"
    _store(src)
    snaps.mkdir()
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text(_WRAPPER)
    subprocess.run(  # nosec B603 B607
        ["make", "-s", "sync-seeds", f"SEED_STORE={src}", f"SEED_DEST={dest}/",
         f"SEED_RSYNC=sh {wrapper} rsync -a"],
        cwd=REPO, check=True, env={"PATH": os.environ["PATH"],
                                   "SNAPS": str(snaps), "DEST": str(dest)},
    )
    bundles = {"./v11/httpbis/httpbis-20261201T000000Z.tar.gz",
               "./v11/tls/tls-20261201T000000Z.tar.gz"}
    manifests = {"./v11/httpbis/manifest.json", "./v11/tls/manifest.json"}
    first = set((snaps / "pass1").read_text().split())
    assert first == bundles | {"./members.json"}
    second = set((snaps / "pass2").read_text().split())
    assert second == first | manifests
    assert set((snaps / "pass3").read_text().split()) == second | {"./v11/index.json"}
    assert not (snaps / "pass4").exists()


def test_missing_arguments_are_a_usage_error() -> None:
    proc = subprocess.run(  # nosec B603 B607
        ["make", "-s", "sync-seeds", "SEED_STORE=x"], cwd=REPO,
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode != 0
    assert "usage: make sync-seeds" in proc.stdout

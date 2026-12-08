"""The suite's sandbox (`conftest.py`), checked from outside it.

A gather job that outlived its test once ran a real gather against the
developer's cache (issue #617). These run a copy of `conftest.py` in a child
pytest whose home is a temp dir, so a leak lands there rather than in
`~/.cache`. Each scenario gets its own child: the gather workers are
process-wide, so one scenario's worker would change what the next one sees.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

_HEADER = '''
import os
import time

import pytest

from ietf_llm.gather import runner, sequencer
from ietf_llm.gather.lifecycle import GatherOutcome

pytestmark = pytest.mark.usefixtures("gather_in_process")


def _slow(*_a, **_k):
    time.sleep(1.0)
    return GatherOutcome.SKIPPED
'''

#: Each scenario: the inner test, and the outcome line pytest's `-rA` prints.
_SCENARIOS: Dict[str, tuple[str, str]] = {
    # No worker has started in the child, so nothing will take the spec.
    "stranded": (
        '''
def test_inner():
    runner._queue.put(runner.GatherSpec(corpus="stranded"))
''',
        "ERROR",
    ),
    "outlives": (
        '''
def test_inner(isolated_home, monkeypatch):
    monkeypatch.setattr(sequencer, "run_gather", _slow)
    assert runner.start(runner.GatherSpec(corpus="outlives"))["started"]
''',
        "PASSED",
    ),
    # The job's S3 calls must finish before `cloud_replica` leaves `mock_aws`.
    "cloud": (
        '''
def test_inner(cloud_replica, monkeypatch):
    monkeypatch.setattr(sequencer, "run_gather", _slow)
    assert runner.start(runner.GatherSpec(corpus="outlives"))["started"]
''',
        "PASSED",
    ),
    "ambient": (
        '''
def test_inner():
    for name in ("IETF_LLM_CACHE_DIR", "IETF_LLM_STORE_BACKEND", "IETF_LLM_STORE_URL"):
        assert name not in os.environ
''',
        "PASSED",
    ),
}

#: Where a leaked request goes instead of the network; seeing it in the child's
#: output means something left the sandbox.
_PROXY = "http://127.0.0.1:9"


def _run_inner(tmp_path: Path, scenario: str) -> tuple[str, Path]:
    shutil.copy(Path(__file__).with_name("conftest.py"), tmp_path / "conftest.py")
    (tmp_path / "test_inner.py").write_text(_HEADER + _SCENARIOS[scenario][0])
    home = tmp_path / "home"
    home.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("IETF_LLM_", "PYTEST_"))
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        HTTP_PROXY=_PROXY,
        HTTPS_PROXY=_PROXY,
        http_proxy=_PROXY,
        https_proxy=_PROXY,
        NO_PROXY="",
        no_proxy="",
        # A developer's settings, which the child's session must drop.
        IETF_LLM_CACHE_DIR=str(home / ".cache" / "ietf-llm"),
        IETF_LLM_STORE_BACKEND="cloud",
        IETF_LLM_STORE_URL="s3://a-real-bucket",
    )
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-p", "no:xdist", "-p", "no:cacheprovider",
            "-rA", "--rootdir", str(tmp_path), str(tmp_path / "test_inner.py"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return proc.stdout + proc.stderr, home


def test_the_session_cache_is_not_the_real_one() -> None:
    from conftest import REAL_HOME_VAR
    from ietf_llm.paths import get_cache_dir, get_config_dir

    real = Path(os.environ[REAL_HOME_VAR])
    for got, root in ((get_cache_dir(), ".cache"), (get_config_dir(), ".config")):
        assert real / root not in (Path(got), *Path(got).parents)


@pytest.mark.parametrize("scenario", sorted(_SCENARIOS))
def test_gather_work_stays_in_the_sandbox(tmp_path: Path, scenario: str) -> None:
    if scenario == "cloud":
        pytest.importorskip("moto")
    out, home = _run_inner(tmp_path, scenario)
    assert f"{_SCENARIOS[scenario][1]} test_inner.py::test_inner" in out, out
    if scenario == "stranded":
        assert "stranded" in out, out
    assert "127.0.0.1" not in out, out
    assert not (home / ".cache" / "ietf-llm").exists(), out
    assert not (home / ".config" / "ietf-llm").exists(), out

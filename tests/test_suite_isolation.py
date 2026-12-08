"""The suite's sandbox (`conftest.py`), checked from outside it.

A gather job that outlived its test once ran a real gather against the
developer's cache (issue #617). These run a copy of `conftest.py` in a child
pytest whose home is a temp dir, so a leak lands there rather than in
`~/.cache`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

INNER = '''
import time

import pytest

from ietf_llm.gather import runner, sequencer
from ietf_llm.gather.lifecycle import GatherOutcome

pytestmark = pytest.mark.usefixtures("gather_in_process")


def test_spec_left_queued():
    # No worker has started in this process yet, so nothing will take it.
    runner._queue.put(runner.GatherSpec(corpus="stranded"))


def test_job_outlives_the_test(isolated_home, monkeypatch):
    def slow(*_a, **_k):
        time.sleep(1.0)
        return GatherOutcome.SKIPPED

    monkeypatch.setattr(sequencer, "run_gather", slow)
    assert runner.start(runner.GatherSpec(corpus="outlives"))["started"]
'''


def _run_inner(tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
    shutil.copy(Path(__file__).with_name("conftest.py"), tmp_path / "conftest.py")
    (tmp_path / "test_inner.py").write_text(INNER)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("IETF_LLM_", "PYTEST_"))
    }
    # A leaked child must not reach the network either.
    proxy = "http://127.0.0.1:9"
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        HTTP_PROXY=proxy,
        HTTPS_PROXY=proxy,
        http_proxy=proxy,
        https_proxy=proxy,
        NO_PROXY="",
        no_proxy="",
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
    return proc, home


def test_the_session_cache_is_not_the_real_one() -> None:
    from conftest import REAL_HOME_VAR
    from ietf_llm.paths import get_cache_dir, get_config_dir

    real = Path(os.environ[REAL_HOME_VAR])
    for got, root in ((get_cache_dir(), ".cache"), (get_config_dir(), ".config")):
        assert real / root not in (Path(got), *Path(got).parents)


def test_gather_jobs_cannot_outlive_a_test_or_reach_the_home(tmp_path: Path) -> None:
    proc, home = _run_inner(tmp_path)
    out = proc.stdout + proc.stderr
    assert "PASSED test_inner.py::test_job_outlives_the_test" in out, out
    # A spec nothing will run fails the test that left it, and is discarded.
    assert "ERROR test_inner.py::test_spec_left_queued" in out, out
    assert "stranded" in out, out
    assert not (home / ".cache" / "ietf-llm").exists(), out
    assert not (home / ".config" / "ietf-llm").exists(), out

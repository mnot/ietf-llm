"""Service-scope config resolution: env > global config.json > default."""

from __future__ import annotations

from pathlib import Path

import pytest

from ietf_llm import config
from ietf_llm.config import service as service_config

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
)


@pytest.fixture(autouse=True)
def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)


def test_store_backend_default(isolated_home: Path) -> None:
    assert service_config.store_backend() == "local"


def test_store_backend_from_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    assert service_config.store_backend() == "cloud"


def test_store_backend_from_global_config(isolated_home: Path) -> None:
    config.save_global({"store_backend": "cloud"})
    assert service_config.store_backend() == "cloud"


def test_env_beats_global_config(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.save_global({"store_backend": "cloud"})
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    assert service_config.store_backend() == "local"


def test_path_keys_resolve_env_then_global_then_none(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.save_global({"store_url": "s3://cfg-bucket", "scratch_dir": "/cfg/scr"})
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://env-bucket")
    assert service_config.store_url() == "s3://env-bucket"  # env wins
    assert service_config.scratch_dir() == "/cfg/scr"  # global used when env unset


def test_gather_max_inflight_default(isolated_home: Path) -> None:
    assert service_config.gather_max_inflight() == 3


def test_gather_max_inflight_from_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_INFLIGHT", "4")
    assert service_config.gather_max_inflight() == 4


def test_gather_max_inflight_invalid_falls_back(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in ("0", "-2", "nope"):
        monkeypatch.setenv("IETF_LLM_GATHER_MAX_INFLIGHT", bad)
        assert service_config.gather_max_inflight() == 3


def test_gather_max_inflight_from_global_config(isolated_home: Path) -> None:
    config.save_global({"gather_max_inflight": "5"})
    assert service_config.gather_max_inflight() == 5


def test_gather_stall_s_defaults_to_six_hours_on_cloud_and_off_locally(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert service_config.gather_stall_s() == 0.0
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    assert service_config.gather_stall_s() == 21600.0
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "0")
    assert service_config.gather_stall_s() == 0.0  # explicit off
    for bad in ("-1", "nope", "nan"):
        monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", bad)
        assert service_config.gather_stall_s() == 21600.0


def test_gather_stall_s_explicit_value_arms_it_locally(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_GATHER_STALL_S", "90")
    assert service_config.gather_stall_s() == 90.0


def test_gather_stall_s_from_global_config(isolated_home: Path) -> None:
    config.save_global({"gather_stall_s": "120"})
    assert service_config.gather_stall_s() == 120.0


def test_retain_versions_default(isolated_home: Path) -> None:
    assert service_config.retain_versions() == 2


def test_retain_versions_from_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_RETAIN_VERSIONS", "4")
    assert service_config.retain_versions() == 4


def test_retain_versions_invalid_falls_back(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in ("0", "-2", "nope"):
        monkeypatch.setenv("IETF_LLM_RETAIN_VERSIONS", bad)
        assert service_config.retain_versions() == 2


def test_retain_versions_from_global_config(isolated_home: Path) -> None:
    config.save_global({"retain_versions": "3"})
    assert service_config.retain_versions() == 3

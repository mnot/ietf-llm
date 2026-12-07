"""Backend selection, cloud-store construction, and serve-config validation."""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path

import pytest

from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store
from ietf_llm.store.cloud import CloudCorpusStore, build_cloud_store

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
)


@pytest.fixture(autouse=True)
def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)


def _select_cloud(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(base / "scratch"))
    # Construction makes a boto3 client (no network call); give it a region.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


def test_default_backend_is_local(isolated_home: Path) -> None:
    assert isinstance(get_corpus_store(), LocalCorpusStore)


def test_cloud_backend_selected(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    assert isinstance(get_corpus_store(), CloudCorpusStore)


def test_cloud_store_is_reused_under_unchanged_config(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    assert get_corpus_store() is get_corpus_store()


@pytest.mark.parametrize(
    "var, value",
    [
        ("IETF_LLM_STORE_URL", "s3://other-bucket/prefix"),
        ("IETF_LLM_SCRATCH_DIR", "elsewhere"),
        ("IETF_LLM_RESOLVE_TTL", "0"),
        ("IETF_LLM_RETAIN_VERSIONS", "5"),
        ("IETF_LLM_STORE_ENDPOINT_URL", "http://localhost:9000"),
        ("IETF_LLM_S3_CONCURRENCY", "3"),
    ],
)
def test_cloud_store_rebuilt_when_config_changes(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    first = get_corpus_store()
    monkeypatch.setenv(var, value)
    second = get_corpus_store()
    assert second is not first
    assert get_corpus_store() is second


def test_failed_build_does_not_displace_the_cached_store(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    first = get_corpus_store()
    monkeypatch.setenv("IETF_LLM_STORE_URL", "http://not-s3")
    with pytest.raises(ValueError):
        get_corpus_store()
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    assert get_corpus_store() is first


def test_concurrent_first_calls_build_one_store(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _select_cloud(isolated_home / "store", monkeypatch)
    with ThreadPoolExecutor(max_workers=8) as pool:
        stores = list(pool.map(lambda _: get_corpus_store(), range(32)))
    assert len({id(s) for s in stores}) == 1


def test_cloud_under_configured_raises(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")  # no db / blob / scratch
    with pytest.raises(ValueError):
        build_cloud_store()


def test_boot_validation_flags_cloud_misconfig(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    errors, _warnings = mcp.serve._serve_config_problems("127.0.0.1")
    assert any("under-configured" in e for e in errors)


def test_boot_validation_unknown_backend(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "bogus")
    errors, _warnings = mcp.serve._serve_config_problems("127.0.0.1")
    assert any("not recognised" in e for e in errors)


def test_store_url_without_cloud_backend_warns(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    errors, warnings = mcp.serve._serve_config_problems("127.0.0.1")
    assert errors == []
    assert any("IETF_LLM_STORE_BACKEND=cloud" in w for w in warnings)


def test_cloud_backend_with_store_url_does_not_warn(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    assert mcp.serve._serve_config_problems("127.0.0.1") == ([], [])


def test_scratch_dir_defaults_under_the_cache_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.config import service as service_config
    from ietf_llm.paths import get_cache_dir

    _select_cloud(isolated_home / "store", monkeypatch)
    monkeypatch.delenv("IETF_LLM_SCRATCH_DIR")
    expected = str(Path(get_cache_dir()) / ".scratch")
    assert service_config.scratch_dir() == expected
    assert mcp.serve._serve_config_problems("127.0.0.1") == ([], [])
    assert build_cloud_store()._scratch == expected  # pyright: ignore


def test_scratch_dir_override_wins(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.config import service as service_config

    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", "/elsewhere")
    assert service_config.scratch_dir() == "/elsewhere"


def _run_cli(
    monkeypatch: pytest.MonkeyPatch, *argv: str
) -> "pytest.ExceptionInfo[SystemExit]":
    from ietf_llm.cli import main as cli_main

    monkeypatch.setattr("sys.argv", ["ietf-llm", *argv])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    return exc


def test_cli_cloud_without_store_url_is_a_one_line_error(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    exc = _run_cli(monkeypatch, "--all")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "IETF_LLM_STORE_URL" in err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_cli_cloud_without_s3_extra_names_the_install_command(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sys

    _select_cloud(isolated_home / "store", monkeypatch)
    monkeypatch.setitem(sys.modules, "ietf_llm.store.s3", None)  # import fails
    exc = _run_cli(monkeypatch, "--all")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "pip install ietf-llm[s3]" in err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_cli_warns_when_store_url_is_ignored(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    exc = _run_cli(monkeypatch, "--all")  # no corpora gathered: exits 1
    assert exc.value.code == 1
    assert "IETF_LLM_STORE_BACKEND=cloud" in capsys.readouterr().err

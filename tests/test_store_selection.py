"""Backend selection, cloud-store construction, and serve-config validation."""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path

import pytest

from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store
from ietf_llm.store.cloud import CloudCorpusStore, build_cloud_stores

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


def test_cloud_process_builds_one_s3_client(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corpus store and the per-WG config store share one bucket, so the
    lease, slots, pointer and config keys all go through one client, however
    often they are reached under unchanged config."""
    from ietf_llm import config
    from ietf_llm.store import s3

    _select_cloud(isolated_home / "store", monkeypatch)
    built: list[object] = []
    real_init = s3.S3Bucket.__init__

    def counting_init(self: s3.S3Bucket, *args: object, **kwargs: object) -> None:
        built.append(self)
        real_init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(s3.S3Bucket, "__init__", counting_init)
    for _ in range(3):
        get_corpus_store()
        config.get_config_store()
    assert len(built) == 1
    assert config.get_config_store()._control is get_corpus_store()._control  # pyright: ignore


def test_a_config_file_edit_switches_backend_on_next_access(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.config import fs
    from ietf_llm.store.capabilities import CLOUD, LOCAL
    from ietf_llm.store.corpus import store_capabilities

    _select_cloud(isolated_home / "store", monkeypatch)
    monkeypatch.delenv("IETF_LLM_STORE_BACKEND")
    monkeypatch.delenv("IETF_LLM_STORE_URL")
    assert isinstance(get_corpus_store(), LocalCorpusStore)
    assert store_capabilities() == LOCAL
    fs.write_global({"store_url": "s3://test-bucket/prefix"})
    assert store_capabilities() == CLOUD
    assert isinstance(get_corpus_store(), CloudCorpusStore)
    fs.write_global({})
    assert isinstance(get_corpus_store(), LocalCorpusStore)


def test_cloud_under_configured_raises(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")  # no db / blob / scratch
    with pytest.raises(ValueError):
        build_cloud_stores()


def test_boot_validation_flags_cloud_misconfig(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    errors, _warnings = mcp.http_app._serve_config_problems("127.0.0.1")
    assert any("IETF_LLM_STORE_URL" in e for e in errors)


def test_boot_validation_unknown_backend(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "bogus")
    errors, _warnings = mcp.http_app._serve_config_problems("127.0.0.1")
    assert any("not recognised" in e for e in errors)


def test_store_url_with_local_backend_refuses(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    errors, _warnings = mcp.http_app._serve_config_problems("127.0.0.1")
    assert any("IETF_LLM_STORE_BACKEND is 'local'" in e for e in errors)


def test_cloud_backend_with_store_url_does_not_warn(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    assert mcp.http_app._serve_config_problems("127.0.0.1") == ([], [])


def test_scratch_dir_defaults_under_the_cache_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.config import service as service_config
    from ietf_llm.paths import get_cache_dir

    _select_cloud(isolated_home / "store", monkeypatch)
    monkeypatch.delenv("IETF_LLM_SCRATCH_DIR")
    expected = str(Path(get_cache_dir()) / ".scratch")
    assert service_config.scratch_dir() == expected
    assert mcp.http_app._serve_config_problems("127.0.0.1") == ([], [])
    assert build_cloud_stores().corpus._scratch == expected  # pyright: ignore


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
    assert exc.value.code == 1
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
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "pip install ietf-llm[s3]" in err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_cli_refuses_a_store_url_with_the_local_backend(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://test-bucket/prefix")
    exc = _run_cli(monkeypatch, "--all")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "IETF_LLM_STORE_BACKEND is 'local'" in err
    assert len(err.strip().splitlines()) == 1


def _read_only_cache(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import os

    if os.geteuid() == 0:
        pytest.skip("root ignores directory modes")
    cache = isolated_home / "ro-cache"
    cache.mkdir()
    cache.chmod(0o555)
    monkeypatch.setenv("IETF_LLM_CACHE_DIR", str(cache))
    return cache


def test_boot_validation_flags_an_unwritable_default_scratch_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _read_only_cache(isolated_home, monkeypatch)
    try:
        _select_cloud(isolated_home / "store", monkeypatch)
        monkeypatch.delenv("IETF_LLM_SCRATCH_DIR")
        errors, _warnings = mcp.http_app._serve_config_problems("127.0.0.1")
        assert any("IETF_LLM_SCRATCH_DIR" in e for e in errors)
        # The override is the fix.
        monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(isolated_home / "scratch"))
        assert mcp.http_app._serve_config_problems("127.0.0.1") == ([], [])
    finally:
        cache.chmod(0o755)


def test_cli_flags_an_unwritable_default_scratch_dir(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache = _read_only_cache(isolated_home, monkeypatch)
    try:
        _select_cloud(isolated_home / "store", monkeypatch)
        monkeypatch.delenv("IETF_LLM_SCRATCH_DIR")
        exc = _run_cli(monkeypatch, "--all")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "IETF_LLM_SCRATCH_DIR" in err
        assert len(err.strip().splitlines()) == 1
    finally:
        cache.chmod(0o755)


def test_cli_missing_aws_profile_is_a_one_line_error(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _select_cloud(isolated_home / "store", monkeypatch)
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile")
    exc = _run_cli(monkeypatch, "--all")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "no-such-profile" in err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_list_on_an_empty_cache_ignores_a_bad_cloud_config(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")  # no store URL
    exc = _run_cli(monkeypatch, "--list")
    assert exc.value.code == 1
    assert "No corpora cached yet" in capsys.readouterr().err


def test_a_populated_scratch_dir_is_not_a_corpus(isolated_home: Path) -> None:
    from conftest import write_cache_file
    from ietf_llm.config import service as service_config
    from ietf_llm.paths import cached_wg_names
    from ietf_llm.store.corpus import LocalCorpusStore

    write_cache_file(isolated_home, "tls", "digests/index.md", "# x\n")
    version = Path(service_config.scratch_dir()) / "tls" / "v1" / "files"
    version.mkdir(parents=True)
    (version / "a.txt").write_text("x")
    assert cached_wg_names() == ["tls"]
    assert LocalCorpusStore().list_corpora() == ["tls"]

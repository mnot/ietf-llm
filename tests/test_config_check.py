"""The shared startup config check (`config.check`) and the three entry points
that run it: the gather CLI, the stdio server and the HTTP server."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ietf_llm import __version__, config, mcp
from ietf_llm.config import check as config_check
from ietf_llm.config import service as service_config
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.corpus import LocalCorpusStore, get_corpus_store

_STORE_ENV = (
    "IETF_LLM_STORE_BACKEND",
    "IETF_LLM_STORE_URL",
    "IETF_LLM_SCRATCH_DIR",
)


@pytest.fixture(autouse=True)
def _env(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _STORE_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("IETF_LLM_SCRATCH_DIR", str(isolated_home / "scratch"))
    # Building the store makes a boto3 client (no network call).
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


def test_nothing_set_is_local_and_clean() -> None:
    assert service_config.store_backend() == "local"
    assert config_check.check() == ([], [])
    assert isinstance(get_corpus_store(), LocalCorpusStore)


def test_an_s3_url_alone_selects_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    assert service_config.store_backend() == "cloud"
    assert config_check.check() == ([], [])
    assert isinstance(get_corpus_store(), CloudCorpusStore)


def test_an_s3_url_in_global_config_selects_cloud() -> None:
    config.save_global({"store_url": "s3://b/p"})
    assert service_config.store_backend() == "cloud"
    assert config_check.check() == ([], [])


def test_explicit_cloud_with_url_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    assert config_check.check() == ([], [])


def test_explicit_local_without_url_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    assert service_config.store_backend() == "local"
    assert config_check.check() == ([], [])


def _one_error_naming_both() -> str:
    errors, warnings = config_check.check()
    assert warnings == []
    assert len(errors) == 1
    assert "IETF_LLM_STORE_BACKEND" in errors[0]
    assert "IETF_LLM_STORE_URL" in errors[0]
    return errors[0]


def test_explicit_local_with_url_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    assert service_config.store_backend() == "local"
    _one_error_naming_both()


def test_local_and_url_both_in_global_config_is_an_error() -> None:
    config.save_global({"store_backend": "local", "store_url": "s3://b/p"})
    (error,) = config_check.check().errors
    assert "run `ietf-llm config unset store_url`" in error
    assert "run `ietf-llm config unset store_backend`" in error
    assert "IETF_LLM_" not in error


def test_the_conflict_message_follows_each_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save_global({"store_backend": "local"})
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    (error,) = config_check.check().errors
    assert "store_backend in config.json is 'local'" in error
    assert "unset IETF_LLM_STORE_URL" in error
    assert "run `ietf-llm config unset store_backend`" in error


def test_explicit_cloud_without_url_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    _one_error_naming_both()


def test_env_local_overrides_a_url_in_global_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The environment wins over config.json, so this is the way to run one
    # command locally on a machine whose config.json points at a bucket.
    config.save_global({"store_url": "s3://b/p"})
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "local")
    errors, warnings = config_check.check()
    assert errors == []
    assert len(warnings) == 1 and "store_url" in warnings[0]
    assert isinstance(get_corpus_store(), LocalCorpusStore)


def test_the_cloud_check_makes_no_network_call(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    # Without static keys, building a boto3 client probes the instance
    # metadata service.
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(isolated_home / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(isolated_home / "no-creds"))
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    connects: "list[object]" = []

    def refuse(_sock: object, address: object) -> None:
        connects.append(address)
        raise OSError("no network in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    assert config_check.check() == ([], [])
    assert connects == []


def test_a_missing_aws_profile_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile")
    (error,) = config_check.check().errors
    assert "no-such-profile" in error


def test_an_s3_url_without_a_bucket_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3:///p")
    (error,) = config_check.check().errors
    assert "s3://bucket" in error


def test_a_non_s3_url_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "gs://b/p")
    errors, _warnings = config_check.check()
    assert len(errors) == 1 and "s3://" in errors[0]


def test_an_unknown_backend_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "Cloud")
    errors, _warnings = config_check.check()
    assert len(errors) == 1 and "not recognised" in errors[0]


# --- every entry point refuses the same config with the same line -----------


def _cloud_without_url(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    (error,) = config_check.check().errors
    return f"Refusing to start: {error}"


def _assert_refused(
    exc: "pytest.ExceptionInfo[SystemExit]", err: str, expected: str
) -> None:
    assert exc.value.code == 1
    assert expected in err
    assert "Traceback" not in err


def test_cli_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.cli import main as cli_main

    expected = _cloud_without_url(monkeypatch)
    monkeypatch.setattr("sys.argv", ["ietf-llm", "--all"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    _assert_refused(exc, capsys.readouterr().err, expected)


def test_stdio_server_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = _cloud_without_url(monkeypatch)
    monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)
    monkeypatch.setattr("sys.argv", ["ietf-llm-mcp"])
    with pytest.raises(SystemExit) as exc:
        mcp.server.main()
    _assert_refused(exc, capsys.readouterr().err, expected)


def test_search_cli_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.cli import search as search_cli

    expected = _cloud_without_url(monkeypatch)
    monkeypatch.setattr("sys.argv", ["ietf-llm-search", "httpbis", "caching"])
    with pytest.raises(SystemExit) as exc:
        search_cli.main()
    _assert_refused(exc, capsys.readouterr().err, expected)


def test_http_server_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = _cloud_without_url(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        mcp.http_app._validate_serve_config("127.0.0.1", 8000)
    _assert_refused(exc, capsys.readouterr().err, expected)


def test_http_posture_reports_the_derived_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_URL", "s3://b/p")
    assert mcp.http_app._serve_config_problems("127.0.0.1") == ([], [])
    assert mcp.http_app._serve_posture("127.0.0.1", 8000)["store_backend"] == "cloud"


def test_http_refuses_an_unrecognised_backend_after_logging_the_posture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "Cloud")
    with pytest.raises(SystemExit):
        mcp.http_app._validate_serve_config("127.0.0.1", 8000)
    err = capsys.readouterr().err
    assert "store_backend=unrecognised" in err and "not recognised" in err


# --- ietf-llm-mcp flags ------------------------------------------------------


@pytest.mark.parametrize("flag", ["--help", "-h", "--version"])
def test_mcp_flags_print_and_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    monkeypatch.setattr(sys, "argv", ["ietf-llm-mcp", flag])
    with pytest.raises(SystemExit) as exc:
        mcp.server.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert __version__ in out if flag == "--version" else "IETF_LLM_" in out


@pytest.mark.parametrize(
    "argv",
    [["--stdio", "extra"], ["--he"], ["--ver"], ["--version=1"], ["-v"]],
)
def test_mcp_ignores_other_arguments_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: "list[str]",
) -> None:
    # A bad store config stops main() at the check, which shows it got past
    # argument handling without starting a server.
    expected = _cloud_without_url(monkeypatch)
    monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)
    monkeypatch.setattr(sys, "argv", ["ietf-llm-mcp", *argv])
    with pytest.raises(SystemExit) as exc:
        mcp.server.main()
    err = capsys.readouterr().err
    assert f"Ignoring arguments: {' '.join(argv)}" in err
    _assert_refused(exc, err, expected)

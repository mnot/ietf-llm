"""`ietf-llm config show / set / unset`."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from ietf_llm import config
from ietf_llm.cli import settings
from ietf_llm.config import fs, service
from ietf_llm.gather.cli import parse_gather_argv
from ietf_llm.gather.sequencer import resolve_global_settings


def _by_env(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {e["env"]: e for e in report["settings"]}


def test_show_reports_value_and_source(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_PORT", "9000")
    monkeypatch.delenv("IETF_LLM_EMBED_MODEL", raising=False)
    monkeypatch.delenv("IETF_LLM_SUMMARIZE", raising=False)
    config.save_global({"embed_model": "openai-embed/m"})
    rows = _by_env(settings.show_report())
    assert rows["IETF_LLM_MCP_PORT"]["value"] == "9000"
    assert rows["IETF_LLM_MCP_PORT"]["source"] == "env"
    assert rows["IETF_LLM_EMBED_MODEL"]["value"] == "openai-embed/m"
    assert rows["IETF_LLM_EMBED_MODEL"]["source"] == "config"
    assert rows["IETF_LLM_SUMMARIZE"]["value"] == "off"
    assert rows["IETF_LLM_SUMMARIZE"]["source"] == "default"


def test_show_masks_secrets(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_EMBED_TOKEN", "sekrit")
    monkeypatch.setenv("IETF_LLM_SUMMARIZE_HEADERS", '{"X-Key": "sekrit2"}')
    report = settings.show_report()
    rows = _by_env(report)
    assert rows["IETF_LLM_EMBED_TOKEN"]["value"] == "(set, hidden)"
    assert rows["IETF_LLM_EMBED_TOKEN"]["source"] == "env"
    text = settings.render(report) + json.dumps(report)
    assert "sekrit" not in text


def test_show_leaves_out_unset_internal_settings(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IETF_LLM_RFC_MIRROR", raising=False)
    monkeypatch.setenv("IETF_LLM_MCP_STATELESS", "1")
    rows = _by_env(settings.show_report())
    assert "IETF_LLM_RFC_MIRROR" not in rows
    assert rows["IETF_LLM_MCP_STATELESS"]["source"] == "env"
    assert "IETF_LLM_SEED_STALE_DAYS" in rows


def test_set_then_the_readers_see_it(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("IETF_LLM_RESOLVE_TTL", "IETF_LLM_SEED_ENABLED", "IETF_LLM_NO_EMBED"):
        monkeypatch.delenv(name, raising=False)
    assert settings.set_value("resolve_ttl", "5") == "resolve_ttl = 5"
    assert service.resolve_ttl() == 5.0
    settings.set_value("seed_enabled", "off")
    assert service.seeding_enabled() is False
    settings.set_value("no_embed", "true")
    assert resolve_global_settings(parse_gather_argv(["httpbis"])).no_embed is True
    assert config.load_global() == {
        "resolve_ttl": "5",
        "seed_enabled": False,
        "no_embed": True,
    }


def test_unset(isolated_home: Path) -> None:
    settings.set_value("embed_model", "openai-embed/m")
    assert settings.unset_value("embed_model") == "embed_model removed; the default applies"
    assert config.load_global() == {}
    assert settings.unset_value("embed_model") == "embed_model was not set"


def test_set_says_when_the_environment_wins(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/env")
    assert settings.set_value("embed_model", "openai-embed/m") == (
        "embed_model = openai-embed/m "
        "(IETF_LLM_EMBED_MODEL is set in the environment and wins)"
    )


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("nope", "1", "unknown key 'nope'"),
        ("no_embed", "maybe", "no_embed can't be 'maybe': a switch takes 1, true"),
        ("retain_versions", "2.5", "retain_versions can't be '2.5': not an integer"),
        ("gather_stall_s", "soon", "gather_stall_s can't be 'soon': not a number"),
        ("resolve_ttl", "nan", "not a finite number"),
        ("gather_stall_s", "inf", "not a finite number"),
        ("resolve_ttl", "-1", "resolve_ttl can't be '-1': below the minimum, 0"),
        ("gather_max_inflight", "0", "below the minimum, 1"),
        ("retain_versions", "-2", "below the minimum, 1"),
        ("embed_model", "", "embed_model can't be empty"),
        ("summarize_model", "  ", "summarize_model can't be empty"),
        ("store_backend", "s3", "store_backend takes local or cloud"),
        ("query_prefix", "off", "unknown key 'query_prefix'"),
    ],
)
def test_set_refuses(isolated_home: Path, key: str, value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        settings.set_value(key, value)
    assert config.load_global() == {}


def test_run_exit_status(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ok = argparse.Namespace(config_command="set", key="summarize", value="yes", json=False)
    assert settings.run(ok) == 0
    bad = argparse.Namespace(config_command="set", key="summarize", value="x", json=False)
    assert settings.run(bad) == 2
    assert "ietf-llm config set: summarize can't be 'x'" in capsys.readouterr().err
    show = argparse.Namespace(config_command="show", json=True)
    assert settings.run(show) == 0
    rows = _by_env(json.loads(capsys.readouterr().out))
    assert rows["IETF_LLM_SUMMARIZE"] == {
        "env": "IETF_LLM_SUMMARIZE",
        "key": "summarize",
        "value": "on",
        "source": "config",
        "scope": "gather",
        "secret": False,
    }


def test_parse_config_commands() -> None:
    from ietf_llm.cli.commands import parse_command

    show = parse_command(["config", "show", "--json"])
    assert show.action == "config" and show.admin is not None
    assert show.admin.config_command == "show" and show.admin.json
    set_cmd = parse_command(["config", "set", "seed_enabled", "false"])
    assert set_cmd.admin is not None
    assert (set_cmd.admin.config_command, set_cmd.admin.key, set_cmd.admin.value) == (
        "set", "seed_enabled", "false",
    )
    unset = parse_command(["config", "unset", "embed_model"])
    assert unset.admin is not None and unset.admin.key == "embed_model"
    with pytest.raises(SystemExit):
        parse_command(["config", "set", "IETF_LLM_NO_EMBED", "1"])


def test_config_runs_ahead_of_the_config_check(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bad saved setting fails the startup check; `config` must still run so
    # it can fix it.
    import sys as _sys

    from ietf_llm.cli import main as cli_main

    monkeypatch.delenv("IETF_LLM_STORE_BACKEND", raising=False)
    config.save_global({"store_backend": "nonsense"})
    monkeypatch.setattr(_sys, "argv", ["ietf-llm", "config", "unset", "store_backend"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 0
    assert config.load_global() == {}


def test_set_accepts_the_edge_values(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IETF_LLM_SEED_URL", raising=False)
    settings.set_value("resolve_ttl", "0")
    settings.set_value("gather_max_inflight", "1")
    settings.set_value("seed_url", "")  # empty turns seeding off
    assert config.load_global() == {
        "resolve_ttl": "0",
        "gather_max_inflight": "1",
        "seed_url": "",
    }
    assert service.seed_url() is None
    rows = _by_env(settings.show_report())
    assert rows["IETF_LLM_SEED_URL"]["value"] == "(empty: seeding off)"
    assert rows["IETF_LLM_SEED_URL"]["source"] == "config"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a read-only dir")
@pytest.mark.parametrize("argv", [("set", "summarize", "true"), ("unset", "embed_model")])
def test_a_failed_write_fails_the_command(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], argv: tuple
) -> None:
    config.save_global({"embed_model": "openai-embed/m"})
    path = Path(fs._global_config_path())
    path.parent.chmod(0o500)
    try:
        args = argparse.Namespace(
            config_command=argv[0], key=argv[1], value=argv[-1], json=False
        )
        assert settings.run(args) == 1
    finally:
        path.parent.chmod(0o700)
    captured = capsys.readouterr()
    assert f"ietf-llm config {argv[0]}: can't write {path}" in captured.err
    assert captured.out == ""
    assert config.load_global() == {"embed_model": "openai-embed/m"}


@pytest.mark.parametrize(
    ("body", "argv"),
    [
        ('{"seed_enabled": false, "embed_model": "x",', ("set", "no_embed", "true")),
        ('{"seed_enabled": false, "embed_model": "x",', ("unset", "embed_model")),
        ('["not", "an", "object"]', ("set", "no_embed", "true")),
    ],
)
def test_an_unparseable_file_is_left_alone(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], body: str, argv: tuple
) -> None:
    path = Path(fs._global_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    args = argparse.Namespace(
        config_command=argv[0], key=argv[1], value=argv[-1], json=False
    )
    assert settings.run(args) == 1
    err = capsys.readouterr().err
    assert f"{path} can't be parsed (" in err
    assert "fix or remove it first" in err
    assert path.read_text(encoding="utf-8") == body


def test_show_reports_an_empty_seed_url(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IETF_LLM_SEED_URL", "")
    assert service.seed_url() is None
    row = _by_env(settings.show_report())["IETF_LLM_SEED_URL"]
    assert (row["value"], row["source"]) == ("(empty: seeding off)", "env")
    assert settings.set_value("seed_url", "https://m/").endswith(
        "(IETF_LLM_SEED_URL is set in the environment and wins)"
    )


def test_show_reports_a_switch_as_its_reader_reads_it(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.embeddings.models import query_prefix

    monkeypatch.setenv("IETF_LLM_QUERY_PREFIX", " No ")
    assert query_prefix("BAAI/bge-small-en-v1.5") == ""
    row = _by_env(settings.show_report())["IETF_LLM_QUERY_PREFIX"]
    assert (row["value"], row["source"]) == ("off", "env")
    monkeypatch.setenv("IETF_LLM_QUERY_PREFIX", "sometimes")
    assert query_prefix("BAAI/bge-small-en-v1.5") != ""
    row = _by_env(settings.show_report())["IETF_LLM_QUERY_PREFIX"]
    assert (row["value"], row["source"]) == ("on", "default")
    assert row["ignored"] == [
        "IETF_LLM_QUERY_PREFIX='sometimes' (a switch takes 1, true, yes or on, "
        "or 0, false, no or off)"
    ]
    assert "on (ignoring IETF_LLM_QUERY_PREFIX='sometimes'" in settings.render(
        settings.show_report()
    )


def test_show_reads_numbers_and_switches_from_the_file(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("IETF_LLM_RESOLVE_TTL", "IETF_LLM_RETAIN_VERSIONS", "IETF_LLM_NO_EMBED"):
        monkeypatch.delenv(name, raising=False)
    config.save_global({"resolve_ttl": 2.5, "retain_versions": 0, "no_embed": "Yes"})
    rows = _by_env(settings.show_report())
    assert (rows["IETF_LLM_RESOLVE_TTL"]["value"], rows["IETF_LLM_RESOLVE_TTL"]["source"]) == ("2.5", "config")
    assert rows["IETF_LLM_RETAIN_VERSIONS"]["source"] == "default"
    assert rows["IETF_LLM_RETAIN_VERSIONS"]["ignored"] == [
        "retain_versions in config.json=0 (below the minimum, 1)"
    ]
    assert rows["IETF_LLM_NO_EMBED"]["value"] == "on"


def test_quiet_hides_the_run_only_notes(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = ["httpbis", "--no-embed", "--embed-model", "openai-embed/m", "--no-seed"]
    resolve_global_settings(parse_gather_argv([*flags, "-q"]))
    assert capsys.readouterr().err == ""
    resolve_global_settings(parse_gather_argv(flags))
    err = capsys.readouterr().err
    assert "--no-embed applies to this run only" in err
    assert "--no-seed applies to this run only" in err
    monkeypatch.setenv("IETF_LLM_SEED_ENABLED", "off")
    resolve_global_settings(parse_gather_argv(["httpbis", "--seed", "-q"]))
    assert capsys.readouterr().err == ""


def test_run_only_flags_say_so_in_their_help() -> None:
    from ietf_llm.gather.cli import build_parser

    helps = {
        option: action.help or ""
        for action in build_parser()._actions
        for option in action.option_strings
    }
    keys = {
        "--summarize": "summarize",
        "--summarize-model": "summarize_model",
        "--no-embed": "no_embed",
        "--embed": "no_embed",
        "--embed-model": "embed_model",
        "--seed": "seed_enabled",
        "--no-seed": "seed_enabled",
    }
    for flag, key in keys.items():
        text = " ".join(helps[flag].split())
        assert "This run only; `ietf-llm config set " + key in text, flag

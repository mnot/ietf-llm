"""`ietf-llm config show / set / unset`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from ietf_llm import config
from ietf_llm.cli import settings
from ietf_llm.config import service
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
        ("no_embed", "maybe", "no_embed takes true or false"),
        ("retain_versions", "2.5", "retain_versions takes an integer"),
        ("gather_stall_s", "soon", "gather_stall_s takes a number"),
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
    assert "ietf-llm config set: summarize takes true or false" in capsys.readouterr().err
    show = argparse.Namespace(config_command="show", json=True)
    assert settings.run(show) == 0
    rows = _by_env(json.loads(capsys.readouterr().out))
    assert rows["IETF_LLM_SUMMARIZE"] == {
        "env": "IETF_LLM_SUMMARIZE",
        "key": "summarize",
        "value": "true",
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

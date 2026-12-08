"""Every reader of a switch, a global-config number or the embedding settings
parses values the same way (`config.values`)."""

from __future__ import annotations

from typing import Any, Callable, Dict, List

import pytest

from ietf_llm import access_stamp, config, tls
from ietf_llm.cli import doctor
from ietf_llm.config import registry, service, values
from ietf_llm.embeddings import models, storage
from ietf_llm.gather import pipeline
from ietf_llm.mcp import debug_log, http_app

_BGE = "BAAI/bge-small-en-v1.5"


def _merged(name: str, default: Any) -> Callable[[], Any]:
    key = registry.lookup(name).key
    return lambda: config.merge_global({}, [(key, name, default)])[0][key]


#: Each switch, its default, and every reader of it.
SWITCHES: Dict[str, "tuple[bool, List[Callable[[], bool]]]"] = {
    "IETF_LLM_RECORD_ACCESS": (True, [access_stamp.record_access_enabled]),
    "IETF_LLM_SYSTEM_TRUST_STORE": (True, [lambda: not tls._opted_out()]),
    "IETF_LLM_SEED_ENABLED": (True, [service.seeding_enabled]),
    "IETF_LLM_INDEX_IMMUTABLE": (
        False,
        [storage._index_immutable, http_app.index_immutable_enabled],
    ),
    "IETF_LLM_DEBUG_LOG": (False, [models._debug_logging, debug_log.is_enabled_env]),
    "IETF_LLM_GATHER_INPROCESS": (False, [pipeline._gather_in_process]),
    "IETF_LLM_NO_EMBED": (
        False,
        [
            lambda: service.no_embed(),
            http_app._effective_no_embed,
            lambda: not doctor._embed_setting()[1],
            _merged("IETF_LLM_NO_EMBED", False),
        ],
    ),
    "IETF_LLM_SUMMARIZE": (False, [_merged("IETF_LLM_SUMMARIZE", False)]),
    "IETF_LLM_QUERY_PREFIX": (True, [lambda: models.query_prefix(_BGE) != ""]),
    "IETF_LLM_ENABLE_GATHER": (False, [service.gather_enabled]),
}

#: Environment value -> what a switch reads it as; None is the default.
SWITCH_VALUES: Dict[Any, Any] = {
    None: None,
    "": None,
    "   ": None,
    "1": True,
    "0": False,
    "true": True,
    "TRUE": True,
    " True ": True,
    "yes": True,
    "No": False,
    "on": True,
    "OFF": False,
    " off ": False,
    "false": False,
    " x ": "invalid",
    "2": "invalid",
    "enabled": "invalid",
}


@pytest.fixture(autouse=True)
def _fresh_warnings(isolated_home: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(values, "_warned", set())
    monkeypatch.setattr(service, "_GATHER_DEFAULT", False)
    for setting in registry.SETTINGS:
        monkeypatch.delenv(setting.env, raising=False)


def test_every_switch_is_covered() -> None:
    switches = {s.env for s in registry.SETTINGS if s.kind == "bool"}
    assert switches == set(SWITCHES)


@pytest.mark.parametrize("name", sorted(SWITCHES))
@pytest.mark.parametrize("raw", list(SWITCH_VALUES), ids=repr)
def test_switch_values(
    name: str,
    raw: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    default, readers = SWITCHES[name]
    if raw is not None:
        monkeypatch.setenv(name, raw)
    expected = SWITCH_VALUES[raw]
    invalid = expected == "invalid"
    want = default if expected is None or invalid else expected
    for reader in readers:
        assert reader() is want, (name, raw, reader)
    err = capsys.readouterr().err
    if invalid:
        assert err.count(f"Ignoring {name}={raw!r}") == 1
    else:
        assert "Ignoring" not in err


#: Each numeric global setting, its default here (local backend) and reader.
NUMBERS: Dict[str, "tuple[Any, Callable[[], Any]]"] = {
    "IETF_LLM_RESOLVE_TTL": (10.0, service.resolve_ttl),
    "IETF_LLM_GATHER_STALL_S": (0.0, service.gather_stall_s),
    "IETF_LLM_RETAIN_VERSIONS": (2, service.retain_versions),
    "IETF_LLM_GATHER_MAX_INFLIGHT": (3, service.gather_max_inflight),
}

#: Value -> (as an integer setting with minimum 1, as a number with minimum 0);
#: None is the default. Strings come from the environment or the file, the
#: rest from the file only.
NUMBER_VALUES: Dict[Any, "tuple[Any, Any]"] = {
    "": (None, None),
    "  ": (None, None),
    "5": (5, 5.0),
    " 5 ": (5, 5.0),
    "2.5": (None, 2.5),
    "2.0": (2, 2.0),
    " 3e0 ": (3, 3.0),
    "1e400": (None, None),
    "0": (None, 0.0),
    "1": (1, 1.0),
    "-1": (None, None),
    "nan": (None, None),
    "inf": (None, None),
    " x ": (None, None),
    5: (5, 5.0),
    2.5: (None, 2.5),
    2.0: (2, 2.0),
    0: (None, 0.0),
    -1: (None, None),
    True: (None, None),
}


def test_every_number_is_covered() -> None:
    numbers = {
        s.env for s in registry.SETTINGS if s.key and s.kind in ("int", "float")
    }
    assert numbers == set(NUMBERS)


def _number_expected(name: str, raw: Any) -> Any:
    default, _reader = NUMBERS[name]
    integer = registry.lookup(name).kind == "int"
    value = NUMBER_VALUES[raw][0 if integer else 1]
    return default if value is None else value


_NUMBER_CASES = [
    pytest.param(layer, raw, id=f"{layer}-{raw!r}")
    for layer in ("env", "config")
    for raw in NUMBER_VALUES
    if layer == "config" or isinstance(raw, str)
]


@pytest.mark.parametrize("name", sorted(NUMBERS))
@pytest.mark.parametrize(("layer", "raw"), _NUMBER_CASES)
def test_number_values(
    name: str, layer: str, raw: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    if layer == "env":
        monkeypatch.setenv(name, raw)
    else:
        config.save_global({registry.lookup(name).key: raw})
    _default, reader = NUMBERS[name]
    got = reader()
    want = _number_expected(name, raw)
    assert got == want and type(got) is type(want), (name, raw, layer)


def test_an_invalid_environment_value_falls_through_to_the_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save_global({"resolve_ttl": 4, "no_embed": True})
    monkeypatch.setenv("IETF_LLM_RESOLVE_TTL", "soon")
    monkeypatch.setenv("IETF_LLM_NO_EMBED", "maybe")
    assert service.resolve_ttl() == 4.0
    assert service.no_embed() is True
    err = capsys.readouterr().err
    assert "Ignoring IETF_LLM_RESOLVE_TTL='soon': not a number." in err
    assert "Ignoring IETF_LLM_NO_EMBED='maybe': a switch takes" in err


@pytest.mark.parametrize(
    ("env", "saved", "want"),
    [
        (None, {}, None),
        ("  openai-embed/m  ", {"embed_model": "openai-embed/x"}, "openai-embed/m"),
        ("", {"embed_model": " openai-embed/x "}, "openai-embed/x"),
        ("   ", {"embed_model": ""}, None),
        (None, {"embed_model": 5}, None),
    ],
)
def test_embed_model_readers_agree(
    env: Any, saved: Dict[str, Any], want: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    if env is not None:
        monkeypatch.setenv("IETF_LLM_EMBED_MODEL", env)
    config.save_global(saved)
    assert service.embed_model() == want
    assert _merged("IETF_LLM_EMBED_MODEL", None)() == want
    shown = want or http_app.DEFAULT_EMBED_MODEL
    assert http_app._effective_embed_model() == shown
    assert doctor._embed_setting()[0] == shown


def test_a_warning_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IETF_LLM_DEBUG_LOG", "loud")
    for _ in range(3):
        assert debug_log.is_enabled_env() is False
    assert capsys.readouterr().err.count("IETF_LLM_DEBUG_LOG") == 1


def test_an_empty_seed_url_still_turns_seeding_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_SEED_URL", "")
    assert service.seed_url() is None


def test_a_seed_url_that_is_not_text_warns(capsys: pytest.CaptureFixture[str]) -> None:
    config.save_global({"seed_url": False})
    assert service.seed_url() == service._DEFAULT_SEED_URL
    assert "Ignoring seed_url in config.json=False: not text." in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["2.0", " 2 ", "2.5"])
def test_set_takes_what_the_readers_take(raw: str) -> None:
    from ietf_llm.cli import settings

    setting = registry.lookup("IETF_LLM_RETAIN_VERSIONS")
    try:
        parsed = values.parse(setting, raw)
    except ValueError:
        parsed = None
    if parsed is None:
        with pytest.raises(ValueError):
            settings.set_value("retain_versions", raw)
    else:
        settings.set_value("retain_versions", raw)
        assert service.retain_versions() == parsed == 2

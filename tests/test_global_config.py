"""Global (non-WG) service config: precedence env > CLI > global-persisted
> default, a CLI value applying to its run only unless saved (`--init`), and
the environment overriding even an explicit CLI flag (container authority).
"""

from __future__ import annotations

from types import SimpleNamespace

from ietf_llm import config

# (arg_name, env_var, default)
_SPEC = [
    ("embed_model", "IETF_LLM_EMBED_MODEL", None),
    ("no_embed", "IETF_LLM_NO_EMBED", False),
]


def _args(**kw):
    # None is the unset sentinel (what argparse stores when no flag is
    # given); a non-None value means the flag was supplied this run.
    values = {"embed_model": None, "no_embed": None}
    values.update(kw)
    return values


def _merge(values, save=False):
    resolved, sources = config.merge_global(values, _SPEC, save=save)
    return SimpleNamespace(**resolved, _global_sources=sources)


def test_default_when_nothing_set(isolated_home):
    args = _args()
    args = _merge(args)
    assert args.embed_model is None
    assert args.no_embed is False


def test_cli_value_applies_to_its_run_only(isolated_home, capsys):
    args = _args(embed_model="openai-embed/m")
    args = _merge(args)
    assert args.embed_model == "openai-embed/m"
    assert config.load_global() == {}
    assert (
        "--embed-model openai-embed/m applies to this run only; to make it the "
        "default, run `ietf-llm config set embed_model openai-embed/m`."
    ) in capsys.readouterr().err
    # A later run with no CLI value is back to the default.
    assert _merge(_args()).embed_model is None


def test_saved_cli_value_persists_globally(isolated_home, capsys):
    _merge(_args(embed_model="openai-embed/m"), save=True)
    assert "config set" not in capsys.readouterr().err
    assert _merge(_args()).embed_model == "openai-embed/m"


def test_no_note_when_the_flag_matches_the_saved_value(isolated_home, capsys):
    _merge(_args(no_embed=True), save=True)
    _merge(_args(no_embed=True))
    _merge(_args(no_embed=False), save=True)
    _merge(_args(no_embed=False))  # --embed, and nothing to undo
    assert "config set" not in capsys.readouterr().err
    _merge(_args(no_embed=True))
    assert "--no-embed applies to this run only" in capsys.readouterr().err


def test_run_only_flag_named_as_typed(isolated_home, capsys):
    _merge(_args(no_embed=True), save=True)
    _merge(_args(no_embed=False))
    assert (
        "--embed applies to this run only; to make it the default, run "
        "`ietf-llm config set no_embed false`."
    ) in capsys.readouterr().err


def test_env_overrides_global_and_default(monkeypatch, isolated_home):
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/env")
    args = _args()
    args = _merge(args)
    assert args.embed_model == "openai-embed/env"


def test_env_overrides_explicit_cli(monkeypatch, isolated_home):
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/env")
    args = _args(embed_model="openai-embed/cli")
    args = _merge(args)
    assert args.embed_model == "openai-embed/env"  # env wins this run


def test_saved_even_when_env_present(monkeypatch, isolated_home):
    # Env wins for the run, but a saved flag is still written so it is
    # remembered once the env var is gone.
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/env")
    args = _args(embed_model="openai-embed/cli")
    args = _merge(args, save=True)
    assert config.load_global()["embed_model"] == "openai-embed/cli"
    monkeypatch.delenv("IETF_LLM_EMBED_MODEL")
    args2 = _args()
    args2 = _merge(args2)
    assert args2.embed_model == "openai-embed/cli"


def test_bool_env_coercion(monkeypatch, isolated_home):
    monkeypatch.setenv("IETF_LLM_NO_EMBED", "yes")
    args = _args()
    args = _merge(args)
    assert args.no_embed is True

    monkeypatch.setenv("IETF_LLM_NO_EMBED", "0")
    args = _args()
    args = _merge(args)
    assert args.no_embed is False


def test_explicit_false_overrides_and_persists_globally(isolated_home):
    # A saved --no-embed persists True...
    _merge(_args(no_embed=True), save=True)
    assert config.load_global()["no_embed"] is True
    # ...and a saved --embed (an explicit False, distinct from the unset None)
    # both overrides it this run AND clears it for later runs.
    args = _args(no_embed=False)
    args = _merge(args, save=True)
    assert args.no_embed is False
    assert config.load_global()["no_embed"] is False
    later = _args()
    later = _merge(later)
    assert later.no_embed is False


def test_records_resolution_source(monkeypatch, isolated_home):
    # default → config → cli → env, surfaced on args._global_sources.
    args = _args()
    args = _merge(args)
    assert args._global_sources["no_embed"] == "default"

    _merge(_args(no_embed=True), save=True)  # persist it
    from_config = _args()
    from_config = _merge(from_config)
    assert from_config._global_sources["no_embed"] == "config"

    cli = _args(embed_model="openai-embed/m")
    cli = _merge(cli)
    assert cli._global_sources["embed_model"] == "cli"

    monkeypatch.setenv("IETF_LLM_NO_EMBED", "yes")
    env = _args()
    env = _merge(env)
    assert env._global_sources["no_embed"] == "env"

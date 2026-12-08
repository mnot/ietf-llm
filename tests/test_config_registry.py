"""The `IETF_LLM_*` settings registry: every environment read goes through it,
every name used is registered, and the docs tables are generated from it."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

import pytest

import ietf_llm
from ietf_llm.config import env_docs, registry
from ietf_llm.gather.sequencer import GLOBAL_SCALARS

_ROOT = Path(ietf_llm.__file__).parent
_REGISTRY = _ROOT / "config" / "registry.py"
_REFERENCE = _ROOT.parent / "docs" / "reference.md"
_NAME = re.compile(r"^IETF_LLM_[A-Z0-9_]+$")


def _is_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _env_reads(tree: ast.AST) -> Iterator[Tuple[int, Optional[ast.expr]]]:
    """Each keyed read of the environment: `os.environ.get(k)`, `os.getenv(k)`,
    `os.environ[k]` and `k in os.environ`, with the key expression."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            keyed = (_is_environ(func.value) and func.attr in ("get", "pop", "setdefault")) or (
                isinstance(func.value, ast.Name) and func.value.id == "os" and func.attr == "getenv"
            )
            if keyed:
                yield node.lineno, node.args[0] if node.args else None
        elif isinstance(node, ast.Subscript) and _is_environ(node.value):
            if isinstance(node.ctx, ast.Load):
                yield node.lineno, node.slice
        elif isinstance(node, ast.Compare) and any(_is_environ(c) for c in node.comparators):
            yield node.lineno, node.left
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            if any(alias.name in ("environ", "getenv") for alias in node.names):
                yield node.lineno, None


def _violations(source: str) -> List[int]:
    """Lines reading an `IETF_LLM_*` name, or a name that isn't a literal
    (which could be one), from the environment."""
    out = []
    for lineno, key in _env_reads(ast.parse(source)):
        literal = isinstance(key, ast.Constant) and isinstance(key.value, str)
        if not literal or str(key.value).startswith("IETF_LLM_"):  # type: ignore[union-attr]
            out.append(lineno)
    return out


def _modules() -> Iterator[Path]:
    yield from (p for p in sorted(_ROOT.rglob("*.py")) if p != _REGISTRY)


def test_no_env_read_outside_registry() -> None:
    found = [
        f"{path.relative_to(_ROOT.parent)}:{line}"
        for path in _modules()
        for line in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not found, found


def test_violation_detection() -> None:
    source = (
        "import os\n"
        'os.environ.get("IETF_LLM_X")\n'
        "os.environ.get(name)\n"
        'os.getenv("IETF_LLM_Y", "1")\n'
        'os.environ["IETF_LLM_Z"]\n'
        '"IETF_LLM_W" in os.environ\n'
        'os.environ.get("GITHUB_TOKEN")\n'
        "env = dict(os.environ)\n"
        "from os import environ\n"
    )
    assert sorted(_violations(source)) == [2, 3, 4, 5, 6, 9]


def _name_constants(tree: ast.AST) -> Iterator[str]:
    """String constants that are a whole `IETF_LLM_*` name, skipping f-string
    fragments."""
    fragments = {
        id(value)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for value in node.values
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _NAME.match(node.value)
            and id(node) not in fragments
        ):
            yield node.value


def test_every_name_used_is_registered() -> None:
    known = {s.env for s in registry.SETTINGS}
    used = {
        name
        for path in _modules()
        for name in _name_constants(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert used <= known, sorted(used - known)
    # A registered setting nothing reads comes off the list.
    assert known <= used, sorted(known - used)


def test_registry_is_a_leaf() -> None:
    for node in ast.walk(ast.parse(_REGISTRY.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("ietf_llm")
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith("ietf_llm") for alias in node.names)


def test_table_is_consistent() -> None:
    envs = [s.env for s in registry.SETTINGS]
    assert len(envs) == len(set(envs))
    keys = [s.key for s in registry.SETTINGS if s.key is not None]
    assert len(keys) == len(set(keys))
    for s in registry.SETTINGS:
        assert s.section is None or s.section in registry.SECTIONS, s.env
        # Secrets come from the environment only.
        assert not (s.secret and s.key), s.env


def test_env_get_refuses_an_unregistered_name() -> None:
    with pytest.raises(KeyError):
        registry.env_get("IETF_LLM_NO_SUCH_SETTING")


def test_env_get_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_MCP_PORT", raising=False)
    assert registry.env_get("IETF_LLM_MCP_PORT") is None
    assert registry.env_get("IETF_LLM_MCP_PORT", "8000") == "8000"
    assert not registry.env_present("IETF_LLM_MCP_PORT")
    monkeypatch.setenv("IETF_LLM_MCP_PORT", "")
    assert registry.env_get("IETF_LLM_MCP_PORT", "8000") == ""
    assert registry.env_present("IETF_LLM_MCP_PORT")


def test_docs_tables_are_generated() -> None:
    text = _REFERENCE.read_text(encoding="utf-8")
    assert env_docs.update(text) == text, "run `make env-docs`"


def test_docs_update_rewrites_a_stale_table() -> None:
    text = _REFERENCE.read_text(encoding="utf-8")
    stale = text.replace("| `IETF_LLM_MCP_PORT` | `8000` |", "| `IETF_LLM_MCP_PORT` | `9` |")
    assert stale != text
    assert env_docs.update(stale) == text


def test_docs_list_the_global_keys() -> None:
    text = _REFERENCE.read_text(encoding="utf-8")
    match = re.search(r"without the prefix\n?(.*?)The environment wins", text, re.DOTALL)
    assert match is not None
    listed = set(re.findall(r"`([a-z_]+)`", match.group(1)))
    assert listed == set(registry.global_keys())


def test_gather_global_scalars_match_registry() -> None:
    for arg, env, _default in GLOBAL_SCALARS:
        assert registry.lookup(env).key == arg


_VALUES = _ROOT / "config" / "values.py"


def _module_constants(tree: ast.Module) -> "dict[str, str]":
    return {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def _raw_reads(source: str) -> Iterator[Tuple[int, str]]:
    """Each `env_get` / `env_present` call whose name is a literal or a
    module-level constant, with that name."""
    tree = ast.parse(source)
    constants = _module_constants(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        func = node.func
        called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if called not in ("env_get", "env_present"):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            yield node.lineno, arg.value
        elif isinstance(arg, ast.Name) and arg.id in constants:
            yield node.lineno, constants[arg.id]


def _switch_reads(source: str) -> List[int]:
    switches = {s.env for s in registry.SETTINGS if s.kind == "bool"}
    return [line for line, name in _raw_reads(source) if name in switches]


def test_switches_are_parsed_only_by_values() -> None:
    # A reader with its own truthy words is how switches drifted apart.
    found = [
        f"{path.relative_to(_ROOT.parent)}:{line}"
        for path in _modules()
        if path != _VALUES
        for line in _switch_reads(path.read_text(encoding="utf-8"))
    ]
    assert not found, f"read these through config.values.switch: {found}"


def test_switch_read_detection() -> None:
    source = (
        '_ENV = "IETF_LLM_DEBUG_LOG"\n'
        "env_get(_ENV)\n"
        'registry.env_get("IETF_LLM_NO_EMBED", "")\n'
        'env_get("IETF_LLM_CACHE_DIR")\n'
        "env_get(name)\n"
        'env_present("IETF_LLM_RECORD_ACCESS")\n'
        'switch("IETF_LLM_DEBUG_LOG", False)\n'
    )
    assert _switch_reads(source) == [2, 3, 6]

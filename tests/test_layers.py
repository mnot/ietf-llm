"""Read-side code must not import the gather package.

The MCP server is read-only and offline, bar the small exceptions
`docs/architecture.md` lists; otherwise gather is the only writer and the only
thing that fetches. A read-side module that imports `ietf_llm.gather` loads
fetch code (and its dependencies) into every server, the read-only HTTP replica
included. Helpers both sides need describe file formats and live in
`ietf_llm.formats`.

The static check walks every module with `ast`, function-level imports
included. The runtime check imports the server in a fresh subprocess, since
other tests in this process will already have imported gather modules.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterator, Set, Tuple

import ietf_llm

_ROOT = Path(ietf_llm.__file__).parent
_GATHER = "ietf_llm.gather"

# Modules outside `gather/` that run only on the gather path, so may import it.
# Importing one of these from the read side counts as importing gather.
_GATHER_SIDE = {
    "ietf_llm.cli.main",  # the `ietf-llm` CLI, which runs gathers
    "ietf_llm.cli.commands",  # parses the `ietf-llm` CLI's gather flags
    "ietf_llm.corpus.canonical",  # consulted only by gather.runner / gather.sequencer
    "ietf_llm.people.build",  # registry ingestion, run by gather.sequencer
    "ietf_llm.people.linking",  # identity passes of people.build (Datatracker, GitHub)
    "ietf_llm.people.meetings",  # meeting participation pass of people.build
    "ietf_llm.seed.publish",  # maintainer seed publishing, refreshes via the gather writers
    "ietf_llm.store.cache_sync",  # gather accelerator caches, hydrated/persisted around a gather
}

# Sanctioned crossings: (read-side module, gather or gather-side module).
_ALLOWED = {
    # The `ietf-llm` entry point, which runs gathers.
    ("ietf_llm.__main__", "ietf_llm.cli.main"),
    # `ietf-llm status` reading a local gather-status record.
    ("ietf_llm.cli.admin", "ietf_llm.gather.runner"),
    # `ietf-llm rollback` and `rm` taking the gather lease; `unlock` naming
    # the holder's gather slot.
    ("ietf_llm.cli.admin", "ietf_llm.gather.lifecycle"),
    # hydrate / persist / clear of the gather caches, called only around a gather.
    ("ietf_llm.store.cloud", "ietf_llm.store.cache_sync"),
    # start_gather / gather_status / stop_gather and suggest_github_repos: the
    # tools are registered only when `gather_enabled()`.
    ("ietf_llm.mcp.gather", "ietf_llm.gather.runner"),
    ("ietf_llm.mcp.gather", "ietf_llm.gather.sources.repo_discovery"),
    # get_rfc on a stale miss, after a `gather_enabled()` check.
    ("ietf_llm.mcp.rfcs", "ietf_llm.gather.sources.rfcs"),
    # Stopping in-session gathers; reached only when `gather_enabled()`.
    ("ietf_llm.mcp.shutdown", "ietf_llm.gather.runner"),
    ("ietf_llm.mcp.shutdown", "ietf_llm.gather.pipeline"),
    # `has_local_status`, after a `gather_enabled()` check.
    ("ietf_llm.mcp.corpus", "ietf_llm.gather.runner"),
    # `local_inflight`, the in-process job registry, on every read. Not gated,
    # but network-free, and gather.runner loads no gather source (see below).
    ("ietf_llm.mcp.banners", "ietf_llm.gather.runner"),
    ("ietf_llm.mcp.guards", "ietf_llm.gather.runner"),
}


def _modules() -> Dict[str, Path]:
    out: Dict[str, Path] = {}
    for path in _ROOT.rglob("*.py"):
        parts = list(path.relative_to(_ROOT.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        out[".".join(parts)] = path
    return out


def _imports(mod: str, path: Path, known: Set[str]) -> Iterator[str]:
    """Every module `mod` imports, resolving relative imports and treating
    `from pkg import name` as importing `pkg.name` when that is a module."""
    package = mod if path.name == "__init__.py" else mod.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join(anchor + ([base] if base else []))
            for alias in node.names:
                sub = f"{base}.{alias.name}"
                yield sub if sub in known else base


def _crossings() -> Set[Tuple[str, str]]:
    modules = _modules()
    found = set()
    for mod, path in modules.items():
        if mod == _GATHER or mod.startswith(_GATHER + ".") or mod in _GATHER_SIDE:
            continue
        for target in _imports(mod, path, set(modules)):
            if target == _GATHER or target.startswith(_GATHER + ".") or target in _GATHER_SIDE:
                found.add((mod, target))
    return found


def test_read_side_does_not_import_gather() -> None:
    crossings = _crossings()
    assert crossings <= _ALLOWED, sorted(crossings - _ALLOWED)
    # A crossing that no longer exists comes off the list.
    assert _ALLOWED <= crossings, sorted(_ALLOWED - crossings)
    assert _GATHER_SIDE <= set(_modules()), sorted(_GATHER_SIDE - set(_modules()))


def test_resolves_relative_and_function_level_imports(tmp_path: Path) -> None:
    pkg = tmp_path / "ietf_llm" / "mcp"
    pkg.mkdir(parents=True)
    (pkg / "x.py").write_text(
        "from ..gather import runner\n"
        "def f():\n    from ..gather.sources.github import y\n"
        "import ietf_llm.gather.sources.mbox\n"
    )
    known = {"ietf_llm.gather.runner"}
    assert set(_imports("ietf_llm.mcp.x", pkg / "x.py", known)) == {
        "ietf_llm.gather.runner",
        "ietf_llm.gather.sources.github",
        "ietf_llm.gather.sources.mbox",
    }


_PROBE = r"""
import sys
import {target}
print("\n".join(sorted(m for m in sys.modules if m.startswith("{prefix}"))))
"""


def _loaded(target: str, prefix: str) -> Set[str]:
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE.format(target=target, prefix=prefix)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return set(proc.stdout.split())


def test_serve_path_loads_no_gather_module() -> None:
    assert not _loaded("ietf_llm.mcp.server", _GATHER)


def test_gather_runner_loads_no_gather_source() -> None:
    # banners / guards import it on the read path, ungated.
    assert not _loaded("ietf_llm.gather.runner", "ietf_llm.gather.sources")

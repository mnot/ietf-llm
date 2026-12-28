"""Every registered tool, as a client sees it in `tools/list`, against a
committed snapshot (`tool_schemas.json`).

A change to a tool's name, description, input or output schema, title or
annotations fails here, so it has to be made on purpose: `make tool-schemas`
rewrites the snapshot, and the diff shows what a client will see.

The tool set depends on the gather gate, and the hints of the gated reads
change with it, so the snapshot holds both modes. `get_session_log` is
registered only with telemetry on, so the gather-enabled mode turns it on.

mcp 2.4 stopped emitting the schema titles derived from field and model names,
so they are dropped here: the snapshot holds on both sides of that change.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
from mcp.server.mcpserver import MCPServer

from ietf_llm.mcp import debug_log
from ietf_llm.mcp.server import _register_tools

SNAPSHOT = Path(__file__).with_name("tool_schemas.json")


async def _listed(monkeypatch: pytest.MonkeyPatch, *, gather_on: bool) -> Dict[str, Any]:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1" if gather_on else "0")
    monkeypatch.setattr(debug_log, "_enabled", gather_on)
    server = MCPServer("t")
    _register_tools(server)
    listed: Dict[str, Any] = {}
    for tool in sorted(await server.list_tools(), key=lambda t: t.name):
        dumped = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        if "description" in dumped:
            dumped["description"] = _as_compiled_by_313(dumped["description"])
        for key, suffix in (("inputSchema", "Arguments"), ("outputSchema", "Output")):
            if key in dumped:
                _drop_derived_titles(dumped[key], f"{tool.name}{suffix}")
        listed[tool.name] = dumped
    return listed


def _drop_derived_titles(schema: Dict[str, Any], generated: str) -> None:
    """Remove the titles only mcp < 2.4 emits: the generated root model's name
    and the ones derived from property names. Any other title stays."""
    if schema.get("title") == generated:
        del schema["title"]
    for model in (schema, *schema.get("$defs", {}).values()):
        for name, prop in model.get("properties", {}).items():
            if prop.get("title") == name.title().replace("_", " "):
                del prop["title"]


def _as_compiled_by_313(doc: str) -> str:
    """`doc` as Python 3.13+ stores a docstring: the first line's leading
    spaces dropped and the common indent of the rest removed (blank lines
    don't count towards it). Earlier versions keep the source indent, which
    would make the snapshot depend on the interpreter."""
    if sys.version_info >= (3, 13):
        return doc
    first, _, rest = doc.expandtabs().partition("\n")
    lines = rest.split("\n")
    margin = min((len(ln) - len(ln.lstrip(" ")) for ln in lines if ln.strip(" ")), default=0)
    trimmed = [ln[min(margin, len(ln) - len(ln.lstrip(" "))) :] for ln in lines]
    return "\n".join([first.lstrip(" "), *trimmed]) if "\n" in doc else first.lstrip(" ")


def _render(snapshot: Dict[str, Any]) -> str:
    return json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"


@pytest.mark.anyio
async def test_registered_tools_match_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = _render(
        {
            "gather_enabled": await _listed(monkeypatch, gather_on=True),
            "gather_disabled": await _listed(monkeypatch, gather_on=False),
        }
    )
    if os.environ.get("UPDATE_TOOL_SCHEMAS") == "1":
        SNAPSHOT.write_text(current, encoding="utf-8")
    assert current == SNAPSHOT.read_text(encoding="utf-8"), (
        "the tools a client sees have changed; if that is intended, run "
        "`make tool-schemas` and commit tests/tool_schemas.json"
    )

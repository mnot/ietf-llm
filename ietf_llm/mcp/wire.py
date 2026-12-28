"""Registering a blocking `tool_*` function as an MCP tool.

`register_tool` builds the `async` wrapper a client calls from the function's
own signature and docstring, so a tool's parameters, defaults and description
are written once. The wrapper offloads the call (`offload_tool`) and changes three
things on the way:

- a parameter the body calls `wg` or `k` is `corpus` or `limit` on the wire
  (`_WIRE_NAMES`);
- a `LooseParam` parameter accepts a JSON number too, and reaches the body as
  `loose_str(value)`; when it is called `section` and arrives as a fraction,
  the reply leads with `float_section_note`;
- keyword-only parameters are for in-process callers and are not exposed.

A tool whose wrapper does more than this is still written out by hand in its
module's `register()`.
"""

from __future__ import annotations

import inspect
import types
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Callable,
    List,
    Set,
    Union,
    get_args,
    get_origin,
)

from .annotations import ToolHints
from .common import LOOSE, LooseStr, float_section_note, loose_str
from .offload import offload_scan_tool, offload_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer  # pragma: no cover

#: Body parameter name -> the name a client sends.
_WIRE_NAMES = {"wg": "corpus", "k": "limit"}


def _wire_type(annotation: Any) -> Any:
    """`annotation` with each `LooseParam` in it widened to `LooseStr`; the
    same object when there is none."""
    if get_origin(annotation) is Annotated and LOOSE in annotation.__metadata__:
        return LooseStr
    if get_origin(annotation) in (Union, types.UnionType):
        args = get_args(annotation)
        widened = tuple(_wire_type(arg) for arg in args)
        if any(w is not a for w, a in zip(widened, args, strict=True)):
            return Union[widened]  # pyrefly: ignore[not-a-type]
    return annotation


def register_tool(
    server: "MCPServer",
    name: str,
    fn: Callable[..., str],
    hints: ToolHints,
    *,
    scan: bool = False,
) -> None:
    """Register `fn` as the tool `name`, described by its docstring. `scan`
    runs it on the scan class's own worker pool (`offload_scan_tool`)."""
    if not fn.__doc__:
        raise ValueError(f"{name}: the tool_* function needs a docstring")
    loose: Set[str] = set()
    params: List[inspect.Parameter] = []
    for param in inspect.signature(fn, eval_str=True).parameters.values():
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            continue
        if param.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD:
            raise ValueError(f"{name}: unsupported parameter {param}")
        wire = _WIRE_NAMES.get(param.name, param.name)
        if any(p.name == wire for p in params):
            raise ValueError(f"{name}: two parameters are `{wire}` on the wire")
        wire_type = _wire_type(param.annotation)
        if wire_type is not param.annotation:
            loose.add(wire)
        params.append(param.replace(name=wire, annotation=wire_type))
    signature = inspect.Signature(params, return_annotation=str)
    offload = offload_scan_tool if scan else offload_tool

    def _sync_call(**kwargs: Any) -> str:
        bound = signature.bind(**kwargs)
        bound.apply_defaults()
        args = [
            loose_str(value) if wire in loose else value
            for wire, value in bound.arguments.items()
        ]
        note = (
            float_section_note(bound.arguments["section"]) if "section" in loose else ""
        )
        return note + fn(*args)

    async def wrapper(**kwargs: Any) -> str:
        bound = signature.bind(**kwargs)
        bound.apply_defaults()
        # Positionally, in signature order: the timeout reply reads the corpus
        # from the first positional argument (`timeout_inflight_note`).
        args = [
            loose_str(value) if wire in loose else value
            for wire, value in bound.arguments.items()
        ]
        note = (
            float_section_note(bound.arguments["section"]) if "section" in loose else ""
        )
        return note + await offload(fn, *args)

    wrapper.__name__ = wrapper.__qualname__ = name
    wrapper.__doc__ = fn.__doc__
    wrapper.__signature__ = signature  # pyrefly: ignore[missing-attribute]
    wrapper.__annotations__ = {p.name: p.annotation for p in params}
    wrapper.__annotations__["return"] = str
    # Used by code-mode `ietf.call()` to run a tool directly on its worker
    # thread without hopping back through the event loop or re-acquiring a
    # scan-pool slot.
    wrapper._ietf_sync = _sync_call  # pyrefly: ignore[missing-attribute]
    server.tool(**hints)(wrapper)

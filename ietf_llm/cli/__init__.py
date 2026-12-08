"""Command-line surfaces — every `ietf-llm*` console script's implementation.

  main.py     — the `ietf-llm` command (its `main`); the top-level
                `ietf_llm.__main__` is a thin `python -m` shim over it
  commands.py — parses an `ietf-llm` command line: the subcommands and the
                flag form they replaced
  search.py   — `ietf-llm search`, also installed as `ietf-llm-search`
  list.py     — the `list` / `refresh` corpus-listing helpers `main` uses
  completion.py    — argcomplete wiring shared by all the ietf-llm CLIs
  skill_install.py — install the bundled Agent Skills (`skills install`)

(The MCP server's `ietf-llm-mcp` main lives in `ietf_llm.mcp`, with its code.)
"""

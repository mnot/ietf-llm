# Connect an MCP client

Where a snippet here disagrees with the client's own MCP documentation, follow the client's. If a
client can't find the command, it inherited a different `PATH` from your shell; use the absolute
path from `which ietf-llm-mcp`.

## Plugin (Claude Code, Codex)

This repository is also a plugin marketplace. The plugin bundles the MCP server and the IETF skills,
so it replaces installing the package, registering the server and `ietf-llm skills install`. It runs
the server with `uvx … @latest`, which picks up each new release when the server starts, so it needs
[uv](https://docs.astral.sh/uv/).

```bash
# Claude Code
claude plugin marketplace add mnot/ietf-llm
claude plugin install ietf-llm@ietf-llm

# Codex
codex plugin marketplace add mnot/ietf-llm
codex plugin add ietf-llm@ietf-llm
```

There is no `ietf-llm` command on your `PATH` this way: ask your client to gather a group, and it
uses the server's `start_gather` tool.

The first start downloads Python 3.12 if uv doesn't have it, and the embedding backend (torch); that
can take several minutes. The plugin gives Codex ten minutes to start the server. Claude Code
gives up sooner, so either start it with a longer timeout once (`MCP_TIMEOUT=600000 claude`) or
finish the download outside the client and then restart it:

```bash
uvx --python 3.12 --from 'ietf-llm[local-embeddings]@latest' ietf-llm-mcp --help
```

### Switching to the plugin from a manual install

Do this before installing the plugin, or you'll end up with two servers and two copies of each
skill.

1. Remove the registered server: `claude mcp remove ietf-llm` (from the project where you added it;
   pass `--scope local`, `user` or `project` for each scope it's registered in), or
   `codex mcp remove ietf-llm`.
2. If you ran `ietf-llm skills install`, delete the `ietf-*` skill directories it installed under
   `~/.claude/skills/` (Claude Code) or `~/.agents/skills/` (Codex). Copy out any local edits first.
3. If no other client needs the package, uninstall it the way you installed it
   (`pipx uninstall ietf-llm`, `uv tool uninstall ietf-llm`, or `pip uninstall ietf-llm`). Your
   gathered corpora in `~/.cache/ietf-llm/` stay, and the plugin's server uses them.

## stdio

### Claude Code

```bash
claude mcp add ietf-llm -- ietf-llm-mcp
```

### Claude Desktop

Edit `claude_desktop_config.json` (create it if missing), then quit and relaunch; it reads the file
only at startup.

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

```json
{ "mcpServers": { "ietf-llm": { "command": "ietf-llm-mcp" } } }
```

Cursor (`~/.cursor/mcp.json`, or `.cursor/mcp.json` per project) and Gemini CLI
(`~/.gemini/settings.json`) take the same JSON.

### Codex CLI

`~/.codex/config.toml`:

```toml
[mcp_servers.ietf-llm]
command = "ietf-llm-mcp"
```

### opencode

`~/.config/opencode/opencode.json`:

```json
{ "mcp": { "ietf-llm": { "type": "local", "command": ["ietf-llm-mcp"], "enabled": true } } }
```

### Zed

`~/.config/zed/settings.json`:

```json
{ "context_servers": { "ietf-llm": { "command": { "path": "ietf-llm-mcp", "args": [] }, "settings": {} } } }
```

## Environment variables

Pass settings to the server through the client. In Claude Code:

```bash
claude mcp add ietf-llm -e IETF_LLM_GATHER_MAX_WAIT=0 -- ietf-llm-mcp
```

In JSON configs, add an `"env": { "NAME": "value" }` object beside `"command"`. A GUI client doesn't
inherit your shell's exports, so this is how the server gets `IETF_LLM_EMBED_*` and store settings,
and a token set this way is stored in plain text in the config file. Other settings to consider:

- `IETF_LLM_GATHER_MAX_WAIT=0` stops the gather tools blocking, for a client that turns choppy during
  a gather (Claude Desktop's Chat tab seems prone to it).
- `IETF_LLM_ENABLE_GATHER=0` removes the gather tools, for a cache on a read-only mount.

## Under WSL

If `ietf-llm` is installed inside WSL but the client is a native Windows process (Claude Desktop
always; the others from a Windows terminal), the client can't run a Linux binary. Route it through
`wsl.exe` with the absolute path from `which ietf-llm-mcp` inside the distro. The config file stays
on the Windows side. For Claude Desktop:

```json
{ "mcpServers": { "ietf-llm": { "command": "wsl.exe",
  "args": ["-d", "<YourDistroName>", "--cd", "~", "-e", "/home/<you>/.local/bin/ietf-llm-mcp"] } } }
```

For Claude Code, from a Windows shell:

```powershell
claude mcp add ietf-llm -- wsl.exe -d <YourDistroName> --cd "~" -e /home/<you>/.local/bin/ietf-llm-mcp
```

Other clients take the same command and arguments in their own format. `-d` is optional with one
distro. Keep `--cd ~`, or `wsl.exe` tries to translate the Windows working directory into the distro
and can fail. Variables in a client's `"env"` block don't cross into WSL, and `~/.bashrc` isn't read,
so name each in
[`WSLENV`](https://learn.microsoft.com/en-us/windows/wsl/filesystems#share-environment-variables-between-windows-and-wsl):

```json
"env": {
  "IETF_LLM_GATHER_MAX_WAIT": "0",
  "WSLENV": "IETF_LLM_GATHER_MAX_WAIT"
}
```

A client that itself runs in WSL needs none of this.

## HTTP

For a shared server ([HTTP server](http-server.md), [Cloud deployment](cloud.md)), give the client
its URL (the MCP endpoint is `/mcp`). For Claude Code:

```bash
claude mcp add --transport http ietf-llm https://mcp.example.org/mcp
```

Add `--header "Name: value"` if your proxy authenticates with a header. claude.ai custom connectors
connect from Anthropic's cloud, so the server needs a public HTTPS URL on port 443. The server has
no authentication of its own, so your proxy supplies whichever scheme the connector uses; see
Anthropic's [connector documentation](https://support.claude.com/en/articles/11175166-custom-connectors).

## Next steps

- [Quick start](stdio.md) if you haven't gathered a corpus yet.
- [Troubleshooting](troubleshooting.md).

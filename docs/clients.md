# Connect an MCP client

**For:** anyone registering `ietf-llm-mcp` (stdio) or a shared server (HTTP) with a client.
**You end up with:** the client listing the `ietf-llm` tools.

A client's own MCP documentation wins if these snippets have gone stale. If a client can't find the
command, it inherited a different `PATH` from your shell; use the absolute path from
`which ietf-llm-mcp`.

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
and a token set this way sits in plain text in the config file. Two other settings are useful:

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

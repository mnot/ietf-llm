# Quick start: your own machine

**For:** one person who wants an MCP client on their own machine to answer questions about IETF
groups. **You end up with:** a client that reads a gathered copy of a group's record, stored on
local disk and searched with an on-device model.

Without torch on the machine (an Intel Mac on Python 3.13, say), do
[Embeddings](embeddings.md#use-a-remote-endpoint) first.

1. Install with [pipx](https://pipx.pypa.io/stable/):

   ```bash
   pipx install 'ietf-llm[local-embeddings]'
   ```

2. Gather a group. Use any Working Group or Research Group shortname.

   ```bash
   ietf-llm httpbis
   ```

   A first gather takes a few minutes. It starts from a prebuilt snapshot where one exists
   ([seed store](seed-store.md)) and also installs the RFC-series data the RFC tools read (a download
   of about 285 MB the first time).

3. Register the server with your client. For Claude Code:

   ```bash
   claude mcp add ietf-llm -- ietf-llm-mcp
   ```

   [Clients](clients.md) has Claude Desktop, Codex, Cursor, Gemini CLI, opencode, Zed and WSL.

4. Ask your client something about the group ("what's open in httpbis?"). The server sends the
   client its own usage guidance, so there's nothing else to configure.

To add more groups, gather them the same way or ask the assistant: a stdio server lets the client
start gathers itself.

## Next steps

- [Gathering](gathering.md): other kinds of corpus, refreshing, scheduling.
- [Clients](clients.md): environment variables and WSL.
- `ietf-llm --install-skills` installs the bundled IETF skills into the agent tools it finds.
- [Troubleshooting](troubleshooting.md).

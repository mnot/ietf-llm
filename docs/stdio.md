# Quick start: your own machine

**For:** one person who wants an MCP client on their own machine to answer questions about IETF
groups. **You end up with:** a client that reads a gathered copy of a group's record, stored on
local disk. It needs Python 3.10 or later.

1. Install with [pipx](https://pipx.pypa.io/stable/). For an on-device embedding model:

   ```bash
   pipx install 'ietf-llm[local-embeddings]'
   ```

   Without torch on the machine (an Intel Mac on Python 3.13, say), install the plain package
   instead, and use a [remote endpoint](embeddings.md#use-a-remote-endpoint):

   ```bash
   pipx install ietf-llm
   ```

2. For a remote endpoint, export its settings in the shell you gather from. Skip this for on-device
   embeddings.

   ```bash
   export IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5 IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1 IETF_LLM_EMBED_TOKEN=...
   ```

3. Gather a group. Use any Working Group or Research Group shortname.

   ```bash
   ietf-llm httpbis
   ```

   A first gather takes a few minutes. It starts from a prebuilt snapshot where one exists
   ([seed store](seed-store.md)) and also installs the RFC-series data the RFC tools read (a download
   of about 285 MB the first time).

4. Register the server with your client. For Claude Code, with on-device embeddings:

   ```bash
   claude mcp add ietf-llm -- ietf-llm-mcp
   ```

   With a remote endpoint, the server needs the same three settings, and a client doesn't inherit
   your shell's exports. Pass them through the client (`-e NAME=value` for Claude Code, or an `env`
   block in a JSON config, as in [Clients](clients.md#environment-variables)). The token then sits in
   plain text in the client's config file.

   [Clients](clients.md) has Claude Desktop, Codex, Cursor, Gemini CLI, opencode, Zed and WSL.

5. Ask your client something about the group ("what's open in httpbis?"). The server sends the
   client its own usage guidance, so there's nothing else to configure.

To add more groups, gather them the same way or ask the assistant: a stdio server lets the client
start gathers itself. A bucket instead of local disk is [one more step](cloud.md#from-a-stdio-client).

## Next steps

- [Gathering](gathering.md): other kinds of corpus, refreshing, scheduling.
- [Clients](clients.md): environment variables and WSL.
- `ietf-llm --install-skills` installs the bundled IETF skills into the agent tools it finds.
- [Troubleshooting](troubleshooting.md).

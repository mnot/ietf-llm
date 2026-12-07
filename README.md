# ietf-llm

Maintain a local, queryable corpus of an [IETF](https://www.ietf.org/) effort's public record -- a
Working Group, an [IRTF](https://irtf.org/) Research Group, a mailing list, or a set of drafts -- for
use with LLM-based tools. It gathers the charter, drafts, RFCs, meeting agendas, minutes, slides,
transcripts, attendance, mailing list archives, and GitHub issues and pull requests, and serves them
to an MCP client such as Claude Code or Claude Desktop.

A working group's history is spread across mailing list archives, the Datatracker, GitHub and meeting
materials. Gathered into one corpus, an LLM can help you:

- **Get up to date** with what's open, what was recently decided, and where a debate stands.
- **Summarise the arguments** already made on an issue: every distinct position, who holds it, and how
  the chairs ruled.
- **Formulate a proposal** by surfacing the objections raised against similar ideas before.
- **Fact-check assertions** about what's happened, against the list traffic and chair statements.

The server's tools cover orientation (what's gathered, who's active, what's open), chartered groups
and RFC text across the whole series, discussion search, issues, pull requests and draft text,
meetings and minutes, and norms for reading the record and contributing to it. The full list is served
to the client with the server's
[instructions](https://github.com/mnot/ietf-llm/blob/main/ietf_llm/data/mcp-instructions.md).

## Quick start

1. Install with [pipx](https://pipx.pypa.io/stable/):

   ```bash
   pipx install 'ietf-llm[local-embeddings]'
   ```

2. Gather a group (any Working Group or Research Group shortname works):

   ```bash
   ietf-llm httpbis
   ```

3. Register the MCP server with your client. For Claude Code:

   ```bash
   claude mcp add ietf-llm -- ietf-llm-mcp
   ```

4. Ask your client about the group.

Other clients, a shared server, and a hosted deployment are covered in the
[documentation](https://github.com/mnot/ietf-llm/blob/main/docs/README.md), which asks how clients
connect (stdio or HTTP), where embeddings come from (on-device or remote) and where data lives (local
disk or a bucket), then sends you to the page for your answer.

> **Gathering reaches the network.** To make a first gather fast, `ietf-llm` pulls a prebuilt snapshot
> of covered corpora from the public
> [seed store](https://github.com/mnot/ietf-llm/blob/main/docs/seed-store.md) at `seed-store.mnot.net`
> and fetches only what changed since. `ietf-llm <corpus> --no-seed` turns that off, and an
> unreachable or unlisted corpus gathers from scratch.

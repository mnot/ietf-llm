# Changes

What might catch you out when you upgrade: removed features, changed behaviour, and anything you need
to do. It isn't a list of every change; each release's
[GitHub release notes](https://github.com/mnot/ietf-llm/releases) have that.

## Unreleased

- **Ten MCP tool names are gone, and `meetings` is new.** If you name tools in a permission
  allowlist, a script or a prompt, update it:

  | Was | Now |
  |---|---|
  | `list_meetings`, `read_minutes` | `meetings`, with a `meeting` code to read its minutes |
  | `get_chunks_batch` | `get_chunk_text(requests=[...])` |
  | `find_replies` | `get_chunk_text(..., replies=True)` |
  | `list_labels` | `read_digest(kind="labels")` |
  | `group_timeline(year=...)` | `get_group_info(timeline=...)`, a year or `"all"` |
  | `find_message_citations(file=...)` | `find_citations(target=...)` |
  | `suggest_github_repos` | `ietf-llm --discover-github NAME` on the command line |
  | `draft_authors` | `get_draft(name, section="authors")` |
  | `search_groups` | `find_efforts`, which now takes `area`, `state` and `kind` |

- **`find_citations`'s `draft_name` argument is now `target`.**

## v0.22.0

- **Caches from before v0.20 need a re-gather.** Upgrades are now supported from v0.20 onwards. A
  cache written by an older release won't read correctly until you gather it again.
- **Your next gather of each corpus rebuilds its search index**, because the index format has
  changed. Only minutes files are embedded again, so it shouldn't take long.
- **Flags on a corpus run now apply to that run only.** This covers `--no-embed`, `--embed-model`,
  `--summarize` and `--seed` / `--no-seed`. Before, `ietf-llm httpbis --no-embed` quietly turned
  embedding off for *every* corpus. `--init` still saves these flags, and a run whose flag differs
  from the saved value tells you so. To change a saved setting, use `ietf-llm config set`.
- **Settings are now read the same way everywhere.** A switch takes `1/true/yes/on` or
  `0/false/no/off`. An invalid value is ignored with a warning, where before it might be
  half-honoured. If something you'd set seems to have stopped working, `ietf-llm config show` will
  tell you what's in force and which values it ignored.
- **`ietf-llm list` and `ietf-llm status` are now commands**, as are `gather`, `refresh`, `init`,
  `search`, `config` and others. To gather the concluded `list` or `status` WG, use
  `ietf-llm gather list` or `ietf-llm gather status`. The flag forms (`ietf-llm httpbis`, `--all`,
  `--init`) work as before.
- **`ietf-llm-export` (the NotebookLM export) is gone**, and nothing replaces it. Your gathered files
  are still under `~/.cache/ietf-llm/<name>/files/`. If you ever used `--create`, delete
  `~/.config/ietf-llm/<name>/token.json`, because it holds a Google refresh token.
- **Gather no longer writes the `files/raw/` mail and GitHub text dumps, and deletes any it finds.**
  Nothing read them by default; if you grep them yourself, copy them elsewhere before you gather.
  `--no-raw`, `--github-label` and `--exclude-github-label` are accepted and ignored for one
  release, then they go.

If you run the HTTP server or the cloud backend:

- **`IETF_LLM_MCP_STATELESS` is gone.** The HTTP transport is always stateless now. `ietf-llm-mcp`
  also refuses arguments it doesn't recognise, where before it ignored them and started anyway.
- **`IETF_LLM_STORE_URL=s3://…` on its own now selects the cloud backend.** Every entry point,
  including the stdio server, refuses to start on conflicting settings.
- **`--all` now removes corpora that a failed first gather left behind**: stored versions with no
  pointer, where the newest version and the lease are both more than a day old. It never touches a
  corpus that has a pointer or a live lease.

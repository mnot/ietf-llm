# Changes

What's changed between releases that you'll notice as a user. The full list of changes for each
release is in its [GitHub release notes](https://github.com/mnot/ietf-llm/releases).

## v0.22.0

### Before you upgrade

- **Caches from before v0.20 need a re-gather.** Upgrades are now supported from v0.20 onwards. A
  cache written by an older release won't read correctly until you gather it again.
- **Flags on a corpus run now apply to that run only.** This covers `--no-embed`, `--embed-model`,
  `--summarize` and `--seed` / `--no-seed`. Before, `ietf-llm httpbis --no-embed` quietly turned
  embedding off for *every* corpus. `--init` still saves these flags, and a run whose flag differs
  from the saved value tells you so. To change a saved setting, use `ietf-llm config set`.
- **Settings are now read the same way everywhere.** A switch takes `1/true/yes/on` or
  `0/false/no/off`. An invalid value is ignored with a warning, where before it might be
  half-honoured. If something you'd set seems to have stopped working, `ietf-llm config show` will
  tell you what's in force and which values it ignored.
- **`ietf-llm-export` (the NotebookLM export) is gone**, and nothing replaces it. Your gathered files
  are still under `~/.cache/ietf-llm/<name>/files/`. If you ever used `--create`, delete
  `~/.config/ietf-llm/<name>/token.json`, because it holds a Google refresh token.
- **Gather no longer writes the `files/raw/` mail and GitHub text dumps.** Nothing read them by
  default, so you can delete any that are left over. `--no-raw`, `--github-label` and
  `--exclude-github-label` are accepted and ignored for one release, then they go.
- **Your next gather of each corpus rebuilds its search index**, because the index format has
  changed. Only minutes files are embedded again, so it shouldn't take long. Mail thread headers
  also gain links to related threads (see below), which appear after that gather.
- **`IETF_LLM_MCP_STATELESS` is gone.** The HTTP transport is always stateless now. `ietf-llm-mcp`
  also refuses arguments it doesn't recognise, where before it ignored them and started anyway.

### New commands

`ietf-llm` now has subcommands: `gather NAME...`, `refresh`, `list`, `init`, `search`,
`skills install` and `completion SHELL`. The flag forms you already use (`ietf-llm httpbis`, `--all`,
`--init`) still work. `gather` takes several corpora at once, and one failing doesn't stop the rest.
The concluded `list` and `status` WGs collide with subcommand names, so reach them with
`ietf-llm gather list` and `ietf-llm gather status`.

Also new:

- **`ietf-llm config show|set|unset`** lists every `IETF_LLM_` setting, its value and where that
  value came from. It also edits the global config.
- **`ietf-llm status` and `ietf-llm versions NAME`** show what's in the store, which gather locks are
  held, and when the last `--all` sweep ran.
- **`ietf-llm doctor`** checks a cloud deployment before its first gather: credentials, conditional
  writes, permissions and scratch space. Add `--embed` to check the embedding model too.
- **`ietf-llm rollback`, `unlock` and `rm`** handle cloud recovery jobs that used to mean editing the
  bucket by hand.

### New in the tools

- **`person_attendance(person)`** answers which IETF plenaries someone was recorded at and which
  meetings they registered for. It reads a mirror that a command-line gather or `ietf-llm --init`
  keeps up to date; until that mirror exists, a local server asks Datatracker directly. Plenary
  records start at IETF 108, so the absence of a record tells you nothing about earlier meetings.
- **`read_file_section(..., author=…)`** returns only one sender's messages from a thread, issue or
  pull request, in full.
- **Threads link to each other.** A mail thread's header now says which earlier thread its first
  message cites ("Opens by citing") and which later threads open by citing it ("Opened by citing
  this"), so a thread that split off from another is one hop away. `find_message_citations` shows
  the same links.
- **Minutes and transcript search hits carry a URL you can cite.** A minutes hit links to its
  Datatracker materials page. A transcript hit links to its ietfminutes.org page, at the timestamp
  or paragraph where it starts. `get_by_url` accepts both kinds of link.

### Running the HTTP server or the cloud backend

- **There's a container image: `ghcr.io/mnot/ietf-llm:<version>`**, published with each release. It
  has no torch, runs as a non-root user and includes a health check. The docs now have a deployment
  recipe, plus a systemd recipe for running on a single host.
- **`IETF_LLM_STORE_URL=s3://…` on its own now selects the cloud backend.** Every entry point,
  including the stdio server, refuses to start on conflicting settings.
- **`/metrics` and `/health` now report the last `--all` sweep**, so you can tell a stopped job from
  corpora that were retired on purpose.
- **`--all` now removes corpora that a failed first gather left behind**: stored versions with no
  pointer, where the newest version and the lease are both more than a day old. It never touches a
  corpus that has a pointer or a live lease.
- **The cloud backend needs an S3-compatible store that enforces conditional writes**
  (`If-None-Match: *` and `If-Match` on `PutObject`). Run `ietf-llm doctor` to check yours.

The [documentation](docs/README.md) has also been reorganised by task.

# Reference

For tasks, start at the [docs index](README.md).

| Command | Job |
|---|---|
| `ietf-llm` | Gather, refresh and search corpora, set a machine up, and inspect the store |
| `ietf-llm-search` | The same as `ietf-llm search` |
| `ietf-llm-mcp` | The MCP server, over stdio or HTTP. It takes only `--help` and `--version`, and ignores other arguments with a warning; see [environment variables](#environment-variables) |

## ietf-llm

```bash
ietf-llm COMMAND [OPTIONS]
```

| Command | Job |
|---|---|
| `gather NAME...` | Gather each corpus in turn, with the same options. One failing doesn't stop the rest; the exit status is non-zero if any failed |
| `refresh` | Refresh every corpus the store knows about, with each one's saved flags. Takes `--used-within` and the gather options except `--clear-cache` and `--clear-config`. Exits non-zero if any corpus failed. On the cloud backend it also publishes the RFC, group and catalogue data, even with nothing to gather |
| `list` | List cached corpora with kind, status, last-gathered date and subject |
| `init` | Set a machine up without gathering: install the RFC-series, chartered-group and catalogue data (the RFC full text is about 285 MB) and sync the bundled skills. Takes `--seed`, `--no-seed`, `--embed`, `--no-embed`, `--embed-model`, `-q` and `-v` |
| `search NAME "QUERY"` | Semantic search over a gathered corpus, on stdout; see [below](#ietf-llm-search) |
| `skills install` | Install the bundled IETF skills into each supported agent tool found (Claude Code, Codex, Gemini CLI, opencode), overwriting existing copies |
| `completion SHELL` | Print a completion script (`bash`, `zsh` or `fish`) |
| `doctor` | Check the configuration, the bucket, the scratch or cache dir and the embedding model, each as pass, fail with the fix, or skip; non-zero exit on any failure. `--embed` also calls the embedding model, `--json` prints JSON |
| `status` | Show what the store holds for each corpus, and the fleet state; `--json` for scripts. See [Inspect the store](operating.md#inspect-the-store) |
| `versions NAME` | List a corpus's stored versions; `--json` for scripts |
| `rollback NAME` | Make an earlier stored version current. Takes `--to VERSION` and `--force`. See [Recover](operating.md#recover) |
| `unlock NAME` | Release a gather lease whose holder died, and its gather slot. Asks first; `--yes` for scripts |
| `rm NAME` | Delete everything the cloud store holds for a corpus. Asks first; `--yes` for scripts |
| `config show` | List every setting with its value and where it comes from (environment, `config.json` or default), secrets hidden; `--json` for scripts |
| `config set KEY VALUE`, `config unset KEY` | Save or remove a [global setting](#environment-variables) in `config.json`; the environment still wins |

```bash
ietf-llm gather httpbis tls --force
ietf-llm refresh --used-within 30
```

Options may come before or after a command's name, but they must be ones that command takes;
`gather` also takes them between names. `ietf-llm COMMAND --help` lists a command's options.

`NAME` is a Working Group, Research Group, editorial group or BoF shortname (`httpbis`), a mailing
list archived at mailarchive.ietf.org (`last-call`), or a label for a custom corpus (an `x-` prefix
skips the group lookup). Sources and scope flags are saved per corpus, so a later
`ietf-llm gather NAME` reuses them.

### The flag form

The flags that came before the commands still work:

| Flag form | Command |
|---|---|
| `ietf-llm NAME` | `ietf-llm gather NAME` |
| `ietf-llm --all` | `ietf-llm refresh` |
| `ietf-llm --list` | `ietf-llm list` |
| `ietf-llm --init` | `ietf-llm init` |
| `ietf-llm --install-skills` | `ietf-llm skills install` |
| `ietf-llm --completion SHELL` | `ietf-llm completion SHELL` |

A first argument that names a command runs it; any other is a corpus. So a corpus named like a
command (`list` is a concluded working group, `status` a concluded BoF) needs `ietf-llm gather list`,
or `ietf-llm --discover-github -- list`.

### Sources

| Option | Meaning |
|---|---|
| `--github OWNER/REPO` | A GitHub repository whose issues and pull requests to include. A group's active draft repositories are found automatically; this overrides or extends them. Repeatable |
| `--draft DRAFT-NAME` | An extra Internet-Draft; the version suffix is dropped and every revision is gathered. Repeatable |
| `--mailing-list LIST` | An extra list, as `rswg` or `rswg@rfc-editor.org`. A group's own list is found automatically. Repeatable |
| `--new-drafts` | Subscribe to new Internet-Drafts: every `-00` submitted within `--months`. The name is a label |
| `--author PERSON` | Every draft this person authored: an email (recommended), a Datatracker person id, or an exact full name. The name is a label |
| `--add-mentioned-drafts` | Also add drafts that the corpus's threads and issues mention; once added, a draft stays |
| `--include-related-drafts` | Also gather active `draft-<author>-<wg>-<topic>` drafts the group follows but hasn't adopted. Can be large |
| `--rfcs` | Also download the group's published RFCs into the corpus. The RFC tools already cover the whole series |

### Scope, index and disk

The embedding, summary and seeding flags apply to this run only. `config set` (or `init`, for the
embedding and seeding flags) makes them the default for every corpus; see
[Embeddings](embeddings.md#where-the-setting-lives).

| Option | Meaning |
|---|---|
| `--months N` | Months of mailing list, meeting and new-draft history (default 12). `0` is all history and requires `--force` |
| `--force` | Gather even within the freshness window: 6 hours (see `IETF_LLM_GATHER_MIN_INTERVAL`), or 30 minutes after a gather that hit an upstream outage, doubling for each such gather in a row |
| `--embed-model MODEL` | Embedding model id: the on-device default, or `openai-embed/<model>` |
| `--no-embed`, `--embed` | Skip, or restore, the search index |
| `--rebuild-embeddings` | Drop and re-embed everything rather than updating |
| `--summarize`, `--summarize-model MODEL` | Add one-line summaries to the digests, with this model |
| `--no-seed`, `--seed` | Turn [seeding](seed-store.md) off or on |
| `--refresh-base` | Re-pull the seed snapshot even when a local copy exists |
| `--no-raw`, `--github-label`, `--exclude-github-label` | No effect; accepted for one release. Gathers no longer write the `raw/` text dumps, the only thing the label flags filtered, and the next gather of a corpus deletes its old `files/raw/` directory |
| `--no-pdf` | Delete slide PDFs after extracting their text. On automatically for MCP gathers and the cloud backend |

### Sweeps, housekeeping and information

| Option | Meaning |
|---|---|
| `--used-within DAYS` | With `refresh`, only corpora read through the MCP tools in the last `DAYS` days. A corpus never read counts from its first gather. Refused with `IETF_LLM_RECORD_ACCESS=off`; skips nothing, with a warning, if no corpus has a recorded read |
| `--clear-cache` | Wipe a corpus's gathered files, index and cached mail, and (cloud) the stored copies, then re-download. Mail older than `--months` can't be fetched again |
| `--clear-config` | Clear a corpus's saved flags, and the creation and last-read times `--used-within` counts from |
| `--discover-github NAME` | Print the GitHub repositories recommended for a group, and the matching `--github` flags. Writes nothing. It has no command form: `ietf-llm --discover-github NAME` |
| `-q`, `--quiet` / `-v`, `--verbose` | Only errors / detailed progress |
| `--version` | Print the version |

## ietf-llm search

```bash
ietf-llm search [OPTIONS] NAME "QUERY"
```

`ietf-llm-search` takes the same arguments.

| Option | Meaning |
|---|---|
| `-k`, `--top N` | Hits to return (default 10) |
| `--format text\|tsv` | Output format (default `text`) |
| `--file GLOB` | Only files whose path matches a glob, such as `'threads/*'` |
| `--since DATE`, `--until DATE` | Only chunks dated on or after, or on or before, an ISO date. Undated chunks, such as drafts, are excluded |
| `-q`, `--quiet` | Suppress status messages |

## Shell completion

Add one line to your shell's rc file. It completes commands, flags and cached corpus names.

```bash
eval "$(ietf-llm completion zsh)"
```

For bash use `bash` in place of `zsh`, in `~/.bashrc`. For fish, in `~/.config/fish/config.fish`:

```fish
ietf-llm completion fish | source
```

## Environment variables

Switches take `1`, `true`, `yes` or `on`, and `0`, `false`, `no` or `off`, in any case. An empty
value counts as unset, except for `IETF_LLM_SEED_URL`. A switch or global setting with a value it
can't take is also treated as unset, with a warning.

The embedding, summariser and seed settings, and the cloud store settings other than the endpoint,
can also go in `~/.config/ietf-llm/config.json`, under the lower-case name without the prefix
(`embed_model`, `no_embed`, `summarize`, `summarize_model`, `seed_enabled`, `seed_url`,
`store_backend`, `store_url`, `scratch_dir`, `resolve_ttl`, `retain_versions`,
`gather_max_inflight`, `gather_stall_s`), where a number can be a JSON number or a string.
The environment wins.

### MCP server

<!-- env-table "MCP server": generated by `make env-docs`; edit ietf_llm/config/registry.py -->

| Variable | Default | Meaning |
|---|---|---|
| `IETF_LLM_MCP_TRANSPORT` | `stdio` | `http` (or `streamable-http`) serves over HTTP |
| `IETF_LLM_MCP_HOST` | `127.0.0.1` | Bind address. Widen only behind an authenticating proxy |
| `IETF_LLM_MCP_PORT` | `8000` | Bind port |
| `IETF_LLM_MCP_ALLOWED_HOSTS` | unset | Comma-separated `Host` allow-list (`host`, `host:port` or `host:*`); setting it turns on DNS-rebinding protection and rejects others with `421`. `loopback` stands for `localhost`, `127.0.0.1` and `[::1]` at the bound port |
| `IETF_LLM_MCP_ALLOWED_ORIGINS` | none; `http://` loopback origins if the hosts list `loopback` | Comma-separated `Origin` allow-list, replacing the default; applies only with `IETF_LLM_MCP_ALLOWED_HOSTS`. Others get `403`; a request with no `Origin` passes |
| `IETF_LLM_ENABLE_GATHER` | on for stdio, off for HTTP and whenever `IETF_LLM_INDEX_IMMUTABLE` is set | Register the gather tools and the live Datatracker lookups (`meeting_schedule`, `draft_status`, `review_record`, `posted_drafts`, and `person_attendance`'s live answer), and `diff_draft`, which fetches draft revisions from the IETF archive |
| `IETF_LLM_TOOL_TIMEOUT` | `120` | Per-call deadline in seconds; `0` disables |
| `IETF_LLM_GATHER_MAX_WAIT` | `10` | Seconds `start_gather` and `gather_status` block; `0` never blocks |
| `IETF_LLM_SCAN_CONCURRENCY` | `4` | Concurrent `grep_corpus` and code-mode `execute` runs |
| `IETF_LLM_CODE_MODE` | off | Experimental code mode (needs the `codemode` extra): `on` or `hybrid` registers `search` and `execute` alongside core direct tools and moves secondary tools behind `execute`; `pure` exposes only `search`, `execute`, the norms tools and (when gather is on) the gather tools |
| `IETF_LLM_LIVE_TTL` | `300` | Seconds a live Datatracker lookup is cached |
| `IETF_LLM_ROUTING_MIN_SCORE` | `0.30` | Confidence floor for `which_corpus`; recalibrate after changing the embedding model with `scripts/calibrate_routing.py` (from a repository checkout; `scripts/` isn't in the package) |
| `IETF_LLM_GROUPS_MIN_SCORE` | `0.62` | Similarity floor for charter matches in `find_efforts` |
| `IETF_LLM_RECORD_ACCESS` | on | `off` stops recording which corpora are read (what `--used-within` uses) |
| `IETF_LLM_LOG_FORMAT` | `text` | `json` for one structured record per line |
| `IETF_LLM_LOG_LEVEL` | `status` on HTTP, `quiet` on stdio | `quiet` (or `0`), `status` (or `1`), or `verbose` (or `2` or `progress`) |
| `IETF_LLM_DEBUG_LOG` | off | Per-request timing in `_debug/` under the cache, and a `get_session_log` tool on stdio. On HTTP only the file is written, unredacted |

<!-- /env-table -->

### Locations and storage

<!-- env-table "Locations and storage": generated by `make env-docs`; edit ietf_llm/config/registry.py -->

| Variable | Default | Meaning |
|---|---|---|
| `IETF_LLM_CACHE_DIR` | `~/.cache/ietf-llm` | Corpus root |
| `IETF_LLM_CONFIG_DIR` | `~/.config/ietf-llm` | Config root |
| `IETF_LLM_INDEX_DIR` | the cache root | Where each corpus's `embeddings.db` lives |
| `IETF_LLM_INDEX_IMMUTABLE` | off | Open indexes in SQLite immutable mode, for a read-only mount. Not with a gather writing them |
| `IETF_LLM_STORE_BACKEND` | `cloud` if a store URL is set, else `local` | `local` or `cloud`. Startup refuses `cloud` without a store URL, and `local` with one, except that `local` in the environment overrides a `store_url` in `config.json`, with a warning |
| `IETF_LLM_STORE_URL` | unset | `s3://bucket/prefix`; setting it selects `cloud` |
| `IETF_LLM_STORE_ENDPOINT_URL` | AWS | Endpoint for a non-AWS S3-compatible service. Environment only |
| `IETF_LLM_SCRATCH_DIR` | `<cache dir>/.scratch` | Where `cloud` materialises published versions. Must be writable, on a local filesystem that supports `flock` |
| `IETF_LLM_RESOLVE_TTL` | `10` | Seconds a replica caches the current-version lookup and corpus list; `0` disables |
| `IETF_LLM_RETAIN_VERSIONS` | `2` | Published versions kept after a publish (minimum 1) |
| `IETF_LLM_S3_CONCURRENCY` | `16` | Parallel object operations |

<!-- /env-table -->

Credentials come from the standard AWS chain (`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or an
instance role).

### Embeddings

<!-- env-table "Embeddings": generated by `make env-docs`; edit ietf_llm/config/registry.py -->

| Variable | Default | Meaning |
|---|---|---|
| `IETF_LLM_EMBED_MODEL` | `sentence-transformers/BAAI/bge-small-en-v1.5` | Model id; `openai-embed/<model>` selects a remote endpoint |
| `IETF_LLM_NO_EMBED` | off | Skip building the search index |
| `IETF_LLM_EMBED_DEVICE` | `cpu`, or `cuda` if present | `cpu`, `mps` or `cuda` for the on-device model |
| `IETF_LLM_QUERY_PREFIX` | on | Prepend the bge query instruction to search queries |
| `IETF_LLM_QUERY_MODEL` | unset | Model to embed queries with for an index built by another, once checked against it |
| `IETF_LLM_EMBED_BASE_URL` | unset | Remote endpoint base URL, such as `https://host/v1` |
| `IETF_LLM_EMBED_TOKEN` | unset | Bearer token for it. Environment only |
| `IETF_LLM_EMBED_HEADERS` | unset | Extra request headers, as a JSON object |
| `IETF_LLM_EMBED_BATCH` | `96` | Inputs per request |
| `IETF_LLM_EMBED_TIMEOUT` | `10` | Per-request timeout, seconds |
| `IETF_LLM_EMBED_RETRIES` | `3` | Retries on `429` or `5xx` while gathering |
| `IETF_LLM_EMBED_QUERY_RETRIES` | `1` | Retries for the single embed behind a search |
| `IETF_LLM_EMBED_CONCURRENCY` | `8` | Files embedded in parallel during a gather (remote only) |

<!-- /env-table -->

### Summaries

<!-- env-table "Summaries": generated by `make env-docs`; edit ietf_llm/config/registry.py -->

| Variable | Default | Meaning |
|---|---|---|
| `IETF_LLM_SUMMARIZE` | off | Same as `--summarize` |
| `IETF_LLM_SUMMARIZE_MODEL` | the `llm` default | Model id; `openai-summarize/<model>` selects a chat-completions endpoint |
| `IETF_LLM_SUMMARIZE_BASE_URL` | unset | Endpoint base URL |
| `IETF_LLM_SUMMARIZE_TOKEN` | unset | Bearer token. Environment only |
| `IETF_LLM_SUMMARIZE_HEADERS` | unset | Extra request headers, as a JSON object |
| `IETF_LLM_SUMMARIZE_TIMEOUT` | `30` | Per-request timeout, seconds |
| `IETF_LLM_SUMMARIZE_RETRIES` | `3` | Retries on `429` or `5xx` |

<!-- /env-table -->

### Gathering

<!-- env-table "Gathering": generated by `make env-docs`; edit ietf_llm/config/registry.py -->

| Variable | Default | Meaning |
|---|---|---|
| `IETF_LLM_GATHER_MIN_INTERVAL` | `6` | Hours within which a corpus counts as fresh and isn't re-gathered; `0` disables. After a gather that hit an upstream outage, 0.5, doubling per such gather in a row up to this |
| `IETF_LLM_GATHER_MAX_INFLIGHT` | `3` | Gathers at once, per host and (cloud) across the fleet |
| `IETF_LLM_GATHER_STALL_S` | `21600` on cloud, off locally | Seconds a running gather may make no progress before it's stopped and marked failed; `0` disables |
| `IETF_LLM_GATHER_QUEUE_MAX` | `16` | Queued plus running in-session gathers per host before `start_gather` is refused |
| `IETF_LLM_GATHER_NICE` | `10` | Scheduling-priority increment for in-session gather processes; `0` disables |
| `IETF_LLM_HTTP_MAX_PER_HOST` | `6` | Concurrent gather requests per upstream host |
| `IETF_LLM_HTTP_MAX_DATATRACKER` | `2` | Concurrent gather requests to the Datatracker |
| `IETF_LLM_SEED_ENABLED` | on | Seeding on or off |
| `IETF_LLM_SEED_URL` | `https://seed-store.mnot.net/` | Seed store base URL; `off`, `none` or empty (unlike other settings) disables |
| `IETF_LLM_SEED_STALE_DAYS` | `60` | Days behind the snapshot before a gather re-seeds |
| `IETF_LLM_SYSTEM_TRUST_STORE` | on | `off` verifies TLS against bundled certificates instead of the OS store, for an image without `ca-certificates` |

<!-- /env-table -->

### Other

`GITHUB_TOKEN` (a read-only token lifts GitHub's anonymous limit of 60 requests an hour),
`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` (a PEM for a TLS-inspecting proxy's root) and `NO_COLOR` are
read too. `IETF_LLM_GATHER_INPROCESS` (tests) and `IETF_LLM_RFC_MIRROR` (where
`scripts/publish_seeds.py` keeps its RFC text mirror) aren't for deployments.

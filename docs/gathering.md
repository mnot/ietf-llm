# Gathering a corpus

**This document is for:** gathering a corpus of IETF materials into the local cache, the first step
for every workflow. Back to the [docs index](README.md).

Every flag is in the [reference](reference.md); [shell completion](shell-completion.md) completes
commands and cached corpus names.

## The basics

Install the package (`pipx install 'ietf-llm[local-embeddings]'`; see
[Running the MCP server locally](mcp-local.md)), then gather a group:

```bash
ietf-llm netconf
```

Everything lands in `~/.cache/ietf-llm/<name>/`.

An MCP client can also gather, with the `start_gather` and `gather_status` tools. A local
[stdio server](mcp-local.md) has them on by default; the shared [HTTP server](mcp-server.md) does
not.

Gathering also builds a **semantic-search index**, by default with the on-device
[`BAAI/bge-small-en-v1.5`](https://huggingface.co/BAAI/bge-small-en-v1.5) model (the
`local-embeddings` extra). The weights download once; after that, searching works offline. To use a
remote endpoint instead, see [Model backends](models.md). `--no-embed` skips the index entirely,
which suits a corpus you only read or search with `grep_corpus`; it is remembered globally, and
`--embed` undoes it.

**Later runs.** The flags you pass are saved in `~/.config/ietf-llm/`, so a refresh is just
`ietf-llm <name>`. Extra flags add to the saved set, and `--clear-config` starts over. The embedding
and summariser settings are the exception: they apply to every corpus (see the
[global model settings](models.md#global-settings)).

**GitHub rate limits.** Set `GITHUB_TOKEN` in the environment if you hit the anonymous
60-requests/hour limit. A read-only token is enough.

## The RFC series, which no gather brings

The RFC tools (`search_rfc_index`, `search_rfc_text`, `get_rfc_info`, `get_rfc_section`, and
`grep_corpus` on `rfcs`) cover every published RFC and belong to no corpus. Their data arrives as
housekeeping after any gather run from the command line (not one started by the assistant through `start_gather`): the RFC metadata mirror, the effort catalog, and the full text of the
series from the [seed store](seed-store.md).

A machine that only reads never gathers, so it never gets that data. `--init` does the housekeeping
on its own and exits:

```bash
ietf-llm --init
```

It downloads about 285 MB (about 650 MB on disk once installed), gathers nothing, is safe to
re-run, and needs a writable cache. If it reports the full text as `NOT installed`, it gives the
reason (seeding is off, no seed store is configured, the store is unreachable, or a TLS certificate
can't be verified). `--init --seed` re-enables seeding first, if an earlier `--no-seed` turned it
off.

On the cloud backend the refreshed data is published to the bucket under `fleet/singletons/`, and
replicas serve it from there; they need no `--init` of their own, and one that has not had it
published reports the RFC, group and catalog tools as "not available". A scheduled `ietf-llm --all`
publishes it (the metadata, group and catalog mirrors at most once a day fleet-wide; the full text
only when the seed store's build is newer than the published one by more than the staleness margin,
which is a bandwidth guard), so a new deployment gets it from its first run without
a manual `--init`; that holds even when the run has no corpus to gather (an empty store, which still
exits non-zero, or `--used-within` finding nothing). `--init` remains the way to do it immediately,
and the only way to fetch the whole group-charter backlog in one run. The in-session `start_gather`
does not run housekeeping ([storage.md](storage.md#rfc-group-and-catalog-data)).
The install lands in the host's scratch before it is published, so a write host needs room for
the 650 MB index. Only one host downloads it at a time: the others see the lease is held and skip
the download.

## Identifying what to gather

The name is classified automatically:

| Command | Corpus |
|---|---|
| `ietf-llm httpbis` | a WG / RG / editorial WG / BoF: charter, drafts, meetings, ballots, list |
| `ietf-llm last-call` | a standalone mailing list archived at mailarchive.ietf.org |
| `ietf-llm new-ids --new-drafts --months 1` | new Internet-Drafts in a rolling window |
| `ietf-llm mnot --author mnot@mnot.net` | every draft a person has authored |

A group's own mailing list and active GitHub repositories are discovered automatically. Add lists
with `--mailing-list` and repositories with `--github`. `--months` sets how much history to gather
(default 12). See the [reference](reference.md).

## Keeping a set of corpora fresh

`ietf-llm --all` re-gathers every corpus the store knows about. On the cloud backend
([storage.md](storage.md#the-cloud-backend)) each corpus is published as it finishes, and one that
another host is already gathering is skipped. A corpus that fails is logged and the sweep carries
on; the exit status is non-zero if any corpus failed or had an unusable name. `--clear-cache` and
`--clear-config` are refused with `--all`.

If Datatracker cannot be reached, a corpus that is due fails rather than being gathered as a custom
corpus, because the name may be a Working Group. One that is inside the freshness window is skipped
as usual, and a locally gathered custom corpus (persisted sources, no `group.md`) proceeds. On the
cloud backend the CLI decides before it fetches the workspace, so the last case fails there too.

`--used-within DAYS` limits the sweep to corpora read through the MCP tools in that many days, so a
daily cron job keeps active corpora fresh and lets the rest go stale:

```bash
ietf-llm --all --used-within 30
```

A corpus nobody has read counts from its first gather, so it is skipped once it is older than the
window, and the run lists what it skipped. Reads must be recorded for this: the option is refused
with `IETF_LLM_RECORD_ACCESS=off`.

On the cloud backend the RFC, group and catalog housekeeping runs at the end of every `--all`,
including one that exits early because there is nothing to gather. The local backend skips it in
that case, so `ietf-llm --all` on a machine with no corpora doesn't start a 285 MB download.

## Stopping a gather

Ctrl-C and SIGTERM stop `ietf-llm` the same way. The run unwinds, releases the corpus lease, the
fleet slot and any singleton lease it holds (the RFC full-text install takes one), marks the gather
`failed` in its status record and exits. A stopped gather publishes nothing further, so the previous
version stays current; the one exception is a stop that lands after the new version's pointer has
flipped but before the status record says `done`, which leaves that version published and the record
`failed`. Ctrl-C exits with status 130 and SIGTERM with 143 (128 plus the signal number), which is
what a shell or scheduler reports. On the local backend there are no leases to release, and the
handler behaves the same. A signal that was ignored when `ietf-llm` started, as SIGINT is for a
background job in a non-interactive shell, stays ignored.

SIGTERM is what `docker stop`, Kubernetes and most job schedulers send when a job reaches its
deadline or a deployment rolls. Downloads already in flight finish and queued ones are dropped;
the release is then a few requests to the bucket, so a runtime's grace period (10 seconds by default
for `docker stop`, 30 for a Kubernetes pod) is normally enough. While the cleanup runs:

- **A second Ctrl-C** ends the process at once with status 130, and whatever is still unreleased
  lapses. This applies after a first SIGTERM as well as after a first Ctrl-C.
- **A repeated SIGTERM** is ignored, with a line on stderr. Some wrappers (GNU `timeout`, a
  supervisor that signals the process and its group) send it twice a few milliseconds apart, and
  acting on the second would abandon the release the first asked for. The runtime's own SIGKILL
  after its grace period is what ends a cleanup that is stuck on an unresponsive bucket.

SIGKILL, power loss and the kernel's out-of-memory kill can't be caught, so they leave the leases to
lapse: after an hour on the cloud backend, when `gather_status` shows the gather as `interrupted`
([storage.md](storage.md#failures-and-recovery)).

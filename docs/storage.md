# Storage & locations

**This document is for:** relocating the cache, config and index onto faster or mounted volumes, or
running the replicated **cloud** backend. Back to the [docs index](README.md).

<!-- START doctoc generated TOC please keep comment here to allow auto update -->
<!-- DON'T EDIT THIS SECTION, INSTEAD RE-RUN doctoc TO UPDATE -->

- [Which backend do you need?](#which-backend-do-you-need)
- [Relocating the local cache](#relocating-the-local-cache)
  - [Considerations for the index](#considerations-for-the-index)
- [The cloud backend](#the-cloud-backend)
  - [Guarantees](#guarantees)
  - [Bucket layout](#bucket-layout)
  - [What you provision](#what-you-provision)
  - [Configuration](#configuration)
  - [Read-path access recording](#read-path-access-recording)
  - [Gather accelerator caches](#gather-accelerator-caches)
  - [Failures and recovery](#failures-and-recovery)

<!-- END doctoc generated TOC please keep comment here to allow auto update -->

## Which backend do you need?

- **local** (default): the CLI, or a single-box server. The live `<cache>/<corpus>` tree is the only
  version; no `IETF_LLM_STORE_*` configuration is needed.
- **cloud**: a replicated fleet (many serving containers; gather by cron and/or in-session MCP).
  Immutable, versioned content and a small coordination layer live in one S3-compatible bucket, so
  every replica sees the same published version with no shared filesystem.

Use local unless more than one box reads the same corpora.

## Relocating the local cache

By default the corpus lives in `~/.cache/ietf-llm/<name>/` (gathered files and `embeddings.db`) and
config in `~/.config/ietf-llm/`. Each can move:

| Variable | What | Default |
|---|---|---|
| `IETF_LLM_CACHE_DIR` | corpus root | `~/.cache/ietf-llm` |
| `IETF_LLM_CONFIG_DIR` | config root | `~/.config/ietf-llm` |
| `IETF_LLM_INDEX_DIR` | per-corpus `embeddings.db` files | the cache root |
| `IETF_LLM_INDEX_IMMUTABLE` | read the index in SQLite immutable mode | off |

Read-only consumers (the MCP server with gathering disabled, `ietf-llm-search`) need the cache to
exist and be readable; gather needs it writable.

### Considerations for the index

A busy server can put the index on tmpfs (`IETF_LLM_INDEX_DIR=/dev/shm/ietf-llm`) while the corpus
stays on a normal volume. The index is a SQLite database in WAL mode:

- **Local POSIX filesystem only.** Never NFS, SMB or an object-store FUSE mount; WAL and locking
  fail there (corruption, or "database is locked").
- **Writable, unless immutable.** A normal open creates `-wal` / `-shm` sidecars and fails on a
  read-only mount. For an index that nothing rewrites in place, set `IETF_LLM_INDEX_IMMUTABLE=1`;
  never while a gather rewrites it.

## The cloud backend

Set `IETF_LLM_STORE_BACKEND=cloud`. One bucket holds each corpus's versioned content (`files/` +
`embeddings.db`) and the control plane (version pointer, gather lease, status, per-WG config).

An in-session `start_gather` and the CLI (`ietf-llm <corpus>`, `--all`) run the same lifecycle: take
the corpus's lease and a fleet gather slot, seed a local workspace from the published version,
restore the accelerator caches, gather, publish a new version, persist the caches. A corpus with no
published version has nothing to seed from, so its first gather starts from the public
[seed store](seed-store.md) instead, when that covers it. The local cache on a cloud host is
scratch; only what is published reaches readers. Per-WG gather config is kept in the bucket, so
hosts need not share `IETF_LLM_CONFIG_DIR`; global config (`config.json`) stays file/env-bound on
each host.

### Guarantees

- **Atomic publish.** Content goes to a fresh prefix nothing references, and the pointer flips last.
  A reader sees the previous version or the new one whole (the previous one is retained for requests
  that resolved it just before a flip); an interrupted publish leaves it current. Replicas keep
  serving the published version throughout a gather and write no content, only the access marker.
- **One gatherer per corpus.** A gather holds the corpus's lease (1 hour TTL, renewed every 15
  minutes). At most `IETF_LLM_GATHER_MAX_INFLIGHT` gathers run across the fleet. The `ietf-llm` CLI
  releases the lease and its slot when it is stopped with Ctrl-C or SIGTERM; a process that is
  killed outright releases neither, and they lapse after the TTL. A second Ctrl-C while it
  releases ends it at once and leaves them to lapse; a repeated SIGTERM is ignored, so a wrapper
  that signals twice does not cost the release.
- **Fenced flip.** Publish flips the pointer only if the publisher still holds the lease and nobody
  has moved the pointer since it started; otherwise it publishes nothing.

### Bucket layout

```
corpora/<name>/pointer                    current version token   (compare-and-swap)
corpora/<name>/lease                      gather lease            (compare-and-swap)
corpora/<name>/status                     latest gather status
corpora/<name>/access                     last read time
corpora/<name>/config/<scope>             per-WG config
corpora/<name>/versions/<version>/...     immutable content + manifest.json
corpora/<name>/gather-cache/...           per-corpus gather caches
fleet/slots                               gather-slot semaphore   (compare-and-swap)
fleet/routing/ , fleet/gather-cache/      shared across corpora
fleet/singletons/<name>/pointer           current version of an RFC, group or catalog singleton
fleet/singletons/<name>/lease             that singleton's refresh lease
fleet/singletons/<name>/checked           when the singleton was last confirmed current
fleet/singletons/<name>/versions/<v>/...  immutable content + manifest.json
```

`<name>` is `_rfc` (RFC metadata), `_catalog` (the effort catalog), `_groups` (the chartered-group
mirror) or `rfcs` (the RFC full-text index). They are versioned and published exactly like a corpus
(same fenced flip, same retention), under `fleet/singletons/` so they never appear in
`list_corpora`. See [RFC, group and catalog data](#rfc-group-and-catalog-data).

### What you provision

- **A bucket with conditional writes** (`If-Match` / `If-None-Match`): AWS S3, Cloudflare R2 or
  MinIO, as `IETF_LLM_STORE_URL=s3://bucket/prefix`. The lease and pointer depend on conditional
  writes, so confirm your target supports them. A lost race is recognised as `412` or `409`. R2 has
  been checked with `scripts/r2_conditional_write_check.py` (create-only, compare-and-swap and
  concurrent writers, with `412` for each lost race); MinIO has not.
- **The `s3` extra** (`pipx install 'ietf-llm[s3]'`). For a non-AWS service set
  `IETF_LLM_STORE_ENDPOINT_URL`.
- **Credentials** from the standard AWS environment or instance-role chain.
- **IAM rights** on the prefix: `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` and
  `s3:AbortMultipartUpload` on `arn:aws:s3:::bucket/prefix/*`, plus `s3:ListBucket` and
  `s3:ListBucketMultipartUploads` on `arn:aws:s3:::bucket` (`s3:ListBucket` can be conditioned on
  `s3:prefix` = `prefix/*` if the role shares the bucket; grant the multipart listing on the bucket
  without assuming that condition applies to it). Without the two multipart actions a failed large
  upload cannot be aborted. R2 and MinIO need the equivalents.
  Without `s3:DeleteObject` publishes still succeed but every old version is kept; each publish
  then logs a `store: could not reap old versions of <corpus>` warning.
- **Scratch** in `IETF_LLM_SCRATCH_DIR`, where a replica materialises the versions it serves
  (superseded ones are reaped, as are staging directories a killed process left behind). Use a
  local filesystem (tmpfs, ext4, overlayfs): the cleanup relies on `flock` on directories, which
  NFS and EFS refuse, so there leaked staging directories are not removed and a warning is logged. Size it for about twice the combined size of the corpora a replica
  reads, since it briefly holds the old and new version of each; on tmpfs it is RAM. The RFC
  full-text index is about 650 MB on its own, so a replica that serves `search_rfc_text` needs
  about 1.3 GB more for it, and the first read of it (`search_rfc_text`, `get_rfc_section`,
  `grep_corpus` on `rfcs`) downloads the whole index. Concurrent first reads in one process share
  that one download; separate processes on one host each make their own. Objects stream between
  the bucket and disk (multipart for large ones), so the download and the publish need no heap
  proportional to the index. `get_rfc_info` does not trigger the download: it points at
  `get_rfc_section` from the version's manifest alone.
- **No object-expiry lifecycle rule.** Each publish deletes older versions after the flip (keeping
  the current one plus `IETF_LLM_RETAIN_VERSIONS - 1`) and any failed-publish orphans. Don't add an
  age-based expiry rule: it would delete the blobs of a current version that hasn't been
  re-gathered recently.
- **On AWS S3, add an `AbortIncompleteMultipartUpload` lifecycle rule** (for example after 2
  days). A large object (every `embeddings.db`, the RFC index) uploads in parts, and the parts of
  an upload that failed or whose process was killed are invisible to the listing the reaper uses,
  so nothing else removes them and AWS bills for them until they are aborted. The rule touches
  only uploads that never completed, never a stored object, so it does not conflict with the
  advice above. A failed upload is also aborted on the spot, best-effort, but only where the abort
  that failed was a transient error: a role without `s3:AbortMultipartUpload` is refused every
  time, and only the lifecycle rule clears those parts. How R2 and MinIO handle incomplete
  uploads has not been verified here.

### Configuration

| Variable | What | Required |
|---|---|---|
| `IETF_LLM_STORE_BACKEND` | `local` (default) or `cloud` | — |
| `IETF_LLM_STORE_URL` | `s3://bucket/prefix` | cloud |
| `IETF_LLM_STORE_ENDPOINT_URL` | endpoint for a non-AWS service; unset = AWS | non-AWS |
| `IETF_LLM_SCRATCH_DIR` | local dir to materialise versions into (default `<cache dir>/.scratch`, which must be writable; boot refuses otherwise) | — |
| `IETF_LLM_RESOLVE_TTL` | seconds a replica caches the current-version lookup, the corpus list and per-WG config; `0` disables (default `10`) | — |
| `IETF_LLM_RETAIN_VERSIONS` | published versions kept when reaping (default `2`, floor `1`) | — |
| `IETF_LLM_S3_CONCURRENCY` | parallel object operations and boto3 pool size (default `16`) | — |
| `IETF_LLM_GATHER_MAX_INFLIGHT` | gathers running at once, per host and fleet-wide (default `3`) | — |
| `IETF_LLM_GATHER_STALL_S` | upper bound, in seconds, on a running gather's silence before it is stopped; `0` disables (default `21600` on cloud, off locally) | — |
| `IETF_LLM_RECORD_ACCESS` | `off` stops recording read access (default on) | — |

The store settings other than the endpoint can also go in the global `config.json` (`store_backend`,
`store_url`, `scratch_dir`, `resolve_ttl`, `retain_versions`, `gather_max_inflight`, `gather_stall_s`); the
environment wins. The endpoint and credentials are environment-only.
The HTTP serve path validates all this at boot and refuses to start if `cloud` is under-configured
([mcp-server.md](mcp-server.md#boot-time-config-validation)).

A replica sees a new version, or a newly published corpus, within `IETF_LLM_RESOLVE_TTL` seconds of
a publish; `0` gives immediate visibility of new versions and corpora at the cost of a
control-plane read per request.

Listing the corpora costs one delimiter LIST of `corpora/` plus a GET of `pointer` for each corpus
the process hasn't yet seen with one, and again once an hour so a pointer removed by hand stops
being listed (that recheck doesn't depend on the TTL). A listing that returned only pointer keys
would have to page through every version blob, since S3 can't filter by key suffix and a version is
hundreds of objects. See [object-store operations per probe](mcp-server.md#health-and-metrics) for
what that costs on a metered bucket.

### Read-path access recording

`--all --used-within DAYS` (see [keeping a set fresh](gathering.md#keeping-a-set-of-corpora-fresh))
refreshes only corpora read recently. A reader records this at most once every six hours per
corpus per process: a `last-accessed` file in `<cache>/<corpus>/` locally, the
`corpora/<corpus>/access` key on cloud. A rejected write never fails a read.

If the serve fleet's role is read-only, either allow `s3:PutObject` on `…/corpora/*/access` or set
`IETF_LLM_RECORD_ACCESS=off` on the serve side; the filter then counts every corpus from its first gather, so each is skipped once it is older than the window.

### Gather accelerator caches

The bucket also holds the caches that stop a scale-to-zero host re-fetching from rate-limited
upstreams once its scratch is wiped: the datatracker ETag cache (a tar per corpus), the shared GitHub
and datatracker identity maps, and the cached mailing-list mail
(including mail archived from any UIDVALIDITY epoch the server has since replaced). A gather
restores them first and uploads them afterwards; nothing is configured, and `--clear-cache` deletes
the stored copies too.

A failed sync costs a cold rebuild, except for stored mailing-list mail
([below](#failures-and-recovery)). The RFC, group and catalog mirrors keep their ETag sidecars in
their published versions instead, so they need no separate cache.

### RFC, group and catalog data

`search_rfc_index`, `get_rfc_info`, `search_rfc_text`, `get_rfc_section`, `grep_corpus` on `rfcs`,
`get_group_info`, `search_groups`, `list_milestones`, `group_timeline` and `find_efforts` read four
fleet singletons. On the cloud backend a replica resolves each one through the store, like a
corpus, and its local cache directory is never consulted for them.

- **Who publishes.** Whoever runs `ietf-llm --init`, or the housekeeping at the end of any CLI
  gather (`ietf-llm <corpus>`, `--all`). On the cloud backend `--all` runs it even when it has
  nothing to gather (an empty store, which still exits 1, or `--used-within` finding nothing,
  which still exits 0), so a scheduled `--all` is enough to populate a new deployment. The
  in-session `start_gather` does not run housekeeping, so a deployment whose only writer is
  `start_gather` never publishes them: `ietf-llm --all` or `--init` on a write host is the expected
  publisher. Each refresh takes the
  singleton's lease, restores the published version into the host's workspace (so ETags and the
  incremental state survive a wiped host), runs the usual refresh, and publishes a new version only
  if a file's content changed.
- **Fleet-wide throttle.** The `checked` key records when the singleton was last confirmed current.
  A host whose scratch was wiped sees every file as new, so the usual mtime check would refresh on
  every run; the housekeeping reads `checked` instead and leaves a singleton alone inside its TTL
  (24 hours for `_rfc`, `_catalog` and `_groups`). `--init` skips the check for `_groups` and the
  RFC text only: it calls the `_rfc` and `_catalog` refreshes as a gather does, so inside the TTL
  it leaves them alone. The check is read again after the lease is taken, since another host may
  have refreshed in between. A refresh that finds nothing new only updates `checked`.
- **A failing upstream.** A refresh that confirms nothing (the fetch failed, or it changed no
  mtime) records `attempted` in `checked`, and no host tries again for an hour unless forced.
  The writers' own failure stamps are host-local and do not survive a wiped host.
- **The RFC full text takes its lease first.** The seed index is about 285 MB, and a host with
  wiped scratch has lost the host-local stamp that throttles the check, so `rfcs` takes its lease
  before the download and re-reads the published build once it holds it. A host that loses the race
  skips the download and returns; one that wins holds the lease, renewed, through the download and
  the publish. It releases the lease on a normal exit, on an error, on Ctrl-C and on SIGTERM (what a
  container runtime or job scheduler sends to stop a job; see
  [Stopping a gather](gathering.md#stopping-a-gather)). A host killed outright (SIGKILL, power loss,
  a second Ctrl-C during the release, or a runtime that stops waiting before the release finishes)
  leaves the lease to expire after one hour (`LEASE_TTL`), and other hosts skip the download until
  then.
- **Long refreshes.** The lease is renewed while a refresh runs. On cloud a forced `--init` fetches
  the whole group-charter backlog in one run (about 900 requests when there is no seed);
  housekeeping inside a gather fetches one batch per daily refresh.
- **What a version holds.** `_rfc`: `rfcs.json`, `refs.json`, `tags.json` and their ETag sidecars.
  The publisher's `text/` and `upstream/` trees are not uploaded. `_groups`: the `files/` tree plus
  the charter `embeddings.db`, without the host-local pacing stamps in `files/state/` and the
  per-refresh `last-gathered` stamp (neither makes a version). `files/state/index-pending` is
  published, so a host that restores a version with charters changed and no index built knows an
  index pass is owed. `rfcs`: the
  `embeddings.db` alone, published by `--init` once the seed install succeeds; its `checked`
  record carries the installed build.
- **Read path.** A read pins one version of each singleton it uses for the whole call, so a publish
  cannot mix two versions in one answer, and the scratch reaper keeps a pinned version, including one pinned by another process sharing the scratch dir (an `flock` on `<scratch>/<corpus>/.<version>.use`, so scratch must be a local filesystem that supports it; where flock is refused the reaper honours only its own process's pins, with one warning, and on Windows it never reaps scratch). A replica
  sees a publish within `IETF_LLM_RESOLVE_TTL` seconds. Nothing on the read path writes to the
  bucket (beyond the access marker); in particular `get_rfc_info` does not revalidate a stale miss
  on the cloud backend, and says how old the mirror is instead.
- **Embedding model.** A search embeds its query with the model recorded in the index. The `rfcs`
  index from the seed store records a `sentence-transformers/` model, which needs the
  `local-embeddings` extra (and torch); a torch-free replica cannot load it. There
  `search_rfc_text` answers that it is unavailable, naming the model, rather than "no hits"; the
  tools that do not embed (`grep_corpus` on `rfcs`, `get_rfc_section`, `search_rfc_index`) still
  work. `search_groups` and `find_efforts` fall back to keyword ranking and say why, when a
  seed-built `_groups` index is in the same position; a writer on a remote embedding model
  re-embeds `_groups` itself and is unaffected. Serving `search_rfc_text` from a torch-free
  replica needs a query-model override (a remote endpoint serving the same weights), which is
  not implemented.
- **Not published yet.** A singleton with no published version reports "not available" and says it
  has not been published to this deployment's store, which is distinct from a search that found
  nothing. `find_efforts` falls back from `_groups` to `_catalog`, and `search_groups` to keyword
  ranking, as they do locally.
- **Upgrading.** The store holds none of these until a publish runs. After upgrading a running
  fleet, the next scheduled `ietf-llm --all` on a write host publishes them (or run
  `ietf-llm --init` to do it at once); until then these tools report "not available".

### Failures and recovery

- **Another host holds the lease.** The CLI exits non-zero (`--all` skips the corpus) and
  `start_gather` reports *already running*. Wait and poll `gather_status`.
- **A gatherer died.** `gather_status` shows `interrupted` once its lease lapses, up to an hour after
  the last renewal. Re-run the gather then; the previous version stayed current.
- **Lease lost mid-gather** (log: *lost the lease … stopping without publishing*): a renewal was
  refused, failed three times running, or went unrenewed for three quarters of the TTL. The gather
  stops at its next checkpoint, publishes and persists nothing, and records `failed` locally
  without overwriting the new holder's status. Re-run, and check store reachability if it recurs.
- **Gather fails before any stage** (*GatherCacheRestoreError*): stored mailing-list mail could not
  be fetched or read from the bucket, and publishing without it would drop threads. Nothing is
  published; re-run once the bucket is reachable. Any other cache restore or persist failure only
  costs a cold rebuild.
- **Publish refused** (*nothing published*): the lease was taken over, or the pointer moved, during
  the upload. Re-run; the refused upload removes its own staged prefix.
- **Credential errors:** check the credential chain and that the policy grants every right above.

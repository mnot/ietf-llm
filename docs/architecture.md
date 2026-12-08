# Architecture

To use or run `ietf-llm`, start at the [docs index](README.md). Where the code and this page
disagree, the code wins.

## Shape

One CLI gathers an effort's public record into a cache and indexes it. Two other programs read that
cache: a semantic-search CLI and an MCP server.

```
Datatracker ─┐                  ┌───────────────────────┐
IMAP archive ┤                  │ corpus: files/ +      │      ┌─> ietf-llm search
GitHub       ┼─> ietf-llm ────> │         embeddings.db │ ─────┤
minutes repo ┘   (gather)       └───────────────────────┘      └─> ietf-llm-mcp (stdio or HTTP)
```

The cache is the single source of truth, gather is the only writer of corpus content, and readers
never need gather to know about them. "The serve path is read-only" lists the read path's small
exceptions. Re-running a gather is idempotent: it fetches what's missing, re-fetches what
changed, regenerates the digests and updates the index incrementally.

What a change costs operators depends on which side it touches. A change to how tools *render*
results is reader-side, and takes effect at once. A change to what gather *writes* (thread files,
digests, group metadata) is write-side: existing caches keep the old content until they're
re-gathered, and on the cloud backend until the re-gather is published.

## Corpora

A corpus is a named bundle of sources. A Working Group is one preset of it (the code calls the name
`wg`). Gather classifies the name once, and the first match wins:

1. `x-` prefix: *synthetic*, with no Datatracker lookup.
2. A generative flag (`--new-drafts`, `--author`): the name is a label for a *custom* corpus.
3. A Datatracker group (WG, RG, editorial group, BoF): *group*, which gets the full pipeline of
   charter, metadata, meetings, documents, transcripts, roles, ballots and timeline.
4. A list archived at mailarchive.ietf.org: *list*, which gathers that list alone.

A name that is none of these and has no saved sources is rejected as a likely typo; it never
produces an empty corpus. Explicit sources compose onto any kind. Flags persist per corpus, so a
bare re-run reuses them. Settings that belong to the tool, not to a corpus (embedding model,
whether to embed, summariser, seeding) resolve environment, then CLI, then global config, then
default. A corpus run's flag applies to that run; only the `init` and `config set` commands write the
global config. Secrets come from the environment only.

A corpus's kind and status are derived from what's on disk, never the network, which is how
`ietf-llm list` and `list_corpora` agree.

## The storage layer

Consumers reach a corpus through `CorpusStore` (`ietf_llm/store/`). A reader asks it for a local
directory holding a corpus's current version; gather hands it a finished tree to `publish`.

- **local** (the default): the live cache tree is the only version. Publish does nothing, and the
  gather lease is a per-corpus `flock` under `.gather-locks/` in the cache, so a second gather of one
  corpus on the machine is refused. Without `fcntl` or a filesystem that supports `flock` (Windows,
  some network mounts), gathers run unexcluded.
- **cloud**: versions are immutable and live in one S3-compatible bucket. A *version* is the whole
  corpus root (files, index, incremental-gather manifests), written under a fresh prefix that
  nothing references. The corpus's *pointer* then flips to it with a compare-and-swap, so a reader
  sees the previous version or the new one whole, never a mixture.

The cloud control plane has no SQL and no transactions, only `get` and a conditional `put`
(`If-None-Match` to create, `If-Match` to swap), which is why the bucket must enforce them. The
cloud backend supports S3-API services that honour both on `PutObject`, and `ietf-llm doctor` checks
a bucket for them; an adapter for Google Cloud Storage, Azure Blob or another non-S3 store isn't
planned. `KvStore` and `BlobStore` are abstract only as the test boundary, so tests can run the
control plane and blob plane over in-memory and on-disk doubles. The control plane gives:

- A per-corpus **lease** (one hour, renewed by a heartbeat) makes one host the gatherer. A gatherer
  that loses its lease stops without publishing.
- A **fenced flip**: publish moves the pointer only if the publisher still holds the lease and nobody
  has moved the pointer since it started. An interrupted publish leaves the current version current.
- A fleet **slot semaphore** caps concurrent gathers across all hosts, so aggregate load on shared
  upstreams stays bounded.

Keys: a corpus's `corpora/<name>/` holds `pointer`, `lease`, `status` and `access` (the last-read
stamp), with each version under `versions/<version>/`. The singletons are under
`fleet/singletons/<name>/` (each with its own `lease`), and the gather slots are `fleet/slots`.
`fleet/last-run` records the latest `refresh`; a compare-and-swap keeps the run that finished last
when two hosts overlap.

Retention keeps the current version and the previous one, so a request that resolved the old pointer
just before a flip still finds its content. Replicas cache the pointer lookup briefly
(`IETF_LLM_RESOLVE_TTL`), and since versions are immutable, a stale lookup serves a valid older
version. A first gather that fails after uploading leaves versions with no pointer; `refresh` deletes
such a corpus under its lease once its newest version and lease are a day old, unless a version is
complete, which only the operator removes.

Every gather, from the CLI or from MCP, goes through one lifecycle (`gather/lifecycle.py`): lease and
slot, seed, hydrate the gather caches, gather, publish, persist the caches, record status. A CLI
gather on the cloud backend therefore publishes exactly as an in-session one does. The gather caches
(HTTP ETags, identity maps, fetched mail) live in the bucket too, so a host with wiped scratch doesn't
re-fetch everything from the rate-limited upstreams. Mail that has aged out of the search window
can't be fetched again, so stored mail is the one gather cache whose loss is permanent.

### Cross-corpus singletons

Some data belongs to no corpus: the RFC series, the catalogue of active efforts, the chartered
groups, the full text of RFCs, and IETF meeting attendance. Each is a singleton (`_rfc`, `_catalog`,
`_groups`, `rfcs`, `_attendance`) refreshed as housekeeping at the end of a gather, under a TTL, so
a failing mirror can't fail a corpus gather. On the cloud backend they use the corpus machinery
(pointer, lease, versions) under `fleet/singletons/`, with a fleet-wide freshness record, because
file mtimes mean nothing on a host with wiped scratch. A failed refresh is throttled fleet-wide, not
per host. Only the CLI housekeeping publishes them; the in-session gather doesn't, so a deployment
serves none of them until `ietf-llm refresh` or `ietf-llm init` has run on a write host.

### The attendance record

Plenary attendance and meeting registration (`_attendance`, read by `person_attendance`) are about a
person across the IETF, so they're a singleton too: `plenary.json` and `registration.json` under
`files/`, in the formats `formats/` defines, refreshed daily by `gather/sources/attendance.py`. Like
`_groups`, a cold start installs the seed store's snapshot first, so a refresh fetches only what isn't
final.

- Both cover all history. A meeting or session is final once a fetch made more than a month after it
  was held returns rows (two years, if it returns none). The fetch date is stored with it, so rows
  fetched during a meeting are fetched again afterwards; everything not final is refetched each
  refresh. Stored entries are carried forward when a listing comes back short, and a meeting or
  chunk of attendees replaces what's stored only if every page arrived, so a failed request can't
  erase or truncate the record.
- Plenary attendance exists from IETF 108. Registration keeps only person id, attendance type,
  checked-in flag and display name. Its pages carry email, so they bypass the ETag store, which is
  persisted to the bucket.
- Where the record isn't gathered and the gather gate is on, `person_attendance` answers live from
  the Datatracker instead (see "Upstream reads follow the gather gate").

## Rules that must hold

### The serve path is read-only

Read tools read files or SQLite rows under the cache, and a reader's only writes are best-effort
bookkeeping (a last-read stamp, a live-lookup cache,
the seed catalogue mirror, opt-in debug telemetry) and two changes to cached data. `get_rfc_info`
refreshes the RFC mirror on a stale miss (see "Upstream reads follow the gather gate"), and a search
against an index with an older schema adds the missing columns (`try_upgrade_schema`): never on an
immutable index, never for a step costlier than adding columns, and only while holding the build
lock. Otherwise each call opens its index read-only, so a read can't create an index or block a
writer. A mistyped corpus name is a miss, never a new directory.
Each call also runs in a worker thread under a deadline, and `grep_corpus` regex scans run in a child
process that's killed at a time budget and reports `INCOMPLETE SCAN`, never zero matches.

### The one writer exception: in-session gather

`start_gather`, `gather_status` and `stop_gather` let a client gather without a shell. They break the
rule above, so their default follows the transport: on for a local stdio server (that user could run
`ietf-llm` against the same cache anyway), off for the shared HTTP replica. `IETF_LLM_ENABLE_GATHER`
overrides either way, and when it's off the tools aren't registered at all.

A daemon thread owns the queue, leases and status; the pipeline runs in a child process, so a
CPU-bound index build can't starve the server and a crash fails only that gather. A first
gather refuses reads, since there's no previous snapshot; a re-gather stays readable on the previous
version. On the cloud backend a gather that makes no progress for `IETF_LLM_GATHER_STALL_S` is stopped,
so a hung one can't hold its lease forever.

Stopping the server stops its gathers (`mcp/shutdown.py`): new ones are refused, the children are
ended, and each worker records `interrupted` and releases its lease and slot, all within one
5-second budget so it fits inside `docker stop`'s grace. A worker stuck in a transfer is released
from outside, and a corpus not released in time is logged and left to lapse. Under HTTP the release
runs in the app's lifespan shutdown, before uvicorn re-raises the signal; on stdio a signal handler
starts it, as does the client closing stdin. The CLI follows the same rule: a second Ctrl-C ends the
process at once and a repeated SIGTERM is ignored, because wrappers often send two.

### Upstream reads follow the gather gate

*Upstream* means the sources gather reads (the Datatracker, GitHub, the mail archives, the RFC
Editor) and anything else on the public Internet. Our own infrastructure isn't upstream: the object
store and control plane on the cloud backend, the endpoint a remote `openai-embed/` model embeds
queries at, and the [seed store](seed-store.md). A read may reach those whatever the gate says.

The gate (`config.service.gather_enabled`, the same one that registers the gather tools) picks one
of two modes:

- **Gate off** (the default for the shared HTTP replica): no read reaches upstream.
- **Gate on** (the default for a local stdio server): a fixed set of tools reaches upstream, because
  what they report changes daily and a gathered cache is too stale for it.
  - `meeting_schedule`, `draft_status`, `review_record` and `posted_drafts` always read the
    Datatracker.
  - `diff_draft` reads the IETF draft archive (`www.ietf.org/archive/id/`) for a revision no
    corpus caches, and the Datatracker for the current revision number when it isn't given. A
    gather keeps only each draft's current revision, so the other side of a diff usually isn't on
    disk (a `--draft` pull, or a cache from before that change, keeps the whole stack). Archived revisions don't change, so their text is kept in process, bounded by
    count, and never written. The replica doesn't get this tool: it would need gather to keep
    previous revisions, which costs a second file per draft and an exclusion from the index, grep
    and export (issue #353).
  - `suggest_github_repos` always reads GitHub.
  - `overview(live=True)` cross-checks the Datatracker.
  - `person_attendance` reads the Datatracker when the attendance record hasn't been gathered.
  - `get_rfc_info` revalidates the RFC mirror on a stale miss, except on the cloud backend, where a
    read must not write the bucket and a copy refreshed into one replica's scratch would be
    invisible to the rest.

`IETF_LLM_ENABLE_GATHER` overrides the default either way. Live results are cached briefly and carry
their fetch time, and an outage is never reported as absence: a 404 means "no such document", and
any other failure falls back to a stale entry or says the source couldn't be reached. The seed
catalogue lookup in `list_corpora` reaches the seed store, which is ours, and runs only with gather
on because it suggests corpora to gather.
Adding another upstream read is a design decision; argue it here.

### The serve path is torch-free

The HTTP replica must run without torch, so `local-embeddings` stays an optional extra. A remote
`openai-embed/` model and the HTTP transport must work without importing it, and
`tests/test_serve_torch_free.py` holds that line. New tools import their heavy dependencies lazily.

### Writers write if changed, and atomically

Anything regenerated every gather (threads, issues, ballots, digests, minutes) is written only if its
bytes changed, so a byte-identical re-render leaves the mtime alone and nothing downstream (index,
publish, seed bundle) sees a change. Writes go through a temp file and `os.replace`, so a reader sees
old bytes or new. The embedder skips unchanged content by hash, stable across hosts, so a replica that
materialises a published version doesn't re-embed it. Temp files are dot-prefixed, skipped by every
listing, and swept when stale. Staging directories left by a killed download are removed after six
hours unless their `flock` is still held; an `.old.` directory whose corpus directory is missing is the
only copy and is kept with a warning. A replica's scratch reaper likewise skips a version another
process has pinned with `flock`, and reaps nothing where `flock` is unavailable.

### The index records its model

An index stores its embedding model, chunker version and vector dimension, and search resolves the
same backend from it. Vectors from different models aren't comparable, so a change of model or
dimension re-embeds on the next gather, while a chunker change re-chunks and reuses stored vectors. The
model id selects the backend by prefix: `sentence-transformers/` loads the on-device model,
`openai-embed/<model>` calls a remote endpoint, and anything else goes through `llm`. The one
exception is `IETF_LLM_QUERY_MODEL`, which embeds queries with another model so a torch-free server can
search a seeded index built on-device (#384). Because a shared name doesn't guarantee a shared vector
space, it's used for an index only after re-embedding some of that index's chunks reproduces their
stored vectors (`embeddings/query_model.py`). An index
schema can upgrade in place on a read, but only cheaply, and never when immutable; otherwise the tool
tells the user to gather.

### Use the Datatracker API; do not scrape HTML

Where the Datatracker's REST API has the data, gather uses it: it returns structured fields and
canonical ids. HTML parsing remains only for a few old minutes written in HTML, and new gather code
that reaches for a rendered page should first confirm the API can't answer. An upstream outage must
never read as "none": a failed ballot fetch leaves existing ballot files alone, and only a successful
empty answer removes them. With the Datatracker unreachable, a due corpus fails, because its name
might be a group; a fresh one is skipped as usual, and only a custom corpus already gathered on local
disk goes ahead.

GitHub issues and pull requests come from the repository's published `archive.json`. The REST API is
the fallback only when there is no archive (404 or 410). If Pages is merely unavailable, the cached
copy is kept for seven days before the API replaces it. The archive fetch follows at most one
redirect, to the owner's own `https` custom domain, and stops past 64 MB. A copy written from the API
is refreshed with `since=`, with a full fetch every 30 days.

### Be a light client

Datatracker responses and each `archive.json` are stored with their ETag and revalidated, meetings
are resolved in batches, material is refetched only when its revision changes, and a slide link that
isn't a PDF isn't requested again for 30 days. Concurrent requests per host are capped. A
`Retry-After` over a minute is not waited out: that host gets nothing until it passes (at most 15
minutes), and a stage that met the cool-down fails the gather, so a gather never publishes data with
holes. A host that answers 429 twice running is paused for 30 seconds. A gather that finishes after
outage errors from a host a corpus is built from (the Datatracker, `www.ietf.org`, the mail archive,
GitHub and its Pages) is stamped with a shorter freshness window, so what it missed is retried soon:
30 minutes, doubling per consecutive degraded gather up to the normal window. Errors from other hosts
don't count, so one flaky third party can't force frequent re-gathers.

### Mail outlives the corpus directory

Raw fetched mail is kept apart from a corpus's `files/`, so rewriting the corpus doesn't lose mail
that's expensive or impossible to fetch again. Only `--clear-cache` removes it. If the IMAP server
changes its UIDVALIDITY epoch, the old files are kept and collapsed by `Message-Id`.

## The seed store

A seed store is a static directory. A schema generation (`v<N>/`) holds one immutable `*.tar.gz`
bundle per corpus version; a same-version republish writes `<name>-<version>-<n>.tar.gz`, so a bundle
name is never reused, and clients take the name from the manifest. `index.json` and `manifest.json`
are rewritten last, so a client never sees an index that names a bundle not yet uploaded, and a lock
at the store root (`.publish.lock`) makes a second publisher wait. A release that changes the index
format starts a new generation, so existing clients keep reading the old one. The RFC full text has
its own store under `rfcs/`.

## Extending it

- A **gather source** goes under `gather/sources/` and is skipped for `x-` corpora if it needs the
  Datatracker.
- An **MCP tool** is a pure `tool_*` function, registered with `mcp/wire.py`'s `register_tool`,
  which builds the wrapper from its signature and docstring; its routing is described in
  `data/mcp-instructions.md`. `tests/tool_schemas.json` snapshots every tool as a client sees
  it. A tool that writes or always reaches the network sits behind the gather gate. Every tool
  needs a title and the behaviour hints from `mcp/annotations.py`, and a tool marked read-only
  must be.
- A **cache path** is a helper in `paths.py`; the layout is defined nowhere else.
- A **helper both gather and the readers need** (a file name, a manifest loader, a header regex)
  goes in `formats/`, which imports nothing from `gather/`. `tests/test_layers.py` fails when
  read-side code imports `gather/` outside its commented allow-list.

`make test lint typecheck` is the gate; `CLAUDE.md` has the rest of the working conventions.

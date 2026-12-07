# Running the MCP server over HTTP

**This document is for:** running `ietf-llm-mcp` as a shared service — one process serving many
clients over HTTP, rather than a per-user stdio subprocess. For the design, see
[architecture.md](architecture.md). — Back to the [docs index](README.md).

For local use the server speaks stdio and needs none of this; see
[Running the MCP server locally](mcp-local.md).

<!-- START doctoc generated TOC please keep comment here to allow auto update -->
<!-- DON'T EDIT THIS SECTION, INSTEAD RE-RUN doctoc TO UPDATE -->

- [Quickstart](#quickstart)
- [Before you start](#before-you-start)
- [Deployment contract](#deployment-contract)
- [Configuration reference](#configuration-reference)
- [Boot-time config validation](#boot-time-config-validation)
- [Health and metrics](#health-and-metrics)
- [Logging](#logging)
- [Limits](#limits)
- [Sizing the container](#sizing-the-container)
- [Cache freshness and degraded mode](#cache-freshness-and-degraded-mode)
- [In-session gather](#in-session-gather)
- [Tool annotations](#tool-annotations)
- [Reference deployment](#reference-deployment)
  - [The image](#the-image)
  - [Requirements](#requirements)
  - [Process roles](#process-roles)
  - [Exposure](#exposure)
  - [Connecting from Claude](#connecting-from-claude)
  - [RFC, group and catalog data](#rfc-group-and-catalog-data)
- [Troubleshooting](#troubleshooting)

<!-- END doctoc generated TOC please keep comment here to allow auto update -->

## Quickstart

A hosted deployment is the stdio server with a remote embeddings endpoint, the HTTP transport, and
storage the replica reads. `ietf-llm-mcp` takes no flags; everything is environment variables.

```bash
# embeddings: remote, no torch in the image
export IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
export IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
export IETF_LLM_EMBED_TOKEN=...

# storage: corpus mounted read-only, index on tmpfs
export IETF_LLM_CACHE_DIR=/data/ietf-llm
export IETF_LLM_INDEX_DIR=/dev/shm/ietf-llm

# transport + observability
export IETF_LLM_MCP_TRANSPORT=http
export IETF_LLM_MCP_HOST=0.0.0.0   # bind wide ONLY behind a proxy (see Deployment contract)
export IETF_LLM_LOG_FORMAT=json

ietf-llm-mcp
```

The MCP endpoint is `/mcp`; `GET /health` is the readiness probe and `GET /metrics` the Prometheus
scrape.

## Before you start

- **Install torch-free:** `pipx install ietf-llm`, plus the `s3` extra for the cloud store backend
  (`pipx install 'ietf-llm[s3]'`), or build the [reference image](#reference-deployment).
- **Embeddings** are remote; see [Model backends](models.md). Only the tools named under
  [degraded mode](#cache-freshness-and-degraded-mode) embed their query.
- **Storage:** a single replica reads a local or mounted cache; a fleet uses the cloud store
  backend. See [Storage](storage.md), including its notes on tmpfs indexes and read-only mounts.
- **Gather on a write node** (`ietf-llm <name>`, with a writable `IETF_LLM_CACHE_DIR`); the server
  only reads, unless [in-session gather](#in-session-gather) is enabled.
- **Run `ietf-llm --init` on the write side** ([what it fetches](gathering.md)) to install the
  data the RFC and chartered-group tools need into the `IETF_LLM_CACHE_DIR` the server reads. It
  needs a writable cache, so run it before the mount is sealed or against the cache you then
  publish. On the cloud store backend a scheduled `ietf-llm --all` from a write host publishes that
  data to the bucket, even on its first run with nothing yet gathered, and replicas serve it from
  there with an empty cache directory; `--init` does the same at once. Until one has run they
  report the RFC, group and effort tools as "not available"
  ([Storage](storage.md#rfc-group-and-catalog-data)).

## Deployment contract

`ietf-llm-mcp` is a read-only query surface over the *public* IETF record. It is not designed to sit
on the open Internet: it has no identity, rate limiting or cost control, and assumes a trust boundary
you control. The default bind is `127.0.0.1`; a proxy in front of anything wider owns identity, rate
limiting and quota.

- **No authentication.** Widen `IETF_LLM_MCP_HOST` only behind a proxy that authenticates. Boot logs
  a warning for a non-loopback bind.
- **No rate limiting.** Only the per-call deadline and the `grep_corpus` scan pool (see
  [Limits](#limits)) bound load. One client can saturate CPU, or hold every scan slot and keep
  `grep_corpus` saturated; other tools are unaffected.
- **No quota.** Each tool that embeds its query (listed under
  [degraded mode](#cache-freshness-and-degraded-mode)) makes a metered `/v1/embeddings` call, with
  no budget cap, circuit breaker or query-embedding cache.
- **No memory limit on regex scans** (see [Sizing the container](#sizing-the-container)).

## Configuration reference

Variables the serve path reads. Storage and embedding variables are in [Storage](storage.md) and
[Model backends](models.md).

| Variable | Purpose | Default |
|---|---|---|
| `IETF_LLM_MCP_TRANSPORT` | `stdio` or `http` | `stdio` |
| `IETF_LLM_MCP_HOST` | bind address | `127.0.0.1` |
| `IETF_LLM_MCP_PORT` | bind port | `8000` |
| `IETF_LLM_MCP_STATELESS` | stateless sessions; `0`/`false`/`no`/`off` for stateful | on |
| `IETF_LLM_MCP_ALLOWED_HOSTS` | comma-separated `Host` allow-list; setting it turns on DNS-rebinding protection and allows only the values listed; `loopback` stands for `localhost`, `127.0.0.1` and `[::1]` at the bound port | unset (off) |
| `IETF_LLM_MCP_ALLOWED_ORIGINS` | comma-separated `Origin` allow-list, replacing the default; applies only with `ALLOWED_HOSTS` | `http://` loopback origins on any port if `ALLOWED_HOSTS` lists `loopback`, otherwise none (a request with no `Origin` passes) |
| `IETF_LLM_SYSTEM_TRUST_STORE` | `off` verifies outbound TLS against certifi instead of the OS store, for an image without `ca-certificates` | unset (OS store) |
| `IETF_LLM_LOG_FORMAT` | `text` or `json` | `text` |
| `IETF_LLM_LOG_LEVEL` | `quiet`, `status` or `verbose` | `status` on HTTP, `quiet` on stdio |
| `IETF_LLM_DEBUG_LOG` | per-request timing telemetry to a file in `_debug/`; registers `get_session_log` on stdio only. On HTTP the file is still written, unredacted, for an operator to read from disk | off |
| `IETF_LLM_TOOL_TIMEOUT` | per-tool-call deadline, seconds; `0` disables | `120` |
| `IETF_LLM_SCAN_CONCURRENCY` | worker slots for `grep_corpus` | `4` |
| `IETF_LLM_ROUTING_MIN_SCORE` | `which_corpus` abstention floor; recalibrate with `scripts/calibrate_routing.py` after changing the embedding model | `0.30` |
| `IETF_LLM_GROUPS_MIN_SCORE` | similarity floor for charter matches in `search_groups` and `find_efforts`; recalibrate after changing the embedding model | `0.62` |
| `IETF_LLM_ENABLE_GATHER` | register the gather tools and live Datatracker lookups; overrides the transport default | on for stdio, off for HTTP |
| `IETF_LLM_GATHER_MAX_INFLIGHT` | gathers at once, per host and (cloud) fleet-wide ([Storage](storage.md)) | `3` |
| `IETF_LLM_GATHER_QUEUE_MAX` | queued plus running gathers per host before `start_gather` is refused | `16` |
| `IETF_LLM_GATHER_MAX_WAIT` | seconds `start_gather` / `gather_status` block; `0` never blocks | `10` |
| `IETF_LLM_GATHER_STALL_S` | upper bound, in seconds, on a running gather's silence before it is stopped and marked failed; `0` disables | `21600` on cloud, off locally |
| `IETF_LLM_GATHER_MIN_INTERVAL` | hours within which a corpus counts as fresh and is not re-gathered (after a gather that hit IETF (Datatracker, draft text, mail archive) or GitHub errors, 0.5, doubling per consecutive such gather up to this); `0` disables | `6` |
| `IETF_LLM_HTTP_MAX_DATATRACKER` | gather requests in flight to datatracker, across all gathers in the process | `2` |
| `IETF_LLM_HTTP_MAX_PER_HOST` | gather requests in flight to each other host, across all gathers in the process | `6` |

**Sessions.** The transport is stateless by default: no `Mcp-Session-Id` state is kept, so any
replica behind a load balancer can answer any request. `IETF_LLM_MCP_STATELESS=0` selects stateful
sessions, which need session affinity. The server speaks the 2026-07-28 MCP revision (always
stateless) and still answers `initialize` for older clients; a fronting proxy must pass the
`Mcp-Method` and `Mcp-Name` headers that revision adds. Stateful mode takes the MCP SDK defaults:
sessions idle out after 30 minutes, at most 10,000 are held, and a request body over 4 MiB gets a
`413`.

**Host / Origin.** With `IETF_LLM_MCP_ALLOWED_HOSTS` unset the server does no `Host` validation and
relies on the proxy. Set it when exposing the server directly; a request whose `Host` is not listed
gets `421 Misdirected Request`, one whose `Origin` is not listed gets `403`, and both are logged
with `event=request_refused`. Entries are `host`, `host:port` or `host:*`
(for example `mcp.example.org,localhost:*`). On a workstation, `IETF_LLM_MCP_ALLOWED_HOSTS=loopback`
keeps web pages from reaching the server by DNS rebinding. Each variable replaces its whole list, so
keep `loopback` (or the loopback origins) alongside any other value local clients still need.

## Boot-time config validation

The serve path validates its configuration before binding and logs a one-line `serve posture:`
banner (transport, bind, stateless, gather, embed backend and model, index directory, immutable,
store backend, host allow-list, log level). It exits 1, logging the reason, when:

- `IETF_LLM_ENABLE_GATHER` and `IETF_LLM_INDEX_IMMUTABLE` are both set.
- Gather is enabled with a local `sentence-transformers/` model, no importable torch, and no
  `IETF_LLM_NO_EMBED`.
- A remote `openai-embed/...` model has no `IETF_LLM_EMBED_BASE_URL`.
- `IETF_LLM_STORE_BACKEND=cloud` lacks `IETF_LLM_STORE_URL`, or the
  backend name is unrecognised.

## Health and metrics

`GET /health` returns `200` when the index directory is readable and one corpus `embeddings.db`
opens, and `503` otherwise. A server with no corpora is ready. It makes no upstream call, so a down
embedding endpoint does not flap readiness. On the cloud backend the index directory is empty by
design, so `200` means the scratch directory is writable and one pointer read of the store
succeeded; that read is the one store call readiness makes. The JSON body carries:

- `status` (`ok` or `unavailable`), `index_probe` (`ok`, `no-corpora` or `failed`),
  `index_dir_usable`, `embed_endpoint_configured` and `version`. On the cloud backend
  `index_dir_usable` reports the scratch directory, `index_probe` the pointer read, and
  `scratch_free_bytes` the free space there (reported, not judged).
- `store` — `unreachable` on the cloud backend when the corpora cannot be listed. Readiness is
  left alone, so the container health check does not recycle replicas during a bucket outage;
  alert on this field instead.
- `gathers_inflight` — in-session gathers running now. A hosting layer with an idle timeout can read
  this to keep the container awake; prefer it to parsing `/metrics`.
- `corpora` — `count`, `tracked` (those with a `last-gathered` sentinel; on the cloud backend,
  those whose pointer names a publish time), and `oldest` / `newest`, each
  `{corpus, last_gathered, age_seconds}` or `null`. `oldest` exposes a stale corpus on an otherwise
  healthy replica. On the cloud backend the time comes from the pointer's version token, which a
  replica refreshes at most hourly for a corpus no tool has read, so `oldest` can overstate the age
  of such a corpus by up to an hour.

The probe's store reads (an S3 LIST on the cloud backend) run off the event loop on a separate
worker pool. The freshness sweep behind `/health` and `/metrics` is shared and reused for 5 seconds,
and a probe arriving during a refresh, or after a failed one, is answered from the previous sweep.
If the first sweep fails, `/metrics` omits the age gauge and keeps the rest.

**Object-store operations per probe (cloud backend).** A sweep enumerates the corpora, which is one
delimiter LIST. A process makes at most one such LIST per `IETF_LLM_RESOLVE_TTL` seconds (default
10), however many probes, tools and sweeps ask, so a sweep inside that window costs nothing. Past
it, a sweep costs one LIST plus a GET for each corpus whose pointer the process hasn't confirmed:
all of them on the first sweep after a start, every corpus once an hour (to catch a pointer removed
out of band), and in between only corpora that have no pointer yet. A corpus with no pointer costs
one GET per LIST for as long as it stays that way, so a first gather in flight is cheap and a failed
first gather that left its keys behind is not; delete those keys. A replica makes these calls
itself, so multiply by the replica count. Cloud readiness adds one pointer GET per
`IETF_LLM_RESOLVE_TTL`. The load balancer's probe and the Prometheus scrape share
one sweep per replica.

At 75 corpora, all with pointers, a probe every 10 seconds is up to about 259,000 LISTs and 54,000
GETs a month per replica. Where the bucket bills a LIST at a higher rate than a GET (as S3 and R2
do; check your provider's price list), the LISTs are the cost left, and they fall in proportion to
the probe interval: probe `/health` and scrape `/metrics` every 30-60 seconds unless something needs
to react faster (up to about 86,000 and 43,000 LISTs a month). A probe interval longer than
`IETF_LLM_RESOLVE_TTL` gets no benefit from the cache; raising the TTL trades LISTs for the delay
before a replica sees a new version or corpus.

`GET /metrics` is a Prometheus text scrape (series prefixed `ietf_llm_`):

- Per tool: `tool_requests_total`, `tool_errors_total`, `tool_timeouts_total`,
  `tool_latency_seconds` (buckets reach the 120 s deadline).
- `grep_scan_stops_total` — regex scans that hit their budget or failed.
- `embed_requests_total`, `embed_errors_total`, `embed_latency_seconds`.
- Per store operation: `store_requests_total`, `store_errors_total`, `store_latency_seconds`; this is
  where the cloud backend's object-store latency shows.
- `gathers_inflight`, `gathers_started_total`, `gathers_total{state}`, `gather_duration_seconds`.
- `inflight_requests`, `build_info{version}`, `corpus_last_gathered_age_seconds{corpus}`.

## Logging

Logs go to stderr and carry no secrets; `IETF_LLM_LOG_FORMAT=json` gives one record per line (`ts`,
`level`, `msg`, plus record-specific fields). Startup logs the version, bind address and `corpora`
freshness floor. At `status` (the HTTP default) each tool call logs an access record with
`event=tool_call`, `tool`, `status` (`ok`, `timeout` or `exception`) and `duration_ms`; `verbose`
adds gather progress notes. `IETF_LLM_DEBUG_LOG=1` writes per-request timing to a JSONL file in
`_debug/` under the cache directory.

## Limits

- **Tool deadline.** A call running past `IETF_LLM_TOOL_TIMEOUT` (120 s) returns a retryable error.
- **`grep_corpus` regex scans.** A literal pattern scans in-process. A regex runs in a child process
  with a 20 s budget (also for the RFC series), killed 3 s later if it has not stopped; the reply
  then begins `INCOMPLETE SCAN` and must not be read as a negative result. At most
  `IETF_LLM_SCAN_CONCURRENCY` scans run at once, in a pool separate from the other tools.
- **`grep_corpus` output.** At most 200 matching lines are rendered per call; the totals stay
  complete.
- **`read_file_section`.** 400 lines by default, 5000 at most, and about 40,000 characters. A cut read
  carries a `PARTIAL READ` banner at both ends naming the `start_line` to continue from; `get_draft`
  and `get_issue` use the same banner and budget.
- **`search_rfc_text`.** At most 50 RFCs per call and about 40,000 characters; a capped reply says
  `PARTIAL RESULT` and how many sections it left out.
- **Gather tools.** `start_gather` and `gather_status` block at most `IETF_LLM_GATHER_MAX_WAIT`
  seconds; some MCP clients degrade when a call stays outstanding much past 10 s.

## Sizing the container

Measure resident size with your corpora loaded, then add:

- **Index on tmpfs.** `IETF_LLM_INDEX_DIR=/dev/shm/...` counts against container memory, as does the
  cloud backend's scratch directory when it is on tmpfs (see [Storage](storage.md)).
- **Regex scans.** The scan child has no memory limit; one pathological pattern over one very long
  line has been seen at about 1.5 GB resident. Allow for `IETF_LLM_SCAN_CONCURRENCY` of them at once.
- **In-session gather.** Each running gather is a child process at lowered scheduling priority
  (`IETF_LLM_GATHER_NICE`, default `10`); allow for `IETF_LLM_GATHER_MAX_INFLIGHT` of them.
- **RFC data.** About 650 MB on disk once installed ([Gathering](gathering.md)); an RFC-series
  `grep_corpus` scan reads about 400 MB of it. On the cloud backend a replica downloads the index
  into its scratch on first use (streamed to disk; concurrent first reads in a process share one
  download) and briefly holds two copies when a new one is published, so budget about 1.3 GB of
  scratch for it. `get_rfc_info` does not trigger the download. The seed index's embedding model
  needs the `local-embeddings` extra: a torch-free replica cannot embed `search_rfc_text` queries,
  and says so; `grep_corpus` on `rfcs` and `get_rfc_section` are unaffected
  ([Storage](storage.md#rfc-group-and-catalog-data)).

## Cache freshness and degraded mode

The serve process writes no corpus data unless in-session gather is on (its only other writes are
best-effort bookkeeping; see [Who writes what](architecture.md#who-writes-what)). Fresh data reaches a
replica by gathering on the write side, then publishing the corpus tree and `embeddings.db` to the
storage the replica reads (a shared mount, or a sync to local disk). Corpus files are written
atomically, so a reader sees old bytes or new. Publish the index immutable, swap it atomically, and
read it with `IETF_LLM_INDEX_IMMUTABLE=1` on a read-only mount (see [Storage](storage.md)). The
replica picks the change up without a restart. The cloud store backend does the publish and
visibility steps for you, fleet-wide.

When the embedding endpoint is down, `search_corpus`, `search_corpora`, `read_topic`,
`search_rfc_text` and `which_corpus` return no results or say the query could not be embedded (an index whose model the server cannot load is reported as such);
`search_groups` and `find_efforts` fall back to keyword ranking. Tools that read files or stored
data keep working, and `grep_corpus` reads files rather than the index, so exact-string search
survives.

## In-session gather

`start_gather` and `gather_status` let a client gather a corpus without a shell, and `stop_gather`
(with the token `start_gather` returned) cancels one. `gather_status` reports `queued`, `running`
(stage and elapsed time), `done`, `failed`, `cancelled` or `interrupted` (the gatherer ended early).
Status lives in `<corpus>/gather-status.json` and, on the cloud backend, in the control plane, so any
replica can report it. The live Datatracker lookups (`meeting_schedule`, `draft_status`) share the
switch.

These tools write and reach the network, the exception to the server's read-only, offline contract
([architecture.md](architecture.md#the-one-writer-exception-in-session-gather)). They default off
for HTTP; `IETF_LLM_ENABLE_GATHER` overrides, and `IETF_LLM_INDEX_IMMUTABLE=1` turns the default
off. On the local backend a gathered corpus is durable only on the box that wrote it. On the cloud
backend a gather publishes a new version under a cross-host lease, so enabling it on a fleet is
safe. On a torch-free image use a remote `openai-embed/...` model.

**Concurrency.** `IETF_LLM_GATHER_MAX_INFLIGHT` caps running gathers per host and, on the cloud
backend, fleet-wide. Further gathers queue up to `IETF_LLM_GATHER_QUEUE_MAX`, past which
`start_gather` is refused. A request for a corpus already gathering anywhere reports *already
running*; one with no free slot reports `queued`. The client polls `gather_status` and does not
retry. A queued or running record whose gatherer died becomes `interrupted`: on the cloud backend
when its lease lapses, on the local backend when the writer's pid is gone or the record is over an
hour old. Stopping the server releases the leases of its in-session gathers (see below), as the
`ietf-llm` CLI does on SIGTERM ([Stopping a gather](gathering.md#stopping-a-gather)).

**CLI gathers** (`ietf-llm <corpus>`, `--all`) share the lifecycle. A mistyped name, or a corpus
gathered within the freshness window (`IETF_LLM_GATHER_MIN_INTERVAL`), exits before taking a lease,
slot or status record; `--force` overrides the window. On the cloud backend a CLI gather takes the
corpus lease (exiting non-zero if one is held) and shows in `gather_status`. On the local backend the
lease is a per-corpus file lock, so a CLI gather and an in-session gather in separate processes
exclude each other. It needs `fcntl` and a filesystem that supports `flock` (so not Windows).

**Stopping the server.** SIGTERM, which is what `docker stop` and Kubernetes send, and SIGINT stop
the in-session gathers before the process goes. `start_gather` is refused from then on, each queued
or running gather is cancelled and its child process ended, and each releases its corpus lease and
fleet slot and records `interrupted`, with an `error` saying the server was stopped while the gather
was running. uvicorn closes its connections (waiting at most 3 seconds for ones that are still open),
runs the app's lifespan shutdown (where this happens) and then re-raises the signal, so the process
still dies of SIGTERM. The whole release has one 5-second budget, which leaves room under the 10
seconds `docker stop` allows by default: it ends the children, waits for the workers to unwind, and
then releases what is left from outside, giving up on a corpus whose bucket requests do not return
(the log names it, and its lease lapses). Set the runtime's grace period above 10 seconds if the
bucket is slow. The 3-second drain also ends any in-flight request that is still open then, a long
`gather_status(wait=...)` call included. A repeated SIGTERM during the release is ignored, since a
supervisor may send two and an MCP client sends one after closing stdin. A second SIGINT (Ctrl-C)
during the release ends the process at once with whatever is unreleased left to lapse, which is also
what SIGKILL, power loss and the kernel's out-of-memory kill leave: the lease lapses after an hour
and `gather_status` then shows the gather as `interrupted`. During the HTTP drain a second Ctrl-C
makes uvicorn stop waiting for connections instead, and the release then runs, so a SIGTERM
followed by Ctrl-C still releases. The exit status of that sequence follows uvicorn and Python: the
process dies of SIGTERM on Python 3.11 and later, and exits 0 on 3.10. On stdio, a signal the process was started with ignored stays
ignored; under HTTP uvicorn takes both signals over at startup. A server with gather off is
unchanged.

**Scale-to-zero platforms.** A gather runs on the replica that accepted it and is durable only at
publish. A platform that sleeps or evicts an idle instance (Cloudflare Containers' `sleepAfter` is
one) drops the unpublished work, and the gather becomes `interrupted`. A background gather does not
count as activity and the container cannot keep itself awake, so the deployment has to: raise the
idle window beyond the longest gather, or renew it from the controlling runtime while `/health`
shows `gathers_inflight` above 0, routing the renewal to the replica that owns the gather. A deploy
or crash still loses unpublished work, and a first full gather of a corpus is unprotected even then:
nothing is published to seed from (apart from the public [seed store](seed-store.md), when it covers
the corpus) and the accelerator caches are not yet persisted.

## Tool annotations

Every tool advertises a `title` and the four standard hints. Only `start_gather` and `stop_gather`
are not read-only, and neither is marked destructive. `openWorldHint` follows the gather gate:
`list_corpora`, `overview` and `get_rfc_info` are open-world where in-session gather is enabled and
closed-world on a read-only replica, so with gather off no tool reports itself open-world. The
hints are advisory; the read-only boundary is enforced by what is registered, not by them.

## Reference deployment

The `Dockerfile` at the root of the repository builds an image for this server. It is
platform-neutral: it assumes nothing about where it runs, and you own the platform, the proxy and
the schedule. This section says what the image gives you and what you provide around it.

### The image

The release workflow (`.github/workflows/image.yml`) builds the image when a `vX.Y.Z` release tag
is pushed, runs the smoke test that pull requests run, and then pushes it to GitHub Container
Registry as `ghcr.io/mnot/ietf-llm`. It is tagged with the release version without the leading `v`
(`ghcr.io/mnot/ietf-llm:1.2.3`), and `latest` moves only for a release whose version is plain
`X.Y.Z`. It is built for `linux/amd64` only. For anything you depend on, use a version tag, and
optionally the digest, rather than `latest`. The image carries the standard
`org.opencontainers.image.*` labels for source, version, revision and licence. Whether the package
is publicly pullable depends on its visibility setting in the GitHub package settings; if a pull
is refused, check that first. To build it yourself, for another architecture for example:

```bash
docker build -t ietf-llm .
```

The examples below use the local name `ietf-llm`; substitute the registry name and a version tag if
you pull instead.

- **Torch-free.** It installs `.[s3]` and not `local-embeddings`, so embeddings come from a remote
  `openai-embed/...` endpoint ([Model backends](models.md)). CI builds the image and fails if
  `torch` or `sentence_transformers` is installed.
- **Non-root.** It runs as `ietf-llm`, set numerically (`USER 10001:10001`) so a policy such as
  Kubernetes `runAsNonRoot` can verify it. Writable state is under `/var/lib/ietf-llm`: the corpus
  cache (`cache/`), global config (`config/`) and the cloud backend's scratch directory
  (`scratch/`), set through `IETF_LLM_CACHE_DIR`, `IETF_LLM_CONFIG_DIR` and
  `IETF_LLM_SCRATCH_DIR`. A serving replica needs only that directory writable, so it runs with a
  read-only root filesystem. Mount a volume there to keep it across restarts; a bind mount of a
  host directory has to be owned by `10001:10001` (`chown 10001:10001`), because the mount hides
  the ownership set in the image. CI also gives the container `/tmp` and `/home/ietf-llm`
  tmpfs mounts; the minimum for the gather job without them has not been tested.
- **Serving by default.** The entrypoint is `ietf-llm-mcp`, with `IETF_LLM_MCP_TRANSPORT=http`,
  `IETF_LLM_MCP_PORT=8000` and `IETF_LLM_LOG_FORMAT=json`. It also sets `IETF_LLM_MCP_HOST=0.0.0.0`,
  because a loopback bind is unreachable from outside the container; boot logs the non-loopback
  warning described under [Deployment contract](#deployment-contract). Override any of them in the
  environment.
- **Health check.** `HEALTHCHECK` polls `GET /health` from inside the container, on
  `IETF_LLM_MCP_PORT` and at `IETF_LLM_MCP_HOST` (a wildcard bind is probed on loopback), so it
  needs no `curl`, and a `503` fails it. An orchestrator doing its own probes can use the same path
  on the container's port.
- **Gather uses the same image.** Override the entrypoint to run the scheduled job
  ([below](#process-roles)).

You supply the embedding endpoint and the store; the embedding variables are not optional for
real use. Without them the image starts and reports healthy, but it has no torch for the default
local model, so every tool that embeds a query fails at request time. For a serving replica on the
cloud backend:

```bash
docker run --rm -p 127.0.0.1:8000:8000 \
  --env-file ietf-llm.env \
  -e IETF_LLM_STORE_BACKEND=cloud \
  -e IETF_LLM_STORE_URL=s3://your-bucket/ietf-llm \
  ietf-llm
```

where `ietf-llm.env` (readable by you only) holds the settings that include secrets:

```
IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
IETF_LLM_EMBED_TOKEN=...
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
```

A value given as `-e NAME=value` lands in your shell history and the process list, and
`docker inspect` shows it. An env file avoids the first two, and an instance or task role avoids
holding AWS keys at all (the standard credential chain, as in [Storage](storage.md)); in an
orchestrator, use its secret mechanism. The `127.0.0.1` in `-p` keeps the unauthenticated port off
the host's other interfaces, which Docker would otherwise publish through the host firewall; the
proxy reaches the container over a private network instead
([Exposure](#exposure)).

Without the store variables it runs on the local backend with an empty cache and answers `/health`
with `200` and `index_probe: no-corpora`, which is what CI checks.

### Requirements

- **Outbound access.** Serving replicas need HTTPS to the embedding endpoint and the bucket. The
  gather job needs those, and, going by the hosts the gather code names, also:
  - `imap.ietf.org` on TCP 993 (IMAPS), which the mailing-list sync uses, not HTTPS;
  - HTTPS to `datatracker.ietf.org`, `mailarchive.ietf.org`, `www.ietf.org` (charters and draft
    text) and `www.rfc-editor.org` (RFC text);
  - HTTPS to `api.github.com` and `github.com` (the meeting-transcripts repository is cloned over
    HTTPS);
  - HTTPS to `rfc.fyi` (the RFC index) and `seed-store.mnot.net` (the RFC full-text corpus, and
    the starting point for the first gather of a corpus that has no published version).

  A replica reads all of its data from the bucket and needs no access to the upstreams or the seed
  store.
- **An S3-compatible bucket that supports conditional writes** (`If-Match` / `If-None-Match`), with
  the permissions listed under [What you provision](storage.md#what-you-provision).
- **An instance that stays warm.** A replica materialises a corpus's published version into scratch
  when it first serves it, so the first call after a cold start pays for that. A platform that
  scales to zero pays it on every wake, and drops any in-session gather that had not yet published
  ([In-session gather](#in-session-gather)).
- **Scratch sized for the corpora served:** about twice their combined size, and RAM if it is on
  tmpfs. The first `get_rfc_section` or `grep_corpus` call on `rfcs` also stages the RFC full-text
  index (about 650 MB) into scratch, and a publish briefly holds two copies, so allow about 1.3 GB
  more; the replica fetches it lazily, not at startup ([Storage](storage.md#what-you-provision),
  [Sizing the container](#sizing-the-container)).

### Process roles

**Serving replicas** run the default entrypoint with in-session gather off, which is the default on
HTTP; leave `IETF_LLM_ENABLE_GATHER` unset. A replica reads the bucket and writes only the access
marker, so it needs read access plus `s3:PutObject` on `corpora/*/access`
([Read-path access recording](storage.md#read-path-access-recording)).
Replicas share no state, so run as many as you need.

**A scheduled gather job** publishes new corpus versions. It runs the same image with the CLI as
the entrypoint, and needs write access to the bucket, the same embedding settings and the outbound
access listed under [Requirements](#requirements):

```bash
docker run --rm --entrypoint ietf-llm \
  --env-file ietf-llm.env \
  -e IETF_LLM_STORE_BACKEND=cloud \
  -e IETF_LLM_STORE_URL=s3://your-bucket/ietf-llm \
  ietf-llm --all --used-within 30
```

**Housekeeping publishes the RFC, group and catalog data.** When a CLI gather finishes it
refreshes these singletons and publishes them to the bucket, where replicas read them
([below](#rfc-group-and-catalog-data)). A fleet-wide record in the bucket throttles the refresh,
so an ephemeral job does not repeat it every run; it downloads the RFC full-text corpus from the
seed store only when the published build is stale, and only after taking the `rfcs` lease, so when
several runs overlap one host downloads and the rest skip it. A job that downloads needs room in its
data directory for the 650 MB index
([Gathering](gathering.md#the-rfc-series-which-no-gather-brings)), as well as for the corpora it
gathers. A run that finds nothing to gather (an empty store, or no corpus used
within `--used-within`) does the housekeeping anyway on the cloud backend, and keeps its exit
status, so a new deployment's first scheduled run publishes them with no manual step. `ietf-llm
--init` from the same image does it immediately, and is the only way to fetch the whole
group-charter backlog in one run; otherwise the backlog drains a batch per daily refresh.

`--used-within` refreshes only the corpora a client has read recently, so the rest go stale instead
of costing upstream traffic ([keeping a set
fresh](gathering.md#keeping-a-set-of-corpora-fresh)). Each corpus is gathered under its lease and a
fleet gather slot, so overlapping runs are safe: a corpus another host holds is skipped. The job
exits non-zero if any corpus fails. Set `GITHUB_TOKEN` (in the env file) to avoid the anonymous
GitHub rate limit ([Gathering](gathering.md)). Add a corpus the store has not seen with
`ietf-llm <name>`, run the same way. On an empty store `--all` finds nothing to gather and exits
`1`, so a schedule created before the first corpus will report failure.

### Exposure

Put a proxy in front, as under [Deployment contract](#deployment-contract). It terminates TLS on
443 and owns identity, rate limiting and quota.

- **Route `/mcp` only.** `/health` and `/metrics` are unauthenticated and share the MCP port, so
  keep them off the public hostname: probe and scrape them on the container's own port from inside
  the network.
- **Pass the `Mcp-Method` and `Mcp-Name` request headers through**
  ([Configuration reference](#configuration-reference)).
- **Set `IETF_LLM_MCP_ALLOWED_HOSTS`** to the public hostname if nothing in front validates `Host`.

### Connecting from Claude

A custom connector in claude.ai makes its requests from Anthropic's cloud, not from the user's
device, so the server needs a public HTTPS URL on the default port (443). A connector can use no
authentication, a fixed request header, or OAuth; this server implements none of them, so the proxy
in front does. Anthropic documents the details in
[Custom connectors](https://support.claude.com/en/articles/11175166-custom-connectors) and
[Authentication](https://www.claude.com/docs/connectors/building/authentication). Which plans and
clients can use custom connectors, and any limits on them, are Anthropic's to state and change;
check those pages rather than this one.

### RFC, group and catalog data

On the cloud backend the RFC tools, the group tools and `find_efforts` read singletons that the
gather job publishes to the bucket, and a replica serves them with an empty cache directory;
[Storage](storage.md#rfc-group-and-catalog-data) has the details. Until the job's first run (or
`ietf-llm --init`) has published them, those tools report "not available", which is different from
a search that found nothing.

The image is torch-free, and the `rfcs` index from the seed store records a local
`sentence-transformers/` embedding model. A replica built from this image therefore cannot embed
`search_rfc_text` queries: the tool says it is unavailable and names the model, rather than
returning "no hits". `grep_corpus` on `rfcs`, `get_rfc_section` and `search_rfc_index` do not
embed and work. Serving `search_rfc_text` from a torch-free replica needs a query-model override
that is not implemented; see [#384](https://github.com/mnot/ietf-llm/issues/384).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Exits 1 at boot | A [boot validation](#boot-time-config-validation) failure | The log names the setting. |
| `/health` is `503`, `index_probe: failed` | Local: a WAL `embeddings.db` on a read-only mount, or a truncated index. Cloud: the pointer read failed (credentials, endpoint or bucket) | Local: set `IETF_LLM_INDEX_IMMUTABLE=1` on a read-only mount; otherwise re-publish the index. The index must be on a local POSIX filesystem, never NFS or FUSE ([Storage](storage.md)). Cloud: check the credentials and the store URL; the log has the error. |
| `/health` is `200`, `store: unreachable` (cloud) | The corpora cannot be listed | Check the endpoint and credentials; the replica still serves what it has staged. |
| `/health` is `503`, `index_dir_usable: false` (cloud) | The scratch directory is missing, read-only or unusable | Fix permissions on `IETF_LLM_SCRATCH_DIR`. |
| `/health` is `200`, `index_probe: no-corpora` | No corpus gathered yet | Expected; gather on the write side. |
| Search tools return nothing or say the query could not be embedded | The embedding endpoint is unreachable | Check `IETF_LLM_EMBED_BASE_URL` and the token. |
| Replica serves stale content | The write side did not publish, or the resolve cache is stale | Compare `corpora.oldest` in `/health`. On cloud, lower `IETF_LLM_RESOLVE_TTL` and confirm the gather published; on local, confirm the sync or mount updated. |
| `grep_corpus` replies `INCOMPLETE SCAN` | A regex outran its 20 s budget | Narrow with `file_pattern` or search a literal phrase. |
| `start_gather` refused (queue full) | Backlog reached `IETF_LLM_GATHER_QUEUE_MAX` | Wait, or raise the cap and `IETF_LLM_GATHER_MAX_INFLIGHT` if upstreams tolerate it. |
| `421 Misdirected Request` | `IETF_LLM_MCP_ALLOWED_HOSTS` is set and the `Host` is not listed | List the host too (the variable replaces the whole list, so keep `loopback` for local clients), or unset the variable if a proxy validates `Host`. |
| Cloud store errors about credentials | Missing or invalid AWS credentials, or an IAM policy lacking an operation | Check `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (or the instance role) and the policy in [Storage](storage.md). |
| Concurrent gathers clobber each other on cloud | The bucket ignores conditional writes (`If-Match` / `If-None-Match`) | The control plane needs them; use an object store that supports them. |

# Operate a server

These tasks apply to an HTTP server, on a [single host](http-server.md) or in the [cloud](cloud.md).

## Watch it

`GET /health` is the readiness probe. It returns `200` when the index directory is readable and one
corpus index opens, and `503` otherwise; a server with no corpora yet is ready. On the cloud backend,
`200` means the scratch directory is writable and one read of the bucket succeeded. It makes no call
to the embedding endpoint, so an outage there doesn't flap readiness. The JSON body has:

- `status` (`ok` or `unavailable`), `version`, `index_dir_usable` (the scratch directory, on cloud),
  `index_probe` (`ok`, `no-corpora` or `failed`) and `embed_endpoint_configured`;
- `query_model`: `null` unless `IETF_LLM_QUERY_MODEL` is set; otherwise its `model` and, in `checks`,
  each index model it was checked against with `accepted`, `refused` (a different vector space, so
  those indexes keep their own model, which a torch-free server can't load) or `failed` (the model
  couldn't be loaded or reached, or the check ran out of time; retried). Empty `checks` means
  nothing has been checked yet. It doesn't affect readiness
  ([Embeddings](embeddings.md#search-an-index-built-on-device-from-a-torch-free-server));
- on cloud, `scratch_free_bytes`, and `store: unreachable` when the corpora can't be listed. That
  doesn't fail readiness, so a bucket outage doesn't recycle replicas; alert on it instead;
- `gathers_inflight`, the in-session gathers running now;
- `corpora`: `count`, `tracked`, and `oldest` and `newest` as `{corpus, last_gathered, age_seconds}`.
  A stale corpus on an otherwise healthy replica shows up in `oldest`, which on cloud can overstate
  an unread corpus's age by up to an hour;
- `last_run`, the latest `ietf-llm refresh`, or `null` if none has finished: `started_at`, `ended_at`,
  `age_seconds`, `version`, counts of corpora `gathered`, `fresh` (not due), `busy` (held by another
  gatherer), `retired` (by `--used-within`) and `failed`, the names in `busy_corpora` and
  `failed_corpora`, and `exit_status` (1 for any failure, and for an empty store). It never affects
  readiness.

`GET /metrics` is a Prometheus scrape, with every series prefixed `ietf_llm_`. The ones to alert on:

- `tool_errors_total` and `tool_timeouts_total`, per tool, against `tool_requests_total`;
- `embed_errors_total`, for a remote endpoint;
- `store_errors_total`, for the bucket;
- `fleet_last_run_age_seconds`, the time since the last `refresh` finished, for a gather job that
  stopped;
- `fleet_last_run_failed` and `fleet_last_run_busy`, the corpora that run failed or skipped because
  another gatherer held them, and `fleet_last_run_exit_status`.

Alert on the run's age rather than on `corpus_last_gathered_age_seconds`: `--used-within` lets an
unread corpus go stale on purpose, so a corpus's age can't tell a stopped job from a retired corpus.
Each finished `refresh` writes the record (`fleet/last-run` in the bucket, `_last-run.json` in the
cache directory on a single host), including runs with nothing to gather, and a server re-reads it
every minute. The gauges are absent until a run has finished, so alert on that too. A record
dated more than five minutes ahead of the server's clock (a gather host whose clock runs fast) is
reported with a negative `age_seconds` on `/health` and no age gauge, so the same alert fires; the
next sweep replaces it. A gauge whose stored value isn't a whole number is left out and logged. For
a daily sweep:

```yaml
- alert: IetfLlmSweepStopped
  expr: >-
    max(ietf_llm_fleet_last_run_age_seconds) > 30 * 3600
    or absent(ietf_llm_fleet_last_run_age_seconds)
  for: 15m
- alert: IetfLlmSweepFailing
  expr: min(ietf_llm_fleet_last_run_failed) > 0
  for: 30h
```

`IetfLlmSweepFailing` fires when failures outlast the next run; `for` is a day plus slack, so a next
run that finishes a few hours later than the failing one still gets to clear it. A corpus listed in
`busy_corpora` run after run is stuck behind a lease; see [Recover](#recover).

Neither path is authenticated, so probe and scrape them from inside your network. On a metered
bucket, probe every 30-60 seconds: each replica lists the bucket to check freshness.

Logs go to stderr and carry no secrets. `IETF_LLM_LOG_FORMAT=json` gives one record per line, and each
tool call logs `tool`, `status` and `duration_ms`. `IETF_LLM_LOG_LEVEL=verbose` adds gather progress,
and `IETF_LLM_DEBUG_LOG=1` writes per-request timing under `_debug/` in the cache (unredacted, on
HTTP; stdio also gets a `get_session_log` tool).

At startup the server logs a `serve posture:` line with its transport, embedding backend, store and
gather settings. It exits 1 with the reason when:

- in-session gather and an immutable index are both enabled;
- in-session gather is on with an on-device model, no torch and embedding not disabled;
- a remote model has no `IETF_LLM_EMBED_BASE_URL`;
- the store settings conflict (`IETF_LLM_STORE_BACKEND=cloud` with no `IETF_LLM_STORE_URL`, or
  `local` with one), the URL isn't `s3://`, or the scratch directory isn't writable. `ietf-llm` and
  the stdio server refuse these too, with the same message.

SIGTERM (what `docker stop` and Kubernetes send) and SIGINT stop the server's in-session gathers
first: each releases its lease and records `interrupted`. The release has a 5-second budget, inside
`docker stop`'s default 10 seconds; raise the runtime's grace period if the bucket is slow.

## Inspect the store

`ietf-llm status` shows what the configured store holds: one line per corpus, then the fleet.

```text
store: cloud, s3://ietf-llm/prod
corpus  version                      gathered           lease                     last gather  last read
quic    none (1 stored, no pointer)  -                  lapsed (host-b:812:9f2c)  failed       -
tls     20261201T030000Z-bbbbbbbb    2026-12-01 03:00Z  free                      done         2026-12-07 22:10Z
gather slots: none in use
last sweep: ended 2026-12-08 03:00Z, exit 0: 1 gathered, 2 not due, 0 busy, 0 retired, 0 failed
mirrors confirmed: _rfc 2026-12-08 02:00Z, rfcs 2026-12-01 02:00Z, _catalog 2026-12-08 02:00Z, _groups never, _attendance 2026-12-08 02:00Z
```

- `version` is the version the pointer names, and `gathered` when it was gathered. `none (N stored,
  no pointer)` is a first gather that failed after uploading; see [Recover](#recover).
- `lease` names the gather lease's holder and when it expires. `lapsed` is a holder that stopped
  renewing, and any gather may take it over. On the local backend the column says whether the gather
  lock is `held` or `free`.
- `last gather` is the state the corpus's last gather recorded, as `gather_status` reports it.
- `last read` is when a reader last opened the corpus, if reads are recorded
  (`IETF_LLM_RECORD_ACCESS`).
- `gather slots` lists the fleet-wide slots in use (`IETF_LLM_GATHER_MAX_INFLIGHT`), and `last
  sweep` the record `/health` reports as `last_run`.
- `mirrors confirmed` says when each shared mirror was last confirmed current: RFC metadata (`_rfc`),
  RFC full text (`rfcs`), the effort catalog (`_catalog`), the chartered groups (`_groups`) and the
  attendance record (`_attendance`).

On the local backend the first line names the cache directory instead of the bucket.

`ietf-llm versions NAME` lists a corpus's stored versions, oldest first, with when each was gathered
and which is current. A version with no manifest is an upload that didn't finish. A publish keeps
the current version and the one before it (`IETF_LLM_RETAIN_VERSIONS`).

Both commands only read. On the cloud backend `status` lists the bucket's corpora once, then for each
corpus lists its keys, reads its pointer, lease, gather status and access stamp, and lists the names
of its versions (one request, whatever their size). It also reads the gather slots and the last
sweep, and each shared mirror's pointer, then when it was last confirmed if the pointer exists: 4 to
8 requests for the four mirrors. `versions` lists the names the same way, then checks each
version's manifest, one request apiece.

`--json` prints the same report as JSON, with `null` where the table shows `-`. Times are UTC ISO
8601 strings. `status --json` has:

- `backend`, and `store` (the bucket URL) or `cache` (the local directory);
- `corpora`, one object per corpus: `corpus`, `version`, `gathered_at`, `versions` (how many are
  stored), `pointerless`, `lease` (`owner`, `acquired_at`, `expires_at`, and `state`: `live`,
  `lapsed` or `released`; `null` without a lease record), `lock` (`held`, `free` or `unknown` on the
  local backend, `null` on cloud), `gather_state`, `gather_updated` and `last_access`;
- `slots`, one object per gather slot entry: `owner`, `corpus`, `expires_at` and `live`;
- `last_run`, the latest sweep's `started_at`, `ended_at`, `host`, `version`, `gathered`, `fresh`,
  `busy`, `retired`, `failed`, `busy_corpora`, `failed_corpora` and `exit_status`, as described
  under [Watch it](#watch-it), or `null`;
- `singletons`, each mirror's name mapped to when it was last confirmed current.

`versions --json` has `corpus` and `versions`, a list of `version`, `gathered_at`, `complete` and
`current`.

## Size it

Measure resident size with your corpora loaded, then add room for:

- Regex `grep_corpus` scans. Each runs in its own process with no memory limit, so allow for
  `IETF_LLM_SCAN_CONCURRENCY` (4) of them at once.
- In-session gathers, each a child process: `IETF_LLM_GATHER_MAX_INFLIGHT` (3).
- The RFC full-text index, about 650 MB on disk, on a gather host as well as a replica.
- Indexes on tmpfs, which count as memory.

## Upgrade

1. Install the new version: `pipx upgrade ietf-llm`, or a new image tag.
2. Restart the server. Replicas can go one at a time.
3. Re-gather if the release notes say a release changes what gather writes (thread files, digests,
   group metadata). Existing caches keep the old content until then:

   ```bash
   ietf-llm refresh
   ```

   On the cloud backend, replicas see the new content only after the gather publishes it.
4. If a tool says its index needs a gather, gather that corpus. Indexes upgrade in place when they
   can; a read-only or immutable index can't, and a changed embedding model re-embeds on the next
   gather.

Changes to how tools render results need no re-gather.

## Back up

- **Local:** the settings in `~/.config/ietf-llm/` are small, so keep a copy (`config.json`, and
  each corpus's saved flags in `<corpus>/gather.json`). Everything in the cache can be gathered again
  except mailing-list mail that has aged out of the `--months` window, which the IETF's servers
  won't give back. Back up `imap-cache/` in the cache directory;
  [Back up the mail cache](http-server.md#back-up-the-mail-cache) has a timer for it and the restore
  steps.
- **Cloud:** back up the bucket prefix. It holds the published corpora, the saved flags for each, and
  the stored mail. Scratch directories hold nothing that isn't in the bucket.

To restore:

- **Local:** copy the settings and `imap-cache/` back, then gather each corpus that has saved flags
  by name. `refresh` won't find them, since it looks for gathered files.
  [Back up the mail cache](http-server.md#back-up-the-mail-cache) has the commands.
- **Cloud:** pause the scheduled `refresh` and make sure no gather is running, copy the prefix back
  with its keys unchanged, then run `ietf-llm status`. Each corpus should show a version. One
  showing `none (N stored, no pointer)` lost its pointer in the copy; `ietf-llm rollback NAME`
  points it at its newest complete version. Restored data gets no grace period: a version's age
  comes from its id, so it is already old. `refresh` still leaves it alone, because it never deletes
  a corpus that has a complete version (one with a manifest); it logs a warning naming `rollback`
  and `rm` instead. A copy that runs in parallel (rclone, `aws s3 sync`) can land the versions
  before the pointers, which is why `refresh` should stay paused until it finishes.

## Recover

Gathers on the cloud backend run under a one-hour lease per corpus, renewed while they work, and a
publish is all or nothing, so a failed gather leaves the previous version serving, and recovery is
usually a re-run:

- **Another host holds the lease** (a CLI gather exits non-zero, `refresh` skips the corpus,
  `start_gather` says *already running*): wait, and poll `gather_status`.
- **A gatherer died** (`gather_status` shows `interrupted`, which appears once the lease lapses, up to
  an hour after the last renewal): re-run.
- **The log says it lost the lease, or that nothing was published**: the lease was taken over, or the
  version pointer moved, mid-gather. Re-run, and check bucket reachability if it recurs.
- **`GatherCacheRestoreError`**: stored mailing-list mail couldn't be read from the bucket, and
  publishing without it would drop threads. Re-run once the bucket is reachable.

A host killed outright (SIGKILL, power loss) leaves its lease standing until it expires. To free it
sooner, once you're sure nothing is gathering that corpus, run `ietf-llm unlock NAME`. It shows the
holder and when the lease expires, asks, then releases the lease and the holder's gather slot. A
gather that was still running after all stops at its next renewal without publishing, and a holder
that renews while you're answering keeps its lease. The shared mirrors' leases are freed the same
way: `ietf-llm unlock _rfc` (or `rfcs`, `_catalog`, `_groups`, `_attendance`).

If a gather published something bad, `ietf-llm rollback NAME` makes the previous complete version
current again, or the one named by `--to VERSION` (`ietf-llm versions NAME` lists them). The
previous version is the newest complete one older than the version the pointer names, even if that
version's files are gone; it never moves forward on its own, so to return to a newer version, name
it with `--to`. With no pointer, it takes the newest complete version. Replicas
switch within `IETF_LLM_RESOLVE_TTL` seconds, and the next gather publishes over it as usual,
keeping the version you rolled back to as its previous one. Rollback is refused while a gather holds
the corpus's lease, since that gather's publish would replace it. With `--force` it goes ahead: a
gather whose publish has already started then fails to publish, and one that hasn't publishes over
the rollback.

A first gather that failed leaves keys but no published version (`ietf-llm status` shows `none (N
stored, no pointer)`), and each bucket listing then costs an extra request for that corpus.
`ietf-llm refresh` removes them, as `rm` would, once the newest version and the lease are more than a
day old. It skips a corpus whose lease is live, and holds the lease while it deletes. It also skips,
with a warning, one that has a complete version, which a gather killed just before publishing can
leave. To remove them
sooner, run `ietf-llm rm NAME`, then gather again. `rm` deletes everything the bucket holds for one
corpus: its pointer, versions, gather status, access stamp, saved flags, stored mail, stored HTTP
responses (the ETag cache) and its entry in the routing table. Stored mail older than the `--months`
window can't be fetched again. It holds the corpus's lease while it deletes, renewing it as it goes,
so it's refused while a gather holds it. If the lease is taken from it (by `unlock`), it stops, and
running it again finishes the job. It leaves each gather host's local cache alone. Where only an
access stamp is left, written by a replica that read the corpus after it was removed, `rm` deletes
that.

`unlock` and `rm` ask before changing anything. A script passes `--yes`; without it they refuse to
run when not attached to a terminal.

## Next steps

- [Troubleshooting](troubleshooting.md).
- [Reference](reference.md) for every setting named above.

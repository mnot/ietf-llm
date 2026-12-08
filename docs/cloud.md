# Deploy a hosted service

A hosted service has several replicas behind a load balancer. An S3-compatible *bucket* holds every
published version of every corpus. A scheduled *gather job* reads the IETF's servers and publishes
to it. *Replicas* read from the bucket, never contact the IETF, and share no state, so add as many
as you need. They see a publish within `IETF_LLM_RESOLVE_TTL` seconds (10 by
default).

## What to provision

- **An S3 bucket that enforces conditional writes** (`If-None-Match: *` and `If-Match` on
  `PutObject`), from AWS or any other service with the S3 API. The cloud store relies on them for
  leases and publishing, and a bucket that ignores them lets two hosts gather one corpus at once;
  `ietf-llm doctor` (step 2) fails such a bucket. There's no adapter for Google Cloud Storage, Azure
  Blob or any other non-S3 store, and none is planned.
  Don't add an age-based lifecycle expiry rule; it would delete content that's still current. On AWS, do add an
  `AbortIncompleteMultipartUpload` rule (after 2 days, say): nothing else removes the parts of an
  upload that failed, and they're billed. How R2 and MinIO treat incomplete uploads is unverified.
- **Credentials** from the standard AWS environment or instance-role chain.
  - Gather job: `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` and `s3:AbortMultipartUpload` on
    `arn:aws:s3:::BUCKET/PREFIX/*`, and `s3:ListBucket` and `s3:ListBucketMultipartUploads` on
    `arn:aws:s3:::BUCKET`. `s3:ListBucket` can take an `s3:prefix` condition of `PREFIX/*` if the
    role shares the bucket. Without `s3:DeleteObject`, old versions are never removed and each publish
    logs a warning.
  - Replica: read and list the same, plus `s3:PutObject` on `PREFIX/corpora/*/access`, the key
    that records which corpora get read, for `--used-within`. Without it, reads go
    unrecorded and `--used-within` skips nothing, with a warning.
  - The `rollback`, `unlock` and `rm` commands ([Recover](operating.md#recover)) need the gather
    job's credentials; the replica's aren't enough.
- **An embedding endpoint** ([Embeddings](embeddings.md#use-a-remote-endpoint)). The container image
  has no torch. `search_rfc_text` can't embed its query on a torch-free replica and says so, unless
  `IETF_LLM_QUERY_MODEL` names an endpoint model that reproduces the RFC index's vectors
  ([Embeddings](embeddings.md#search-an-index-built-on-device-from-a-torch-free-server)); the other RFC
  tools work either way.
- **Scratch space** on each host, in `IETF_LLM_SCRATCH_DIR` (default `<cache dir>/.scratch`), on a
  local filesystem such as tmpfs or ext4, since NFS and EFS refuse the `flock` its cleanup needs. It
  holds the corpora the host serves, with room for a second copy of each while a new version
  arrives. A replica that serves the RFC full text also stages its index there (about 650 MB), on
  first use, and the gather job's host stages it before publishing it. Scratch on tmpfs counts as
  memory.
- **Network access.** Replicas need HTTPS to the bucket and the embedding endpoint, and nothing
  else. The gather job also needs [what a gather contacts](gathering.md#what-a-gather-contacts).
- **A proxy** for TLS, authentication, rate limiting and quota, as in
  [Run a shared server](http-server.md).

## Steps

1. Create the bucket and credentials, then three env files, each readable only by you. Passing
   secrets as `-e NAME=value` leaves them in shell history and `docker inspect`; an instance or task
   role avoids holding AWS keys at all. Replicas get the shared file and their own, and never the
   job's.

   `ietf-llm.env`, for the job and the replicas:

   ```
   IETF_LLM_STORE_URL=s3://your-bucket/ietf-llm
   IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
   IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
   IETF_LLM_EMBED_TOKEN=...
   ```

   `job.env`, for the gather job only: the write credentials (`AWS_ACCESS_KEY_ID` and
   `AWS_SECRET_ACCESS_KEY`) and `GITHUB_TOKEN`. `replica.env`: the replicas' credentials. Add
   `IETF_LLM_STORE_ENDPOINT_URL` to `ietf-llm.env` for a non-AWS service such as R2.

2. From the job host, check the deployment, then gather the first corpus. The image is `ghcr.io/mnot/ietf-llm:X.Y.Z`, tagged with
   the release version, as listed under the repository's Packages (`latest` follows plain releases;
   pin a version for anything you depend on). It's `linux/amd64` only; `docker build -t ietf-llm .`
   builds your own. Use `--entrypoint ietf-llm` to run the CLI from it.

   ```bash
   docker run --rm --entrypoint ietf-llm --env-file ietf-llm.env --env-file job.env ghcr.io/mnot/ietf-llm:X.Y.Z doctor --embed
   docker run --rm --entrypoint ietf-llm --env-file ietf-llm.env --env-file job.env ghcr.io/mnot/ietf-llm:X.Y.Z gather httpbis
   ```

   `doctor` reads the settings the server reads and reports each check as passed, failed (with the
   fix) or skipped; it exits non-zero if any fails. It needs the job's credentials, since it writes
   and deletes a few objects under `doctor/` in the bucket. `--embed` also calls the embedding
   endpoint. Run it again after changing the bucket or its policy.

   A corpus with nothing published yet starts from the [seed store](seed-store.md) when it covers it.

3. Schedule the sweep, daily for example. It re-gathers each corpus that readers have used in the last
   30 days, and publishes the RFC-series and chartered-group data the replicas need. Each corpus is
   gathered under a lease, so overlapping runs are safe: one that another host holds is skipped. The
   job exits non-zero if any corpus fails, and on an empty store.

   ```bash
   docker run --rm --entrypoint ietf-llm --env-file ietf-llm.env --env-file job.env ghcr.io/mnot/ietf-llm:X.Y.Z refresh --used-within 30
   ```

4. Start replicas. The image serves on port 8000 by default. Publish the port to the proxy's network
   only: Docker's `-p 8000:8000` exposes it on every interface. [The image](#the-image) has a
   read-only variant. Without Docker, install `ietf-llm[s3]`, set the `ietf-llm.env` and
   `replica.env` settings, and run the server as in
   [Run a shared server](http-server.md).

   ```bash
   docker run -d -p 127.0.0.1:8000:8000 --env-file ietf-llm.env --env-file replica.env ghcr.io/mnot/ietf-llm:X.Y.Z
   ```

5. Check a replica.

   ```bash
   curl http://127.0.0.1:8000/health
   ```

   `index_probe` is `no-corpora` until step 2 has published, and the RFC and chartered-group tools say
   "not available" until step 3 has run once (or `ietf-llm init` has).

6. [Connect clients](clients.md#http) through the proxy.

## The image

The image runs as UID 10001, binds `0.0.0.0` (so the port is reachable, hence step 4), logs JSON, and
has a health check on `/health`. Writable state is `/var/lib/ietf-llm` (`cache/`, `config/`,
`scratch/`). A replica can run with `--read-only` and three tmpfs mounts, as CI does. Use a volume at
`/var/lib/ietf-llm` instead if scratch won't fit in RAM; a bind-mounted host directory there must be
owned by `10001:10001`.

```bash
docker run -d -p 127.0.0.1:8000:8000 --read-only --tmpfs /tmp --tmpfs /home/ietf-llm:uid=10001,gid=10001 --tmpfs /var/lib/ietf-llm:uid=10001,gid=10001 --env-file ietf-llm.env --env-file replica.env ghcr.io/mnot/ietf-llm:X.Y.Z
```

A replica copies a corpus into scratch the first time it serves it, so the first call after a cold
start is slow, and a platform that scales to zero pays that on every wake. A platform that sleeps an
idle instance also loses any unpublished in-session gather. Leave in-session gather off and gather
from the job; if you must enable it, keep the instance awake for the longest gather, using
`gathers_inflight` from `/health`.

## From a stdio client

A stdio client can read the bucket directly, which suits one person on several machines. Install
everything together, because a later reinstall with only one extra drops the other:

```bash
pipx install 'ietf-llm[local-embeddings,s3]'
```

The index records its model, so the corpora must have been gathered with the on-device model; a bucket
built with a remote one needs the remote settings here instead. Set `store_url` in
`~/.config/ietf-llm/config.json`, which the CLI and the client's server both read;
`IETF_LLM_STORE_BACKEND=local` in the environment points one command at the local cache instead.
Credentials come from the standard AWS chain: a shared `~/.aws/credentials` profile works, and
exported variables don't reach a GUI client. For R2 or MinIO, also set
`IETF_LLM_STORE_ENDPOINT_URL`, which is environment only, so pass it through the client
(`claude mcp add -e NAME=value`). Use read-only credentials unless this machine gathers.

## Next steps

- [Operating](operating.md): metrics, upgrades, backup, recovery.
- [Embeddings](embeddings.md) and [Storage](storage.md).
- [Troubleshooting](troubleshooting.md).

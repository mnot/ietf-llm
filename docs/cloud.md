# Deploy a hosted service

**For:** an operator running `ietf-llm` for many users, with several replicas behind a load balancer.
**You end up with:** one scheduled gather job that publishes corpora to an S3-compatible bucket, and
any number of stateless server replicas that serve what's published.

A **bucket** holds every published version of every corpus. The **gather job** reads the IETF's
servers and publishes to it. **Replicas** read from the bucket, never talk to the IETF, and share no
state, so add as many as you need. They see a publish within `IETF_LLM_RESOLVE_TTL` seconds (10 by
default).

## What to provision

- **A bucket that supports conditional writes** (`If-Match` and `If-None-Match`): AWS S3 and
  Cloudflare R2 do. The cloud store relies on them for leases and publishing, and a store that
  ignores them lets two hosts gather one corpus at once. To test any other, run
  `scripts/r2_conditional_write_check.py` against it (the script's header lists the variables).
  Don't add an age-based lifecycle expiry rule; it would delete content that's still current.
- **Credentials** from the standard AWS environment or instance-role chain.
  - Gather job: `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on
    `arn:aws:s3:::BUCKET/PREFIX/*`, and `s3:ListBucket` on `arn:aws:s3:::BUCKET`.
  - Replica: read and list the same, plus `s3:PutObject` on `PREFIX/corpora/*/access`. That key
    records which corpora get read, for `--used-within`. Set `IETF_LLM_RECORD_ACCESS=off` instead to
    give replicas read-only access; the sweep then falls back to gather times.
- **An embedding endpoint** ([Embeddings](embeddings.md#use-a-remote-endpoint)). The container image
  has no torch. `search_rfc_text` can't embed its query on a torch-free replica and says so; the other
  RFC tools work.
- **Scratch space** on each host, in `IETF_LLM_SCRATCH_DIR`: the corpora it serves, with room for a
  second copy of each while a new version arrives. A replica that serves the RFC full text also
  stages its index there (about 650 MB), on first use. Scratch on tmpfs counts as memory.
- **Network access.** Replicas need HTTPS to the bucket and the embedding endpoint, and nothing
  else. The gather job also needs [what a gather contacts](gathering.md#what-a-gather-contacts).
- **A proxy** for TLS, authentication, rate limiting and quota, as in
  [Run a shared server](http-server.md).

## Steps

1. Create the bucket and credentials. Put the shared settings in an env file readable only by you
   (`ietf-llm.env`). Passing secrets as `-e NAME=value` leaves them in shell history and
   `docker inspect`; an instance or task role avoids holding AWS keys at all.

   ```
   IETF_LLM_STORE_BACKEND=cloud
   IETF_LLM_STORE_URL=s3://your-bucket/ietf-llm
   IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
   IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
   IETF_LLM_EMBED_TOKEN=...
   AWS_ACCESS_KEY_ID=...
   AWS_SECRET_ACCESS_KEY=...
   ```

   Add `IETF_LLM_STORE_ENDPOINT_URL` for a non-AWS service such as R2, and `GITHUB_TOKEN` for the
   gather job. Without the container image, also set `IETF_LLM_SCRATCH_DIR` and install
   `pipx install 'ietf-llm[s3]'`.

2. Gather the first corpus from the job host. The image is `ghcr.io/mnot/ietf-llm:X.Y.Z`, tagged with
   the release version (`latest` follows plain releases; pin a version for anything you depend on).
   It's `linux/amd64` only; `docker build -t ietf-llm .` builds your own. Use `--entrypoint ietf-llm`
   to run the CLI from it.

   ```bash
   docker run --rm --entrypoint ietf-llm --env-file ietf-llm.env ghcr.io/mnot/ietf-llm:X.Y.Z httpbis
   ```

   A corpus with nothing published yet starts from the [seed store](seed-store.md) when it covers it.

3. Schedule the sweep, daily for example. It re-gathers each corpus that readers have used in the last
   30 days, and publishes the RFC-series and chartered-group data the replicas need. Each corpus is
   gathered under a lease, so overlapping runs are safe: one that another host holds is skipped. The
   job exits non-zero if any corpus fails, and on an empty store.

   ```bash
   docker run --rm --entrypoint ietf-llm --env-file ietf-llm.env ghcr.io/mnot/ietf-llm:X.Y.Z --all --used-within 30
   ```

4. Start replicas. The image serves on port 8000 by default. Publish the port to the proxy's network
   only: Docker's `-p 8000:8000` exposes it on every interface.

   ```bash
   docker run -d -p 127.0.0.1:8000:8000 --env-file ietf-llm.env ghcr.io/mnot/ietf-llm:X.Y.Z
   ```

5. Check a replica.

   ```bash
   curl http://127.0.0.1:8000/health
   ```

   `index_probe` is `no-corpora` until step 2 has published, and the RFC and chartered-group tools say
   "not available" until step 3 has run once (or `ietf-llm --init` has).

6. [Connect clients](clients.md#http) through the proxy.

## The image

It runs as UID 10001, binds `0.0.0.0` (so the port is reachable, hence step 4), logs JSON, and has a
health check on `/health`. Writable state is `/var/lib/ietf-llm` (`cache/`, `config/`, `scratch/`); a
replica runs with `--read-only` and tmpfs mounts for `/tmp` and `/home/ietf-llm`, as CI does. A
bind-mounted host directory at the data path must be owned by `10001:10001`.

A replica copies a corpus into scratch the first time it serves it, so the first call after a cold
start is slow, and a platform that scales to zero pays that on every wake. A platform that sleeps an
idle instance also loses any unpublished in-session gather. Leave in-session gather off and gather
from the job; if you must enable it, keep the instance awake for the longest gather, using
`gathers_inflight` from `/health`.

## Next steps

- [Operating](operating.md): metrics, upgrades, backup, recovery.
- [Embeddings](embeddings.md) and [Storage](storage.md).
- [Troubleshooting](troubleshooting.md).

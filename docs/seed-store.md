# Seed store

The seed store is a static, public mirror of prebuilt corpora at `https://seed-store.mnot.net/`. When
you gather a corpus it covers, the gather starts from the snapshot and fetches only what changed
since. It also supplies the RFC-series full text that `ietf-llm init` installs. Seeding is on by
default and happens during a gather; on a stdio server, `list_corpora` also looks up the catalogue
there. If the host is unreachable or doesn't list your corpus, the gather runs from scratch.

A gather seeds when there's no local copy, or when the local copy is more than 60 days behind the
snapshot and the snapshot covers what you asked for (`IETF_LLM_SEED_STALE_DAYS` changes the 60). On
the cloud backend only a corpus with nothing published yet seeds. Mailing lists are re-read from the
IETF either way.

The snapshots' search indexes use the default on-device model. If you use a
[remote model](embeddings.md), the gather takes the snapshot's text and builds the index itself. You
still save the fetching, but the first index build embeds everything.

## Turn it off

```bash
ietf-llm gather httpbis --no-seed
```

`--no-seed` applies to that run, which gathers from scratch and offline.
`ietf-llm config set seed_enabled false` (or `ietf-llm init --no-seed`) saves it, so every gather
does that and `list_corpora` skips its lookup of the snapshot catalogue;
`ietf-llm config unset seed_enabled` turns it back on. You can also set
`IETF_LLM_SEED_ENABLED=off`, or `IETF_LLM_SEED_URL=off` (or empty) to disable by URL. Any other
`IETF_LLM_SEED_URL` points gathers at your own mirror. `--refresh-base` re-pulls the snapshot even
when a local copy exists.

## Publish your own

To serve your own snapshots from a static host, you need a repository checkout
(`scripts/` isn't in the package), installed with on-device embeddings into a virtual environment you
run the script from, because a store holds one model. You also need somewhere that serves files over
HTTPS (a web server, S3 or R2, GitHub Pages).

1. Choose the members and publish them in one run. The store remembers the members, so later runs
   need only `--prune`. `--add CORPUS [--months N]` adds a member and `--remove CORPUS` drops one;
   `--add _groups` adds the chartered-group mirror and `--add _attendance` the attendance record,
   which has no index and so publishes only alongside an indexed member. Each member is gathered, so
   a first run is slow. Add `--dry-run` to see the plan, or `--no-gather` to publish the cache as it is. A second run into
   the same store waits for the first.

   ```bash
   python scripts/publish_seeds.py ~/seed-store --add httpbis --add tls --prune
   ```

2. Sync the whole base directory to the host, under a hostname you can repoint later. Give `*.tar.gz`
   files `Cache-Control: public, max-age=31536000, immutable`, and `index.json` and `manifest.json` a
   TTL of a few minutes, since only those change.

   Copy the bundles first, then every `manifest.json`, then `index.json`. Each names files from the
   step before, and rsync puts each file in place as soon as it arrives, so a single pass can serve
   a manifest before its bundle or an index before its manifests. From the checkout,
   `make sync-seeds SEED_STORE=~/seed-store SEED_DEST=host:/var/www/seed/` runs:

   ```bash
   rsync -a --exclude .publish.lock --exclude manifest.json --exclude index.json \
     ~/seed-store/ host:/var/www/seed/
   rsync -a --include '*/' --include manifest.json --exclude '*' ~/seed-store/ host:/var/www/seed/
   rsync -a --include '*/' --include index.json --exclude '*' ~/seed-store/ host:/var/www/seed/
   ```

3. Point clients at it.

   ```bash
   export IETF_LLM_SEED_URL=https://host/seed/
   ```

   Or set `"seed_url"` in `~/.config/ietf-llm/config.json`.

4. Repeat steps 1 (without the `--add` flags) and 2 on a schedule, monthly for the 12-month window.
   After a release that changes the index format, republish every member.

The RFC full text (`rfcs`) lives in its own store under `rfcs/`, built from the index
[rfc.fyi](https://github.com/mnot/rfc.fyi) publishes plus an RFC Editor text mirror (needs `rsync` and
disk for that mirror):

```bash
python scripts/publish_seeds.py ~/seed-store/rfcs --add rfcs
```

## Next steps

- [Gathering](gathering.md).
- [Embeddings](embeddings.md), if your model differs from the snapshots'.

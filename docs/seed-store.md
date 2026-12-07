# Seed store

**For:** anyone who wonders why a first gather is fast or wants it off, and anyone who wants to run
their own snapshots. **You end up with:** seeding on, off, or pointed at your mirror.

The seed store is a static, public mirror of prebuilt corpora at `https://seed-store.mnot.net/`. When
you gather a corpus it covers, the gather starts from the snapshot and fetches only what changed
since. It also supplies the RFC-series full text that `ietf-llm --init` installs. Seeding is on by
default and happens during a gather; on a stdio server, `list_corpora` also looks up the catalog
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
ietf-llm httpbis --no-seed
```

That's remembered across gathers; `--seed` turns it back on. Gathers then run from scratch and
offline, and `list_corpora` skips its lookup of the snapshot catalog. You can also set
`IETF_LLM_SEED_ENABLED=off`, or `IETF_LLM_SEED_URL=off` (or empty) to disable by URL. Any other
`IETF_LLM_SEED_URL` points gathers at your own mirror. `--refresh-base` re-pulls the snapshot even
when a local copy exists.

## Publish your own

For an organisation that wants its own snapshots on a static host. You need the normal install with
on-device embeddings, because a store holds one model, and somewhere that serves files over HTTPS
(a web server, S3 or R2, GitHub Pages). The publisher gathers each member itself.

1. Choose the members. The store remembers them.

   ```bash
   python scripts/publish_seeds.py ~/seed-store --add httpbis --add tls
   ```

   `--add CORPUS [--months N]` adds a member and `--remove CORPUS` drops one. `--add _groups` adds the
   chartered-group mirror.

2. Publish. This gathers each member incrementally, bundles what changed, and rebuilds `index.json`
   last. Add `--dry-run` to see the plan first, or `--no-gather` to publish the cache as it is.

   ```bash
   python scripts/publish_seeds.py ~/seed-store --prune
   ```

3. Sync the whole base directory to the host (every generation and `rfcs/` go together), under a
   hostname you can repoint later. Bundles (`*.tar.gz`) never change, so give them
   `Cache-Control: public, max-age=31536000, immutable`; `index.json` and `manifest.json` change on
   every publish, so a few minutes' TTL.

   ```bash
   rsync -a ~/seed-store/ host:/var/www/seed/
   ```

4. Point clients at it.

   ```bash
   export IETF_LLM_SEED_URL=https://host/seed/
   ```

   Or set `"seed_url"` in `~/.config/ietf-llm/config.json`.

5. Repeat on a schedule, monthly for the 12-month window. A release that changes the index format
   starts a new `v<N>` generation under the base: republish every member afterwards.

The RFC full text (`rfcs`) lives in its own store under `rfcs/`, built from the index
[rfc.fyi](https://github.com/mnot/rfc.fyi) publishes plus an RFC Editor text mirror (needs `rsync` and
disk for that mirror):

```bash
python scripts/publish_seeds.py ~/seed-store/rfcs --add rfcs
```

## Next steps

- [Gathering](gathering.md).
- [Embeddings](embeddings.md), if your model differs from the snapshots'.

# Choose where the data lives

**For:** anyone deciding between local disk and a bucket, or moving the cache. **You end up with:**
the backend you need and, if local, the directories where you want them.

|  | Local disk (default) | S3-compatible bucket |
|---|---|---|
| Choose it for | the CLI, a stdio server, a server on one host | several replicas that must serve the same corpora |
| Setup | none | [Cloud deployment](cloud.md) |
| Sharing | one machine (or a mount you manage) | every replica sees the same published version |
| Gathering | writes the live cache; a second gather of one corpus is refused (not on Windows) | one gatherer per corpus; readers see a new version only when it's published |

Use local unless more than one machine reads the same corpora. A bucket starts empty: caches already
gathered on disk aren't uploaded, so gather each corpus into it.

## Where things live (local)

| What | Default | Move it with |
|---|---|---|
| Gathered corpora and their search indexes, one directory per corpus | `~/.cache/ietf-llm/` | `IETF_LLM_CACHE_DIR` |
| Settings: `config.json`, and `<corpus>/gather.json` for each corpus's saved flags | `~/.config/ietf-llm/` | `IETF_LLM_CONFIG_DIR` |
| Each corpus's `embeddings.db` (the search index) | beside the corpus | `IETF_LLM_INDEX_DIR` |

`ietf-llm --list` shows what's cached. A read-only consumer (a server with gathering off,
`ietf-llm-search`) needs the cache to exist and be readable; a gather needs it writable.

### Putting the index elsewhere

A busy server can keep the indexes in memory (`IETF_LLM_INDEX_DIR=/dev/shm/ietf-llm`) while the
corpora stay on disk. Indexes are SQLite databases, so:

- Keep them on a local POSIX filesystem. NFS, SMB and object-store FUSE mounts corrupt them or fail
  with "database is locked".
- A read-only mount needs `IETF_LLM_INDEX_IMMUTABLE=1`, because a normal open creates sidecar files.
  Set it only for indexes nothing rewrites in place; never while a gather is writing them.

## The bucket

One bucket holds every published version of every corpus, plus the coordination records that keep
gathers from colliding. The settings are `IETF_LLM_STORE_BACKEND=cloud`, `IETF_LLM_STORE_URL` and,
optionally, `IETF_LLM_SCRATCH_DIR`; what to provision is in [Cloud deployment](cloud.md). Per-corpus gather
settings live in the bucket, so gather hosts needn't share a config directory. The global
`config.json` stays on each host.

What to back up is in [Operating](operating.md#back-up).

## Next steps

- [Cloud deployment](cloud.md) to use a bucket.
- [Operating](operating.md) for backup and recovery.
- [Reference](reference.md#locations-and-storage) for every storage setting.

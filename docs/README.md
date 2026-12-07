# ietf-llm documentation

Answer three questions, then follow the link to the page that takes you from nothing to a working
setup. Each page ends with next steps.

## 1. Who talks to the server?

- **stdio**: one person, one machine. The MCP client starts `ietf-llm-mcp` itself.
- **HTTP**: a shared server that many clients connect to over the network.

## 2. Where do embeddings come from?

- **On-device**: the server's own CPU computes them. Needs the `local-embeddings` extra (which pulls
  in torch), no API key, works offline.
- **Remote**: an OpenAI-compatible `/v1/embeddings` endpoint that you supply. No torch, which the
  container image requires.

[Embeddings](embeddings.md) compares them.

## 3. Where does the data live?

- **Local disk**: the default, and what almost everyone wants.
- **S3-compatible bucket**: needed once more than one server reads the same corpora.

[Storage](storage.md) compares them.

## Your setup

| You want | Transport | Embeddings | Storage | Start here |
|---|---|---|---|---|
| An assistant on your own machine | stdio | on-device | local | [Quick start](stdio.md) |
| The same, without installing torch | stdio | remote | local | [Quick start](stdio.md), then [Embeddings](embeddings.md#use-a-remote-endpoint) |
| One shared server for a team | HTTP | either | local | [HTTP server](http-server.md) |
| A hosted service with several replicas | HTTP | remote | bucket | [Cloud deployment](cloud.md) |

Combinations that don't fit:

- **stdio with a bucket** works, and gains nothing unless several machines read the same corpora.
- **Several HTTP replicas on local disk** need a shared filesystem that you manage. Use a bucket.
- **A bucket with on-device embeddings** works only if every replica installs
  `local-embeddings`. The container image doesn't.

## Whichever you chose

- [Gathering](gathering.md): add corpora and keep them fresh.
- [Operating](operating.md): health, upgrades, backup, recovery.
- [Troubleshooting](troubleshooting.md): symptom, cause, fix.
- [Reference](reference.md): every command, flag and environment variable.
- [Seed store](seed-store.md): the public snapshots that make a first gather fast.
- [Search from the command line](search-cli.md): `ietf-llm-search`, no MCP client needed.
- [Architecture](architecture.md): the design, for contributors.

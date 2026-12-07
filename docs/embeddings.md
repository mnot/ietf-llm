# Choose where embeddings come from

**For:** anyone deciding how semantic search gets its vectors, or switching. **You end up with:** a
working backend and an index built with it.

Gathering builds a search index of each corpus, and search tools embed each query with the same model.
The index records which model built it, so a corpus is always searched with the model that indexed
it.

|  | On-device (default) | Remote endpoint |
|---|---|---|
| Install | `ietf-llm[local-embeddings]`, which pulls in torch | plain `ietf-llm`, no torch |
| Cost | none; about 130 MB of model weights, downloaded once | per request, on your provider's bill |
| Offline | yes, after the first download | no; search fails if the endpoint is down |
| Choose it for | one machine, or a server that can carry torch | the container image, or any torch-free install |

Switching backend, model or vector size re-embeds each corpus on its next gather. A file that fails
to embed is retried on the next gather; the gather fails only if nothing usable resulted, and a
failed model switch keeps the old index.

## Use on-device embeddings

```bash
pipx install 'ietf-llm[local-embeddings]'
```

The model (`BAAI/bge-small-en-v1.5`) downloads from Hugging Face on first use. It runs on the CPU, or
on CUDA when present. Apple Silicon's GPU (MPS) isn't used unless you ask: indexing one modest corpus
there used about 11 GB against 1-2 GB on the CPU. `IETF_LLM_EMBED_DEVICE=mps` overrides it.

An Intel Mac needs Python 3.10-3.12, because PyTorch publishes no Intel Mac wheels for 3.13 and
later. Install with `pipx install --python python3.12 'ietf-llm[local-embeddings]'`, or use a remote
endpoint.

## Use a remote endpoint

Anything that serves OpenAI-compatible `/v1/embeddings` works: a hosted service, a gateway, vLLM or
TEI. Install the plain package (`pipx install ietf-llm`), prefix the model name with `openai-embed/`,
and set the endpoint in the environment of every process that gathers or serves:

```bash
export IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
export IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
export IETF_LLM_EMBED_TOKEN=...
```

Then gather as usual (`ietf-llm httpbis`). The token is read from the environment and never written
to disk by `ietf-llm`. A GUI client doesn't inherit your shell's exports, so a stdio server gets these
through the client's `env` setting, which puts the token in plain text in that config file
([Clients](clients.md#environment-variables)). A service reads them from an env file, a unit's
`EnvironmentFile=` or the platform's secret store. For an endpoint that needs more than a bearer token, `IETF_LLM_EMBED_HEADERS` takes extra
headers as a JSON object. Raise `IETF_LLM_EMBED_CONCURRENCY` for throughput against a generous
endpoint, or lower it if the endpoint rate-limits you; the other tuning settings are in the
[reference](reference.md#embeddings). An HTTP server with a remote model refuses to start without
`IETF_LLM_EMBED_BASE_URL`.

When the endpoint is down, `search_corpus`, `search_corpora`, `read_topic`, `search_rfc_text` and
`which_corpus` return nothing or say the query couldn't be embedded, and `search_groups` and
`find_efforts` fall back to keyword ranking. The tools that read files or stored data, and
`grep_corpus`, keep working.

### Where the setting lives

The embedding model, whether to embed, and the summariser apply to every corpus. They resolve in
this order: environment, CLI flag, `~/.config/ietf-llm/config.json`, default. A flag
(`--embed-model`) is saved to that file, and the environment wins even over an explicit flag.
`--no-embed` skips the index entirely, which suits a corpus you only search with `grep_corpus`;
`--embed` undoes it.

## Summaries (optional)

`ietf-llm <corpus> --summarize` adds a one-line summary to each issue and thread in the digests.
By default it goes through Simon Willison's [`llm`](https://llm.datasette.io/), so any provider with
an `llm` plugin works, configured on the gathering host. To call a chat-completions endpoint
directly, set `IETF_LLM_SUMMARIZE_MODEL=openai-summarize/<model>` with
`IETF_LLM_SUMMARIZE_BASE_URL` and `IETF_LLM_SUMMARIZE_TOKEN`. Summaries are plain text in the cache,
so changing summariser needs no rebuild.

## Next steps

- [Gathering](gathering.md) to build an index with the backend you chose.
- [Reference](reference.md#embeddings) for every `IETF_LLM_EMBED_*` and `IETF_LLM_SUMMARIZE_*` setting.
- [Troubleshooting](troubleshooting.md) if search says it can't embed.

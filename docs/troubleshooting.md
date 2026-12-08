# Troubleshooting

For stuck gathers on the cloud backend, see [Operate a server](operating.md#recover).

## Install and connect

| Symptom | Cause | Fix |
|---|---|---|
| "On-device embeddings need the optional `local-embeddings` extra" | No torch in this install | `pipx install 'ietf-llm[local-embeddings]'`, or [use a remote endpoint](embeddings.md#use-a-remote-endpoint) |
| "No matching distribution found for torch" on an Intel Mac | PyTorch has no Intel Mac wheels for Python 3.13+ | Install under Python 3.12, or use a remote endpoint |
| The client can't find `ietf-llm-mcp` | The client's `PATH` differs from your shell's | Use the absolute path from `which ietf-llm-mcp` |
| Claude Desktop shows no `ietf-llm` tools | It reads its config only at startup | Quit and relaunch it |
| The client turns choppy during a gather | A tool call stays outstanding too long | Set `IETF_LLM_GATHER_MAX_WAIT=0` |

## Gathering

| Symptom | Cause | Fix |
|---|---|---|
| Reads refuse because the corpus is being gathered | A first gather is still running | Poll `gather_status`; a re-gather stays readable |
| A TLS certificate error | A TLS-inspecting proxy whose root isn't in the OS trust store | Point `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` at the proxy's root PEM |
| GitHub data is incomplete, with a rate-limit warning | Anonymous GitHub access allows 60 requests an hour | Set `GITHUB_TOKEN` |
| `ietf-llm gather <name>` does nothing | The corpus was gathered within the last 6 hours (less after an upstream outage) | Pass `--force` |
| `--months 0` is refused | All-history gathers are slow | Add `--force` |
| A name is rejected as a likely typo | The name isn't a group or list, and no sources are saved | Check the name, or give `--draft`, `--mailing-list` or `--github` |
| RFC or chartered-group tools say "not available" | Their data isn't installed | `ietf-llm init`; on the cloud backend, run a scheduled `ietf-llm refresh` |
| The seed store is unreachable | Network, or `--no-seed` | Not an error: the gather runs from scratch |
| `ietf-llm refresh` exits non-zero | A corpus failed, or the store is empty | The log names the corpus |
| A due corpus fails while the Datatracker is down | The name might be a Working Group, so it isn't gathered as a custom corpus | Re-run once the Datatracker is back |
| A gather fails saying a host asked us to back off | The host sent a `Retry-After` over a minute, and gets no requests until it passes (at most 15 minutes) | Re-run later |
| `--used-within` is refused | `IETF_LLM_RECORD_ACCESS=off`, so no read is recorded | Turn recording on, or drop `--used-within` |
| A gather is refused as already running | Another gather of that corpus is running on this machine | Wait for it, or poll `gather_status` |

## Search

| Symptom | Cause | Fix |
|---|---|---|
| Search returns nothing, or says the query couldn't be embedded | The embedding endpoint is unreachable, or this server can't load the index's model | Check `IETF_LLM_EMBED_BASE_URL` and the token. File and keyword tools keep working |
| `search_rfc_text` says it's unavailable | A torch-free server can't load the RFC index's on-device model, and `IETF_LLM_QUERY_MODEL` is unset or failed its check (the log says which) | Set `IETF_LLM_QUERY_MODEL` to an endpoint serving the same model ([Embeddings](embeddings.md#search-an-index-built-on-device-from-a-torch-free-server)), or install `local-embeddings`. `grep_corpus` on `rfcs` and `get_rfc_section` work meanwhile |
| A `grep_corpus` reply begins `INCOMPLETE SCAN` | A regex outran its 20-second budget | Narrow with `file_pattern`, or search a literal phrase. The reply is not a negative result |

## HTTP server

| Symptom | Cause | Fix |
|---|---|---|
| The server exits 1 at startup | A configuration check failed | The log names the setting ([list](operating.md#watch-it)) |
| `/health` is `503` with `index_probe: failed` | Local: a WAL index on a read-only mount, a truncated index, or one on NFS. Cloud: the bucket read failed | Local: `IETF_LLM_INDEX_IMMUTABLE=1` for a read-only mount; otherwise re-publish, and keep indexes on local disk. Cloud: check the credentials and store URL; the log has the error |
| `/health` is `503` with `index_dir_usable: false` (cloud) | The scratch directory is missing or read-only | Fix `IETF_LLM_SCRATCH_DIR` or its permissions |
| `/health` is `200` with `store: unreachable` (cloud) | The corpora can't be listed | Check the endpoint and credentials; the replica serves what it has |
| `/health` is `200` with `no-corpora` | Nothing is gathered yet | Expected; gather |
| `421 Misdirected Request` or `403` | `IETF_LLM_MCP_ALLOWED_HOSTS` is set and the `Host` (or `Origin`) isn't listed | List it too, keeping `loopback` if local clients need it; or unset it if the proxy validates `Host` |
| `start_gather` is refused, queue full | `IETF_LLM_GATHER_QUEUE_MAX` reached | Wait, or raise it and `IETF_LLM_GATHER_MAX_INFLIGHT` |
| A tool call times out | The 120-second deadline | Retry, or raise `IETF_LLM_TOOL_TIMEOUT` |

## Cloud backend

| Symptom | Cause | Fix |
|---|---|---|
| A replica serves stale content | The gather job didn't publish, or the lookup is cached | Compare `corpora.oldest` in `/health`; confirm the job ran; lower `IETF_LLM_RESOLVE_TTL` |
| Credential errors | Missing or invalid keys, or a policy without every right in [Deploy](cloud.md#what-to-provision) | Check the credential chain and the policy |
| Two gathers of one corpus ran at once | The bucket ignores conditional writes | Use a store that enforces them (`ietf-llm doctor` checks); see [Deploy](cloud.md#what-to-provision) |
| The first request after a restart is slow | The replica is copying the corpus into scratch | Expected; keep instances warm |

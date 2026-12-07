# Run a shared server on one host

**For:** a team that wants one `ietf-llm` server on a single machine or VM, reading a cache on that
machine's disk. **You end up with:** an MCP endpoint at `/mcp` that many clients share, kept fresh by
a scheduled gather.

For several replicas behind a load balancer, use [Cloud deployment](cloud.md). The container image
also runs here: with no store settings it uses local disk, so mount a volume at `/var/lib/ietf-llm`
(see [the image](cloud.md#the-image)).

The server has no authentication, rate limiting or quota, and with a remote endpoint each search is a
metered embedding call. Keep it behind a proxy you control.

1. Install. With on-device embeddings:

   ```bash
   pipx install 'ietf-llm[local-embeddings]'
   ```

   Or without torch, using a [remote endpoint](embeddings.md#use-a-remote-endpoint):

   ```bash
   pipx install ietf-llm
   ```

2. Gather the corpora to serve. This writes the cache that the server reads.

   ```bash
   ietf-llm httpbis
   ```

3. Start the server. `ietf-llm-mcp` takes no flags; everything is environment variables. It binds
   `127.0.0.1:8000`.

   ```bash
   IETF_LLM_MCP_TRANSPORT=http ietf-llm-mcp
   ```

   On a remote endpoint, also set `IETF_LLM_EMBED_MODEL`, `IETF_LLM_EMBED_BASE_URL` and
   `IETF_LLM_EMBED_TOKEN`. Run it under systemd or similar.

4. Check it.

   ```bash
   curl http://127.0.0.1:8000/health
   ```

5. Put a proxy in front, and widen the bind only once it's there (`IETF_LLM_MCP_HOST=0.0.0.0`; boot
   logs a warning for any non-loopback bind). The proxy must:

   - terminate TLS and handle authentication, rate limiting and quota;
   - route `/mcp` only, since `/health` and `/metrics` are unauthenticated and share the port;
   - pass the `Mcp-Method` and `Mcp-Name` request headers through.

   If nothing in front validates the `Host` header, set `IETF_LLM_MCP_ALLOWED_HOSTS` to the public
   hostname; other `Host` values then get `421 Misdirected Request`.

6. Keep the cache fresh with a scheduled gather, for example daily from cron. The server notices
   new data without a restart.

   ```bash
   ietf-llm --all --used-within 30
   ```

7. [Connect clients](clients.md#http).

In-session gather (`start_gather`) is off on HTTP. `IETF_LLM_ENABLE_GATHER=1` turns it on, which lets
any client write to the server's cache and reach the network from it.

## Next steps

- [Operating](operating.md): probes, metrics, logs, upgrades.
- [Gathering](gathering.md): add corpora; what a gather contacts.
- [Reference](reference.md#mcp-server) for every `IETF_LLM_MCP_*` setting.

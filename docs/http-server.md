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

2. For a remote endpoint, write its settings to a file only the service user can read, such as
   `/etc/ietf-llm.env`. Every process that gathers or serves needs them: load the file in your shell
   for steps 3 and 4 (`set -a; . /etc/ietf-llm.env`), in the systemd unit (`EnvironmentFile=`) and in
   the crontab entry for step 7.
   Without them a gather falls back to the on-device model and fails with an error about the
   `local-embeddings` extra.

   ```
   IETF_LLM_EMBED_MODEL=openai-embed/bge-small-en-v1.5
   IETF_LLM_EMBED_BASE_URL=https://your-endpoint/v1
   IETF_LLM_EMBED_TOKEN=...
   ```

   Skip this step for on-device embeddings.

3. Gather the corpora to serve, which writes the cache the server reads.

   ```bash
   ietf-llm httpbis
   ```

4. Start the server. `ietf-llm-mcp` takes no flags, and `--help` starts it; everything is environment
   variables. It binds `127.0.0.1:8000`. Run it under systemd or similar.

   ```bash
   IETF_LLM_MCP_TRANSPORT=http ietf-llm-mcp
   ```

5. Check it.

   ```bash
   curl http://127.0.0.1:8000/health
   ```

6. Put a proxy in front, and widen the bind only once it's there (`IETF_LLM_MCP_HOST=0.0.0.0`; boot
   logs a warning for any non-loopback bind). The proxy must:

   - terminate TLS and handle authentication, rate limiting and quota;
   - route `/mcp` only, since `/health` and `/metrics` are unauthenticated and share the port;
   - pass the `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` request headers through unchanged;
     the MCP SDK rejects a request whose headers disagree with its body.

   If nothing in front validates the `Host` header, set `IETF_LLM_MCP_ALLOWED_HOSTS` to the public
   hostname; other `Host` values then get `421 Misdirected Request`. On a workstation with no proxy,
   `IETF_LLM_MCP_ALLOWED_HOSTS=loopback` stops web pages reaching the server by DNS rebinding. The
   variable replaces the whole list, so keep `loopback` beside any other host local clients use.

7. Keep the cache fresh with a scheduled gather, for example daily from cron. The server notices
   new data without a restart.

   ```bash
   ietf-llm --all --used-within 30
   ```

   Cron doesn't read your shell profile: load the step 2 file before the command.

8. [Connect clients](clients.md#http).

In-session gather (`start_gather`) is off on HTTP. `IETF_LLM_ENABLE_GATHER=1` turns it on, which lets
any client write to the server's cache and reach the network from it.

## Next steps

- [Operating](operating.md): probes, metrics, logs, upgrades.
- [Gathering](gathering.md): add corpora; what a gather contacts.
- [Reference](reference.md#mcp-server) for every `IETF_LLM_MCP_*` setting.

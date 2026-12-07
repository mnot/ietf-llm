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
   for steps 3 and 4 (`set -a; . /etc/ietf-llm.env`), in the [systemd units](#run-it-under-systemd)
   (`EnvironmentFile=`) and in the crontab entry for step 7.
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

4. Start the server. `ietf-llm-mcp` takes only `--help` and `--version`, and ignores other
   arguments with a warning; everything else is environment variables. It binds `127.0.0.1:8000`.
   Run it under [systemd](#run-it-under-systemd) or similar.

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

7. Keep the cache fresh with a scheduled gather, for example daily from cron or a
   [systemd timer](#run-it-under-systemd). The server notices new data without a restart.

   ```bash
   ietf-llm --all --used-within 30
   ```

   Cron doesn't read your shell profile: load the step 2 file before the command.

8. [Connect clients](clients.md#http).

In-session gather (`start_gather`) is off on HTTP. `IETF_LLM_ENABLE_GATHER=1` turns it on, which lets
any client write to the server's cache and reach the network from it.

## Run it under systemd

These units run the server and a daily sweep as an `ietf-llm` user, with the cache and settings under
`/var/lib/ietf-llm` as in [the image](cloud.md#the-image). Follow this section in place of steps 1, 3,
4 and 7.

Install into a virtual environment at a fixed path (with the extra from step 1 for on-device
embeddings), since the pipx that Debian 12 and Ubuntu 24.04 package predates `pipx install --global`.
On those, `python3 -m venv` needs the `python3-venv` package. Then create the user:

```bash
sudo python3 -m venv /opt/ietf-llm
sudo /opt/ietf-llm/bin/pip install ietf-llm
sudo useradd --system --home-dir /var/lib/ietf-llm --shell /usr/sbin/nologin ietf-llm
```

To upgrade, run `sudo /opt/ietf-llm/bin/pip install --upgrade ietf-llm` and restart the server.

Add the locations and a GitHub token to `/etc/ietf-llm.env`, creating it if you skipped step 2, and
make it owned by `ietf-llm` with mode `600`. A read-only token will do. A restore needs it most: every
corpus is then gathered from scratch, with no cached responses, and anonymous access to GitHub allows
60 requests an hour.

```
IETF_LLM_CACHE_DIR=/var/lib/ietf-llm/cache
IETF_LLM_CONFIG_DIR=/var/lib/ietf-llm/config
GITHUB_TOKEN=...
```

`/etc/systemd/system/ietf-llm-mcp.service`:

```ini
[Unit]
Description=ietf-llm MCP server
Wants=network-online.target
After=network-online.target

[Service]
User=ietf-llm
StateDirectory=ietf-llm
EnvironmentFile=/etc/ietf-llm.env
Environment=IETF_LLM_MCP_TRANSPORT=http
ExecStart=/opt/ietf-llm/bin/ietf-llm-mcp
Restart=on-failure
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/ietf-llm-gather.service`:

```ini
[Unit]
Description=ietf-llm gather sweep
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=ietf-llm
StateDirectory=ietf-llm
EnvironmentFile=/etc/ietf-llm.env
ExecStart=/opt/ietf-llm/bin/ietf-llm --all --used-within 30
Nice=10
TimeoutStopSec=60
```

`/etc/systemd/system/ietf-llm-gather.timer`:

```ini
[Unit]
Description=Daily ietf-llm gather sweep

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
```

systemd won't start a sweep while the last one is still running, and `Persistent=true` runs one that
was missed while the host was down. `TimeoutStopSec` lowers systemd's 90-second default for how long
a stopping process gets to release its corpus lease before it's killed; the server needs about 8
seconds.

Start the server, gather the first corpus as `ietf-llm` (the sweep refreshes only corpora that
exist), then start the timer:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ietf-llm-mcp.service
sudo -H -u ietf-llm sh -c 'set -a; . /etc/ietf-llm.env; exec /opt/ietf-llm/bin/ietf-llm httpbis'
sudo systemctl enable --now ietf-llm-gather.timer
```

A sweep in which any corpus failed leaves `ietf-llm-gather.service` failed; `journalctl -u
ietf-llm-gather` has the log.

### On a cloud gather host

The gather service and timer also run the [cloud](cloud.md) gather job on a VM. Install
`'ietf-llm[s3]'` into the virtual environment, add the `ietf-llm.env` and `job.env` settings from cloud step 1 to `/etc/ietf-llm.env`,
and leave out the server unit. The bucket then holds the stored mail, so
[back up the bucket](operating.md#back-up) in place of the next section.

### Back up the mail cache

`/var/lib/ietf-llm/cache/imap-cache/` holds every mailing-list message the host has fetched (about
1.3 GB on one cache of 65 corpora). A gather fetches only the `--months` window, so older mail exists
nowhere else; the rest of the cache can be gathered again. Back it up with
`/var/lib/ietf-llm/config/`, which holds each corpus's saved flags.

Keep dated snapshots: a `--clear-cache` deletes a corpus's mail, and a plain mirror would copy the
deletion. With [restic](https://restic.net/), put the repository settings (`RESTIC_REPOSITORY`,
`RESTIC_PASSWORD_FILE` and the storage credentials) in `/etc/ietf-llm-backup.env`, owned by `ietf-llm`
with mode `600` (the password file too), and create the repository once:

```bash
sudo -H -u ietf-llm sh -c 'set -a; . /etc/ietf-llm-backup.env; exec restic init'
```

`/etc/systemd/system/ietf-llm-backup.service` runs as `ietf-llm`, which owns the files and gives
restic a home directory for its cache:

```ini
[Unit]
Description=Back up the ietf-llm mail cache and settings
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=ietf-llm
EnvironmentFile=/etc/ietf-llm-backup.env
ExecStart=/usr/bin/restic backup /var/lib/ietf-llm/cache/imap-cache /var/lib/ietf-llm/config
ExecStart=/usr/bin/restic forget --prune --keep-daily 7 --keep-weekly 8
```

`/etc/systemd/system/ietf-llm-backup.timer`:

```ini
[Unit]
Description=Daily ietf-llm backup

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ietf-llm-backup.timer
```

Each message is written to the cache whole, so a backup can run during a sweep.

To restore onto a new host, set it up as above without starting any units, then restore, fix the
ownership and gather. `--all` finds corpora by their gathered files, which aren't in the backup, so
the loop gathers each corpus that has saved flags. That includes any whose cache you deleted and
whose settings you didn't, so first delete the config directory of any corpus you don't want back.
Every gather threads all the mail in the cache, restored and new.

```bash
sudo sh -c 'set -a; . /etc/ietf-llm-backup.env; exec restic restore latest --target /'
sudo chown -R ietf-llm: /var/lib/ietf-llm
sudo -H -u ietf-llm sh -c 'set -a; . /etc/ietf-llm.env; for f in "$IETF_LLM_CONFIG_DIR"/*/gather.json; do /opt/ietf-llm/bin/ietf-llm "$(basename "$(dirname "$f")")"; done'
sudo systemctl enable --now ietf-llm-mcp.service ietf-llm-gather.timer ietf-llm-backup.timer
```

## Next steps

- [Operating](operating.md): probes, metrics, logs, upgrades.
- [Gathering](gathering.md): add corpora; what a gather contacts.
- [Reference](reference.md#mcp-server) for every `IETF_LLM_MCP_*` setting.

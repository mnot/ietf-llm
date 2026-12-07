# Gather corpora and keep them fresh

**For:** anyone adding corpora or keeping them current. **You end up with:** the corpora you want,
refreshed on a schedule.

A *corpus* is a named bundle of an effort's public record: charter, drafts, meetings, mailing list
archives, GitHub issues and pull requests. `ietf-llm <name>` fetches it and builds its search index.
Running it again fetches only what changed.

## Add a corpus

The name is classified for you.

| Command | Corpus |
|---|---|
| `ietf-llm httpbis` | a Working Group, Research Group, editorial group or BoF: everything above |
| `ietf-llm last-call` | a standalone list archived at mailarchive.ietf.org |
| `ietf-llm new-ids --new-drafts --months 1` | new Internet-Drafts in a rolling window (the name is a label) |
| `ietf-llm mnot --author mnot@mnot.net` | every draft one person has authored |
| `ietf-llm x-mytopic --draft draft-foo-bar` | a custom set: an `x-` name skips the group lookup |

A group's own list and active GitHub repositories are found automatically. Extend a corpus with
`--mailing-list LIST`, `--github OWNER/REPO` and `--draft NAME`, and widen it with `--months N`
(default 12). A name that matches nothing and has no sources is rejected as a likely typo. Every flag
is in the [reference](reference.md#ietf-llm).

An MCP client can gather too, through `start_gather` and `gather_status`. A stdio server has them on;
an HTTP server doesn't unless `IETF_LLM_ENABLE_GATHER=1`. Stopping the server, or closing the client
of a stdio server, stops its gathers. A second gather of a corpus that is already being gathered, from
the CLI or a client, is refused as already running.

## Refresh

```bash
ietf-llm httpbis
```

The flags you've used are saved, so a bare re-run uses them. New flags add to the saved set;
`--clear-config` starts over. A corpus gathered in the last 6 hours is skipped unless you pass
`--force` (`IETF_LLM_GATHER_MIN_INTERVAL` changes the window, in hours). A gather that hit an outage
at the Datatracker, the mail archive, `www.ietf.org` or GitHub still publishes what it got, but its
window is 30 minutes, doubling for each such gather in a row up to the full window; a clean gather
resets it.

## Schedule

`--all` refreshes every corpus the store knows about, using each one's saved flags. `--used-within`
skips corpora that no client has read recently, so the rest go stale instead of costing upstream
requests. A corpus nobody has read counts from its first gather, and the run lists what it skipped.
Reads must be recorded, so it's refused with `IETF_LLM_RECORD_ACCESS=off`. From cron, daily:

```bash
ietf-llm --all --used-within 30
```

A corpus that fails is logged and the sweep carries on; the exit status is non-zero if any failed, and
on an empty store. A corpus another gatherer holds is skipped without failing the run. Each run ends
with a `Sweep finished:` line and a record of what it did, which a server reports so you can
[alert when the sweeps stop](operating.md#watch-it). Set `GITHUB_TOKEN` (a read-only token will do) if you hit GitHub's anonymous limit
of 60 requests an hour.

Ctrl-C and SIGTERM stop a gather cleanly: it releases what it holds, publishes nothing further and
exits 130 (Ctrl-C) or 143 (SIGTERM). A second Ctrl-C exits at once; a repeated SIGTERM is ignored. A gather killed
outright leaves its cloud lease to lapse ([Recover](operating.md#recover)).

## RFC-series data

The RFC and chartered-group tools cover everything the IETF has published and belong to no corpus.
Any gather run from the command line installs their data; one started through `start_gather`
doesn't. A machine that serves but never gathers needs it installed directly:

```bash
ietf-llm --init
```

`--init` downloads about 285 MB (about 650 MB on disk, which a gather host needs too), gathers
nothing, needs a writable cache, and is safe to repeat. It's also the only way to fetch the whole
chartered-group backlog in one run; a scheduled sweep brings in one batch per daily refresh. If it
reports the RFC full text as `NOT installed`, it says why (seeding off, seed store unreachable, or a
certificate it can't verify). `ietf-llm --init --seed` turns seeding back on first, after an earlier
`--no-seed`.

A sweep refreshes the RFC-series data at most daily (hourly after a failure), so `--all` right after
another run leaves it alone.

## What a gather contacts

For firewalls and egress rules:

- `datatracker.ietf.org`, `mailarchive.ietf.org`, `www.ietf.org` and `www.rfc-editor.org`, over HTTPS.
- `imap.ietf.org` on TCP 993 (IMAPS), for mailing-list archives.
- `api.github.com` and `github.com`, over HTTPS.
- `rfc.fyi` (the RFC index) and `seed-store.mnot.net` (the [seed store](seed-store.md)).

Gathers go easy on these servers: responses are cached by ETag, and concurrent requests per host are
capped (`IETF_LLM_HTTP_MAX_DATATRACKER`, `IETF_LLM_HTTP_MAX_PER_HOST`). Behind a TLS-inspecting proxy,
see [Troubleshooting](troubleshooting.md#gathering).

## Next steps

- [Seed store](seed-store.md): why a first gather is fast, and how to turn it off.
- [Operating](operating.md): what to re-gather after an upgrade.
- [Reference](reference.md#ietf-llm): every gather flag.
- [Shell completion](reference.md#shell-completion) for corpus names.

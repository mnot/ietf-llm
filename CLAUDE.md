# ietf-llm — working notes

`docs/architecture.md` has the design; `README.md` has usage. This file is the
working context that isn't in either — conventions and gotchas learned
the hard way.

## The gate (run before every commit)

- `make test lint typecheck` must pass: `ruff check` (config in `ruff.toml`)
  and `pyrefly check` (strict preset, `pyrefly.toml`) exit zero. Judge by the
  exit code. Suppress a ruff rule with `# noqa: <code>`; ruff ignores
  `# pylint:` comments.
- **black is not in CI**, but keep `ietf_llm/` black-clean:
  `.venv/bin/black --check --target-version py313 <changed files>` before
  committing, or a later `make tidy` will churn them in an unrelated
  commit. `make tidy` formats **only `ietf_llm/`, not `tests/`** — do not
  run black over the test files; they use a compact style black fights
  and it isn't enforced there.
- Do **not** edit files `make update` overwrites from mnot/pyproject-tmpl
  (the authoritative list is `UPDATE_MAKEFILES` + `UPDATE_FILES` in
  `Makefile.pyproject`): `Makefile.pyproject`, `Makefile.venv`, `pyrefly.toml`,
  `ruff.toml`, `.isort.cfg`, `tools/partial_update.py`,
  `tools/update_python_targets.py`, `.github/workflows/publish.yml`. Each carries a
  banner saying so.
- `.github/workflows/test.yml`, `.gitignore` and `.editorconfig` are managed
  *except* inside `# === pyproject-tmpl: start "<name>" ===` regions, whose
  contents are spliced back in on update. Project-specific CI steps go in a
  region, never outside one.
- The top-level **`Makefile` is ours** — no banner, not in either update list,
  and already where `PROJECT` and the project's `test` target live. Add
  project-specific targets there rather than reaching for a bare script.

## Commit conventions

- Subject: `Added:` / `Changed:` / `Fixed:` / `Removed:` + lowercase
  summary. A pure chore (e.g. applying black) gets **no prefix** — it is
  not a changelog entry (just `Apply black formatting`).
- End the body with a `Co-Authored-By: <model> <noreply@anthropic.com>`
  trailer naming the model you are *actually* running as — use your real
  current version, not a string copied from here or an old commit.
- **Gotcha:** `git commit -m "$(cat <<'EOF' … EOF)"` breaks on an
  apostrophe in the body (`corpus's`, `typo'd`, `WG's`) — shell reports
  "unexpected EOF". Reword to avoid apostrophes, or commit another way.
- One feature per commit; PR only when asked.

## PR checklist (for reviews + before opening PRs)

Most items point to a section below for the detail — this is the scan, not
the spec. Skip an item only when you can say *why* it doesn't apply.

- **Reader-side vs write-side?** Does this change what gather *writes*? If so
  existing caches are stale until re-gathered (cloud: until *published*) —
  flag it in the PR. See the section below.
- **Local backend.** Default `local` (filesystem) path still works and is
  unchanged in behaviour? This is the path almost everyone runs.
- **Cloud backend.** Touch `store/` / S3 / the control plane? Re-check
  the CAS pointer flip, the gather lease, the `fleet/slots` semaphore, and
  the accelerator caches. See "Conventions that are load-bearing".
- **Concurrency.** Cloud is multi-host: any new shared state needs a
  CAS/lease story (no SQL, no transaction — `get` + conditional `put`). Local
  is single-process — don't assume that on cloud.
- **Efficiency.** Too much time waiting for a result (or a gather) will
  lose us users.
- **Source burden.** We need to be friendly to our back-end services: datatracker,
  GitHub, etc.
- **Read-only boundary.** Read tools stay read-only. They reach upstream
  (Datatracker, GitHub, mail archives, anything on the public Internet) only
  as one of the gated live tools, and only when gather is enabled. Our own
  infrastructure (the object store, the control plane, a configured
  embedding endpoint, the seed store) isn't upstream. New write code belongs
  only on the gather path (or the gather tools `start_gather` /
  `gather_status`, registered only when gather is enabled); a new upstream
  read is a design decision (see the conventions below). Don't materialise a
  cache from a read tool.
- **Torch-free serve path.** The serve path must stay **torch-free**
  (`tests/test_serve_torch_free.py`): remote `openai-embed/` embeddings
  (`embeddings/models.py`) and HTTP transport must keep working without
  importing torch.
- **Operability.** New failure mode that needs to be diagnosable in the cloud
  deployment? Wire it into what exists — no external logging/metrics libs, all
  hand-rolled: structured logs (`IETF_LLM_LOG_FORMAT=json`, `log.log`),
  Prometheus RED metrics at `GET /metrics` (`serve_metrics.py`), `GET /health`
  readiness, per-gather egress in `gather-metrics.json` (`net/http_metrics.py`),
  and opt-in request telemetry (`IETF_LLM_DEBUG_LOG`, `get_session_log`).
- **Dead code sweep.** Remove anything this change orphans — old branches,
  now-unused helpers, superseded config.
- **Docs.** `README.md` (usage) and `docs/architecture.md` (design) still
  accurate? Update them in the same PR.
- **Routing brain + tool docstrings.** `ietf_llm/data/mcp-instructions.md` is
  the routing brain, served to clients as the MCP `instructions` field. Update
  it and the affected tool docstrings whenever behaviour changes. (The skills
  vendored under `ietf_llm/data/skills/<name>/` are separate installed Agent
  Skills, not the routing brain — and are vendored, so edit them upstream in
  mnot/ietf-skill and re-run `make vendor-skills`; CI runs
  `make vendor-skills-check`, so drift from the pin fails the build.)
- **The gate.** `make test lint typecheck` clean, and
  `ietf_llm/` is black-clean. See "The gate" above.

## Reader-side vs write-side (matters for "does this need a re-gather?")

- Changes to how tools **render** (overview, `digest/query`,
  search, read_topic) are reader-side — existing caches benefit
  immediately.
- Changes to what gather **writes** (per-thread files / `elide_quotes`,
  `group.md`, `documents.json`, charter text, digests) are write-side —
  existing caches keep the old content until the next `ietf-llm <wg>`.
  Flag this when proposing such a change.

## Verifying

- Unit tests stub the network and embedding model. For real behaviour,
  call the `tool_*` functions directly against the gathered caches in
  `~/.cache/ietf-llm/` (`httpbis`, `tls`, `aipref`, …) — that is how most
  of the MCP work here was validated, and it catches things fixtures miss.
- **Test against real writer output, not only hand-built fixtures.** A
  digest-rendering bug slipped because `query_digest` was tested against
  synthetic tables that didn't match what the writer emits. The durable
  guard is a writer→reader round-trip: drive `generate_digests`, then
  read its bytes back through the tool.
- `_build_with_stub(wg, isolated_home)` (two args) builds an embedding
  index for a seeded cache. The stub model scores every chunk equally
  (search returns all of them — use `k`/limits to shape output).
- **`tests/test_rfc_corpus_spotcheck.py` reads the real cache**, which every
  other test is forbidden to do. It samples the installed RFC corpus against
  the RFC Editor's own text — a property no fixture can stand in for — and
  skips when the corpus or the `_rfc/text` mirror is absent, so CI never
  sees it. `IETF_LLM_RFC_SPOTCHECK=0` skips it anyway. Keep its checks ones
  that cannot fail spuriously: "every returned line exists in the source"
  holds regardless of where a section is thought to begin, whereas anything
  that reconstructs section extents by matching text will not — older RFCs
  repeat lines, and three attempts at that reported failures that were the
  metric.

## Conventions that are load-bearing

- `ietf_llm/data/mcp-instructions.md` is served to clients as the MCP
  `instructions` field — it's the routing brain. Update it (and the tool
  docstrings) whenever behaviour changes. (The installed Agent Skills live
  separately under `ietf_llm/data/skills/<name>/SKILL.md`.)
- The MCP server is read-only; gather is the only writer, bar the
  bookkeeping and index schema upgrade in `docs/architecture.md` ("The
  serve path is read-only") and the gated tools below. Keep that
  boundary. (`get_wg_file_cache_dir` *creates* the dir — use a read-only
  existence check at the tool boundary so a mistyped corpus name doesn't
  materialise a junk cache.)
  - **Upstream access is a mode, chosen by one gate.** *Upstream* is the
    sources gather reads and the public Internet; our own infrastructure
    (object store, control plane, embedding endpoint, seed store) isn't.
    `config.service.gather_enabled` picks the mode: a networked *read*
    belongs on the same side of the line as the networked *writer*, so both
    default on for stdio and off for the HTTP replica, which keeps that
    deployment off upstream. With the gate on: the **gather tools**
    (`start_gather` / `gather_status` / `stop_gather`), which write *and*
    reach upstream; the **live tools** `meeting_schedule`, `draft_status`,
    `review_record`, `posted_drafts` (Datatracker), `diff_draft` (the IETF
    draft archive) and `suggest_github_repos` (GitHub); and
    the sometimes-live `overview(live=True)`, `person_attendance` (when the
    `_attendance` record isn't gathered) and `get_rfc_info`, which
    revalidates the `_rfc/` mirror on a stale miss. The seed catalogue lookup
    in `list_corpora` reaches the seed store, which is ours, and runs only
    with gather on because it suggests corpora to gather
    (`docs/architecture.md`, "Upstream reads follow the gather gate"). Adding
    a *new* upstream read is a real design decision — argue it against that
    section — but it is a sanctioned pattern, not a boundary breach.
    With the gate off, no read reaches upstream. The gather tools default **on**
    for a local stdio server (that user can already run `ietf-llm` against the
    same cache) and **off** for the shared HTTP deployment (keeping it
    read-only); `IETF_LLM_ENABLE_GATHER` overrides either way, and an
    immutable index mount also forces the default off. When gather is
    disabled the tools aren't registered, so the HTTP surface keeps the
    boundary intact.
- **The cache is reached through a `CorpusStore` seam** (`ietf_llm/store/`):
  read tools resolve a corpus's files dir via `get_corpus_store().local_cache_dir`
  (the `corpus_files_dir` / `corpus_exists` boundary in `mcp`, which also keeps
  the read-only existence check above), and a gather publishes via
  `store.publish`. The default `local` backend is today's filesystem — no
  behaviour change. The opt-in `cloud` backend (`IETF_LLM_STORE_BACKEND=cloud`,
  `IETF_LLM_STORE_URL=s3://…`) is **object-store only**: one S3-compatible bucket
  holds both the immutable version content (the blob plane) and the control plane
  — a `KvControlPlane` over the `KvStore` compare-and-swap seam (`get` + a
  conditional `put`; no SQL, no transaction). `S3KvStore` and `S3BlobStore` share
  one `S3Bucket`. Per-corpus control lives under `corpora/<name>/{pointer,lease,
  status}`, content (and its manifest) under `corpora/<name>/versions/<version>/`,
  and the cross-corpora keys at `fleet/slots` (the gather-slot semaphore) and
  `fleet/last-run` (the latest `--all` sweep, CAS so the later finisher wins).
  The same bucket also holds the **gather accelerator caches** (`store/cache_sync.py`),
  hydrated before a gather and persisted after so an ephemeral host doesn't re-hit
  rate-limited upstreams: the ETag store (a directory of per-URL gzip bodies plus
  an index, `http_cache.py`) sharded per corpus as one tar at
  `corpora/<name>/gather-cache/http-cache.tar` (lease-serialised, plain RMW), the shared
  GitHub/datatracker identity maps at `fleet/gather-cache/` (CAS-merge), and the
  per-list IMAP `.eml` cache at
  `corpora/<name>/gather-cache/imap/<list>/` (lease-serialised; gzip-tar chunks of
  512 UIDs + an `index.json` carrying the UIDVALIDITY epoch — persist never
  replaces a chunk with fewer messages, since mail outside the window lives only
  there, and replaces a stored epoch only when the gather's sync confirmed the
  local one with the server, first archiving the old epoch's mail as an
  `epoch-<n>/` unit; `--clear-cache` deletes the stored copies via
  `clear_gather_caches`, or hydrate would restore them; see issue #260). These are gather-only (the read path never
  touches them) and best-effort — except that stored IMAP mail the store errors
  on fetching raises `GatherCacheRestoreError` and fails the gather before any
  stage runs (publishing without it would drop old threads). `_rfc/` is deferred (non-rate-limited CDN
  mirror). See issue #82.
  publish is the explicit write→read handoff (a compare-and-swap pointer flip),
  and the gather lease is cross-host. So on the cloud backend the reader-side vs
  write-side line above is mediated by *publish*: a re-gather is not visible to
  readers until it publishes a new version. See `docs/architecture.md` ("The
  storage layer").

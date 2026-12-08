PROJECT = ietf_llm


.PHONY: clean
clean: clean_py

.PHONY: lint
lint: lint_py

.PHONY: typecheck
typecheck: typecheck_py

.PHONY: tidy
tidy: tidy_py

# Most of the suite's wall time is spent waiting on subprocesses, real signal
# handling and shutdown budgets rather than on CPU, so it runs in parallel
# (pytest-xdist, one worker per CPU). Work stealing keeps a run of slow tests
# in one file (test_mcp_signals.py) from landing on a single worker.
# `make test PYTEST_WORKERS=0` runs it serially, in one process.
# --durations lists the slowest tests, so a new one that waits shows up in
# the CI log rather than only as a longer run.
PYTEST_WORKERS ?= auto

.PHONY: test
test: venv
	$(VENV)/python -m pytest -n $(PYTEST_WORKERS) --dist worksteal --durations=10 tests/

# Rewrite tests/tool_schemas.json, the snapshot of every tool as a client sees
# it, after an intended change to a tool's name, description, schema or hints.
.PHONY: tool-schemas
tool-schemas: venv
	UPDATE_TOOL_SCHEMAS=1 $(VENV)/python -m pytest -q -p no:xdist tests/test_tool_schemas.py

# Regenerate the environment tables in docs/reference.md after changing a
# setting in ietf_llm/config/registry.py.
.PHONY: env-docs
env-docs: venv
	$(VENV)/python -m ietf_llm.config.env_docs docs/reference.md

# Re-vendor the Agent Skills from mnot/ietf-skill. `make vendor-skills` tracks
# the newest upstream tag; `make vendor-skills REF=v0.4.1` pins one.
# Needs only git + curl: the repo is public, so no GitHub credentials at all.
.PHONY: vendor-skills
vendor-skills:
	./scripts/vendor-skills.sh $(REF)

# Verify the vendored skills still match the tag pinned in VENDORED.md.
# The script exits 1 for drift and 2 for "could not ask" (no network, a 5xx);
# make collapses every recipe failure to its own exit 2, so the distinction has
# to be acted on here rather than by the caller. Not being able to ask is not a
# failure -- a check that cries wolf on a bad minute at GitHub is one people
# stop reading.
.PHONY: vendor-skills-check
vendor-skills-check:
	@./scripts/vendor-skills.sh --check; code=$$?; \
	if [ $$code -eq 2 ]; then \
		echo "could not query upstream; vendored skills not checked"; \
		[ -n "$$GITHUB_ACTIONS" ] && \
			echo "::warning::vendored-skill pin not checked (could not query upstream)"; \
		exit 0; \
	fi; \
	exit $$code

# Sync a seed store to its host: `make sync-seeds SEED_STORE=~/seed-store
# SEED_DEST=host:/var/www/seed/`. rsync renames each file into place as soon as
# it arrives, in file-list order (a directory's files before its
# subdirectories), so one pass can expose a manifest.json before its bundle, or
# an index.json before the manifests it lists. Each gets a pass of its own.
SEED_RSYNC ?= rsync -a

.PHONY: sync-seeds
sync-seeds:
	@[ -n "$(SEED_STORE)" ] && [ -n "$(SEED_DEST)" ] || \
		{ echo "usage: make sync-seeds SEED_STORE=dir SEED_DEST=[host:]dir"; exit 2; }
	$(SEED_RSYNC) --exclude .publish.lock --exclude manifest.json --exclude index.json \
		$(SEED_STORE)/ $(SEED_DEST)
	$(SEED_RSYNC) --include '*/' --include manifest.json --exclude '*' \
		$(SEED_STORE)/ $(SEED_DEST)
	$(SEED_RSYNC) --include '*/' --include index.json --exclude '*' \
		$(SEED_STORE)/ $(SEED_DEST)

# Build the reference container image (see Dockerfile and docs/cloud.md).
IMAGE ?= ietf-llm:ci
# Extra `docker build` arguments, for example --build-arg VERSION=... (image.yml).
IMAGE_ARGS ?=

.PHONY: image
image:
	docker build $(IMAGE_ARGS) -t $(IMAGE) .

# Build the image, then check the properties a deployer relies on: no torch or
# sentence-transformers installed; and, from a read-only root filesystem with
# only the data directory and /tmp writable, a local-store empty-cache server
# that reports healthy and answers /health with 200 and `no-corpora`.
.PHONY: image-check
image-check: image
	@docker run --rm --entrypoint python $(IMAGE) -c \
		'import importlib.util as u, sys; bad = [m for m in ("torch", "sentence_transformers", "llm_sentence_transformers") if u.find_spec(m)]; sys.exit("installed: " + ", ".join(bad) if bad else 0)'
	@set -eu; ok=0; \
	cid=$$(docker run -d --read-only --tmpfs /tmp \
		--tmpfs /home/ietf-llm:uid=10001,gid=10001 \
		--tmpfs /var/lib/ietf-llm:uid=10001,gid=10001 \
		--health-interval=2s \
		-e IETF_LLM_EMBED_MODEL=openai-embed/probe \
		-e IETF_LLM_EMBED_BASE_URL=https://example.invalid/v1 $(IMAGE)); \
	trap 'if [ $$ok -ne 1 ]; then docker logs $$cid; fi; docker rm -f $$cid >/dev/null' EXIT; \
	for i in $$(seq 1 60); do \
		[ "$$(docker inspect -f '{{.State.Health.Status}}' $$cid)" = healthy ] && break; \
		sleep 1; \
	done; \
	[ "$$(docker inspect -f '{{.State.Health.Status}}' $$cid)" = healthy ] \
		|| { echo "image-check: container never became healthy"; exit 1; }; \
	docker exec $$cid python -c \
		'import json, urllib.request as u; r = u.urlopen("http://127.0.0.1:8000/health", timeout=3); b = json.load(r); assert r.status == 200 and b["index_probe"] == "no-corpora", b; print("image-check: ok", b)'; \
	ok=1

include Makefile.pyproject

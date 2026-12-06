# Reference image for the shared HTTP MCP server (docs/mcp-server.md,
# "Reference deployment"). It installs the `s3` extra for the cloud store
# backend and deliberately not `local-embeddings`, so there is no torch: the
# embedding backend is a remote `openai-embed/...` endpoint.
#
# The same image runs the scheduled gather job:
#   docker run --entrypoint ietf-llm <image> --all --used-within 30

FROM python:3.13-slim AS build

WORKDIR /src
COPY pyproject.toml README.md LICENSE.md MANIFEST.in ./
COPY ietf_llm ./ietf_llm
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir '.[s3]'


FROM python:3.13-slim

# Fixed IDs so a bind-mounted or pre-populated volume can be chowned to match.
RUN groupadd --system --gid 10001 ietf-llm \
    && useradd --system --uid 10001 --gid ietf-llm \
        --create-home --home-dir /home/ietf-llm --shell /usr/sbin/nologin ietf-llm \
    && mkdir -p /var/lib/ietf-llm/cache /var/lib/ietf-llm/config /var/lib/ietf-llm/scratch \
    && chown -R ietf-llm:ietf-llm /var/lib/ietf-llm

COPY --from=build /opt/venv /opt/venv

# The bind address has to be wide for the container's port to be reachable;
# keep the published port off the public Internet (docs/mcp-server.md).
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    IETF_LLM_MCP_TRANSPORT=http \
    IETF_LLM_MCP_HOST=0.0.0.0 \
    IETF_LLM_MCP_PORT=8000 \
    IETF_LLM_LOG_FORMAT=json \
    IETF_LLM_CACHE_DIR=/var/lib/ietf-llm/cache \
    IETF_LLM_CONFIG_DIR=/var/lib/ietf-llm/config \
    IETF_LLM_SCRATCH_DIR=/var/lib/ietf-llm/scratch

USER ietf-llm
WORKDIR /home/ietf-llm
EXPOSE 8000

# stdlib only (the slim image has no curl). A 503 raises, which fails the check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ['IETF_LLM_MCP_PORT'], timeout=4)"]

ENTRYPOINT ["ietf-llm-mcp"]

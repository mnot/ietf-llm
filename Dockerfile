# Reference image for the shared HTTP MCP server (docs/mcp-server.md,
# "Reference deployment"). It installs the `s3` extra for the cloud store
# backend and deliberately not `local-embeddings`, so there is no torch: the
# embedding backend is a remote `openai-embed/...` endpoint.
#
# The same image runs the scheduled gather job:
#   docker run --entrypoint ietf-llm <image> --all --used-within 30

# Pinned by digest of the multi-platform index for python:3.13-slim; bump it
# deliberately to take base-image updates.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build

WORKDIR /src
COPY pyproject.toml README.md LICENSE.md MANIFEST.in ./
COPY ietf_llm ./ietf_llm
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir '.[s3]'


FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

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

# Numeric, so an admission policy that requires a non-root user (for example
# Kubernetes `runAsNonRoot`) can verify it without being told the ID again.
USER 10001:10001
WORKDIR /home/ietf-llm
EXPOSE 8000

# stdlib only (the slim image has no curl). A 503 raises, which fails the check.
# A wildcard bind is probed on loopback; any other bind address is probed as is.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as u; h = os.environ.get('IETF_LLM_MCP_HOST', ''); h = '127.0.0.1' if h in ('', '0.0.0.0') else '[::1]' if h == '::' else '[%s]' % h if ':' in h else h; u.urlopen('http://%s:%s/health' % (h, os.environ.get('IETF_LLM_MCP_PORT', '8000')), timeout=4)"]

ENTRYPOINT ["ietf-llm-mcp"]

# Last, so changing them does not invalidate the layers above. The release
# workflow passes the tag and commit; a local build leaves the defaults.
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/mnot/ietf-llm" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

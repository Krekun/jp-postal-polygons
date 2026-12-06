# syntax=docker/dockerfile:1

ARG PYTHON_IMAGE=python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
ARG UV_IMAGE=ghcr.io/astral-sh/uv@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f

FROM ${UV_IMAGE} AS uv_bin

FROM ${PYTHON_IMAGE} AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    CONTAINER_BASE_DIGEST=sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

COPY --from=uv_bin /uv /uvx /usr/local/bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE LICENSE-DATA THIRD_PARTY_NOTICES.md ./
COPY docs/SOURCES.md ./docs/SOURCES.md
COPY src ./src
COPY config ./config

FROM base AS test
RUN uv sync --frozen --no-install-project && uv sync --frozen
COPY wrangler.jsonc ./
COPY scripts ./scripts
COPY tests ./tests
CMD ["pytest", "-v"]

FROM base AS runtime
RUN uv sync --frozen --no-dev
ENTRYPOINT ["jp-postal"]
CMD ["--help"]

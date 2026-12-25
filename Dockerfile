# Datamatic API image (DM-02): the supported factory, from the frozen uv lock, non-root.
#
# Built only by `python scripts\datamatic.py stack image`, from the allowlisted build
# workspace (never from this copy). It installs uv.lock's runtime dependencies and
# nothing else: no requirements.txt, no Redis, ChromaDB, model or assistant clients.
# Base images are pinned by digest. `stack image --offline` rebuilds it with no network.
#
# The inherited stack's Dockerfile (requirements.txt, worker and sandbox stages) is no
# longer a supported launch path; it remains in the DM-02 rollback archive.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7

FROM ${UV_IMAGE} AS uv

# ── Locked runtime dependencies ─────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS deps
ARG UV_OFFLINE=0
# A new value re-runs every dependency step (used by the offline rebuild). Not --no-cache:
# that would also hand BuildKit a fresh, empty uv cache mount.
ARG REBUILD=setup
ENV UV_NO_CONFIG=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_DEFAULT_INDEX=https://pypi.org/simple \
    UV_OFFLINE=${UV_OFFLINE}
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,id=datamatic-uv,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python3.12

# ── Test dependencies (the `test` target only; never in the runtime image) ──
FROM deps AS test-deps
RUN --mount=type=cache,id=datamatic-uv,target=/root/.cache/uv \
    uv sync --frozen --all-groups --no-install-project --python /usr/local/bin/python3.12

# ── Runtime ─────────────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS runtime
LABEL org.opencontainers.image.title="datamatic-api" \
      org.opencontainers.image.description="Datamatic API (supported factory, DM-02)"
RUN groupadd --system --gid 10001 datamatic \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin datamatic
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
COPY app/__init__.py app/__init__.py
COPY app/datamatic app/datamatic
ENV PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
# One worker: the Prometheus client runs in single-process mode.
CMD ["python", "-m", "uvicorn", "app.datamatic.factory:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--loop", "asyncio", "--no-access-log", "--no-server-header", "--log-level", "info"]

# ── Test image: database tests run inside the run's private network ─────────
FROM runtime AS test
USER root
COPY --from=test-deps /opt/venv /opt/venv
COPY pyproject.toml ./
COPY tests_datamatic tests_datamatic
USER 10001:10001
CMD ["python", "-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider", "-q", "tests_datamatic/db"]

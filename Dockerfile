# syntax=docker/dockerfile:1

# Multi-stage, uv-driven build.
#   builder -> Python dependency venv
#   runtime -> slim final image: venv + app, non-root, no build tools

ARG PYTHON_VERSION=3.12

############### builder: dependency venv ###############
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /uvx /bin/

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
# Drop bundled test suites from site-packages; they are never imported at runtime.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project \
    && find /app/.venv/lib -depth -type d \( -name tests -o -name test \) -path "*/site-packages/*/*" -exec rm -rf {} +

############### runtime: slim, non-root, app + venv ###############
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CACHE_HOME=/tmp/.cache \
    PATH="/app/.venv/bin:$PATH" \
    VIRTUAL_ENV=/app/.venv \
    PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus-multiproc

WORKDIR /app

# Runtime libraries only: unixodbc + msodbcsql18 speak to SQL Server; Pango + HarfBuzz let
# WeasyPrint shape Arabic for the needs-analysis PDF (fonts are bundled in app/). curl/gnupg are
# used once to register the Microsoft repo and are purged in the same layer.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        unixodbc \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz-subset0 \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
        | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" \
        > /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -rf /var/lib/apt/lists/*

RUN addgroup --system app && adduser --system --ingroup app app

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app app ./app
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app scripts ./scripts

USER app
EXPOSE 8000

# --no-access-log: the app already writes one structured `request_completed` line per request
# (app/core/middleware.py); uvicorn's plain-text copy doubled log volume and CPU under load.
# WEB_CONCURRENCY runs several uvicorn workers behind one container port: one
# event loop per process is the concurrency ceiling for the search endpoint.
# PROMETHEUS_MULTIPROC_DIR: every uvicorn worker writes its metric samples there and
# /metrics merges them (app/core/metrics.py). Cleared on start so a restarted container
# never reports the previous run's counters.
CMD ["sh", "-c", "rm -rf \"$PROMETHEUS_MULTIPROC_DIR\" && mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log --workers ${WEB_CONCURRENCY:-3}"]

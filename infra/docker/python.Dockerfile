# syntax=docker/dockerfile:1
# ChargeResolve's Python services (DESIGN.md section 12): one target per service, built from
# the repository root (make images; CI builds them for linux/amd64 and linux/arm64):
#   docker build -f infra/docker/python.Dockerfile --target gateway .
# Each image has only its service's packages (uv sync --package), their code, and config/ (the
# merchants, the gateway's routes, the rules, and the MCP servers' reviewed tools, as defaults
# a deployment can replace by mounting its own). No secrets: settings come from the
# environment. Runs as a non-root user.

ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

# The workspace's lock and sources; uv needs every member's pyproject.toml to check the lock.
FROM ${PYTHON_IMAGE} AS workspace
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY libs libs
COPY apps apps
COPY evals/pyproject.toml evals/pyproject.toml
COPY evals/src evals/src

FROM workspace AS build-gateway
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-gateway
FROM workspace AS build-store
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-store
FROM workspace AS build-processor
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-processor
FROM workspace AS build-carrier
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-carrier
FROM workspace AS build-support
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-support
FROM workspace AS build-stripe
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-stripe
FROM workspace AS build-api
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-api
FROM workspace AS build-worker
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package chargeresolve-worker
# Every package: the one-off tasks use the database's, the processor's (with the store's,
# carrier's, and support's), and the agents'.
FROM workspace AS build-migrate
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --all-packages

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --create-home --uid 10001 chargeresolve
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
ARG VERSION=dev
# The commit the runs are recorded with (chargeresolve_agents.rounds.run_version).
ENV CHARGERESOLVE_VERSION=${VERSION}
LABEL org.opencontainers.image.source="chargeresolve" org.opencontainers.image.version=${VERSION}
COPY libs libs
COPY config config

# The model gateway.
FROM runtime AS gateway
COPY --from=build-gateway /app/.venv .venv
COPY apps/gateway apps/gateway
USER chargeresolve
EXPOSE 8101
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8101/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_gateway.main:app", "--host", "0.0.0.0", "--port", "8101", "--timeout-graceful-shutdown", "20"]

# The simulated store, processor (with the issuer), carrier, and support desk, each with its
# MCP server; and the Stripe bridge. The processor seeds them all (chargeresolve_processor.seed).
FROM runtime AS store
COPY --from=build-store /app/.venv .venv
COPY apps/store apps/store
USER chargeresolve
EXPOSE 8102
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8102/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_store.main:app", "--host", "0.0.0.0", "--port", "8102", "--timeout-graceful-shutdown", "20"]

FROM runtime AS processor
COPY --from=build-processor /app/.venv .venv
COPY apps/store apps/store
COPY apps/carrier apps/carrier
COPY apps/support apps/support
COPY apps/processor apps/processor
USER chargeresolve
EXPOSE 8103
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8103/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_processor.main:app", "--host", "0.0.0.0", "--port", "8103", "--timeout-graceful-shutdown", "20"]

FROM runtime AS carrier
COPY --from=build-carrier /app/.venv .venv
COPY apps/store apps/store
COPY apps/carrier apps/carrier
USER chargeresolve
EXPOSE 8104
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8104/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_carrier.main:app", "--host", "0.0.0.0", "--port", "8104", "--timeout-graceful-shutdown", "20"]

FROM runtime AS support
COPY --from=build-support /app/.venv .venv
COPY apps/store apps/store
COPY apps/support apps/support
USER chargeresolve
EXPOSE 8105
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8105/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_support.main:app", "--host", "0.0.0.0", "--port", "8105", "--timeout-graceful-shutdown", "20"]

FROM runtime AS stripe
COPY --from=build-stripe /app/.venv .venv
COPY apps/store apps/store
COPY apps/carrier apps/carrier
COPY apps/support apps/support
COPY apps/processor apps/processor
COPY apps/stripe_bridge apps/stripe_bridge
USER chargeresolve
EXPOSE 8106
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8106/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_stripe.main:app", "--host", "0.0.0.0", "--port", "8106", "--timeout-graceful-shutdown", "20"]

# The console's API, which decides through the same functions as the command line.
FROM runtime AS api
COPY --from=build-api /app/.venv .venv
COPY apps/agents apps/agents
COPY apps/api apps/api
USER chargeresolve
EXPOSE 8107
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8107/healthz', timeout=2)"]
CMD ["uvicorn", "chargeresolve_api.main:app", "--host", "0.0.0.0", "--port", "8107", "--timeout-graceful-shutdown", "20"]

# The worker: the disputes' workflows and the rounds, as Temporal activities. No HTTP port.
FROM runtime AS worker
COPY --from=build-worker /app/.venv .venv
COPY apps/agents apps/agents
COPY apps/worker apps/worker
USER chargeresolve
CMD ["python", "-m", "chargeresolve_worker"]

# The one-off tasks (make aws-up), each run with its own command: the simulated systems'
# databases (python -m chargeresolve_db.databases), the migrations (the default), the
# merchants, the seed, and the networks' rules. Settings from the environment.
FROM runtime AS migrate
COPY --from=build-migrate /app/.venv .venv
COPY apps/agents apps/agents
COPY apps/store apps/store
COPY apps/carrier apps/carrier
COPY apps/support apps/support
COPY apps/processor apps/processor
COPY apps/stripe_bridge apps/stripe_bridge
COPY apps/gateway apps/gateway
COPY apps/api apps/api
COPY apps/worker apps/worker
COPY evals evals
USER chargeresolve
CMD ["alembic", "-c", "libs/db/alembic.ini", "upgrade", "head"]

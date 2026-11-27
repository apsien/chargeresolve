COMPOSE := docker compose -f infra/compose/docker-compose.yml
# The services' telemetry: traces to the local collector and JSON logs, when the collector is
# up (`make up`); otherwise off.
TELEMETRY = $(if $(shell nc -z localhost 4328 2>/dev/null && echo up),OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4328 CHARGERESOLVE_LOG_FORMAT=json)
ALEMBIC := uv run alembic -c libs/db/alembic.ini

.PHONY: install up down logs migrate seed run-gateway run-store run-processor run-carrier \
	run-support mcp-pin \
	smoke-llm rules rules-eval evals lint fmt typecheck test check

install:
	uv sync

# Postgres, Redis, the OpenTelemetry Collector, and Langfuse (http://localhost:3102).
up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

# ChargeResolve's own database. Says whether anything was applied, and the database's version.
migrate:
	@before=$$($(ALEMBIC) current 2>/dev/null | awk '{print $$1}'); \
	$(ALEMBIC) upgrade head || exit 1; \
	after=$$($(ALEMBIC) current 2>/dev/null | awk '{print $$1}'); \
	if [ "$$before" = "$$after" ]; then \
		echo "Database already at the latest version ($$after); nothing to migrate."; \
	else \
		echo "Database migrated from version $${before:-none} to $$after."; \
	fi

# The merchants from config/merchants, then the simulated store and processor, replaced, and
# the merchant's runs and decisions forgotten. A merchant whose systems aren't simulated is
# skipped, or refused when named: make seed [SEED=42] [MERCHANT=larkfield-outdoor]
seed: migrate
	uv run python -m chargeresolve_db.merchants
	uv run python -m chargeresolve_processor.seed $(if $(SEED),--seed $(SEED)) $(if $(MERCHANT),--merchant $(MERCHANT))
	uv run python -m chargeresolve_agents.reset

run-gateway:
	$(TELEMETRY) uv run uvicorn chargeresolve_gateway.main:app --reload --port 8101

run-store:
	$(TELEMETRY) uv run uvicorn chargeresolve_store.main:app --reload --port 8102

run-processor:
	$(TELEMETRY) uv run uvicorn chargeresolve_processor.main:app --reload --port 8103

run-carrier:
	$(TELEMETRY) uv run uvicorn chargeresolve_carrier.main:app --reload --port 8104

run-support:
	$(TELEMETRY) uv run uvicorn chargeresolve_support.main:app --reload --port 8105

# The MCP servers' tools against their reviewed copies (config/mcp/<server>.json): shows the
# differences; WRITE=1 makes the live tools the reviewed copy. Needs the four servers running,
# with STORE_MCP_TOKENS, PROCESSOR_MCP_TOKENS, CARRIER_MCP_TOKENS, and SUPPORT_MCP_TOKENS in .env.
# make mcp-pin [SERVER=store|processor|carrier|support] [WRITE=1]
mcp-pin:
	uv run python -m chargeresolve_adapters.mcp_pin $(if $(SERVER),--server $(SERVER)) $(if $(WRITE),--write)

# One real model call through the running gateway (well under a cent); needs
# ANTHROPIC_API_KEY and GATEWAY_API_KEY in .env.
smoke-llm:
	uv run python -m chargeresolve_gateway.smoke

# The networks' rules (config/rules/networks/), embedded into rule_chunks through the running
# gateway (Voyage, well under a cent; needs VOYAGE_API_KEY in .env). Run after changing them.
rules: migrate
	uv run python -m chargeresolve_agents.retrieval

# The retrieval eval: recall@5 and MRR by words, by meaning, merged, and reranked
# (Voyage, well under a cent). Needs `make rules` first.
rules-eval:
	uv run python -m chargeresolve_evals.rules

# The dispute evals against the running services (model calls: about $1.50). Re-seeds.
# BASELINE=write makes this run the baseline in evals/baselines/.
evals:
	uv run python -m chargeresolve_evals $(if $(BASELINE),--write-baseline)

lint:
	uv run ruff check .
	uv run ruff format --check .

fmt:
	uv run ruff check --fix .
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

check: lint typecheck test

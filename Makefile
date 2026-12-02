COMPOSE := docker compose -f infra/compose/docker-compose.yml
# The services' telemetry: traces to the local collector and JSON logs, when the collector is
# up (`make up`); otherwise off.
TELEMETRY = $(if $(shell nc -z localhost 4328 2>/dev/null && echo up),OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4328 CHARGERESOLVE_LOG_FORMAT=json)
ALEMBIC := uv run alembic -c libs/db/alembic.ini
# Site analytics: the home page and the tour are counted in Umami when it's up (`make up`);
# otherwise not. The website's id is the same everywhere (on AWS too:
# infra/terraform/env/observability.tf).
ANALYTICS_WEBSITE_ID := 0d5e8edf-8062-4aa3-9a94-2d3ab1678fee
ANALYTICS = $(if $(shell nc -z localhost 3103 2>/dev/null && echo up),CHARGERESOLVE_ANALYTICS_WEBSITE_ID=$(ANALYTICS_WEBSITE_ID))

.PHONY: install up down logs migrate seed run-gateway run-store run-processor run-carrier \
	run-support run-stripe run-worker run-api run-web web-install open-dispute stripe-seed \
	mcp-pin smoke-llm rules rules-eval evals evals-gate judge-check lint fmt typecheck test \
	web-check check-rules images check-images check-terraform aws-bootstrap aws-shared \
	aws-api-keys aws-push aws-up aws-smoke aws-status aws-open-dispute aws-down check

install: web-install
	uv sync

# The console (apps/web): its pnpm packages, and the browser for its Playwright tests.
web-install:
	cd apps/web && pnpm install --frozen-lockfile && pnpm exec playwright install chromium

# Postgres, Redis, Temporal (its UI at http://localhost:8243), the OpenTelemetry Collector, and
# Langfuse (http://localhost:3102), and Umami (http://localhost:3103, with ChargeResolve's
# website added).
# The services that read a configuration file at start are restarted, so a changed file (a
# rule, a dashboard, the collector's pipelines) is picked up: Compose doesn't recreate a
# container whose mounted file changed.
up:
	$(COMPOSE) up -d
	$(COMPOSE) restart otel-collector tempo loki prometheus alertmanager grafana
	uv run python infra/analytics_setup.py http://localhost:3103 $(ANALYTICS_WEBSITE_ID) http://localhost:3100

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

# The Stripe bridge: Stripe's test mode behind the processor's MCP tools, for the Stripe
# merchant (larkfield-outdoor-stripe). Needs STRIPE_TEST_SECRET_KEY and STRIPE_MCP_TOKENS.
run-stripe:
	$(TELEMETRY) uv run uvicorn chargeresolve_stripe.main:app --reload --port 8106

# The worker: each dispute's workflow, and each merchant's intake every 2 minutes, on Temporal
# (DESIGN.md section 2.4). Needs `make up`, the gateway, and the MCP servers.
# The console's API (needs Keycloak, from `make up`, for sign-in).
run-api:
	$(TELEMETRY) uv run uvicorn chargeresolve_api.main:app --reload --port 8107

# The console at http://localhost:3100, talking to the API (make run-api); its session
# secret comes from apps/web/.env.local (apps/web/.env.example says how).
run-web:
	@grep -qs '^CONSOLE_SESSION_SECRET=.\{32,\}' apps/web/.env.local || { \
		echo "Set CONSOLE_SESSION_SECRET in apps/web/.env.local first: see apps/web/.env.example"; exit 1; }
	cd apps/web && $(ANALYTICS) pnpm dev

run-worker:
	$(TELEMETRY) uv run python -m chargeresolve_worker

# One new dispute at the simulated processor, opened now: a copy of a seeded dispute of the
# scenario (delivered by default), due in DUE_IN (10m, 2h, 3d; 21 days by default), for intake
# to find. make open-dispute [SCENARIO=delivered] [DUE_IN=10m]
open-dispute:
	uv run python -m chargeresolve_processor.open $(if $(SCENARIO),--scenario $(SCENARIO)) $(if $(DUE_IN),--due-in $(DUE_IN))

# Test-mode payments in Stripe for orders `make seed` reserved for the Stripe merchant, with
# Stripe's dispute test payment methods, so Stripe opens test disputes on them (free).
# make stripe-seed [COUNT=3]
stripe-seed:
	uv run python -m chargeresolve_stripe.seed $(if $(COUNT),--count $(COUNT))

# The MCP servers' tools against their reviewed copies (config/mcp/<server>.json): shows the
# differences; WRITE=1 makes the live tools the reviewed copy. Needs the five servers running,
# with STORE_MCP_TOKENS, PROCESSOR_MCP_TOKENS, CARRIER_MCP_TOKENS, SUPPORT_MCP_TOKENS, and
# STRIPE_MCP_TOKENS in .env.
# make mcp-pin [SERVER=store|processor|carrier|support|stripe] [WRITE=1]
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

# The dispute evals against the running services, with the judge (model calls: about
# $3.30). Re-seeds. BASELINE=1 makes this run the baseline in evals/baselines/.
evals:
	uv run python -m chargeresolve_evals $(if $(BASELINE),--write-baseline)

# The gate: 5 cases and an adversarial one, failing on a regression (model calls: about
# $0.30). Re-seeds. BASELINE=1 makes a passing run the gate's baseline.
evals-gate:
	uv run python -m chargeresolve_evals --gate $(if $(BASELINE),--write-baseline)

# Checks the judge on hand-written drafts; needs only the gateway (model calls: about $0.25).
judge-check:
	uv run python -m chargeresolve_evals.judge_check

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

# The console: ESLint, TypeScript's check, and its Playwright tests against a stand-in API.
web-check:
	cd apps/web && pnpm lint && pnpm typecheck && pnpm test

# The images (infra/docker; DESIGN.md section 12), for this machine's architecture, tagged
# chargeresolve-<name>:local and :<commit>; CI builds them for x86 and ARM.
PYTHON_IMAGES = gateway store processor carrier support stripe api worker migrate
VERSION ?= $(shell git describe --always --dirty)
images:
	for target in $(PYTHON_IMAGES); do \
		docker build -q -f infra/docker/python.Dockerfile --target $$target --build-arg VERSION=$(VERSION) \
			-t chargeresolve-$$target:local -t chargeresolve-$$target:$(VERSION) . || exit 1; \
	done
	docker build -q -f infra/docker/web.Dockerfile --target web --build-arg VERSION=$(VERSION) \
		-t chargeresolve-web:local -t chargeresolve-web:$(VERSION) .
	docker build -q -f infra/docker/observability.Dockerfile --build-arg VERSION=$(VERSION) \
		-t chargeresolve-observability:local -t chargeresolve-observability:$(VERSION) .

# Each image: not root, a health check (servers), its version, no secrets, and its code starts.
check-images:
	uv run python infra/docker/check_images.py $(PYTHON_IMAGES) web observability

# The alerts: Prometheus's own checks of its configuration and rules, and the tests in
# infra/compose/prometheus/tests (with Prometheus's image; needs Docker).
PROMTOOL = docker run --rm -v "$(CURDIR)/infra/compose/prometheus:/etc/prometheus:ro" \
	-w /etc/prometheus --entrypoint promtool prom/prometheus:v3.15.1
check-rules:
	$(PROMTOOL) check config prometheus.yml
	$(PROMTOOL) test rules tests/alerts_test.yml

# AWS (DESIGN.md section 12.3), with the AWS CLI profile `aws login` signed in
# (CHARGERESOLVE_AWS_PROFILE, default chargeresolve, never an AWS_PROFILE already in the
# shell; region us-east-2). PROFILE: demo, staging, or
# production. Each costs money while it runs: make aws-down PROFILE=… when done.
aws-bootstrap:
	AWS_PROFILE=$${CHARGERESOLVE_AWS_PROFILE:-chargeresolve} AWS_REGION=us-east-2 infra/terraform/bootstrap.sh

aws-shared:
	infra/terraform/aws.sh shared

aws-api-keys:
	infra/terraform/aws.sh api-keys

aws-push:
	infra/terraform/aws.sh push

aws-up:
	infra/terraform/aws.sh up $(PROFILE)

aws-smoke:
	infra/terraform/aws.sh smoke $(PROFILE)

aws-status:
	infra/terraform/aws.sh status $(PROFILE)

# A dispute on the environment's simulated processor (SCENARIO and DUE_IN as make open-dispute).
aws-open-dispute:
	infra/terraform/aws.sh open $(PROFILE) $(SCENARIO) $(DUE_IN)

aws-down:
	infra/terraform/aws.sh down $(PROFILE)

# The Terraform's formatting and validity (no AWS calls; its own data folder, apart from the
# one make aws-* uses).
check-terraform:
	terraform fmt -check -recursive infra/terraform
	for dir in shared env; do \
		TF_DATA_DIR=.terraform/check terraform -chdir=infra/terraform/$$dir init -backend=false -input=false >/dev/null && \
		TF_DATA_DIR=.terraform/check terraform -chdir=infra/terraform/$$dir validate -no-color || exit 1; \
	done

check: lint typecheck test web-check check-rules check-terraform

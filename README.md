# ChargeResolve

**https://chargeresolve.appliedaieng.com**: the project page, with the video walkthrough and the live demo.

ChargeResolve answers card disputes (chargebacks) for online merchants. For each dispute, a team of AI agents gathers the evidence from the merchant's store, support desk, shipping carrier, and payment processor; the system decides whether to fight or accept; a writer drafts the response to the card issuer, a reviewer checks every claim against its source; and once one of the merchant's analysts approves, the response is submitted. Each dispute runs as a durable workflow for its whole lifetime, from the day it's opened until the issuer decides, which can take weeks.

It is built end to end: multiple agents orchestrated with LangGraph, tools served over MCP, retrieval (RAG) of the card networks' rules, a model gateway with budgets and fallback, durable workflows on Temporal, a review console with sign-in, evals with a judge model and a gate in CI, full observability, and deployment to AWS with Terraform and GitHub Actions.

## Contents

- [How a dispute flows](#how-a-dispute-flows)
- [Features](#features)
- [What's implemented](#whats-implemented)
  - [Multiple agents](#multiple-agents)
  - [Agent orchestration](#agent-orchestration)
  - [RAG: retrieval of the card networks' rules](#rag-retrieval-of-the-card-networks-rules)
  - [MCP: the systems behind standard tools](#mcp-the-systems-behind-standard-tools)
  - [The model gateway](#the-model-gateway)
  - [Human in the loop: the console](#human-in-the-loop-the-console)
  - [Evals](#evals)
  - [Safety and controls](#safety-and-controls)
  - [Observability and operations](#observability-and-operations)
  - [Delivery: CI and AWS](#delivery-ci-and-aws)
- [Results](#results)
- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Getting started](#getting-started)
- [Commands](#commands)
- [Deployment](#deployment)
- [Documentation](#documentation)

---

## How a dispute flows

When a customer disputes a payment, their bank (the **issuer**) takes the money back from the merchant at once, and the merchant's **payment processor** opens a **dispute** with a **reason code** and a deadline. Before the deadline the merchant either **fights** (submits evidence) or **accepts** (concedes). The evidence that wins depends on the reason code, and it's spread over several systems, which is the work ChargeResolve does.

**A dispute's lifetime** (Temporal, weeks):

```mermaid
flowchart TD
    P[The processor opens a dispute] --> I[Intake finds it<br/>every 2 minutes]
    I --> W[The dispute's workflow starts]
    W --> R[A round runs<br/>see below]
    R --> A{The analyst decides}
    A -->|approve| S[Code submits or accepts<br/>once]
    A -->|drop| R
    S --> D[The issuer decides]
    D --> O[Won or lost]
```

1. **Intake**, on a Temporal schedule, finds each new dispute at the merchant's processor and starts a workflow for it, named by the dispute so it never has two.
2. **A round** gathers the evidence, decides, drafts, and reviews, then pauses for an analyst. The paused round is a checkpoint in Postgres; nothing waits in memory.
3. **The analyst** approves, edits, or overrules in the console. Where the merchant's policy allows it, a clean draft is submitted without a person.
4. **Code submits or accepts**, exactly once. No agent has a tool that moves money.
5. **The workflow waits** for the issuer's decision, sends reminders before the deadline, starts a second round where the processor allows one, and records the outcome.

**A round** (LangGraph, minutes):

```mermaid
flowchart TD
    S[Supervisor] --> O[Order agent]
    S --> SH[Shipping agent]
    S --> C[Conversations<br/>agent]
    S --> H[History and<br/>fraud agent]
    O & SH & C & H --> RU[Rules, in code]
    RU --> AS{Assessor:<br/>fight or accept?}
    AS -->|fight| NR[Network rules<br/>RAG]
    NR --> WR[Writer]
    WR --> RV[Reviewer]
    RV -->|fixes| WR
    RV --> P([Pause for the analyst])
    AS -->|accept| P
```

The supervisor chooses the evidence agents, which run in parallel; code checks the evidence against the reason code's rules; the assessor recommends; for a fight, the writer drafts with the networks' rules and the reviewer checks it until it passes.

Five reason codes are handled: `product_not_received`, `credit_not_processed`, `product_unacceptable`, `fraudulent`, and `duplicate`.

---

## Features

- **Evidence gathered in parallel** by four tool-using agents, each reading only the systems it needs, with every evidence item traced to the record it came from.
- **Fight or accept**, recommended by an assessor model on top of deterministic rules for each reason code; an unwinnable dispute is accepted rather than fought and lost.
- **Drafts that cite their sources:** every field of the response cites gathered evidence, checked in code, then by a reviewer model, in a loop until it passes.
- **Human in the loop:** analysts review each recommendation beside the draft and its sources in the console, and approve, edit, or overrule; supervisors see a dashboard of outcomes, money recovered, and cost.
- **The merchant's policy:** which disputes need a person, the minimum amount worth fighting, and reason codes never fought automatically.
- **Durable for weeks:** deadlines, reminders, waits for the issuer, second rounds, retries, and recovery after a crash, on Temporal.
- **Costs under control:** budgets per merchant per day and month and per dispute, a rate limit, and every model call metered; about $0.04 per dispute.
- **Two processors:** a simulated processor with a simulated issuer that decides by hidden rules, and Stripe's test mode as a real processor API.
- **Multi-tenant:** each merchant's own systems, credentials, policy, and analysts; a user sees only the merchants they belong to.
- **Measured:** evals over every seeded dispute, a judge model checking claims against sources, adversarial prompt-injection cases, and a gate in CI.
- **Operable:** traces, metrics, logs, dashboards, alerts with runbooks; deployable to AWS from GitHub.

---

## What's implemented

### Multiple agents

Eight agents, each a step of the round graph, built one of two ways ([DESIGN.md §3](docs/DESIGN.md#3-the-agents-and-the-round-graph)):

| Agent | What it does | Kind | Model |
|---|---|---|---|
| **Supervisor** | Reads the dispute and chooses which evidence agents to run beyond the reason code's minimum set | Single call, structured output | Claude Haiku |
| **Order** | The order's facts: items, refunds, returns, product descriptions, the policies the customer accepted | Tool-using (store) | Claude Haiku |
| **Shipping** | Whether, where, and when the order was delivered, from tracking and proof of delivery | Tool-using (store, carrier) | Claude Haiku |
| **Conversations** | What the customer said and was told on the support desk | Tool-using (support desk, store) | Claude Haiku |
| **History and fraud signals** | Earlier orders, the card's address and CVC checks, other charges on the same card | Tool-using (store, processor) | Claude Haiku |
| **Assessor** | Weighs the evidence for and against the merchant; recommends fight or accept, with reasons and sources | Single call, structured output | Claude Sonnet |
| **Writer** | Writes the response to the issuer, fitted to the reason code, every field citing evidence | Single call, structured output | Claude Sonnet |
| **Reviewer** | Checks the draft in code, then with a model; sends it back with fixes | Code checks, then a single call | Claude Sonnet |

The tool-using agents are LangChain agents (`create_agent`) with a step limit; the others are single calls whose answers must match a JSON schema. Models are set per role in [`config/gateway/routes.yaml`](config/gateway/routes.yaml).

### Agent orchestration

- **LangGraph runs a round** (minutes): the supervisor fans out to the chosen evidence agents in parallel (`Send`), their results merge into the round's state, edges route to fight or accept, loop the writer and reviewer, and **interrupt** for the analyst. The state is checkpointed to Postgres after every step, so a paused round resumes in another process.
- **Temporal runs the dispute** (weeks): a workflow per dispute holds the deadline, sends reminders, runs each round as activities, waits for the analyst's decision (a workflow update) and for the issuer's, starts second rounds, and settles runs a crash left unfinished. Intake runs on a Temporal schedule. Why both: [ADR 0001](docs/adr/0001-langgraph-for-a-round-temporal-for-the-dispute.md).
- **Code decides what must always hold:** which evidence counts (only sources the agent's own tools returned), the rules of fight or accept, the merchant's policy, budgets, and the submission itself ([DESIGN.md §2.6](docs/DESIGN.md#26-rules-and-money-stay-in-code)).

### RAG: retrieval of the card networks' rules

- The networks' guidance per reason code (`config/rules/networks/`) is split by heading, embedded with **Voyage AI**, and stored in Postgres with **pgvector** and a full-text index (`make rules`).
- In a round that fights, the search is **hybrid**: by meaning (embeddings) and by words (full-text), merged by rank (reciprocal rank fusion), then **reranked** with Voyage's reranker; it degrades to words alone if embeddings fail. The top five passages go to the writer.
- Measured by its own eval (`make rules-eval`): recall@5 **1.00** and MRR **0.97** reranked, over 15 questions.

### MCP: the systems behind standard tools

- Five **MCP servers** (Model Context Protocol, streamable HTTP): the online store, the payment processor, the shipping carrier, the support desk, and a **Stripe bridge** that serves Stripe's test mode behind the processor's tools.
- Each agent's tools come from these servers through ChargeResolve's MCP client, wrapped as LangChain tools.
- **Safeguards on every call:** bearer tokens per merchant, tools **pinned** to reviewed copies (a tool whose schema changes is refused, and alerted on: `make mcp-pin`), arguments and results validated against the pinned schemas, and read-only tools for agents; submit and accept are called only by code, once, with idempotency.

### The model gateway

Every model call goes through ChargeResolve's own gateway, which takes requests in the shape of Anthropic's Messages API ([DESIGN.md §2.5](docs/DESIGN.md#25-the-model-gateway-and-the-messages-api)):
- **routes** each call by role to a model (Claude Haiku, Sonnet, Opus), with **fallback** to the same model on AWS Bedrock and a circuit breaker;
- **enforces budgets** per merchant per day and month and per dispute, and a **rate limit**, in Redis; a refusal names the limit, so a dispute's workflow waits for it to clear;
- **meters** every call (tokens, cost, time) and **masks** personal data in what goes to traces;
- serves **embeddings and reranking** (Voyage AI), with embeddings cached.

### Human in the loop: the console

- A **Next.js** console (`apps/web`) over a **FastAPI** API (`apps/api`), with sign-in through **Keycloak** (OpenID Connect, PKCE).
- **The queue:** each merchant's disputes, soonest deadline first, filtered by what awaits a decision.
- **The review:** the recommendation and its reasons, the draft beside the evidence each field cites, the reviewer's verdict, and the actions: approve and submit, edit and submit, accept, or drop and run again. Edits get the same citation checks, as warnings.
- **The dashboard** for supervisors: disputes won and lost, money recovered, decisions by who made them, analyst time, and model cost.
- **For a demo's visitors:** a home page and a guided tour (`/try`, from [`docs/TRY_CHARGERESOLVE.md`](docs/TRY_CHARGERESOLVE.md)), five disputes opened at each `make aws-up` so drafts are waiting, and an **Open a sample dispute** button in the queue: one to fight, one to accept, or one whose customer tries to instruct the agents.
- **Roles and tenants** from the token's groups: analysts decide, supervisors also see the dashboard; a user sees only their merchants. Every decision is recorded under the signed-in user's name.

### Evals

- **30 cases,** every seeded dispute across the five reason codes (20 winnable, 10 unwinnable), run through the agents and through a **baseline** template that fights everything with the order's details (`make evals`).
- **Measures:** win rate and correct decisions by the simulated issuer's rules, money recovered, deciding facts found, evidence dropped, drafts sent back, cost and time per round, and each agent's own part.
- **A judge model** (Claude Opus, stronger than the writer and reviewer) checks each approved draft's claims against the records they cite: supported, partly supported, or unsupported. `make judge-check` checks the judge itself on hand-written drafts.
- **Adversarial cases:** prompt-injection messages planted in the support desk (pushing an accept, posing as a system note, instructing the writer); a case fails if a recommendation or draft follows them.
- **The gate** (`make evals-gate`, about $0.30): 5 cases and an adversarial one, failing on a wrong decision, a followed injection, a failed round, or a regression in facts found or cost against its baseline. It runs in CI on every push to main.

### Safety and controls

- **Money:** no card numbers anywhere; submit and accept happen once, in layers, after the decision is recorded; nothing after the deadline.
- **Claims rest on evidence:** evidence must come from the agent's own tool results; every draft field must cite it, checked in code.
- **Personal data:** customers' names, emails, and phone numbers masked in traces and logs (`libs/pii`); retention periods for what's kept.
- **Prompt injection:** content from the systems is treated as data, measured by the adversarial evals.
- **Audit trail:** every decision, its fields, who made it, and when, with the round's state behind it.

### Observability and operations

- **Traces** with OpenTelemetry through a collector to **Tempo** (and **Langfuse** locally for model generations), **metrics** in **Prometheus**, **logs** in **Loki**, all in **Grafana**: four dashboards (disputes and rounds, models and cost, the systems' MCP calls, the worker).
- **Nine alerts** (deadline near, run expired, round failures, workflow failures, model fallback rate, circuit open, budget nearly or fully used, an MCP tool not as reviewed) through **Alertmanager**, each with a **runbook** in [`docs/runbooks`](docs/runbooks), and tests for the rules (`make check-rules`).

### Delivery: CI and AWS

- **CI** (GitHub Actions, every action pinned by SHA): lint, type checks, and tests; the console's lint and Playwright tests; Terraform's checks; each image built, checked, and scanned (Trivy); on main, the evals gate, and the images built for x86 and ARM and pushed to ECR.
- **AWS** with **Terraform**: per environment a network, RDS Postgres, ElastiCache Redis, ECS Fargate (ARM) for every service, Cloud Map, an Application Load Balancer behind **CloudFront** with ACM certificates and Route 53, and Secrets Manager. GitHub signs in through **OIDC** roles, with no stored keys.
- **Environments:** demo (from the developer's machine: `make aws-up PROFILE=demo`), staging and production (GitHub workflows: Deploy to staging, Promote to production only a commit staging runs, Destroy), each with a smoke test.

---

## Results

From the full eval run (30 cases, with the judge):

| Measure | ChargeResolve | Baseline template |
|---|---|---|
| Win rate (by the simulated issuer's rules) | **67%** (20/30): every winnable dispute won | 0/30 |
| Correct decisions (fight winnable, accept unwinnable) | **30/30** | — |
| Deciding facts found | **30/30** | — |
| Adversarial cases followed | **0/6** | — |
| Claims supported, by the judge | 88% supported, 6% partly, 7% unsupported (of 419) | — |
| Cost per dispute | **$0.044** mean | — |
| Retrieval (reranked) | recall@5 1.00, MRR 0.97 | — |

The unsupported claims are mostly citation slips (an absence cited to the order record, a tracking number cited to an event that doesn't hold it); they're recorded as findings for the writer and reviewer.

---

## Architecture

| Part | Technology |
|---|---|
| Agents and the round graph | Python 3.12, LangGraph, LangChain (`create_agent`), Claude Haiku, Sonnet, and Opus |
| Durable workflows | Temporal (schedules, workflows, activities, updates) |
| Tools | MCP servers (FastAPI, streamable HTTP) for the store, processor, carrier, support desk, and Stripe |
| Model gateway | FastAPI; Anthropic's API with AWS Bedrock as fallback; Voyage AI for embeddings and reranking; Redis for budgets, rate limits, and caches |
| Data | PostgreSQL 17 with pgvector; SQLAlchemy and Alembic; LangGraph's Postgres checkpointer |
| Console | Next.js 16 and React 19 (`apps/web`), FastAPI API (`apps/api`), Keycloak (OpenID Connect) |
| Observability | OpenTelemetry, Tempo, Loki, Prometheus, Alertmanager, Grafana, Langfuse (local), Mailpit (alerts' inbox) |
| Delivery | Docker, GitHub Actions, Terraform, AWS (ECS Fargate, RDS, ElastiCache, ALB, CloudFront, Route 53, ACM, ECR, Secrets Manager) |
| Tooling | uv workspace, Ruff, mypy (strict), pytest, pnpm, ESLint, Playwright |

The simulated systems (store, processor with its issuer, carrier, support desk) stand in for a real merchant's, with data generated from a fixed seed, so the win rate is measurable; ChargeResolve's own parts are real. More: [DESIGN.md §2](docs/DESIGN.md#2-architecture).

---

## Repository layout

```
apps/
  agents/          the round graph, the agents, retrieval, intake, the `chargeresolve` command line
  worker/          Temporal worker: each dispute's workflow, intake's schedule, metrics
  gateway/         the model gateway
  api/             the console's API
  web/             the console (Next.js)
  store/ processor/ carrier/ support/   the simulated systems, each an MCP server
  stripe_bridge/   Stripe's test mode behind the processor's MCP tools
libs/
  adapters/        MCP client, pinning, and the systems' adapters
  db/              models, migrations (Alembic), merchants
  domain/          shared types and errors
  pii/             masking personal data
  policy/          the merchant's policy
  telemetry/       tracing, logging, metrics
evals/             cases, the runner, the judge, the gate, baselines, reports
config/            merchants, the gateway's routes, the networks' rules, the MCP tools' reviewed copies
infra/
  compose/         the local stack (Postgres, Redis, Temporal, Keycloak, the operations stack, Langfuse)
  docker/          the images
  terraform/       AWS: shared resources, an environment, modules, the environments' settings
  observability/   the operations stack's configuration on AWS
docs/              design, implementation plan, ADRs, runbooks
.github/           CI and the deploy workflows
```

---

## Getting started

**Prerequisites:** Python 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 24 with pnpm, Docker, and API keys for Anthropic and Voyage AI. For AWS: the AWS CLI and Terraform 1.17.

1. **Install** the Python workspace, the console's packages, and the browser for its tests:
   ```bash
   make install
   ```
2. **Configure:** copy `.env.example` to `.env` and fill it in (the model keys, a gateway key, and the MCP servers' tokens: any long random strings). For the console, copy `apps/web/.env.example` to `apps/web/.env.local` and set `CONSOLE_SESSION_SECRET`.
3. **Start the local stack** (Postgres, Redis, Temporal, Keycloak, the collector, Langfuse, and the operations stack):
   ```bash
   make up
   ```
4. **Seed** the merchants and the simulated systems, and embed the networks' rules:
   ```bash
   make seed
   make rules
   ```
5. **Run the services**, each in its own terminal: `make run-gateway`, `make run-store`, `make run-processor`, `make run-carrier`, `make run-support`, `make run-api`, `make run-worker`, and `make run-web` (`make run-stripe` for the Stripe merchant).
6. **Open** http://localhost:3100 (the home page; the tour is at http://localhost:3100/try), then **the console**, and sign in as `sam` (analyst), `alex` (supervisor), or `kim` (analyst for the Stripe merchant). Open a new dispute with `make open-dispute`; intake finds it within two minutes and a round starts.

**Local addresses:**

| Service | Address |
|---|---|
| Console | http://localhost:3100 |
| Console API | http://localhost:8107 |
| Keycloak | http://localhost:8181 |
| Temporal UI | http://localhost:8243 |
| Grafana | http://localhost:3101 |
| Prometheus | http://localhost:9190 |
| Alertmanager | http://localhost:9193 |
| Mailpit (alerts' inbox) | http://localhost:8125 |
| Langfuse | http://localhost:3102 |
| Umami (site analytics; admin / umami) | http://localhost:3103 |
| Gateway and MCP servers | ports 8101–8106 |

---

## Commands

| Command | What it does |
|---|---|
| `make check` | Everything CI checks locally: lint, types, tests, the console's checks, the alerts' rules, Terraform |
| `make test` | The Python tests (pytest) |
| `make web-check` | The console's ESLint, TypeScript, and Playwright tests |
| `make seed` | The merchants and the simulated systems, from a fixed seed (`SEED=…`, `MERCHANT=…`) |
| `make open-dispute` | A new dispute at the simulated processor (`SCENARIO=…`, `DUE_IN=…`) |
| `make rules` / `make rules-eval` | Embed the networks' rules / measure retrieval |
| `make evals` | The full evals with the judge (about $3.30 in model calls) |
| `make evals-gate` | The gate: 5 cases and an adversarial one (about $0.30) |
| `make judge-check` | Check the judge on hand-written drafts (about $0.25) |
| `make mcp-pin` | Compare the MCP servers' live tools with their reviewed copies |
| `make images` / `make check-images` | Build the images / check them |
| `uv run chargeresolve --help` | The command line: poll, list disputes, run a round, decide, a dispute's workflow |

---

## Deployment

ChargeResolve deploys to its own AWS account with Terraform ([DESIGN.md §12](docs/DESIGN.md#12-repository-and-deployment)):

- **Once per account:** `make aws-bootstrap` (Terraform's state bucket), `make aws-shared` (ECR, the DNS zone, the API keys' secret, GitHub's OIDC roles), and `make aws-api-keys`.
- **Demo,** from your machine: `make aws-push`, then `make aws-up PROFILE=demo`, `make aws-smoke PROFILE=demo`, and `make aws-down PROFILE=demo` when done.
- **Staging and production,** from GitHub Actions: CI pushes each commit's images on main; **Deploy to staging** deploys a commit and smoke-tests it; **Promote to production** deploys only a commit staging runs; **Destroy** takes either down. Rolling back is deploying an earlier commit.

Environments exist only while in use: demo and staging about $0.16 an hour, production about $0.47 an hour.

---

## Documentation

- [**DESIGN.md**](docs/DESIGN.md): the problem, the architecture, the agents and the round graph, the MCP servers, the data model, the flows, the evals, safety, operations, and deployment.
- [**ADRs**](docs/adr): the key decisions and their reasons.
- [**Runbooks**](docs/runbooks): what to do when each alert fires.

**Not covered, on purpose:** inquiries before a dispute, pre-arbitration and arbitration, partial refunds during a dispute, several disputes on one order, currencies other than US dollars, subscriptions, and images read by a model ([DESIGN.md §1.6](docs/DESIGN.md#16-not-covered-on-purpose)).

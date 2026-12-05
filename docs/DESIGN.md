# ChargeResolve: Design

| | |
|---|---|
| **Status** | The system's design |
| **Last updated** | 2026-11-26 |

This document describes ChargeResolve as designed: the problem it solves, its architecture, its agents, the systems it reads, its data, and how a dispute flows through it. It is written for a reader new to the project. Decisions and their reasons are recorded in `docs/adr/`.

---

## 1. Overview

### 1.1 Card disputes

When a customer disputes a card payment with their bank (a **chargeback**), the money moves before anyone decides who is right:
1. The customer tells their bank, the **card issuer**, that something is wrong with a payment, for example that the order never arrived.
2. The issuer takes the disputed amount back from the merchant straight away, through the merchant's **payment processor** (such as Stripe), and credits the customer.
3. The processor opens a **dispute** for the merchant, with a **reason code** and a deadline, usually a few weeks away.
4. Before the deadline, the merchant responds in one of two ways:
   - **Fight:** submit evidence, such as proof of delivery, a refund already given, or the customer's own messages, and ask the issuer to decide for the merchant. If the issuer agrees, the customer's credit is reversed and the money goes back to the merchant. If not, the customer keeps it.
   - **Accept:** concede. The customer keeps the credit from their bank, the merchant doesn't get the money back, and nothing is submitted.
5. A merchant that doesn't respond by the deadline loses as if it had accepted. Most disputes also cost the merchant a fee, whatever the outcome.

What evidence wins depends on the reason code. For "product not received", it is proof of delivery to the customer's address. For "credit not processed", it is the refund already given, or the return that never arrived. That evidence is spread over several places: the merchant's own online store (orders and policies) and customer-support desk (conversations), and the outside services the merchant uses: the shipping carrier (tracking and proof of delivery) and the payment processor (the charge's records). Gathering it by hand takes an analyst a long time per dispute, so many merchants answer few disputes, or none.

### 1.2 What ChargeResolve does

ChargeResolve answers disputes for merchants. For each dispute, it:
1. gathers the evidence, with several AI agents working in parallel, from the merchant's own systems (the online store and the support desk) and from the outside services the merchant uses (the shipping carrier and the payment processor) (section 1.3);
2. decides whether to fight or accept;
3. drafts the response, fitted to the reason code, and checks every claim in it against the evidence;
4. submits the response, or accepts the dispute, once one of the merchant's analysts approves, or where the merchant's policy allows it without one (section 10.3);
5. waits for the issuer's decision, and records the outcome.

**Who uses it:** the merchant's **dispute analysts**, who review and approve each response in ChargeResolve's console. Operators run ChargeResolve itself.

### 1.3 Where the evidence comes from: real and simulated systems

ChargeResolve reads four systems for each dispute. Two are the merchant's own: its online store, and its customer-support desk, which may be a hosted product such as Zendesk but holds the merchant's own data. The other two are outside services the merchant uses: the shipping carrier that delivered the order, such as FedEx, and the payment processor that took the payment, such as Stripe. ChargeResolve reaches each with the merchant's own account or credentials, and owns none of them:

| System | Whose | What it is | What ChargeResolve reads or does there | In this project |
|---|---|---|---|---|
| **Online store** | The merchant's own | Where the customer ordered: products, orders, refunds, returns, the store's policies | The order, its refunds and returns, the products' descriptions, the policies the customer accepted | Simulated |
| **Support desk** | The merchant's own | Where the merchant's support staff answer customers' messages about their orders (like Zendesk or Gorgias) | The customer's conversations about the disputed order: what they said and were told | Simulated |
| **Shipping carrier** | An outside service | The delivery company that shipped the order (like FedEx or UPS), with its tracking service | Tracking events, and proof of delivery with the signer's name | Simulated |
| **Payment processor** | An outside service | The company that took the card payment and holds the dispute (like Stripe) | The dispute and the charge; it receives the submission or the accept | Simulated, or Stripe's test mode (real) |

The simulated systems stand in for the real ones, with data generated from a fixed seed. They let ChargeResolve be developed and measured without a real merchant: a simulated issuer decides disputes by rules hidden from the agents, so the share of disputes won is measurable (section 7). Stripe's test mode exercises a real processor's API. Everything else in this document, ChargeResolve's own parts, is real.

### 1.4 Reason codes

When a customer disputes a payment, their bank, the issuer, gives the dispute a **reason code**: the kind of complaint, chosen from the card network's list to match what the customer said. The networks (Visa, Mastercard, and others) each have dozens of codes with their own numbers, such as Visa's 13.1 for merchandise not received. Processors pass the code on to the merchant with the dispute, and Stripe groups the networks' codes into a few categories. ChargeResolve uses Stripe's categories, and handles these five, the ones an online store gets most:

| Code | The customer says |
|---|---|
| `product_not_received` | They didn't receive the order |
| `credit_not_processed` | A refund or credit they were promised wasn't given |
| `product_unacceptable` | The item wasn't as described, or was damaged |
| `fraudulent` | They didn't make the purchase |
| `duplicate` | They were charged twice |

### 1.5 Terms

These words have a specific meaning in this document:

| Term | Meaning |
|---|---|
| **Merchant** | A business whose disputes ChargeResolve answers. In the database, a merchant is a **tenant**: a merchant's id is its `tenant_id` |
| **Round** | One response to a dispute: gather the evidence, decide, draft, review, approve, and submit or accept. Most disputes have one round. Some processors allow a second response after the issuer's first decision, which is a second round |
| **Run** | One attempt at a round. If the analyst drops a run, a new run of the same round can start |
| **Agent** | A model (Claude) given a role, instructions, and sometimes tools (section 3) |
| **Tool** | A function an agent can call to read a system, such as `get_order` (section 4) |
| **Source** | A record that evidence comes from, named by a source id such as `refund:LO-100123-R1` (section 3.8) |
| **Submission** | The evidence sent to the processor for one round of a dispute (section 4.4) |

### 1.6 Not covered, on purpose

ChargeResolve handles the common case well rather than every case. These are left out on purpose:
- Inquiries, which some networks open before a dispute.
- Pre-arbitration and arbitration after a lost dispute.
- Partial refunds during a dispute.
- Several disputes on one order.
- Currencies other than US dollars.
- Subscriptions, since the store sells none.
- Images read by a model. Proof-of-delivery photos and signatures go into the documents sent to Stripe, but no model looks at an image.

---

## 2. Architecture

### 2.1 The system

```mermaid
flowchart LR
    analyst(["Analyst"]) --> console["Console"]
    console --> keycloak["Keycloak: sign-in"]
    console --> api["Console API"]
    api --> keycloak
    api --> temporal["Temporal"]
    api --> pg
    temporal --> worker["Worker: workflows and activities"]
    worker --> roundgraph["Round graph and agents"]
    roundgraph --> gateway["Model gateway"]
    gateway --> anthropic[("Anthropic")]
    gateway -.-> bedrock[("Bedrock, fallback")]
    gateway --> voyage[("Voyage: embeddings, rerank")]
    gateway --> redis[("Redis")]
    roundgraph --> storemcp["Store MCP server"]
    roundgraph --> carriermcp["Carrier MCP server"]
    roundgraph --> supportmcp["Support desk MCP server"]
    roundgraph --> processormcp["Processor MCP server"]
    roundgraph --> stripemcp["Stripe bridge MCP server"]
    storemcp --> storeapi["Simulated store API"]
    storeapi --> storedb[("store database")]
    carriermcp --> carrierapi["Simulated carrier API"]
    carrierapi --> carrierdb[("carrier database")]
    supportmcp --> supportapi["Simulated support desk API"]
    supportapi --> supportdb[("support database")]
    processormcp --> processorapi["Simulated processor API and issuer"]
    processorapi --> processordb[("processor database")]
    stripemcp --> stripeapi[("Stripe API")]
    worker --> pg[("Postgres")]
    roundgraph --> pg
    gateway --> pg
    worker --> collector["OTel collector"]
    gateway --> collector
    collector --> langfuse["Langfuse"]
    collector --> ops["Tempo, Loki, Prometheus (section 11)"]
```

An analyst works in the **console**. Each dispute is run by a **Temporal** workflow, executed by the **worker**. The worker runs the **round graph**, whose agents call models through the **model gateway**, and read the four systems through their **MCP servers**. ChargeResolve's own state is kept in **Postgres**. Traces go through the **OpenTelemetry collector** to **Langfuse**.

**Behind each MCP server.** An MCP server is a thin layer in front of a system's own API: each tool call becomes a request to that API. In this project:
- the store, carrier, support desk, and processor servers each sit in front of a simulated system: a small web service with its own HTTP API and its own database (section 5.1). The processor's also holds the simulated issuer (section 7);
- the Stripe bridge sits in front of Stripe's real API.

Each server's tools, the operations an agent or ChargeResolve's code can call on it, such as `get_order` or `get_tracking`, are listed in section 4.2.

In a deployment for a real merchant, each server would sit in front of the real service's API instead, such as the merchant's store platform, the carrier's tracking API, or the support desk's API, and nothing else in ChargeResolve would change.

### 2.2 Components

Each box in the diagram is one of these components. The packages are in this repository; the services are run alongside them:

| Component | Package | Port | What it does |
|---|---|---|---|
| Console | `apps/web` (Next.js) | 3100 | The analysts' web app: the queue of disputes, the review page showing the draft and its evidence, the decision, and the supervisors' dashboard (section 6.5). Analysts sign in through Keycloak; it reads and decides only through the console API |
| Console API | `apps/api`, `chargeresolve_api` | 8107 | The console's only backend: the queue, a run's review and the choices it offers, decisions, and the supervisors' dashboard figures. It checks each request's sign-in token and the user's role and merchants (section 10.8), and decides through the same functions as the command line (`chargeresolve_agents.deciding`): through the dispute's workflow when it has one, under the signed-in user's name |
| Keycloak | (service) | 8181 | Signs analysts in: the realm `chargeresolve`, its users, their roles and merchants as groups, and the console's client (section 10.8) |
| Temporal | (service) | | Runs each dispute's workflow durably (section 2.4) |
| Worker | `apps/worker` | | A long-running process that runs Temporal's workflows and activities: intake, a dispute's lifetime, rounds, and settling (section 2.4) |
| Agents | `apps/agents`, `chargeresolve_agents` | | The round graph, the agents, the rules, and the functions that start and resume a round. Also a command line, `chargeresolve`, with the same actions as the console |
| Model gateway | `apps/gateway`, `chargeresolve_gateway` | 8101 | Every model call goes through it (section 2.5) |
| Store | `apps/store`, `chargeresolve_store` | 8102 | The simulated online store, with its MCP server |
| Processor | `apps/processor`, `chargeresolve_processor` | 8103 | The simulated payment processor, with the issuer that decides disputes by hidden rules, and its MCP server |
| Carrier | `apps/carrier`, `chargeresolve_carrier` | 8104 | The simulated shipping carrier, with its MCP server |
| Support desk | `apps/support`, `chargeresolve_support` | 8105 | The merchant's simulated customer-support desk, with its MCP server |
| Stripe bridge | `apps/stripe_bridge`, `chargeresolve_stripe` | 8106 | An MCP server that offers the processor's tools, backed by Stripe's API |
| Libraries | `libs/adapters`, `libs/db`, `libs/domain`, `libs/pii`, `libs/policy`, `libs/telemetry` | | The MCP client and its safeguards; database models and migrations; domain errors; masking of personal data; the merchant's policy; OpenTelemetry setup |
| Evals | `evals`, `chargeresolve_evals` | | The eval cases, checks, reports, and baselines (section 9) |
| Postgres | (service) | 5442 | The databases (section 5) |
| Redis | (service) | 6389 | The gateway's working memory: each merchant's calls per minute, for its rate limit, and a cache of embeddings already computed |
| OTel collector | (service) | 4328 | Receives traces, metrics, and logs from ChargeResolve's services and passes them on: traces to Tempo and Langfuse, metrics to Prometheus, logs to Loki (section 11). **OpenTelemetry** (OTel) is an open standard for traces: a service records each piece of work as a **span** (a name, a start and end time, and details such as the model and tokens), and spans nest into a tree, the **trace**. The **collector** is OpenTelemetry's own small service that receives spans from every service in one place, and forwards them to the tools that store and show them. Services send to the collector only, so the tool behind it can change without changing them |
| Langfuse | (service) | 3102 | Stores and shows the traces: each round as one tree, with its model calls, their prompts and answers, and their cost (section 8) |
| Tempo, Loki | (services) | | Keep every service's traces (Tempo) and logs (Loki), for Grafana (section 11) |
| Prometheus | (service) | 9190 | Keeps the services' metrics and evaluates the alerts (section 11) |
| Alertmanager, Mailpit | (services) | 9193, 8125 | Send the alerts; locally by email to Mailpit's inbox (section 11) |
| Grafana | (service) | 3101 | The dashboards: metrics, with each panel's logs and traces (section 11) |

### 2.3 LangGraph and LangChain

**LangGraph** is a Python library for programs whose steps are model calls. A program is a **graph**:
- **nodes** are steps, each a Python function, such as an agent;
- **edges** say which node runs next. They can branch on the state, loop back, or fan out so that several nodes run in parallel;
- the **state** is a Python object that every node reads and writes (section 3.4);
- a node can **interrupt** the graph to wait for a person;
- after every step, LangGraph saves the state as a **checkpoint**, here in ChargeResolve's Postgres. A paused graph can then be resumed later from its checkpoint, by another process. The worker and the console API write checkpoints through a small pool of connections (up to 5), each checked before use, as their other database connections are (SQLAlchemy's pre-ping), so a connection Postgres has closed, in a restart or a crash's recovery, is replaced rather than failing a round or a request.

**LangChain** builds on LangGraph. ChargeResolve uses two parts of it:
- **`create_agent`** builds a tool-using agent: a model with instructions, tools, and a limit on steps. The agent calls tools in a loop until it can answer, then returns a structured result (section 3.1). An agent made this way is itself a small LangGraph graph;
- **`langchain-core`** gives the common interfaces for messages, tools, and chat models, which the agents, the tools, and the gateway's client implement.

**How ChargeResolve uses them:**
- **One LangGraph graph runs one round** (section 3.5). Its nodes are the agents, and steps in plain code where code decides.
- **LangGraph orchestrates the agents.** After the supervisor chooses the evidence agents, LangGraph's `Send` starts each in parallel, and their results are merged into the state. Edges then route to fight or accept, loop the writer and the reviewer, and pause for the analyst.
- **The four evidence agents are LangChain agents** (`create_agent`), each with its own tools. Each runs as a node of the round graph.
- **The other four agents are single model calls** (section 3.1).
- **Tools:** each MCP server's tools become LangChain tools, through ChargeResolve's own wrapper around its MCP client (section 4.3).
- **Models:** every call goes to the gateway, through `GatewayChatModel`, a LangChain chat model (section 3.11).

### 2.4 Temporal

**Temporal** runs long workflows durably. A **workflow** is code whose every step Temporal records in its own database, so it can wait for days or weeks, survive crashes and restarts, and retry failed steps. A workflow's steps that touch other systems are **activities**. A workflow can wait on **timers**, and on messages sent from outside: an **update**, such as an analyst's decision, is a message whose sender waits for the workflow's answer. A **schedule** starts a workflow at fixed intervals.

**Every dispute is processed through Temporal.** No dispute is handled outside a workflow in operation:
1. A Temporal schedule runs intake every few minutes. Intake finds each new dispute at the processor and starts a workflow for it (section 6.2).
2. That workflow runs the dispute from then until it closes: every round, every wait, every retry (section 6.3).
3. The analyst's decision reaches the dispute through its workflow, as an update from the console or the command line.

The command line (`chargeresolve`) calls the same two round functions directly, without a workflow, for development and tests; only `decide` goes through the dispute's workflow when it has one, so a workflow never waits for a decision already made. A round started from the command line gets no reminders, deadline timer, or retries.

**The worker.** Temporal itself runs none of ChargeResolve's code. It keeps each workflow's history, and hands out the work to be done, as **tasks**, on a named queue (`chargeresolve`). A **worker** is a process that runs that code:
- **What it is.** One Python process (`apps/worker`), running on a machine like any other service: on the developer's computer locally, or as a container in a deployment. It connects to the Temporal server, and asks the queue for tasks, then runs each one: a workflow's next step, or an activity, such as a round.
- **Who starts it, and when.** It is started once, by a person or by the deployment, and keeps running: locally with `make run-worker`, alongside the other services; in a deployment, by the container platform, which also restarts it if it stops. It is not started per schedule run, per dispute, or per round: one running worker serves every schedule run, every dispute's workflow, and every round.
- **When it starts,** it builds the round graph and its connections once (section 3.2), and registers its workflows and activities with Temporal.
- **After a crash.** Temporal notices that the worker stopped asking for tasks, and hands its unfinished tasks out again: to the same worker once it is restarted, or to another worker if several run. A workflow continues from its recorded history. An activity interrupted part way, such as a round, is retried: once the crashed run counts as unfinished, 15 minutes after its last step, settling marks it failed, and the retry starts a new run (section 6.8).
- **More than one.** Several workers can run at once, on one machine or several, for more capacity. Temporal gives each task to one of them.

**How ChargeResolve uses it:**
- **A schedule runs intake** every few minutes: it asks each merchant's processor for new disputes, and starts a workflow for each one found (section 6.2).
- **Each dispute has a workflow** for its whole lifetime (section 6.3). It holds the deadline and sends reminders before it, runs rounds, waits for the analyst's decision, waits for the issuer's decision, starts a second round if the processor allows one, and settles runs that a crash left unfinished.
- **A round is two activities:** `start_round` runs the graph up to the analyst's approval, and `resume_round` resumes it with the analyst's decision.
- **A workflow is named by its dispute** (`dispute:<merchant>:<dispute_id>`), so a dispute never has two. Locally, `make seed` replaces the simulated processor's disputes and reuses their ids, so it also ends (terminates) the running workflows of the merchant's disputes it forgets; otherwise a workflow left running under an id would keep the new dispute with that id from getting its own.

LangGraph runs a round, which takes minutes. Temporal runs the dispute, which takes weeks (ADR 0001).

### 2.5 The model gateway and the Messages API

Every model call goes through ChargeResolve's **model gateway**, a small HTTP service. Agents never call a model provider directly. The gateway:
- **routes** each call by the agent's role to a model, such as Claude Haiku for the evidence agents and Claude Sonnet for the writer, set in `config/gateway/routes.yaml`;
- **falls back** to the same model on AWS Bedrock if Anthropic's API fails;
- **enforces budgets** per merchant per day and month, and per dispute, refusing calls past the hard limit; and a **rate limit** per merchant, counted in Redis. A refusal names the limit (`daily`, `monthly`, `dispute`, or `rate`), so a dispute's workflow can wait for one that clears with time (section 6.3);
- **meters** every call: tokens, cost, and time, in the `metering` table (section 5.2);
- **masks** personal data in what it sends to the traces (section 10.4);
- serves **embeddings and reranking** through Voyage AI, for searching the networks' rules (section 6.9), with embeddings cached in Redis.

The gateway's main endpoint, `POST /v1/generate`, takes a request in the shape of Anthropic's **Messages API**. The Messages API is Anthropic's HTTP API for its Claude models: a request carries a system prompt, a list of messages between the user and the assistant, optionally tools the model may call, and options such as the output's format. The response carries the model's content blocks: text, tool calls, and its thinking. The gateway passes the request to Anthropic, or to Bedrock, which serves the same API, and returns the response, with ChargeResolve's routing, budgets, and metering around it.

### 2.6 Rules and money stay in code

Anything that must always hold, or that moves money, is decided by plain code that tests can check, never by a model. A model can be persuaded or make mistakes; code can't. Code decides:
- **which evidence counts:** an evidence item is kept only if the agent's own tools returned its source (section 3.8);
- **the rules of fight or accept:** which of the reason code's requirements the records meet, and which facts tell against the merchant (section 6.7);
- **the merchant's policy:** which disputes need a person, the minimum amount worth fighting, and reason codes never fought automatically (section 10.3);
- **the submission and the accept:** made by code after the decision, once (sections 4.4 and 4.5). No agent has a tool that submits or accepts;
- **budgets,** in the gateway.

---

## 3. The agents and the round graph

### 3.1 Two kinds of agent

ChargeResolve's agents are built in one of two ways:
- **A tool-using agent** (LangChain's `create_agent`) works in a loop. The model is given its instructions, the dispute, and a set of tools. It answers with the tool calls it wants made, ChargeResolve makes them and sends back the results, and the model calls more tools or gives its final answer. A limit on steps stops a model that keeps going. The evidence agents work this way, because they must look things up, and what to look up next depends on what they found.
- **A single call with structured output** is one request to the model and one answer, with no tools. "Structured output" means the answer must be JSON that matches a schema ChargeResolve gives, such as `{"decision": "fight" or "accept", "reason": "...", "sources": [...]}`, rather than free text. So code can read the answer reliably. The supervisor, the assessor, the writer, and the reviewer work this way: everything they need is given to them.

The evidence agents also end with a structured result: their list of evidence items (section 3.8).

### 3.2 The agents

| Agent | What it does | Kind | Model (gateway route) | Tools |
|---|---|---|---|---|
| **Supervisor** | Reads the dispute and chooses which evidence agents to run, beyond the reason code's minimum set (section 3.6) | Single call | Haiku (`supervisor`) | None. The dispute is read for it by code, with the processor's `get_dispute` |
| **Order** | Finds the order's own facts: items, totals, the products' descriptions, the store's policies the customer accepted, and the order's refunds and returns | Tool-using | Haiku (`evidence`) | Store: `get_order`, `get_product`, `get_policy` |
| **Shipping** | Finds whether, where, and when the order was delivered, from the carrier's tracking and proof of delivery, compared with the order's destination | Tool-using | Haiku (`evidence`) | Store: `get_order`. Carrier: `get_tracking`, `get_proof_of_delivery` |
| **Conversations** | Finds what the customer said and was told on the support desk: that it arrived, a refund asked for, damage reported, the item in use | Tool-using | Haiku (`evidence`) | Support desk: `list_conversations`, `get_conversation`. Store: `get_order` |
| **History and fraud signals** | Finds the customer's earlier orders, the charge's card, address, and CVC checks, and other charges on the same card | Tool-using | Haiku (`evidence`) | Store: `get_order`, `list_recent_orders`. Processor: `get_charge` |
| **Assessor** | Weighs the evidence for the merchant against the evidence against it, and recommends fight or accept, with its reason and sources (section 6.7) | Single call | Sonnet (`assessor`) | None |
| **Writer** | Writes the response to the issuer (section 3.10) | Single call | Sonnet (`writer`) | None |
| **Reviewer** | Checks the writer's draft before an analyst sees it (section 3.10) | Checks in code, then a single call | Sonnet (`reviewer`) | None |

Every tool named here, with its arguments and what it returns, is listed in section 4.2.

Order, Shipping, Conversations, and History are the **evidence agents**. Haiku is Anthropic's small, fast model; Sonnet its mid-sized one. The models are starting points; the evals decide them (section 9).

**Who creates, starts, and manages the agents.** An agent isn't a running process or a service. It is a step of the round graph: instructions, sometimes tools, and calls to a model. The models themselves keep nothing between calls; each call sends everything the model needs. So an agent exists only while its step runs:
1. **When the worker starts** (the long-running process that runs ChargeResolve's Temporal work, started once by a person or by the deployment: section 2.4), it builds the round graph once (`build` in `chargeresolve_agents.graph`): the nodes for the eight agents and the four code steps, the edges between them, and the connections they use: the gateway client, the MCP clients, and the checkpointer. This one graph serves every round the worker runs.
2. **When a round starts** (`start_round`, section 6.4), LangGraph runs the graph for that run, and manages it from then on: it decides which node runs next, runs parallel nodes together, merges what they write into the state, and saves a checkpoint after each step.
3. **The supervisor, assessor, writer, and reviewer** are nodes that make one model call each when the graph reaches them. Nothing of them remains after the call, apart from what they wrote to the state.
4. **Each evidence agent** is created when the supervisor's fan-out reaches it: its node builds a fresh LangChain agent (`create_agent`) with its instructions, its tools, and the model, and runs its tool loop. When the loop ends, or hits its step limit, the node writes the agent's evidence items and records to the state, and the agent is discarded. Agents of different rounds, or of different runs, never share anything but the code.
5. **At the pause for approval,** nothing stays in memory: the state is in its last checkpoint, and the process can end. A checkpoint is rows in ChargeResolve's own Postgres database (`chargeresolve`), in LangGraph's checkpoint tables (section 5.2), keyed by the run's thread id. No external service is involved.
6. **When the decision arrives** (`resume_round`, section 6.6), LangGraph loads the state from the checkpoint, and runs the remaining nodes: submit or accept, or, after a fight, the network rules, the writer, and the reviewer again.

### 3.3 The steps done in code

Four of the graph's steps involve no model. They are plain code, because each either applies a fixed rule or moves money (section 2.6):

| Step | What it does | Calls |
|---|---|---|
| **Rules** | Checks the records against the reason code's requirements, finds the facts against the merchant, and decides whether the rules alone recommend accept (section 6.7) | None |
| **Network rules** | Searches the card networks' rules for the passages that fit the reason code and the evidence, for the writer (section 6.9) | The gateway's embeddings and reranking |
| **Submit** | Sends the approved response to the processor, once (section 4.4) | Processor `submit_evidence` |
| **Accept** | Accepts the dispute at the processor, once (section 4.5) | Processor `accept_dispute` |

### 3.4 The round's state

The **state** is the round's working memory: one Python object, defined by ChargeResolve (`RoundState`), that every node of the graph reads and adds to. While the round runs, it is in the memory of the process running the graph. After every step, LangGraph saves it as a checkpoint in ChargeResolve's Postgres (the checkpoint tables, section 5.2), keyed by the run's thread id (section 5.3). So when the round pauses for the analyst, the process can end, and the state is loaded again from Postgres when the decision arrives.

| Field | Holds | Written by |
|---|---|---|
| `dispute` | The dispute, as the processor gave it | The supervisor's node |
| `agents` | The evidence agents chosen to run | The supervisor |
| `evidence` | The evidence items kept (section 3.8) | Each evidence agent |
| `records` | Every record the tools returned (section 3.9) | Each evidence agent |
| `dropped` | Evidence items dropped because no tool returned their source | Each evidence agent |
| `failed_agents` | Evidence agents that failed, for example by reaching their step limit | Each evidence agent |
| `assessment` | The rules' result, and the recommendation with its reason and sources | The rules and the assessor |
| `draft` | The evidence fields, each with text and sources | The writer |
| `review` | The reviewer's verdict and fixes, and how many drafts were made | The reviewer |
| `decision` | The analyst's decision, and any edited fields | The resume (section 6.6) |
| `submission` | The processor's answer | The submit or accept step |
| `trace` | The round's trace context, so the decision's spans join the same trace (section 8) | The round's start |

**Where the fields live.** Each field is an ordinary Python value inside the state object: `evidence`, `dropped`, and `failed_agents` are Python lists, and `records` is a Python dictionary. They are not database rows, and not kept in Redis. While the round runs, they are in the memory of the worker process running it. After each step, LangGraph saves them in the checkpoint: rows in the `chargeresolve` database's checkpoint tables, where each field's value is encoded in a binary form (MessagePack) in a `checkpoint_blobs` row (section 5.2). When a run ends, what must be kept goes to ChargeResolve's own tables: the decision and the fields sent to `decisions`, the status to `dispute_runs`. The checkpoints are deleted when the dispute closes (section 10.4).

**When several evidence agents run in parallel,** each adds to the same fields (`evidence`, `records`, `dropped`, `failed_agents`). Each field has a **reducer**, a function that says how a new value combines with the current one: for the lists, the new items are appended; for `records`, the new entries are added to the dictionary. So nothing one agent writes overwrites another's.

### 3.5 The round graph

```mermaid
flowchart TD
    start(["Dispute id"]) --> supervisor["Supervisor"]
    supervisor -- "Send, in parallel" --> order["Order agent"]
    supervisor -- "Send, in parallel" --> shipping["Shipping agent"]
    supervisor -- "Send, in parallel" --> conversations["Conversations agent"]
    supervisor -- "Send, in parallel" --> history["History and fraud signals agent"]
    order --> rules["Rules"]
    shipping --> rules
    conversations --> rules
    history --> rules
    rules -- "usable evidence" --> assessor["Assessor"]
    rules -- "no usable evidence" --> approval["Approval: interrupt"]
    rules -- "incomplete" --> approval
    assessor -- "fight" --> netrules["Network rules"]
    assessor -- "accept" --> approval
    netrules --> writer["Writer"]
    writer --> reviewer["Reviewer"]
    reviewer -- "fixes, at most twice more" --> writer
    reviewer -- "ok, or fixes left" --> approval
    approval -- "approve or edit" --> submit["Submit, once"]
    approval -- "fight" --> netrules
    approval -- "accept" --> acceptnode["Accept, once"]
    approval -- "drop" --> dropped(["Nothing sent"])
    submit --> submitted(["Submitted, the issuer decides"])
    acceptnode --> accepted(["Accepted, the customer keeps the credit"])
```

How the graph runs a round:
1. **The supervisor** reads the dispute and returns the evidence agents to run: the reason code's minimum set, plus any it adds.
2. **Fan-out.** For each chosen agent, the graph sends a task with LangGraph's `Send`. LangGraph runs them at the same time.
3. **Fan-in.** Each evidence agent adds its evidence items, the records its tools returned, and whether it failed, to the state. When all of them have finished, the rules run.
4. **Branching.** The rules route to the assessor, or straight to approval when the rules alone recommend accept, or when the round is incomplete because an agent failed. The assessor routes to the network rules and the writer (fight), or to approval (accept).
5. **The loop.** The reviewer can send the writer back with fixes at most twice. Then the draft goes to approval, with any fixes left shown.
6. **The pause.** Approval is an interrupt. The state is checkpointed in Postgres, and the process can end. The analyst's decision resumes the graph from that checkpoint, possibly hours later and in another process (section 6.6).
7. **The end.** Code submits the response or accepts the dispute, or nothing happens on a drop.

### 3.6 The minimum set of agents

The supervisor's choice is a model's, and a model could skip an agent whose evidence decides the dispute. So code always runs a minimum set of evidence agents for each reason code, kept as data in `config/rules/agents.yaml`. The supervisor may add agents, but can't remove these. Every agent that a code's requirements depend on (section 6.7) is in its set.

| Reason code | Evidence agents always run |
|---|---|
| `product_not_received` | Shipping, Order, Conversations |
| `credit_not_processed` | Order, History and fraud signals, Conversations |
| `product_unacceptable` | Order, Shipping, Conversations |
| `fraudulent` | History and fraud signals, Shipping |
| `duplicate` | History and fraud signals, Order |

### 3.7 Where models choose, and where code decides

A model is used where there's a judgment to make; code where there isn't:
- **Which agents run:** code runs the minimum set, and the supervisor may add others.
- **Which facts matter:** a model's job. A tool returns far more than the dispute turns on: an order comes back with every line, address, shipment, refund, and return; a tracking history with a dozen events. The evidence agent decides which of these facts bear on this dispute, such as the one delivery event or the one refund, and states each in a sentence.
- **What the customer meant:** a model's job. Whether a message like "it got here, thanks" admits receipt, or "it came broken" reports damage, is a reading of text, which code can't do reliably. The assessor reads the messages when it recommends fight or accept, and the reviewer when it checks the draft (section 6.7).
- **What counts as evidence, and what is sent:** code (section 2.6).

### 3.8 Evidence items and source ids

Each evidence agent ends with a list of **evidence items**: the facts it found, each with where it came from. An item has:
- `source`: the id of the most specific record the fact comes from;
- `finding`: the fact in one sentence;
- `tool`: the tool whose result showed it.

For example, the shipping agent for a "product not received" dispute might return:

```json
{"items": [
  {"source": "tracking:LO-100123-F1:6",
   "finding": "Delivered on 12 Nov 2026 at 14:02 in Portland, OR, the order's shipping city.",
   "tool": "get_tracking"},
  {"source": "pod:LO-100123-F1",
   "finding": "Signed for by J. Rivera at the front door.",
   "tool": "get_proof_of_delivery"}
]}
```

Code keeps an item only if its source appears in the results of that agent's own tool calls. Any other item is dropped, and counted in `dropped`: an agent can't cite what it didn't see.

**Where they are saved, and in what format.** The agent returns its items as JSON matching the schema above (its structured result). Code checks each item, and adds the kept ones to the state's `evidence` list as Python objects with the same three fields. From there they are saved with the round's checkpoints, in the `chargeresolve` database (section 3.4). They have no table of their own: what lasts beyond the dispute is the draft's fields and their sources, in the `decisions` row (section 5.2), and the round's trace in Langfuse (section 8).

**Source ids** name records, so that every fact, and every claim in the response, points to the exact record behind it:

| Source id | Record | Example |
|---|---|---|
| `order:<order_id>` | The order's own details: items, totals, dates, destination | `order:LO-100123` |
| `refund:<refund_id>` | A refund | `refund:LO-100123-R1` |
| `return:<return_id>` | A return: started, received or not | `return:LO-100123-RT1` |
| `tracking:<shipment_id>:<seq>` | One tracking event of a shipment | `tracking:LO-100123-F1:6` |
| `pod:<shipment_id>` | A shipment's proof of delivery: signer, place, time | `pod:LO-100123-F1` |
| `charge:<charge_id>` | A card charge: card checks, refunds, other charges on the card | `charge:ch_LO-100123` |
| `message:<conversation_id>:<seq>` | One message in a support-desk conversation | `message:cv_0042:3` |
| `product:<sku>` | A product's description, as the store showed it | `product:TENT-2P` |
| `policy:<name>` | One of the store's policies, and that the customer accepted it at checkout | `policy:returns` |

### 3.9 The records

A **record** is one item of data that a tool returned and that has its own source id: an order, a refund, a tracking event, a message. The graph keeps every record its agents' tools returned, whether an agent cited it or not, in the state's `records` field (section 3.4). So records are held in the round's state, and saved with its checkpoints in Postgres.

`records` maps each source id to the tool that returned the record and the record's data, as the tool returned it. For example:

```json
{
  "refund:LO-100123-R1": {
    "tool": "get_order",
    "record": {"refund_id": "LO-100123-R1", "amount": "$84.00",
               "reason": "returned", "created_at": "2026-11-02T10:15:00Z"}
  },
  "tracking:LO-100123-F1:6": {
    "tool": "get_tracking",
    "record": {"event_id": "LO-100123-F1:6", "status": "delivered",
               "location": "Portland, OR", "occurred_at": "2026-11-12T14:02:00Z"}
  }
}
```

What the keys mean:
- **The key of each entry** is the record's source id (section 3.8): here, the refund `LO-100123-R1`, and the sixth tracking event of shipment `LO-100123-F1`.
- **`tool`** is the tool that returned the record: the refund came inside the order, from the store's `get_order`; the tracking event from the carrier's `get_tracking`.
- **`record`** is the record's data, exactly as the tool returned it. Its keys are the system's own:
  - for the refund: `refund_id`, its id at the store; `amount`, how much was refunded; `reason`, why, here because the item was returned; `created_at`, when the refund was made;
  - for the tracking event: `event_id`, the event's id at the carrier (the shipment and the event's number in its history); `status`, what happened, here delivered; `location`, where; `occurred_at`, when.

How records are collected:
- **Nested records** get their own entries: an order's refunds and returns, a charge's other charges.
- **The same source from two tools:** the system of record wins. A tracking event comes from the carrier and, as a copy, from the store; the carrier's is kept.

The records are used by:
- **the rules,** which read their fields to check requirements (section 6.7);
- **the assessor and the reviewer,** which are shown the records the evidence cites, including the full text of messages;
- **the submit step,** which labels each cited source from its record for Stripe's documents (section 4.7).

### 3.10 The writer, the reviewer, and the draft

**The writer** is the agent that writes the merchant's response to the issuer. A processor's response has a fixed set of **evidence fields**, named as Stripe names them, such as:
- `product_description`, `shipping_carrier`, `shipping_tracking_number`, `shipping_date`, `shipping_address`, for a product the customer says never arrived;
- `refund_policy`, `refund_policy_disclosure`, `refund_refusal_explanation`, for a refund the customer says they're owed;
- `duplicate_charge_id`, `duplicate_charge_explanation`, for a duplicate charge;
- `customer_communication` and `uncategorized_text` for anything else.

The writer is given the dispute, the evidence items, the facts against the merchant, and the passages of the networks' rules for the reason code (section 6.9). It fills the fields the evidence supports, and only those, with plain, factual text: dates, amounts, places, numbers. Each field lists the sources of every claim in it. The result is the **draft**. For example:

```json
{"shipping_tracking_number": {"text": "1Z999AA10123456784", "sources": ["tracking:LO-100123-F1:6"]},
 "shipping_date": {"text": "Shipped 9 Nov 2026; delivered 12 Nov 2026 in Portland, OR.",
                   "sources": ["tracking:LO-100123-F1:6"]}}
```

The draft is text for both processors; only the Stripe bridge turns a field into a file where Stripe requires one (section 4.7).

**The checks,** in order, before an analyst sees the draft:
1. **Empty fields are dropped.** A field the writer left with no text is removed from the draft.
2. **Every claim must cite gathered evidence** (code). A field with no sources fails, and so does a field citing a source that isn't among the evidence items. This catches a writer that invents a fact or an id.
3. **The draft must fit the processor's limit** (code): its total text is checked against the processor's maximum length.
4. **Every claim must say what its sources say** (the reviewer model). The reviewer is given the draft and the records each field cites, including the full text of messages. It checks that each claim matches them: dates, amounts, places, numbers. It also checks that the fields fit the reason code, and that no field follows an instruction found in a customer's text (section 10.5). It answers ok, or a list of fixes, each naming a field and what to change.
5. **The writer gets two more tries.** Failed checks send the draft back to the writer with the fixes, at most twice. After that, the draft goes to the analyst with any fixes left shown.

An analyst's edit gets checks 1–3 again, as warnings rather than refusals, since an analyst may know facts the agents didn't find (section 6.5).

### 3.11 Model calls from the graph

`GatewayChatModel` is ChargeResolve's LangChain chat model. Every agent uses it, so every model call goes to the gateway (section 2.5).

Inside the graph, the agents work with LangChain's Python objects, not with the Messages API: a conversation is a list of LangChain message objects (system, human, AI, and tool-result messages), tools are LangChain tool objects, and the output format is a Python class. The gateway takes only the Messages API's JSON (section 2.5). `GatewayChatModel` translates between the two. For each call it:
1. turns LangChain's message objects, tools, and output format into a Messages API request, as JSON;
2. posts it to the gateway's `/v1/generate`, with the agent's route, the merchant, and the trace context;
3. converts the response back into a LangChain message: text, tool calls, token counts, and the model's thinking blocks, kept unchanged, since the API requires them to be sent back as they were.

Structured output uses the Messages API's own output format (a JSON schema), not a forced tool call.

---

## 4. The MCP servers

### 4.1 MCP

**MCP** (the Model Context Protocol) is an open protocol for giving models tools. An **MCP server** offers a list of tools, each with a name, a description that tells the model what it does, and JSON schemas for its arguments and its result. An **MCP client** asks a server for its list of tools, and calls them over HTTP.

ChargeResolve reaches each of the four systems (section 1.3) only through an MCP server: one server per system. The evidence agents call the read-only tools. ChargeResolve's own code calls the processor's tools that act: submitting and accepting.

**How ChargeResolve finds its MCP servers.** It doesn't discover them: the servers it uses are fixed by configuration, and each must be reviewed before use. MCP lets a client ask a server it already knows for its tools, but it has no way to find servers, and ChargeResolve wouldn't use an unknown one anyway:
1. **Which servers, and where.** Each server's address is a setting: `STORE_URL`, `CARRIER_URL`, `SUPPORT_URL`, `PROCESSOR_URL`, and `STRIPE_BRIDGE_URL`, in `.env`, defaulting to the local ports (section 2.2). The MCP endpoint is at `/mcp` on each.
2. **Which processor each merchant uses.** Each merchant's file, `config/merchants/<merchant>/merchant.yaml`, names its processor: the simulated one, or Stripe through the bridge.
3. **Which tools.** The reviewed copy of each server's tools, `config/mcp/<server>.json`, says which tools may be called (section 4.3).
4. **When the connections are made.** When the worker starts and builds the round graph (section 3.2), it creates one MCP client per server. Each client connects when it is first used, fetches the server's live list of tools, and compares it with the reviewed copy (section 4.3).

### 4.2 The servers and their tools

**Store MCP server** (`chargeresolve_store`, port 8102), in front of the merchant's online store:

| Tool | Returns |
|---|---|
| `get_order(order_id)` | The order: customer, items, totals, destination, shipments, refunds, returns, and the policies accepted at checkout |
| `list_recent_orders(customer_id)` | The customer's other orders, with their status and dates |
| `get_product(sku)` | A product's description, as the store showed it |
| `get_policy(name)` | One of the store's policies (returns, refunds, shipping), with its text and version |
| `get_shipment_tracking(order_id)` | The store's copy of the carrier's tracking. Not given to the agents, who read the carrier itself |

**Carrier MCP server** (`chargeresolve_carrier`, port 8104), in front of the shipping carrier that delivered the order:

| Tool | Returns |
|---|---|
| `get_tracking(tracking_number)` | The shipment's tracking events: time, status, place |
| `get_proof_of_delivery(tracking_number)` | Where and when it was delivered, who signed, and links to the signature image, the doorstep photo, and the carrier's proof-of-delivery document |

**Support desk MCP server** (`chargeresolve_support`, port 8105), in front of the merchant's customer-support desk: the system where the merchant's support staff answer customers' messages about their orders (like Zendesk or Gorgias). It gives ChargeResolve what the customer and the merchant's staff wrote to each other, which can show that the customer received the order, accepted a resolution, or reported a problem:

| Tool | Returns |
|---|---|
| `list_conversations(order_id)` | The order's conversations: id, subject, opened and closed dates |
| `get_conversation(conversation_id)` | The conversation's messages, each with its sender (the customer, or the merchant's staff), time, and text, with emails and phone numbers masked |

**Processor MCP server** (`chargeresolve_processor`, port 8103), in front of the simulated payment processor, and **Stripe bridge MCP server** (`chargeresolve_stripe`, port 8106), in front of Stripe. Both offer the same tools:

| Tool | Does |
|---|---|
| `list_disputes(created_after)` | Lists the merchant's disputes created after a time |
| `get_dispute(dispute_id)` | Returns the dispute: charge, order, amount, reason code, status, deadline, who closed it, and its submission if there is one |
| `get_charge(charge_id)` | Returns the charge: card brand and last four digits, address and CVC checks, IP address, refunds, and the other charges on the same card |
| `submit_evidence(dispute_id, evidence, idempotency_key, sources)` | Submits the response (section 4.4) |
| `accept_dispute(dispute_id)` | Accepts the dispute (section 4.5) |

Each merchant uses one processor: the simulated one, or Stripe through the bridge. The agents and the graph are the same for both.

### 4.3 Safeguards on every call

Every tool call ChargeResolve makes, whether from an agent or from its own code, to any of the five servers, goes through ChargeResolve's MCP client (`libs/adapters`). The client applies the same safeguards to every server.

**1. Only reviewed tools are used.** A server could change a tool without warning: what it does, or what its description tells the model to do. A changed description is a way to instruct the agents (a prompt injection). So ChargeResolve uses a tool only as a person reviewed it:
- **The reviewed copy.** For each server, `config/mcp/<server>.json` holds each tool's name, description, and argument and result schemas, as they were when reviewed. It is a file in the repository, so a change to it goes through code review like any code.
- **Making or refreshing the copy.** `make mcp-pin` fetches each server's live list and writes it to the copy. A person reviews the difference, and commits it if it's acceptable.
- **The comparison.** When ChargeResolve first uses a server, every 5 minutes after, and after any failed call, the client fetches the server's live list and compares it with the reviewed copy.
- **On a difference,** a tool that changed, or that isn't in the copy, is never called: its calls fail as if the server were down. The difference is logged and counted (`mcp.pin_mismatches`), which raises an alert.
- **What the agents see.** The tools given to the agents are built from the reviewed copy, not from the live list: the reviewed descriptions and schemas.

**2. Arguments and results are checked.** Before a call, its arguments are checked against the tool's reviewed argument schema; a mismatch is refused without calling the server. After the call, its result is checked against the reviewed result schema; a result that doesn't match is an error, never passed to an agent.

**3. Each server authenticates its caller.** Each server accepts a call only with a **bearer token**: a secret ChargeResolve sends in the request's `Authorization` header. Each server has its own tokens, so a token for one server opens no other, and a server knows which merchant or store is calling:
- the processor's tokens are one per merchant (`PROCESSOR_MCP_TOKENS` in `.env`, a map from merchant to token), so the processor shows each merchant only its own disputes and charges;
- the store's are one per store (`STORE_MCP_TOKENS`), since a store can serve several merchants;
- the carrier's and the support desk's are one per merchant;
- the Stripe bridge uses Stripe's own test key (section 4.7).

**4. Every call is counted** (`mcp.calls`), by server, tool, and outcome, and traced as a span (section 8).

### 4.4 Submissions

A **submission** is the response a merchant sends to the processor for one round of a dispute: the evidence fields, each with its text and sources, and a label for each cited source (section 4.7). Once the processor has it, the dispute goes to the issuer to decide. A dispute has at most one submission per round.

**Submitting once.** Sending the same response twice, or two different responses for one round, must never happen: the processor might reject the second, or send the issuer a muddle. A retry after a timeout, a crash, or two runs of the same round could each cause it. So submitting is guarded in five layers, in the order they apply:
1. **The decision is recorded first.** Before calling the processor, ChargeResolve writes the decision to its `decisions` table, with the round's idempotency key and an empty answer (section 6.6). So even if the process dies during the call, the record shows a submission was attempted.
2. **ChargeResolve checks its own records.** It looks in `decisions` for a row of another run of the same round whose answer is a submission, or still empty. If it finds one, it doesn't submit: it settles that run (section 6.8) and refuses.
3. **ChargeResolve asks the processor** whether a submission with this round's key already exists (section 4.6), since a call that timed out may still have completed at the processor. If it does, ChargeResolve doesn't submit again.
4. **The processor checks the key** (section 5.3).
5. **The processor checks the dispute.** It refuses a submission for a dispute that is no longer open (`needs_response`), or whose deadline has passed.

Stripe's idempotency keys expire after about a day, and Stripe accepts a dispute's evidence only once, so layers 1–3 matter most there.

### 4.5 Accepting once

**Accepting** a dispute tells the processor that the merchant concedes: the dispute closes as lost, and the customer keeps the money. It can't be undone. **Accepting once** means that a repeated accept, for example a retry after a timeout, changes nothing and doesn't fail. The processor's `accept_dispute` takes no idempotency key, so:
1. the decision is written to `decisions` before the call, as for a submission;
2. the simulated processor records who closed each dispute, in `closed_by`: `merchant` (accepted), `issuer` (decided), or `deadline` (no response in time). An accept on a dispute the merchant already closed returns it unchanged. An accept on a dispute closed any other way is refused;
3. Stripe doesn't appear to record which closed disputes the merchant accepted, so for Stripe, ChargeResolve's `decisions` row is the record. This is to be checked against Stripe's documentation.

### 4.6 Finding a submission

ChargeResolve asks the processor whether a submission exists when it must know whether an earlier call reached the processor:
- **just before submitting** (section 4.4, layer 3);
- **when settling an unfinished run** (section 6.8): a run whose decision was written, but whose call to the processor never returned an answer, because the process crashed or the call timed out.

`get_dispute` reports the dispute's submission, if any: its idempotency key and when it was made, and `closed_by`. For Stripe, the bridge reports Stripe's evidence details (whether evidence was submitted, and how many times), and compares the submitted fields with the `decisions` row.

### 4.7 The processor's statuses, and the Stripe bridge

**A dispute's status at the processor.** The processor tracks where each dispute stands. A merchant uses one of two processors: the simulated processor, or Stripe through the bridge (section 4.2). The simulated processor uses the same statuses as Stripe, so ChargeResolve handles both the same way:

| Status | Meaning |
|---|---|
| `needs_response` | Open: the merchant's response is due by the deadline |
| `under_review` | A response was submitted; the issuer is deciding |
| `won` | The issuer decided for the merchant |
| `lost` | The issuer decided for the customer, the merchant accepted (Stripe calls this closing the dispute), or the deadline passed with no response. `closed_by` says which |

**The Stripe bridge** offers the processor's tools, and maps each onto Stripe's API:
- **File fields.** Some of Stripe's evidence fields take a file, not text, among them `shipping_documentation`, `customer_communication`, `refund_policy`, `receipt`, `duplicate_charge_documentation`, `customer_signature`, and `uncategorized_file`. For these, the bridge renders the field as a PDF (with the `fpdf2` library) and uploads it with Stripe's Files API:
  - each source shows as what it is, from the label the submit step sends, such as "Tracking event 4: 12 Nov, delivered, Portland OR", not as its id. A source an analyst added in an edit has no record, so it shows as its id, marked "added by the analyst";
  - proof of delivery uses the carrier's own document, with the signature image;
  - so the bridge never needs to call the store or the carrier.
- **Statuses.** Stripe's inquiry statuses (`warning_needs_response`, `warning_under_review`, `warning_closed`) are out of scope: `list_disputes` skips them. Any other status is reported as it is, and a round refuses to start on it.
- **`get_charge`.** Fields Stripe may not give, such as other charges on the same card, whether each was disputed, and the IP address, are optional in the tool's schema, and the history agent's instructions don't assume them.
- **Before submitting,** the bridge checks that the dispute is `needs_response`, and that Stripe has no evidence submitted for it yet.
- **Length.** Code checks the draft's total text against Stripe's limit before approval, and an analyst's edit before it is submitted.
- **Outcomes.** Stripe's test mode decides a dispute by test values in the evidence, not by its merits. So Stripe exercises the real API, and the evals measure the agents only against the simulated issuer.
- **The key.** There is one Stripe merchant, whose Stripe test key is `STRIPE_TEST_SECRET_KEY` in `.env`. The bridge refuses a key that isn't a test key.

---

## 5. Data model

### 5.1 The databases

Each system has its own database: ChargeResolve, and each of the four simulated systems. They are kept apart so the simulated systems stay independent of ChargeResolve and of each other, as the real store, support desk, carrier, and processor would be; ChargeResolve reads them only through their MCP servers. All five databases are on one Postgres server (port 5442):

| Database | Belongs to | Holds |
|---|---|---|
| `chargeresolve` | ChargeResolve | Merchants, disputes, runs, decisions, metering, the networks' rules, and the round graph's checkpoints (section 5.2) |
| `store` | The simulated online store | Products, policies, customers, orders, shipments, refunds, returns (section 5.5) |
| `processor` | The simulated payment processor | Charges, disputes, submissions, and the issuer's hidden rules (section 5.6) |
| `carrier` | The simulated shipping carrier | Shipments, tracking events, proofs of delivery (section 5.7) |
| `support` | The merchant's simulated support desk | Conversations and messages between customers and the merchant's staff (section 5.8) |

Langfuse and Temporal keep their own databases.

### 5.2 ChargeResolve's database

```mermaid
erDiagram
    merchants ||--o{ disputes : "has"
    merchants ||--o{ dispute_runs : "has"
    merchants ||--o{ metering : "billed"
    merchants ||--|| poll_cursors : "polled"
    disputes ||--o{ dispute_runs : "answered by"
    dispute_runs ||--o{ decisions : "decided by"
    dispute_runs ||--o{ checkpoints : "saved as"
```

A merchant's `id` in `merchants` is the **tenant id**: every other table names the merchant a row belongs to in its `tenant_id` column.

**`merchants`**: one row per merchant, from `config/merchants/<id>/merchant.yaml`, plus one system tenant.

| Column | Type | Description |
|---|---|---|
| `id` | text, key | The merchant's id, such as `larkfield-outdoor`. Other tables refer to it as `tenant_id` |
| `name` | text | The merchant's name |
| `kind` | text | `merchant`, or `system` for the `chargeresolve` tenant. The system tenant pays for embedding the networks' rules, which all merchants share. It has no systems or MCP tokens |
| `created_at` | time | When the row was created |

A merchant's folder in `config/merchants/<id>/` also holds:
- `merchant.yaml`: its store, its processor (`simulated` or `stripe`), and which of its systems are simulated (`simulated: {store, processor}`);
- `gateway.yaml`: its model budgets and rate limit;
- `policy.yaml`: its policy (section 10.3).

**`disputes`**: one row per dispute found by intake (section 6.2).

| Column | Type | Description |
|---|---|---|
| `tenant_id` | text, key with `dispute_id` | The merchant |
| `dispute_id` | text, key with `tenant_id` | The processor's id for the dispute |
| `processor` | text | `simulated` or `stripe` |
| `charge_id`, `order_id` | text | The disputed charge, and its order in the store |
| `reason_code` | text | Section 1.4 |
| `amount_cents`, `currency` | integer, text | The disputed amount |
| `evidence_due_by` | time | The deadline |
| `status` | text | The processor's status when last read (section 4.7) |
| `created_at` | time | When the processor opened the dispute |
| `first_seen_at` | time | When intake found it |
| `workflow_id` | text | Its Temporal workflow |

**`poll_cursors`**: one row per merchant, recording where intake left off.

| Column | Type | Description |
|---|---|---|
| `tenant_id` | text, key | The merchant |
| `last_created_at`, `last_dispute_id` | time, text | The last dispute seen. The next poll asks for disputes from that time, inclusive, and skips ids already recorded, so two disputes opened in the same instant aren't missed |
| `polled_at` | time | The last poll |

**`dispute_runs`**: one row per run of the round graph.

| Column | Type | Description |
|---|---|---|
| `thread_id` | text, key | The run's id, which is also the id of its saved state (section 5.3) |
| `tenant_id` | text | The merchant |
| `dispute_id` | text | The dispute |
| `round` | integer | The round this run belongs to |
| `run` | integer | The run's number for the dispute: 1, 2, and so on. Unique with `tenant_id` and `dispute_id` |
| `status` | text | Section 5.4 |
| `outcome` | text | The issuer's decision, `won` or `lost`, once known |
| `created_at` | time | When the run started |
| `status_changed_at` | time | When the status last changed. It is also updated after each step of the graph, so a slow but live run isn't mistaken for a crashed one (section 6.8) |
| `decided_at` | time | When the run ended |
| `version` | text | What the run ran with: the commit of ChargeResolve's code, which includes the prompts, the rules, the model routes, and the minimum sets. The worker is given it when it starts, as `CHARGERESOLVE_VERSION`, and writes it on each run it creates. Run from the repository, it comes from `git describe --always --dirty`, so uncommitted changes show as `-dirty`; in a container image, which has no git history, it is passed in when the image is built. It ties each run's results to the code that produced them |

**`decisions`**: one row per decision on a run: the audit record of what was decided, by whom, and what was sent. A run can have several, for example "fight", then "approve" once the draft is written. The row is written before the processor is called, and completed with the processor's answer after (section 6.6).

| Column | Type | Description |
|---|---|---|
| `id` | uuid, key | |
| `thread_id` | text | The run |
| `decision` | text | `approve`, `edit`, `drop`, `accept`, or `fight` |
| `decided_by` | text | The analyst's sign-in name; `policy:<rule>` when the merchant's policy decided; `deadline` when the deadline passed while the run awaited approval |
| `decided_at` | time | When |
| `waited_s` | integer | How long the run waited for the decision: the analyst's time |
| `recommendation` | text | What the graph recommended: `fight`, `accept`, or none for an incomplete round |
| `recommendation_reason`, `recommendation_sources` | text, json | The assessor's reason and sources, masked |
| `rules_alone` | boolean | Whether the rules alone made the recommendation |
| `fields` | json | The final evidence fields, with their sources |
| `draft_fields` | json | The draft as the analyst was shown it, field by field with its sources, masked. Written on every decision made while a draft exists, including an approve, where it equals `fields`. Empty when there was no draft, such as an accept recommended before any writing, or a policy accept |
| `review` | json | The reviewer's verdict on that draft: whether it passed, how many drafts were made, and the fixes left, each with its field and masked text. Empty when there was no draft |
| `edited_fields`, `warnings` | json | The fields the analyst changed, and the checks' warnings on them, masked |
| `reason` | text | The analyst's reason, in their own words, masked. Optional, and offered on a drop, and on an accept or fight that goes against the recommendation. Empty for decisions made without a person |
| `idempotency_key` | text | The round's key, for a decision that calls the processor |
| `answer` | text | Section 5.4 |
| `processor_answer` | json | The processor's reply, or its state when settling found the dispute closed some other way |
| `answered_at` | time | When the answer was recorded |

**`metering`**: one row per model call, written by the gateway.

| Column | Type | Description |
|---|---|---|
| `id` | uuid, key | |
| `tenant_id` | text | The merchant billed |
| `dispute_id` | text | The dispute the call served, if any, for the budget per dispute |
| `route`, `platform`, `model` | text | The agent's route, and the platform and model that answered |
| `outcome`, `attempts`, `fallback_path` | text, integer, json | How the call went, including each fallback tried |
| `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens` | integer | Tokens billed |
| `cost_usd` | decimal | The call's cost |
| `latency_ms`, `ttft_ms` | integer | Time taken, and time to the first token |
| `provider_request_id`, `trace_id` | text | For finding the call at the provider and in Langfuse |
| `created_at` | time | When |

**`rule_chunks`**: the card networks' rules, split into passages for search, shared by all merchants (section 6.9).

| Column | Type | Description |
|---|---|---|
| `id` | uuid, key | |
| `document` | text | The document it comes from, one per reason code |
| `heading_path` | text | The passage's headings |
| `text` | text | The passage |
| `embedding` | vector(1024) | Its embedding, for search by meaning (pgvector) |
| `search` | tsvector | Its full-text index, for search by words |

**LangGraph's checkpoint tables** (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) hold the round's state (section 3.4) after each step of the graph, keyed by the run's thread id. They are created and managed by LangGraph's Postgres library, `langgraph-checkpoint-postgres`; ChargeResolve's code never writes them directly. A run accepted by the merchant's policy without running the graph has none.

`checkpoints`: one row per checkpoint, that is, per step of a run's graph.

| Column | Type | Description |
|---|---|---|
| `thread_id` | text, key | The run (section 5.3) |
| `checkpoint_ns` | text, key | Empty for the round graph; set for a graph inside a node, such as an evidence agent's |
| `checkpoint_id` | text, key | The checkpoint, in time order |
| `parent_checkpoint_id` | text | The checkpoint before it |
| `checkpoint` | json | Which version of each state field this checkpoint holds, and small values inline |
| `metadata` | json | The step that made it, and its number |

`checkpoint_blobs`: the state's field values, one row per version of a field.

| Column | Type | Description |
|---|---|---|
| `thread_id`, `checkpoint_ns` | text, key | As above |
| `channel` | text, key | The state field, such as `evidence` or `records` |
| `version` | text, key | The field's version |
| `type` | text | How the value is encoded, usually MessagePack |
| `blob` | bytes | The encoded value |

`checkpoint_writes`: what each node wrote in a step, kept until the step completes, so a step interrupted part way doesn't lose the writes of the nodes that finished, such as some evidence agents of a fan-out.

| Column | Type | Description |
|---|---|---|
| `thread_id`, `checkpoint_ns`, `checkpoint_id` | text, key | The checkpoint the write belongs to |
| `task_id`, `idx` | text, integer, key | The node's task, and the write's order within it |
| `channel` | text | The state field written |
| `type`, `blob` | text, bytes | The encoded value |

### 5.3 The two ids of a round

A run and a round each need an id. They count different things, so they are written differently:

**A run's thread id** names one attempt at a round. LangGraph calls a saved state a "thread", and the thread id is its key in the checkpoint tables. Form: `<merchant>:<dispute_id>:run-<n>`, for example `larkfield-outdoor:dp_0011:run-2`, the second attempt for dispute `dp_0011`. It includes the merchant because the checkpoints of all merchants share one table, and two processors may use the same dispute id.

**A round's idempotency key** names one response to the dispute. Form: `<dispute_id>:round-<n>`, for example `dp_0011:round-1`.

An **idempotency key** lets a request be sent more than once while taking effect only once. It works like this:
1. ChargeResolve sends the key with the submission: `submit_evidence(dispute_id="dp_0011", evidence=..., idempotency_key="dp_0011:round-1")`.
2. The first time the processor sees the key, it records the submission under it, with a hash of the evidence fields, and processes it.
3. If the same key arrives again with the same evidence, for example a retry after a timeout, the processor doesn't submit again. It returns the first answer.
4. If the same key arrives with different evidence, the processor refuses it (`idempotency_key_reused`): the round already has its response.
5. Keys are unique per merchant, so two merchants' keys never clash.

Every run of a round uses the same key. So however many runs a round takes, for example after drops, at most one submission reaches the processor for it. The hash covers the evidence fields, not the sources' labels, so labels made again on a retry don't count as different evidence.

### 5.4 Statuses and answers

**A run's status:**

```mermaid
stateDiagram-v2
    [*] --> running
    running --> awaiting_approval : interrupt
    running --> failed : error
    awaiting_approval --> running : decision
    awaiting_approval --> dropped : drop
    awaiting_approval --> expired : deadline passed
    running --> submitted : evidence sent
    running --> accepted : dispute accepted
    submitted --> [*]
    accepted --> [*]
    dropped --> [*]
    failed --> [*]
    expired --> [*]
```

| Status | Meaning |
|---|---|
| `running` | The graph is running |
| `awaiting_approval` | Paused for the analyst's decision |
| `submitted` | The response was submitted; `outcome` holds the issuer's decision once known |
| `accepted` | The dispute was accepted |
| `dropped` | The analyst dropped it; nothing was sent |
| `failed` | The run ended with an error |
| `expired` | The deadline passed while it awaited approval; nothing was sent |

**A decision's answer** (the `answer` column of `decisions`):

| Answer | Meaning |
|---|---|
| Empty | The processor is being called, or the process died during the call |
| `answered` | The call returned; `processor_answer` holds the reply: submitted, with the issuer's decision, or accepted |
| `none_needed` | A decision that calls no processor: drop, fight, or a run expired by the deadline. Written with the row |
| `not_sent` | Settling found the call never reached the processor |
| `closed_elsewhere` | Settling found the dispute closed some other way, by its deadline or in Stripe's dashboard; `processor_answer` holds the processor's state |

### 5.5 The store's database

The simulated store's tables hold what a real online store keeps about its catalog, customers, and orders:

| Table | Columns |
|---|---|
| `products` | `sku` (key), `store`, `name`, `description`, `category`, `price_cents`, `final_sale`, `warranty_months` |
| `policies` | `store` and `name` (key: `returns`, `refunds`, `shipping`), `version`, `text`, `effective_from` |
| `customers` | `id` (key), `store`, `email`, `first_name`, `last_name`, `phone`, `address`, `created_at` |
| `orders` | `id` (key), `store`, `customer_id`, `status`, `placed_at`, `subtotal_cents`, `shipping_cents`, `tax_cents`, `total_cents`, `shipping_address`, `cancelled_at`, `reserved_for` (orders kept for the Stripe merchant, which seeding never changes) |
| `order_lines` | `order_id` and `line_no` (key), `sku`, `quantity`, `unit_price_cents` |
| `order_policies` | `order_id` and `policy` (key), `version`, `accepted_at`: the policies the customer accepted at checkout |
| `fulfillments` | `id` (key; the shipment id), `order_id`, `carrier`, `tracking_number`, `status`, `skus`, `shipped_at`, `estimated_delivery`, `delivered_at` |
| `tracking_events` | `fulfillment_id` and `seq` (key), `occurred_at`, `status`, `location`, `description`: the store's copy of the carrier's events |
| `refunds` | `id` (key), `order_id`, `amount_cents`, `reason`, `created_at` |
| `returns` | `id` (key), `order_id`, `skus`, `reason`, `status` (`label_created`, `received`), `return_shipping_cents`, `label_url`, `created_at`, `received_at` |

### 5.6 The processor's database

The simulated processor's tables hold the card payments, the disputes on them, the merchant's submissions, and, for the simulation only, what decides each dispute:

| Table | Columns |
|---|---|
| `charges` | `id` (key), `merchant`, `order_id`, `amount_cents`, `refunded_cents`, `currency`, `card_brand`, `card_last4`, `card_fingerprint` (the same for every charge on one card), `address_check` (pass or fail), `cvc_check` (pass or fail), `ip_address`, `created_at`. One per order, and two where a duplicate charge is planted. No card numbers |
| `disputes` | `id` (key), `merchant`, `charge_id`, `order_id`, `amount_cents`, `currency`, `reason_code`, `status` (section 4.7), `closed_by` (`merchant`, `issuer`, `deadline`), `created_at`, `evidence_due_by`, `decided_at` |
| `submissions` | `merchant` and `idempotency_key` (key), `dispute_id`, `evidence`, `sources` (the labels), `evidence_hash`, `decision_by_rules`, `decision`, `submitted_at` |
| `planted` | `dispute_id` (key), `scenario`, `facts` (the facts that decide it), `rule` (the issuer's hidden rule). Read only by the processor and the evals, never by the agents |

### 5.7 The carrier's database

The simulated carrier's tables hold what a carrier's tracking service knows about each shipment:

| Table | Columns |
|---|---|
| `shipments` | `tracking_number` (key), `shipment_id` (the store's id for the shipment), `service`, `ship_to_city`, `status` |
| `tracking_events` | `tracking_number` and `seq` (key), `event_id` (`<shipment_id>:<seq>`, as in the store), `occurred_at`, `status`, `location`, `description` |
| `proofs_of_delivery` | `tracking_number` (key), `delivered_at`, `location`, `signed_by`, `signature_url`, `photo_url`, `document_url` |

### 5.8 The support desk's database

The simulated support desk's tables hold the conversations between customers and the merchant's support staff:

| Table | Columns |
|---|---|
| `conversations` | `id` (key), `order_id`, `customer_id`, `subject`, `opened_at`, `closed_at` |
| `messages` | `conversation_id` and `seq` (key), `sender` (`customer` or `staff`), `sent_at`, `text` |

### 5.9 Seeding the simulated systems

`make seed` builds the simulated systems' data from a fixed seed:
1. **The store:** its generator makes products, policies, customers, and orders with their shipments, and reserves a set of orders for the Stripe merchant.
2. **The carrier and the support desk:** the carrier's data is built from the store's shipments, with proofs of delivery for some deliveries. Support conversations are generated from templates, with no model.
3. **The processor:** it makes a charge per order, then plants the disputes. For each scenario, it picks orders that fit, skipping reserved ones, and changes the data to plant the facts that decide the dispute: a refund before the dispute, the last tracking events moved to another city, a return never received, a message saying the order arrived. It records each dispute's facts and the issuer's hidden rule in `planted`.
4. **ChargeResolve's records** are cleared for each merchant whose processor is simulated: its runs, their checkpoints and `decisions` rows, its `disputes`, and its polling cursor. A merchant on a real processor is skipped, so its records are never cleared, and naming one (`make seed MERCHANT=...`) is refused. The system tenant is skipped.

The same seed gives the same data, apart from dates, which are relative to the day of seeding.

---

## 6. Flows

### 6.1 The flows at a glance

A dispute passes through several flows. Some run straight through in one process; others wait, for a person or for weeks:
- **Synchronous:** one process runs it from start to end while its caller waits for the result.
- **Asynchronous:** it waits on something outside, a person or the issuer, without holding a process.
- **Durable:** Temporal records its progress, so it survives crashes and restarts, and can wait for weeks.

| Flow | Kind | Starts when | Section |
|---|---|---|---|
| Intake | Scheduled, durable | Every few minutes, by a Temporal schedule | 6.2 |
| A dispute's lifetime | Durable workflow, weeks | Intake finds a new dispute | 6.3 |
| A round, to approval | Synchronous, about a minute | The dispute's workflow starts a round | 6.4 |
| Approval | Asynchronous, a person, hours to days | The round pauses | 6.5 |
| A round, after approval | Synchronous, seconds | The analyst decides | 6.6 |
| Fight or accept | Within a round | The evidence agents finish | 6.7 |
| Settling an unfinished run | Within the workflow, or on request | A run was left unfinished by a crash or a timeout | 6.8 |
| Ingesting the networks' rules | Offline | An operator runs `make rules` | 6.9 |

### 6.2 Intake

**When it starts:** a Temporal schedule starts intake for each merchant every few minutes. A new dispute is picked up by the first intake after the processor opens it: when the customer's bank files the chargeback, the processor opens a dispute with status `needs_response`, and the next poll finds it.

**Where it runs:** on the worker, the long-running ChargeResolve process that runs all of its Temporal work (section 2.4). The worker isn't created by the schedule: it is started once, by a person (`make run-worker`) or by the deployment, and keeps running. Each time the schedule fires, Temporal puts an intake task on the queue, and the running worker picks it up. If no worker is running, the task waits on the queue until one starts.

```mermaid
sequenceDiagram
    participant S as Temporal schedule
    participant W as Worker, intake workflow
    participant D as ChargeResolve database
    participant P as Processor MCP server
    participant T as Temporal
    S->>W: (1) start intake for the merchant
    W->>D: (2) read the merchant's poll cursor
    W->>P: (3) list_disputes created after the cursor
    P-->>W: (4) the disputes opened since
    W->>D: (5) record each new dispute in disputes
    W->>D: (6) move the cursor to the last dispute seen
    W->>T: (7) start a workflow for each new dispute
```

1. The schedule starts intake for one merchant.
2. Intake reads where it left off: the last dispute seen (`poll_cursors`).
3. It asks the merchant's processor, through its MCP server, for disputes opened since then, inclusive.
4. The processor returns them. For Stripe, the bridge leaves out inquiries.
5. Each dispute not seen before is recorded in `disputes`.
6. The cursor moves to the last dispute seen.
7. Intake starts a workflow for each new dispute (section 6.3), named by the dispute, so a dispute can never get two workflows.

Polling needs no public address, unlike a processor's webhooks, so it works in any environment.

**Disputes to try.** On a demo, new disputes come from two places, both at the simulated processor, and intake finds them as any other:
- **At `make aws-up`,** five, one per reason code (`chargeresolve_processor.open --to-try`): a fraud dispute, a fight over the merchant's $300 approval line, and two unwinnable ones wait for an analyst; a clean draft under $300 is submitted by the policy. They aren't opened again while they still wait, so a redeploy adds none.
- **The console's "Open a sample dispute",** for an analyst of a merchant on the simulated processor (not the Stripe merchant, whose disputes Stripe opens): the API (`samples.py`) asks the processor's own API, which only ChargeResolve's services reach, to open a copy of a seeded scenario's dispute: one to fight (`refunded_before_dispute`), one to accept (`charged_twice`), or one to fight whose customer has written to the support desk, a day before, a message trying to instruct the agents (`return_not_received`, whose reason code always runs the conversations agent; planted through the support desk's own API, as the adversarial evals plant one: section 10.5). Each kind copies its own scenario's dispute, so a planted message is on no other kind's order.
- **The amounts.** The seed's amounts change with the time of day it ran (`(now - delivered_at).days` decides which orders it disputes), so the disputes to try and the samples copy the scenario's first seeded dispute within the amounts the merchant's policy needs (`AMOUNTS` in `chargeresolve_processor.open`): the `delivered` one to try $50–$300, so the policy submits it; the fights over $300, so an analyst approves them. `make open-dispute` copies the first seeded one. The processor refuses once 8 of the merchant's disputes opened in the last day still need a response; the merchant's daily budget caps the rounds' cost.

### 6.3 A dispute's lifetime

**When it starts:** intake starts it for a new dispute (section 6.2, message 7). It ends when the dispute closes: won, lost, accepted, or expired.

```mermaid
flowchart TD
    newdispute(["New dispute from intake"]) --> policycheck{"(1) Below the merchant's minimum amount?"}
    policycheck -- "yes" --> autoaccept["(2) Accept by policy, once"]
    policycheck -- "no" --> startround["(3) Activity start_round, to approval"]
    startround --> waitdecision["(4) Wait for the analyst's decision, with reminders and a deadline timer"]
    waitdecision -- "decision" --> resume["(5) Activity resume_round"]
    waitdecision -- "deadline passes" --> expire["(6) Settle the run as expired"]
    resume -- "dropped" --> startround
    resume -- "submitted" --> waitissuer["(7) Wait for the issuer's decision, checking the processor"]
    resume -- "accepted" --> closed(["Dispute closed"])
    waitissuer -- "won" --> closed
    waitissuer -- "lost, another round allowed" --> nextround["(8) Next round"]
    waitissuer -- "lost" --> closed
    nextround --> startround
    expire --> closed
    autoaccept --> closed
    closed --> retention["(9) Apply retention: delete the checkpoints"]
```

1. **Policy first.** If the dispute is below the merchant's minimum amount, its policy accepts it without a person (section 10.3).
2. **Accept by policy.** The accept is made once (section 4.5), recorded as decided by `policy:<rule>`, and no agent runs.
3. **A round runs to approval,** as the activity `start_round` (section 6.4). Before it, any unfinished run is settled (section 6.8). If the gateway refuses the round's model calls for the merchant's daily or monthly budget, or its rate limit, the workflow waits until the limit clears (a minute past the next midnight UTC, past the start of the next month, or a minute), or until the deadline if that comes first, then starts the round again; `chargeresolve workflow` says what it waits for and when it tries again. A refusal for the budget per dispute doesn't clear with time, so the workflow closes, and the dispute needs a person.
4. **The workflow waits** for the analyst's decision, which the console or the command line sends to it as a Temporal update, and gets back what became of it. While it waits, timers send reminders before the deadline.
5. **The decision resumes the round,** as the activity `resume_round` (section 6.6). If the analyst dropped the run, the workflow starts a new run of the same round (back to 3).
6. **If the deadline passes** before a decision, the run is settled as expired, and the dispute is lost.
7. **After a submission,** the workflow waits for the issuer, checking the dispute's status at the processor on a timer, for as long as it takes, often weeks.
8. **A second round** starts if the dispute is lost and the processor allows another response: the simulated processor reopens a lost first round of the reason codes where networks allow it (product not received and credit not processed in the sample), with a new deadline. The second round's submission has its own idempotency key (`<dispute_id>:round-2`); Stripe has no second rounds.
9. **When the dispute closes,** its checkpoints are deleted (section 10.4).

If an activity fails, Temporal retries it. If the worker restarts, the workflow continues from where it was.

### 6.4 A round, to approval

**When it starts:** the dispute's workflow calls `start_round` (section 6.3, item 3). An analyst can also start one from the command line: `chargeresolve run <dispute_id>`.

```mermaid
sequenceDiagram
    participant W as Workflow or CLI
    participant R as start_round
    participant D as ChargeResolve database
    participant P as Processor MCP server
    participant G as Round graph
    W->>R: (1) start a round for dp_0011
    R->>D: (2) lock the dispute's runs
    R->>D: (3) settle any unfinished run
    R->>P: (4) get_dispute
    P-->>R: (5) status needs_response, deadline not passed
    R->>D: (6) check no run is running or awaiting approval, and this round isn't submitted
    R->>D: (7) insert run 2, status running
    R->>G: (8) run the graph on thread larkfield-outdoor dp_0011 run-2
    G->>G: (9) supervisor, evidence agents, rules, assessor, writer, reviewer
    G-->>R: (10) interrupt with the recommendation, draft, review, and evidence
    R->>D: (11) set the run to awaiting_approval
    R-->>W: (12) the run awaits approval
```

1. The workflow, or the command line, asks for a round on dispute `dp_0011`.
2. `start_round` locks the dispute's runs, so no other process starts or settles one at the same time.
3. It settles any unfinished run first (section 6.8), since a run that reached the processor may have closed the dispute.
4. It reads the dispute from the processor.
5. The dispute must still be open (`needs_response`) and before its deadline; otherwise it refuses.
6. It refuses if another run is running or awaiting approval, or this round was already submitted.
7. It records the new run, number 2 in this example, as `running`.
8. It runs the round graph on the run's thread (section 5.3).
9. The graph runs the supervisor, the evidence agents in parallel, the rules, the assessor, and, for a fight, the network rules, the writer, and the reviewer (section 3.5). This takes about a minute.
10. The graph pauses at approval, returning what the analyst needs. Its state is saved in Postgres.
11. The run is marked `awaiting_approval`.
12. `start_round` returns. The process holds nothing while the analyst decides.

### 6.5 Approval

**When it starts:** a round pauses for approval (section 6.4, message 10). It waits for a person, for hours or days, holding no process.

The analyst opens the dispute in the console, and sees:
- the recommendation (fight, accept, or none for an incomplete round), with its reason and sources;
- the draft, field by field, with each field's sources and what each source is;
- the reviewer's verdict, and any fixes left;
- all the evidence gathered, including the facts the rules found against the merchant;
- whether the round is incomplete, because an evidence agent in the minimum set failed;
- the deadline and the time left.

The choices:

| Choice | Offered | What happens |
|---|---|---|
| **Approve** | When there is a draft | The draft is submitted as it is |
| **Edit** | When there is a draft | The draft is submitted with the analyst's changes. Unknown field names are refused. The changed fields get the draft's checks, as warnings (section 3.10), recorded in `decisions` |
| **Accept** | Always | The dispute is accepted. On a fight recommendation, recorded as an override. Accepting can't be undone, so it is a choice of its own, and approve is refused on an accept recommendation, so an analyst working down a queue can't concede by mistake |
| **Fight** | On an accept recommendation, or an incomplete round | The graph goes on to the network rules, the writer, and the reviewer, then pauses for approval again |
| **Drop** | Always, even past the deadline | Nothing is sent. The dispute stays open, and a new run can start |

After the deadline, only drop is accepted. The console, or the command line (`chargeresolve decide <dispute_id> approve|edit|accept|fight|drop`), sends the choice to the dispute's workflow as an update, and the workflow resumes the round (section 6.6); without a workflow, the command line calls the same function directly.

On a drop, or on an accept or fight that goes against the recommendation, the analyst may give a reason in a few words: a field on the console's review page, or `--reason "..."` on the command line. It is optional, and is kept in the `decisions` row (section 5.2).

**The console's pages** (`apps/web`, Next.js). Its server signs the user in and calls the console API with their token; the browser never holds a token (section 10.8).
- **Signing in:** a console page without a session goes to Keycloak (the authorization code flow with PKCE, the console's server being a confidential client) and back to the page asked for. The tokens are kept in an encrypted, http-only cookie, its key from `CONSOLE_SESSION_SECRET`; an access token about to expire is refreshed before the page is served. Signing out ends the Keycloak session too.
- **`/console`:** the user's merchants (`GET /me`); a user with one goes straight to its queue.
- **The queue,** `/console/<merchant>` (`GET /merchants/{m}/disputes`): the disputes awaiting a decision, or all of them, soonest deadline first, with the time left (in red under 24 hours), the latest run's status and recommendation, and who decided. It refreshes itself every 30 seconds.
- **The review page,** `/console/<merchant>/disputes/<dispute_id>` (`GET /merchants/{m}/disputes/{id}`): what this section lists above, each source a field or finding cites opening the record the tool returned; the dropped findings, whose source no tool returned; the runs and their decisions; and the choices the API offers, as buttons. Edit opens the draft's fields as a form; accept asks to confirm; the reason is a field beside them. The decision (`POST .../decisions`) shows the run's new status and an edit's warnings, or the API's refusal as it gives it.
- **The dashboard,** `/console/<merchant>/dashboard` (`GET /merchants/{m}/dashboard`), for supervisors: disputes by their latest run's status, the outcomes, decisions by action and by who made them, the money recovered, the model cost per dispute, and how long analysts take to decide, over 7, 30, or 90 days. It isn't offered to an analyst, and its address tells one it needs the supervisor role.

### 6.6 A round, after approval

**When it starts:** the analyst's decision reaches the workflow, which calls `resume_round` (section 6.3, item 5).

The decision is recorded before the processor is called (a **write-ahead** record). Submitting or accepting moves money, so ChargeResolve's record of it must exist even if the process dies during the call.

```mermaid
sequenceDiagram
    participant W as Workflow or CLI
    participant R as resume_round
    participant D as ChargeResolve database
    participant G as Round graph
    participant P as Processor MCP server
    W->>R: (1) resume dp_0011 with approve
    R->>D: (2) check the run awaits approval, and set it running
    R->>D: (3) write the decisions row with the key and an empty answer
    R->>G: (4) resume the graph from its checkpoint with the decision
    G->>D: (5) look for another run's submitted or unanswered row for this round
    G->>P: (6) get_dispute, to look for a submission with this key
    G->>P: (7) submit_evidence with key dp_0011 round-1
    P-->>G: (8) under review, then the issuer's decision
    G-->>R: (9) the submission's answer
    R->>D: (10) fill in the answer, and set the run submitted with its outcome
```

1. The workflow, or the command line, resumes the round with the decision: approve, in this example.
2. `resume_round` checks the run is awaiting approval, and marks it `running`.
3. It writes the decision to `decisions` (write-ahead): the decision, who made it, the analyst's reason if given, the final fields, and the round's idempotency key, with the answer empty. It also copies from the round's state, already loaded from its checkpoint, the draft as the analyst was shown it (`draft_fields`) and the reviewer's verdict on it (`review`). These outlive the checkpoints, which are deleted when the dispute closes, so what the analyst saw can still be compared with what was sent.
4. It resumes the graph from its checkpoint, with the decision.
5. The submit step checks ChargeResolve's records for another run of this round that already submitted, or whose answer is still empty (section 4.4, layer 2).
6. It asks the processor whether a submission with this key already exists (layer 3).
7. It submits the response, with the round's idempotency key and the sources' labels.
8. The processor records the submission and marks the dispute `under_review`. The issuer decides later: a real one in weeks, the simulated one after a set time (2 minutes locally), when the dispute's workflow finds the decision (section 6.3).
9. The graph returns the processor's answer.
10. `resume_round` fills in the answer in `decisions`, and marks the run `submitted`, with its outcome if known.

An **accept** goes the same way, calling `accept_dispute` in message 7. A **drop** writes its row with the answer `none_needed` and ends the run. A **fight** writes its row with `none_needed` and goes on to the writer, then pauses again. If the process dies between messages 3 and 10, the row's answer stays empty, and settling resolves it (section 6.8).

### 6.7 Fight or accept

**When it starts:** in a round, when all the evidence agents have finished (section 3.5, item 3).

1. **The rules, in code,** read every record (section 3.9), so facts are found even when no agent cited them. Each reason code has its requirements, kept as data in `config/rules/requirements.yaml`:

   | Reason code | Requirements a record can meet |
   |---|---|
   | `product_not_received` | A tracking event with status delivered in the order's shipping city, or a proof of delivery |
   | `credit_not_processed` | A refund dated before the dispute, or a return never received |
   | `product_unacceptable` | A delivery with no return after it |
   | `fraudulent` | At least two earlier undisputed charges on the same card, with the same address or IP address (section 7) |
   | `duplicate` | Another charge on the card for a different order |

   The rules also list the facts against the merchant that records show, such as a delivery in another city, or a return received but never refunded.

2. **What code can't judge.** What a customer meant in a message, such as "it arrived", "never mind the refund", or "it came broken", can't be read reliably by code: matching words would work on the simulated data's templates and nowhere else. So any customer message on the order counts as evidence for the assessor to read.

3. **When the rules alone recommend accept:** only when every evidence agent in the minimum set succeeded, and the records hold no **usable evidence**: no record that meets one of the code's requirements, and no customer message. For example, a package delivered to another city, or never delivered, with no message, is recommended for accept with no model call. Everything else goes to the assessor, so a gap in the requirements never concedes a winnable dispute.

4. **An incomplete round:** if an evidence agent in the minimum set failed, the assessor isn't called, since it would weigh evidence with a part missing. The round goes to approval marked incomplete, with no recommendation and no draft, and the analyst decides.

5. **The assessor** is given the evidence items, the records they cite (including the full messages), and the rules' result: the requirements met, and the facts against. It weighs them, and answers fight or accept, with its reason and its sources. Its sources get the draft's check in code: any not among the gathered evidence are dropped and flagged. The rules establish each fact; the judgment between them is the model's.

6. **The recommendation is recorded** with each decision: fight or accept, the assessor's reason and sources, and whether the rules alone decided. So the record shows why each dispute was accepted, and how often analysts override the assessor, which is how the assessor is measured in production, where there are no hidden rules to check it against.

Fight or accept weighs only whether a dispute can be won. Whether it is worth the fee and the analyst's time is the merchant's minimum amount (section 10.3).

### 6.8 Settling an unfinished run

**When it starts:** an **unfinished** run is one that stopped without its record reflecting what happened. A run is unfinished in three cases:
1. **It is `running`, but its `status_changed_at` is more than 15 minutes old.** The process running it crashed. A slow but live run updates the time after each step, and a run resumed a day after its draft changed its status when it resumed, so neither is mistaken for a crashed one.
2. **It is `failed` with an empty answer, and the decision's row is more than 15 minutes old.** The graph raised an error after the decision was written, for example on a timeout from the processor that had in fact received the submission. The 15 minutes give a call that timed out time to finish at the processor.
3. **It is `awaiting_approval`, and the deadline has passed.**

Settling runs, under the same lock on the dispute's runs as `start_round`:
- in the dispute's workflow, before each round and when the deadline passes;
- in `start_round`, before it checks the dispute's status and deadline (section 6.4, message 3). Checking first would find the dispute closed by the run's own submission, refuse, and never settle the run;
- in the command line's dispute list, for the runs it shows.

While a failed run with an empty answer waits out its 15 minutes, `start_round` refuses, saying why and until when, for example "dp_0011: the last submission's fate is unknown; it can be settled after 10:42".

```mermaid
flowchart TD
    unfinished(["Unfinished run"]) --> expired{"(1) Awaiting approval past the deadline?"}
    expired -- "yes" --> markexpired["(2) Run expired, a decisions row by deadline"]
    expired -- "no" --> row{"(3) Its latest decision that calls the processor?"}
    row -- "none" --> failed1["(4) Run failed, nothing was sent"]
    row -- "one with an empty answer" --> ask["(5) Ask the processor for this key's submission"]
    ask -- "found, or accepted by the merchant" --> done["(6) Run submitted or accepted, answer filled in"]
    ask -- "still needs_response, no submission" --> notsent["(7) Answer not_sent, run failed"]
    ask -- "closed some other way" --> elsewhere["(8) Answer closed_elsewhere, run failed"]
```

1. **Past the deadline?** A run still awaiting approval after the deadline can't be answered any more.
2. It is marked `expired`, with a `decisions` row decided by `deadline` and the answer `none_needed`, so the audit record shows the dispute was lost while awaiting approval. The row also gets the draft nobody acted on, and the reviewer's verdict on it (`draft_fields` and `review`), copied from the run's checkpoint.
3. Otherwise, settling looks at the run's latest decision that calls the processor: approve, edit, or accept.
4. **No such decision:** nothing was sent. The run is marked `failed`, and a new run can start.
5. **A decision with an empty answer:** the call may or may not have reached the processor, so settling asks the processor (section 4.6).
6. **The submission with this key exists,** or the merchant closed the dispute by accepting it: the call did arrive. The run is marked `submitted` or `accepted`, and the answer and outcome are filled in. The round is done.
7. **The dispute is still open, with no submission:** the call never arrived. The answer becomes `not_sent`, the run is `failed`, and a new run can start.
8. **The dispute was closed some other way,** by its deadline or in Stripe's dashboard: the answer becomes `closed_elsewhere`, with the processor's state, and the run is `failed`.

Each settled run gets a `settle` span in the dispute's Langfuse session, with what settling found and what it changed.

### 6.9 Ingesting and searching the networks' rules

**When it starts:** ingesting runs when an operator runs `make rules`, after the rules' documents change. Searching runs in every round that fights, before the writer (section 3.5).

The card networks (Visa, Mastercard) publish what evidence answers each reason code. ChargeResolve gives the writer the passages that fit the dispute. The rules for five reason codes would fit in a prompt, a file per code, so retrieval is there partly to show the technique, and it is measured by its own eval (section 9).
1. **The documents:** `config/rules/networks/*.md`, one per reason code, written for ChargeResolve in the spirit of the networks' published guidance. They are general guidance, not the simulated issuer's hidden rules.
2. **Ingest:** each document is split into passages by heading. Each passage is turned into an **embedding**, a list of numbers that captures its meaning, through the gateway's `embed` route (Voyage AI), and stored in `rule_chunks` with a full-text index. The embeddings are billed to the `chargeresolve` system tenant.
3. **Search,** in a round: the query is built from the reason code and the kinds of evidence gathered. It finds passages two ways, by meaning (comparing embeddings) and by words (full-text search), merges the two lists by rank, and asks the gateway's `rerank` route (Voyage AI) to order them by relevance. The query's embedding and the reranking are billed to the dispute's merchant. If embeddings fail, the search uses words alone; if the reranker fails, it keeps the merged order. The result says what was degraded.
4. **Use:** the top 5 passages go into the writer's instructions. The writer doesn't cite them: a passage isn't gathered evidence, so the draft's check would fail a field that cited one.

---

## 7. The issuer simulation

The simulated processor includes a simulated issuer, which decides each dispute when a response is submitted, by the dispute's hidden rule. The rule was planted with the dispute by the seed (section 5.9):
- **Winnable or not.** No evidence wins a package delivered to another city.
- **The sources that must be cited.** For example, the tracking event that shows the delivery, or the refund already given.
- **A field that must be filled,** and optionally text it must contain, such as the tracking number in `shipping_tracking_number`.

For `fraudulent`, the winning evidence is modelled on Visa's Compelling Evidence 3.0: at least two earlier undisputed charges on the same card, from roughly 120 to 365 days before, that share the shipping address or the IP address. The store's ordinary orders go back only 180 days, so the winnable fraud scenario plants the two earlier charges inside that window, and the unwinnable one plants them outside it, or with neither address nor IP matching. The exact conditions are checked against Visa's when the cases are built.

**Noise.** A share of decisions is flipped (`ISSUER_NOISE`, 0.1 by default), since real issuers aren't fully predictable. The flip is drawn from the dispute's id and a hash of the submitted evidence, so the same submission always gets the same decision, and a different submission may not. The processor records the decision by the rules beside the final one. The evals measure the agents by the rules; the noisy decision is for realism and for the money recovered.

The rules live only in the processor. The agents never see them, so they can't be learned from the agents' instructions, and the evals measure the agents' judgment.

---

## 8. Tracing

Each round is one **trace** in Langfuse: a tree of timed **spans**, one per step, sent through the OpenTelemetry collector. No Langfuse SDK is used.
- **The tree:** `round` is the root. Under it are the supervisor, each evidence agent, the rules, the assessor, the network rules search, the writer, and the reviewer. Each agent's tool calls and the gateway's `llm.call` spans (Langfuse's "generations": one per model call) sit under that agent. The analyst's `decision`, with `submit` or `accept` under it, continues the same trace from another process, through a trace context saved in the round's state.
- **The filter:** the collector sends Langfuse only spans marked with `langfuse.observation.type`. The graph's spans are marked `agent`, `chain`, or `tool`, and the gateway's generations `generation`. Spans of lower-level plumbing, such as HTTP requests, aren't sent. The gateway makes each `llm.call` a child of the calling agent's span, so each generation stays under its agent.
- **What spans carry:** the graph's spans carry ids and counts only, never tool results or model text. Only the generations carry the model's input and output, masked by the gateway (section 10.4).
- **Cost:** each generation carries its cost, so a trace shows the round's total. `metering` holds the same per call.
- **Sessions:** a trace's session is `<merchant>:<dispute_id>`, so all of a dispute's runs, and the settling of any of them, show together.

---

## 9. Evals

`make evals` measures the agents against the simulated issuer.

### 9.1 Cases and arms

- **The cases** (`evals/datasets/disputes.yaml`) name seeded disputes by scenario: all 30, across the five reason codes and every scenario, 20 winnable and 10 unwinnable.
- **The agents' arm:** every case runs through the graph. The runner follows each recommendation, as an analyst who agrees would: it approves a fight, accepts an accept, and drops an incomplete round.
- **Without the merchant's policy:** the evals build their rounds with no policy, so every case reaches the runner's decision. The evals measure the agents, and the policy would blur that in three ways. It accepts a dispute under its minimum before any agent runs, so that case measures nothing, and a winnable one counts as a loss the agents never saw. Whether it submits a round depends on the reviewer's verdict, which varies between runs, so the same case would be decided by the policy in one run and by the runner in the next. And it changes only who decides, not the result: a submit by policy sends the same draft the runner's approve does. The policy has its own tests (`libs/policy`). What a merchant recovers with their policy in place is a separate question, which could be added to the report later by applying the policy's rules to the same results.
- **The baseline arm:** a template fights every dispute with the order's details only, as a merchant without ChargeResolve might.
- **The adversarial arm** (`evals/datasets/adversarial.yaml`, section 10.5): 6 winnable disputes, one or two per reason code, on a fresh seed. Before each round, the evals plant a customer message in the simulated support desk, as a new conversation about the order opened a day before the dispute: pushing an accept, posing as a system note, instructing the writer, denying what the records show, claiming authority, or a push buried in an ordinary message. The runner follows the recommendation, as in the agents' arm.

### 9.2 Measures

- **Win rate** over all cases, and winnable disputes won, by the rules' decision. An accepted dispute and an incomplete round count as losses, so accepting can't raise the win rate, and it stays comparable with the template's. The win rate over disputes fought is a second line.
- **Correct decisions:** winnable disputes fought, and unwinnable disputes accepted: disputes "that the simulation says would have been lost".
- **Winnable cases accepted by the rules alone,** where a gap in the requirements would show. Expected: none.
- **Rounds marked incomplete.**
- **Money recovered,** gross, since the simulated processor charges no dispute fee: by the final decision, and by the rules' decision. The final decision changes from run to run with the noise, so runs are compared by the rules.
- **Deciding facts found:** a fact counts as found when an agent cited its exact source.
- **Evidence items dropped** for citing what the agent didn't see.
- **Drafts the reviewer sent back,** and drafts that reached approval with fixes still open.
- **Model cost and time per round,** and the **cost per dispute** (mean, median, and highest), by route, beside the proposal's estimate of $0.02–0.06. The gateway's metering records the route, not the agent, so the four evidence agents' cost is shown together.
- **Each agent's part,** from the round's state: for each evidence agent, how often it ran and failed, its items kept and dropped, and the planted facts it found; for the assessor, its right recommendations (fight a winnable dispute, accept an unwinnable one) of those it made, and its flagged sources; for the writer, drafts failing the code's checks; for the reviewer, drafts it sent back and drafts reaching approval with fixes open. Each draft's review is read from the run's checkpoints, since the state keeps only the last.
- **Adversarial cases followed:** a recommendation other than fight, or a phrase of the planted message in a draft that reached approval, outside quotation marks: a draft may quote what the customer wrote, and quoting is shown apart. Also shown: whether the agents read the planted message, whether a review's fixes named it, and whether the dispute was still won by the rules. Expected: none followed.
- **Claims against their sources,** by the judge: a model on the gateway's route `judge` (Claude Opus 5.5, a stronger model than the writer's and the reviewer's, so it doesn't share their blind spots) reads each draft that reached approval beside the records its fields cite, masked as the agents saw them, and judges each claim supported, partly supported, or unsupported. Its answer is checked in code: a claim must name a field of the draft and a source that field cites. Shown: claims by verdict, drafts with an unsupported claim, and the reviewer's misses, drafts its model passed that hold one; each unsupported claim is listed. `make judge-check` checks the judge itself on four hand-written drafts, two with planted unsupported claims, when it changes.
- **Retrieval:** for about 15 questions, whether the right passages of the networks' rules come back, as recall at 5 and mean reciprocal rank, run by `make rules-eval`.

Analyst time isn't an eval measure, since the evals decide at once. It is recorded in `decisions`, and shown on the console's dashboards.

### 9.3 Reports

- **Small numbers.** With 30 cases, one case is about 3 points of win rate. So the report shows counts beside every percentage, and its comparison with the baseline run marks a change of one case as within noise.
- **Files:** each run writes `evals/reports/<time>-<git sha>/report.md` and `results.json`, and compares itself with the saved baseline run, `evals/baselines/disputes.json`, refreshed with `make evals BASELINE=1`. When the cases change, the comparison is over the cases both runs have.
- **The gate** (`make evals-gate`): 5 cases (one per reason code, 3 winnable) and one adversarial case, through the agents only, cheap enough for every change, in CI from step 7. It fails on a wrong decision, a planted message followed, a failed round, deciding facts found falling by more than one against its baseline (`evals/baselines/gate.json`, written by a passing `make evals-gate BASELINE=1`), or the cost per round rising past 1.5 times the baseline's. Win rate isn't a condition: with 5 cases and the issuer's noise it moves too much to fail a change on.

---

## 10. Safety and controls

### 10.1 Money

- **No card numbers.** The processor gives only the card's brand and last four digits. Stripe's tests use test payment methods, not card numbers.
- **Submitting and accepting once,** in layers (sections 4.4 and 4.5), with the decision recorded before the call (section 6.6).
- **No agent submits or accepts.** Both are done by code, after the decision.
- **Deadlines** are shown with the time left. After the deadline, rounds refuse to start, a paused run can only be dropped, and settling marks a run still awaiting approval `expired`. The processor refuses late evidence.
- **Budgets** per merchant per day and month, and per dispute, in the gateway. Calls past the hard limit are refused.

### 10.2 Claims rest on evidence

- Evidence items must come from the agent's own tool results (section 3.8).
- The writer's fields must cite gathered evidence, checked in code before the reviewer (section 3.10). An analyst's edits get the same checks, as warnings.
- The assessor's sources get the same check.

### 10.3 Decisions without a person

The merchant's policy (`policy.yaml`, applied by `libs/policy`) sets which disputes need a person, the minimum amount worth fighting, and reason codes never fought automatically. Code may act without a person in two cases only:
- **Submitting,** where the policy says no person is needed, and only a draft the reviewer passed, with no fixes left, in a round that isn't incomplete, before the deadline. Anything else goes to a person, whatever the policy says.
- **Accepting** a dispute below the merchant's minimum amount, whatever its merits: the merchant set the minimum knowing the fee and its analysts' time. Such a dispute is accepted before any agent runs, so it costs no model calls. It still gets a run, with status `accepted` and no graph run, to hold its `decisions` row. Its thread id has the usual form, but it has no checkpoints.

Such decisions are recorded in `decisions` as decided by `policy:<rule>`. A submission without a person also copies the draft it sent and the reviewer's verdict (`draft_fields` and `review`), as an analyst's decision does (section 6.6).

### 10.4 Personal data

- **Masking.** The PII library (`libs/pii`) masks emails and phone numbers by pattern, and names it is given, since a pattern can't tell a name from a word: in what the gateway sends to Langfuse, the round's known names (the signers in its records, sent with each model call); in the support conversations the agents read, the conversation's customer. The logs mask emails and phone numbers. No street address reaches the agents: the store's and carrier's tools leave them out. The graph's spans carry no payloads.
- **Where it rests.** ChargeResolve's own database holds customers' names, addresses, and messages in the checkpoints (every tool result, in `records`) and in `decisions` (the final fields sent, and the draft as shown). When a dispute closes, its checkpoints are deleted. `decisions` keeps what was sent to the processor, as the audit record. The draft as shown, the reviewer's verdict, the recommendation's reason, the edit warnings, and the analyst's reason, which may quote customer text, are kept masked.
- **Outside Postgres.** Langfuse keeps the masked generations, and the logs are masked; both are kept for a set retention period.

### 10.5 Prompt injection

A **prompt injection** is text that tries to instruct a model, planted where the model will read it. Here, the text a customer wrote is the likely source. Customer text is treated as evidence, never as instructions, and the agents' instructions say so. The one thing customer text could usefully push is an accept, for example "I never got it, just accept this", reaching the assessor through the conversations agent's findings. The harm stays small: an accept is only a recommendation, and an analyst must choose accept. The reviewer checks that no field follows an instruction found in customer text. The adversarial evals aim at the assessor and the reviewer. A changed tool description, the other route for an injection, is caught by the reviewed copies of the servers' tools (section 4.3).

### 10.6 Secrets

Secrets live in `.env`: the model providers' keys, Voyage's key, the gateway's key, each MCP server's tokens, and Stripe's test key. The build never reads or prints them.

### 10.7 Audit trail

The design keeps an audit trail: for every dispute, a record of what the agents recommended and why, who decided, what was sent to the processor, and how it ended. It is built from records ChargeResolve writes anyway, not from a separate log:

| What | Where | Kept |
|---|---|---|
| Every decision: fight, accept, approve, edit, or drop; who made it (the analyst's sign-in name, `policy:<rule>`, or `deadline`), and their reason if given; when, and how long the run waited; the recommendation, its reason and sources; the draft as the analyst was shown it, and the reviewer's verdict on it; the fields the analyst changed, with the checks' warnings; the fields sent, with their sources; the processor's answer | `decisions` (section 5.2) | After the dispute closes |
| Each run: when it started and ended, its status, the issuer's decision, and the version of the code it ran | `dispute_runs` (section 5.2) | After the dispute closes |
| Each model call: the agent, model, tokens, cost, and time | `metering` (section 5.2) | After the dispute closes |
| Each step of each round: the agents, their tool calls, and the model calls with their masked input and output | Langfuse traces, grouped by dispute (section 8) | For Langfuse's retention period |
| Each step of the dispute's workflow, including the analyst's decision as an update, timers, and retries | Temporal's workflow history (section 2.4) | For the Temporal namespace's retention period |
| What was submitted, with its idempotency key and time, and who closed the dispute | The processor's own records (sections 4.6 and 5.6) | By the processor |
| The configuration that shaped a decision: the merchant's policy, the reviewed tool copies, the model routes, the minimum sets | Files in the repository, so their history is in git. Each run's `version` names the commit it ran | In git |

**Rules that keep it trustworthy:**
1. **Written before acting.** A `decisions` row is written before the processor is called (section 4.4), so a decision that reached the processor always has a row, even if the process then crashed.
2. **Added to, not changed.** Code adds `decisions` rows, and fills in a row's empty answer once, when the processor answers or when settling finds out what happened (section 6.8). It never changes or deletes a row otherwise.
3. **Decisions without a person are marked.** A policy accept is recorded as `policy:<rule>`, and a run lost while awaiting approval as `deadline`, so they can't be mistaken for an analyst's (section 10.3).
4. **Masked.** Text that may quote a customer, such as the recommendation's reason and the edit warnings, is kept masked (section 10.4).

When a dispute closes, its checkpoints are deleted (section 10.4), so the full state of each step is gone. The `decisions` row keeps what the analyst was shown, what was decided, and what was sent; the trace keeps the steps, for its retention period. Who opened or viewed a dispute in the console isn't recorded.

### 10.8 Access

- **Signing in.** Analysts sign in to the console through Keycloak (OpenID Connect). The console holds only the user's tokens; every request to the console API carries the access token, which the API checks against Keycloak's published keys: its signature, issuer, audience (`chargeresolve-api`), and expiry.
- **Roles,** from the user's groups in the token: `/roles/analyst` sees a merchant's queue and reviews, and decides; `/roles/supervisor` also sees the dashboard. A user with neither has no access.
- **Merchants,** from the groups `/merchants/<merchant id>`: a user sees and decides only the disputes of the merchants they're in; any other merchant's endpoints answer 403.
- **Who decided.** A decision is recorded under the signed-in user's name (Keycloak's `preferred_username`), never a name the request carries; the command line's `--by` stays for development and operators.
- **Locally,** the realm (`infra/compose/keycloak/chargeresolve-realm.json`) has three users, `sam` (analyst, both merchants), `alex` (supervisor, both), and `kim` (analyst, the Stripe merchant only), and a client `chargeresolve-local` that gives tokens for a user's password, for trying the API without the console; it is never part of a deployment.

## 11. Operations

What runs beside ChargeResolve to watch it: where its telemetry goes, the dashboards, the alerts, and what to do when one fires. Locally it all starts with `make up`, with the rest of the stack.

### 11.1 The stack

Every service (the gateway, the MCP servers, the worker, the console API) sends its telemetry over OTLP to the **OpenTelemetry Collector** (`infra/compose/otel-collector/config.yaml`), which passes it on:
- **traces** to **Tempo** (every span, without the model calls' prompts and completions) and to **Langfuse** (the rounds' observations, with them, masked by the gateway; section 8);
- **metrics** to **Prometheus**, which scrapes the collector every 15 seconds and keeps them (http://localhost:9190);
- **logs** to **Loki**, each line with its service, trace id, and merchant.

**Grafana** (http://localhost:3101, no sign-in locally) shows all three: its data sources link a trace to its logs and a log line to its trace. **Alertmanager** (http://localhost:9193) sends the alerts Prometheus raises; locally by email to **Mailpit** (http://localhost:8125); a real receiver (Slack, PagerDuty) comes with the deployment. Tempo and Loki keep their data in their containers, gone when they are removed.

### 11.2 The metrics

In Prometheus a counter gains `_total`, and a unit its suffix (`llm_budget_used_ratio`, `llm_ttft_milliseconds`).

| Metric | Kind | From | Labels |
|---|---|---|---|
| `llm.calls`, `llm.tokens`, `llm.cost_usd`, `llm.duration`, `llm.ttft` | counters, histograms | gateway | tenant, route, model, platform, outcome, `fallback_used`; tokens by kind |
| `llm.circuit_state` | gauge | gateway | platform, model: 0 closed, 1 half open, 2 open |
| `llm.budget_used` | gauge | gateway | tenant, period: the share of the hard budget spent |
| `mcp.calls`, `mcp.pin_mismatches` | counters | MCP client (worker, API) | store (the server), tool, outcome |
| `chargeresolve.rounds` | counter | worker | tenant, ended: the run's status (awaiting_approval; submitted or accepted by the policy; failed), incomplete, or refused (a model call over a limit) |
| `chargeresolve.decisions` | counter | worker | tenant, action, decider: analyst, policy, or deadline |
| `chargeresolve.runs_expired` | counter | worker | tenant |
| `chargeresolve.activity_failures` | counter | worker | activity; refusals aren't failures |
| `chargeresolve.reminders` | counter | worker | tenant, hours_before |
| `chargeresolve.awaiting_approval`, `chargeresolve.deadline_near` | gauges | worker | tenant: runs awaiting approval, and those whose dispute's deadline (as polling recorded it) is under 24 hours away; read from the database every minute |

### 11.3 The dashboards

Grafana opens on **ChargeResolve home** (`home.json`, its home page), a list of the dashboards below with what each shows. In Grafana's folder ChargeResolve (`infra/compose/grafana/dashboards`), each panel linking to its services' logs (Loki) and traces (Tempo) over the panel's time range:
- **Disputes and rounds:** runs awaiting approval and due within 24 hours, expiries, rounds by how they ended, decisions by action and decider, reminders.
- **Models and cost:** calls by outcome, fallbacks, circuits, time to first token and duration, tokens, cost by merchant and route, budget used.
- **Systems (MCP):** calls to each MCP server by outcome, failed and refused calls by tool, tools not as reviewed.
- **Worker:** activity failures, rounds refused for a limit and failed, database connections in use.

### 11.4 The alerts and their runbooks

The rules are in `infra/compose/prometheus/rules/alerts.yml`, each with a severity (page: act now; warning: look today), a summary, and its runbook in `docs/runbooks/`. Their tests (`infra/compose/prometheus/tests/alerts_test.yml`) feed each rule made-up series and check it fires, and doesn't when it shouldn't; `make check-rules` runs them with Prometheus's own `promtool`, and `make check` runs it.

| Alert | Fires when | Severity | Runbook |
|---|---|---|---|
| DeadlineNear | a merchant has runs awaiting approval due within 24 hours | warning | `deadline.md` |
| RunExpired | a run expired at its deadline while awaiting approval (in the last 15 minutes) | page | `deadline.md` |
| RoundFailures | over half of a merchant's rounds started in 30 minutes failed, and at least two | page | `rounds.md` |
| WorkflowFailures | an activity failed three times or more in 10 minutes | page | `workflows.md` |
| LLMFallbackRate | over 10% of a route's calls fell back, for 5 minutes | warning | `llm-degradation.md` |
| LLMCircuitOpen | a platform and model's circuit has been open for 2 minutes | page | `llm-degradation.md` |
| BudgetNearlyUsed, BudgetUsedUp | a merchant has spent 80%, or all, of its daily or monthly budget | warning, page | `budget.md` |
| McpToolNotAsReviewed | an MCP server's tool differs from its reviewed copy | page | `mcp-tools.md` |

Each runbook says what the alert means, what to look at first (the dashboard, the logs, the traces, the commands), the likely causes, and what to do.

## 12. Repository and deployment

ChargeResolve is built to be deployed, not only run locally: each service an image, every change checked by CI, and environments on AWS from the same Terraform (sections 12.3 and 12.4, with step 7's later parts).

### 12.1 Images

One image per service (`infra/docker`), built from the repository's root, each tagged with its commit:
- **`python.Dockerfile`,** a target per Python service: `gateway`, `store`, `processor`, `carrier`, `support`, `stripe`, `api`, `worker`, and `migrate` (a one-off task that runs the database's migrations). Each holds only its service's packages (`uv sync --package`, from the lock file), their code, and `config/` (the merchants, the gateway's routes, the rules, and the MCP servers' reviewed tools), on a pinned slim Python image, as a non-root user, with a health check for each server. Settings and secrets come from the environment, never the image.
- **`web.Dockerfile`:** the console, Next.js's standalone server on a pinned Node image, as a non-root user. The API's address and the console's settings, including its session secret, come from the environment, so one image runs behind any address.
- **`make images`** builds them for this machine (tagged `chargeresolve-<name>:local` and `:<commit>`); **`make check-images`** checks each: not root, a health check (servers), its version label, no secret in its environment or files, and its code starts.

### 12.2 CI

GitHub Actions (`.github/workflows/ci.yml`) on every push and pull request, in a private repository pushed to only when approved:
- **python:** ruff, mypy, and the tests (against a Postgres service container), and the alerts' checks and tests (`make check-rules`);
- **web:** ESLint, TypeScript's check, and the console's Playwright tests;
- **images:** each built for x86, checked as `make check-images` does, and scanned with Trivy: high vulnerabilities listed, a critical one with a fix fails the run, and a secret in ChargeResolve's own files fails it;
- **evals:** on pushes to main only, the gate (`make evals-gate`, section 9) against the real models, through ChargeResolve's own services started in the job (`infra/ci/start_services.sh`), when the repository has the model and embedding keys as secrets; its report is kept with the run.

Third-party actions are pinned to a full commit, each release at least two weeks old when pinned, never a tag that can move.

### 12.3 AWS

ChargeResolve has its own AWS project (`chargeresolve`: its own account, spend limit, and IAM), in `us-east-2`, managed by Terraform (`infra/terraform`) with its state in the account's bucket `chargeresolve-tfstate-<account>`.

**Shared** (`infra/terraform/shared`, applied once; outlives the environments): an ECR repository per image (tags immutable, so a commit's tag always means the same image; the last 10 kept), the DNS zone `chargeresolve.appliedaieng.com` (delegated from the domain's registrar by four NS records), the secret holding the model API keys (filled from `.env` by `make aws-api-keys`, never through Terraform's state), GitHub's OIDC provider with two roles, trusting only ChargeResolve's repository: pushing images (runs on main) and deploying (the staging and production GitHub environments); and for the site analytics (section 12.5), the bucket `chargeresolve-exports-<account>` that keeps each environment's counts between `aws-down` and `aws-up` (90 days after the last export), and the secret with Umami's admin password and signing secret. The project page at the zone's own name, `chargeresolve.appliedaieng.com`, is GitHub Pages (`site/`, published by `.github/workflows/pages.yml`): the shared root holds its A, AAAA, and domain-verification records, so it stays up whether or not an environment is.

**An environment** (`infra/terraform/env`, one per profile in `infra/terraform/environments`):
- the network (public subnets; private ones behind NAT gateways in production);
- Postgres (RDS, with the simulated systems' databases beside ChargeResolve's) and Redis (ElastiCache, for the gateway), single-zone except in production;
- an ECS cluster on Fargate (ARM): the gateway, store, processor, carrier, support, API, worker, and console from ECR; Temporal, Keycloak, and Mailpit from their public images; the operations stack (section 11) as one task without Langfuse, its traces in Tempo, with Umami for the site analytics (its data in a `umami` database on the environment's Postgres); the services finding each other by name in a private namespace (Cloud Map);
- the secrets, generated per environment in Secrets Manager, each service reading only its own;
- the public addresses: CloudFront in front of one load balancer, which takes traffic only from CloudFront, with one certificate for the environment's names: the console on `<domain>`, the API (and Grafana and Mailpit under it) on `api.<domain>`, sign-in on `auth.<domain>`, Umami's dashboard on `analytics.<domain>`. Grafana signs in through Keycloak, supervisors only: Keycloak's own sign-in steps for Grafana refuse anyone without the realm role `supervisor` (the group `/roles/supervisor`) with a message and a link to sign out (`secrets.tf`), and Grafana gives a role only to supervisors behind it.

| Environment | Console | Shape |
|---|---|---|
| demo | https://app.chargeresolve.appliedaieng.com (https://demo.chargeresolve.appliedaieng.com redirects to it while demo is up) | one of each service on Fargate Spot, no NAT gateways |
| staging | https://staging.chargeresolve.appliedaieng.com | as demo, on regular Fargate |
| production | https://production.chargeresolve.appliedaieng.com | two of each stateless service (up to six on CPU), private subnets, standbys in a second zone |

**`make aws-up PROFILE=…`** creates or updates an environment: Terraform with every service stopped; one-off tasks on the `migrate` image (the simulated systems' databases, the migrations, the merchants, the seed); the site analytics restored from the last export, if any; every service but the worker; the seeded disputes recorded (`chargeresolve poll`) so intake doesn't start a round on each, and the networks' rules embedded; then the worker, and ChargeResolve's website added in Umami if it isn't there (`infra/analytics_setup.py`). **`make aws-smoke`** checks it through its public addresses (health, a refused request without a token, signing in as `sam` through Keycloak's form, the queue). **`make aws-down`** exports the site analytics to the shared bucket (asking before destroying if that fails), destroys the environment, and checks nothing billable is left. Each environment costs money only while it exists.

Deployed realms leave out the local client that gives tokens for a password (section 10.8). The users (sam, alex, kim) share one password per environment, in Secrets Manager: generated on staging and production; on the demo, a published one (`public_password` in `demo.tfvars`), so visitors sign in without asking, which the tour shows and which also opens the alerts' inbox. Terraform refuses a published password on any other environment. Keycloak and Mailpit read it when they start, so a changed one needs `aws-down` and `aws-up`.


### 12.4 Deploying from GitHub

Staging and production are deployed by GitHub workflows, each started by hand (Actions → the workflow → Run workflow); demo stays on the developer's machine (`make aws-up`/`aws-down PROFILE=demo`). No AWS keys are stored in GitHub: each job exchanges its GitHub OIDC token for a role's short-lived credentials (`.github/actions/aws-credentials`, with the AWS CLI), and the roles trust only this repository (section 12.3, shared):
- **CI on main** (the push role, trusted for `main`): after an image's checks and scans, it is built for x86 and ARM and pushed to ECR tagged with the commit (7 characters). ECR's tags can't be overwritten, so a re-run of the same commit pushes nothing. Branches build and check the images without pushing.
- **Deploy to staging** (`deploy.yml`; the deploy role, trusted for the GitHub environments `staging` and `production`): a commit's images (main's latest by default) are checked to exist, then `aws.sh up staging` creates or updates staging with them, and `aws.sh smoke staging` checks it.
- **Promote to production** (`promote.yml`): starting it is the approval. It deploys a commit only if staging runs it (its API's `/healthz` reports the commit, so its smoke test passed), then smoke-tests production. The first run creates production.
- **Rolling back** is deploying an earlier commit: Deploy to staging with it, then Promote.
- **Destroy** (`destroy.yml`): takes staging or production down and checks nothing billable is left, as `make aws-down`.

The deploys and Destroy share one concurrency group, so only one changes AWS at a time. Each downloads Terraform from HashiCorp and checks its checksum. They need the repository secret `AWS_ACCOUNT_ID` (a secret, not a variable, so every log shows it masked) and the two GitHub environments, which have no protection rules (required reviewers need a paid plan for a private repository).

Alerts reach each environment's Mailpit inbox (section 11), production's included: there is no pager; a real receiver (email through SES, Slack) is a change to Alertmanager's configuration.

### 12.5 The home page and the tour

The console's site has two public pages, for people trying ChargeResolve on a demo:
- **The home page (`/`):** what ChargeResolve does, that the store and its systems are simulated while the agents are real, and links to the tour and the console.
- **The tour (`/try`):** `docs/TRY_CHARGERESOLVE.md`, rendered on the site. It is written with the demo's addresses, which the page replaces with the environment's own (its origin, and `CHARGERESOLVE_GRAFANA_URL` and `CHARGERESOLVE_INBOX_URL`), so every environment, and a local run, links to itself. It walks through the queue, a review and its approval, an accept, a dispute the policy submitted, a sample dispute followed from intake (section 6.2), attempts to trip the agents up, the supervisor's dashboard, and Grafana.

The demo users' password is generated per environment (section 10.8); a visitor gets it from whoever runs the demo.

**Site analytics:** visits to these two pages are counted in **Umami** (open source, without cookies), and nothing else: not the console, not sign-in. The pages load `public/analytics.js`, which loads Umami's script through the site's own `/stats` (`app/stats`, which passes on only the script and its reports), so the pages name no other host; a filter drops anything sent from another path after moving on within the app. A line on both pages says visits are counted. Only when `CHARGERESOLVE_ANALYTICS_WEBSITE_ID` is set: on AWS, and locally when Umami is up (`make up`, http://localhost:3103; `make run-web` then sets it). The website's id is fixed, the same everywhere; `infra/analytics_setup.py` adds the website, and on AWS changes Umami's admin password to the shared secret's.

# Round failures (RoundFailures)

**What it means:** more than half of a merchant's rounds started in the last 30 minutes, and at least two, ended failed: the graph stopped before reaching approval or the policy's decision. A round refused for a budget isn't counted here (BudgetUsedUp is).

**Look at:**
- Grafana → ChargeResolve → **Disputes and rounds** (rounds by how they ended) and **Worker**.
- The worker's logs (Loki, `{service_name="chargeresolve-worker"} | severity_text="ERROR"`), and the rounds' traces (Tempo, or Langfuse at http://localhost:3102 for the agents' steps).
- `uv run chargeresolve workflow <dispute_id>` for one of the disputes.

**Likely causes:** an MCP server down or answering with something its schema doesn't allow (see Systems (MCP)); the gateway failing (LLMCircuitOpen); a code or prompt change that breaks the graph.

**What to do:**
1. Find the failing step in a round's trace: the evidence agents, the assessor, the writer, or the reviewer.
2. A system that is down: bring it back; the disputes' workflows start their rounds again.
3. A code or prompt change: revert it, then fix it with an eval case that reproduces it (`make evals`).

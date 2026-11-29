# Workflow failures (WorkflowFailures)

**What it means:** one of the worker's activities (`activity` label: poll, start_round, resume_round, settle, check, remind, forget) failed three times or more in 10 minutes. Temporal retries each failed attempt, so the disputes' workflows wait rather than fail, but nothing moves while it keeps failing. Refusals (a round or tool refused, a model call over a limit) are outcomes, not failures, and aren't counted.

**Look at:**
- Temporal's UI (http://localhost:8243): the workflows with a pending activity and its last error.
- The worker's logs (Loki, `{service_name="chargeresolve-worker"} | severity_text="ERROR"`) and the activity's trace (Tempo).
- Grafana → ChargeResolve → **Worker**: failures by activity, and the database connections in use.

**Likely causes:** the processor or another MCP server down; Postgres down or restarting; the gateway down; a bug in the activity.

**What to do:**
1. Read the activity's error in Temporal's UI.
2. A system that is down: bring it back; Temporal's retries carry on from there.
3. A bug: fix it and restart the worker; the pending activities run again on the new code.

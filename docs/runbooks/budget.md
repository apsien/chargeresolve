# Budget (BudgetNearlyUsed, BudgetUsedUp)

**What it means:** a merchant has spent 80% or more (warning) or all (page) of its daily or monthly hard budget for model calls (`config/merchants/<merchant>/gateway.yaml`, in US dollars per UTC day and calendar month). Once it's used up, the gateway refuses the merchant's calls: new rounds wait for the budget to clear (the next day at 00:01 UTC, or the next month), or until their dispute's deadline if that comes first.

**Look at:**
- Grafana → ChargeResolve → **Models and cost**: cost by merchant and route, tokens, and budget used.
- Langfuse (http://localhost:3102): the most expensive rounds and their calls.
- The `metering` table, for the exact spend.
- `uv run chargeresolve workflow <dispute_id>`: a waiting dispute says when it tries again.

**Likely causes:** more disputes than planned; a round stuck in a loop of tool calls (each dispute also has its own budget); a route moved to a more expensive model; the prompt cache not being hit; an eval run against the merchant's budget.

**What to do:**
1. If it's expected volume, agree a higher budget with the merchant and raise `hard_usd` (and `soft_usd`), then restart the gateway (it reads the file at start).
2. Watch the disputes near their deadline (DeadlineNear): a round waiting for the budget may need an analyst to decide quickly once it runs.
3. If it's a loop or a mistake, find the rounds in Langfuse and fix the cause.

# Deadlines (DeadlineNear, RunExpired)

**What it means:**
- DeadlineNear: a merchant has runs awaiting an analyst's approval whose dispute's evidence is due within 24 hours (the worker counts them every minute, from the deadlines polling recorded). If no one decides in time, nothing is submitted, and the dispute is lost by default.
- RunExpired: a run's deadline passed while it awaited approval: the worker expired it, and nothing was submitted for that round.

**Look at:**
- The console's queue (http://localhost:3100/console/<merchant>): the disputes awaiting a decision, soonest deadline first, red under 24 hours.
- Grafana → ChargeResolve → **Disputes and rounds**: runs awaiting approval, those due within 24 hours, expiries, reminders.
- `uv run chargeresolve workflow <dispute_id>`: what the dispute's workflow waits for, and its next reminder.

**Likely causes:** analysts away or the queue too long; reminders unnoticed (sent 72, 24, and 4 hours before the deadline); a round that reached approval late, after waiting out a budget.

**What to do:**
1. DeadlineNear: decide the runs in the console, starting with the soonest; drop one that shouldn't be fought (a later run can start while the dispute is open).
2. RunExpired: nothing can be submitted for that round. Check the dispute at the processor; if it reopens for a second round, its workflow starts a new run.
3. If it keeps happening, look at who works on the merchant's disputes (Keycloak's groups) and at the merchant's policy, which can decide more disputes without an analyst (`config/merchants/<merchant>/policy.yaml`).

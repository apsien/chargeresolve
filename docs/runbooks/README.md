# Runbooks

One per alert, or pair of alerts (DESIGN.md section 11; the rules are in `infra/compose/prometheus/rules/alerts.yml`). Each alert's `runbook_url` points here. Locally, alerts arrive by email in Mailpit (http://localhost:8125); the dashboards are in Grafana (http://localhost:3101, folder ChargeResolve); the alerts' state is in Prometheus (http://localhost:9190/alerts) and Alertmanager (http://localhost:9193).

| Alert | Severity | Runbook |
|---|---|---|
| DeadlineNear, RunExpired | warning, page | [deadline.md](deadline.md) |
| RoundFailures | page | [rounds.md](rounds.md) |
| WorkflowFailures | page | [workflows.md](workflows.md) |
| LLMFallbackRate, LLMCircuitOpen | warning, page | [llm-degradation.md](llm-degradation.md) |
| BudgetNearlyUsed, BudgetUsedUp | warning, page | [budget.md](budget.md) |
| McpToolNotAsReviewed | page | [mcp-tools.md](mcp-tools.md) |

Page: someone acts now. Warning: someone looks the same day.

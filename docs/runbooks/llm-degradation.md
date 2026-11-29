# Model degradation (LLMFallbackRate, LLMCircuitOpen)

**What it means:**
- LLMFallbackRate: more than 10% of a route's calls used a fallback model for 5 minutes: the primary fails or times out.
- LLMCircuitOpen: the gateway stopped calling a platform and model for 2 minutes or more (`platform`, `model` labels) after repeated failures; it probes it again every 30 seconds.

Calls still succeed on the fallbacks, but slower or with another model; if every target fails, the round fails (RoundFailures).

**Look at:**
- Grafana → ChargeResolve → **Models and cost**: calls by outcome, fallbacks by route, circuit states, duration and time to first token.
- The gateway's logs (Loki, `{service_name="chargeresolve-gateway"}`): the platform's errors (overloaded, rate limited, timeouts, authentication).
- The platform's status page.

**Likely causes:** the platform overloaded or down; the account's rate limits; an expired or wrong API key; a model retired or renamed in `config/gateway/routes.yaml`; timeouts too short for a route.

**What to do:**
1. If the platform is down, wait: the fallbacks carry the calls, and the circuit closes when a probe succeeds.
2. If it's the key or a model name, fix it and restart the gateway.
3. If one route keeps falling back, consider making the fallback its primary for a while (`config/gateway/routes.yaml`, or the merchant's `gateway.yaml`).

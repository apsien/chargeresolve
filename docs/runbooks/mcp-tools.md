# An MCP tool isn't as reviewed (McpToolNotAsReviewed)

**What it means:** an MCP server ChargeResolve calls (the store, processor, carrier, support, or Stripe bridge; the `store` label) lists a tool that differs from its reviewed copy in `config/mcp/<server>.json`: its description, schemas, or annotations changed, it's new, or it's missing. ChargeResolve never calls that tool: the agents' calls to it fail as if the server were down, so rounds that need it may fail or come out incomplete.

**Look at:**
- The worker's and the API's logs (Loki, `{service_name="chargeresolve-worker"} |= "isn't as reviewed"`): which tool, and what changed.
- `make mcp-pin SERVER=<server>` (with the server reachable): the differences, line by line.
- Grafana → ChargeResolve → **Systems (MCP)**.

**Likely causes:** the server deployed a new version; a server, or something between it and ChargeResolve, changing what the model would read (the reason for the check).

**What to do:**
1. Read the differences. A description is what the model reads, and the schemas what it may send and gets back: a change that tells the model to do something, asks for more data, or returns more personal data is not accepted.
2. If the change is expected and harmless, `make mcp-pin SERVER=<server> WRITE=1`, review the diff in git, and deploy it; until then the tool stays unused.
3. If not, ask the server's owner about the change; meanwhile rounds needing the tool run without it.

#!/usr/bin/env bash
# Starts ChargeResolve's services for the evals in CI (.github/workflows/ci.yml), as they run
# locally: the simulated systems' databases, the migrations and the seed, the gateway and the
# MCP servers on their usual ports, and the networks' rules embedded for retrieval. Postgres
# (5442) and Redis (6389) are the job's service containers. Tokens and the gateway's key are
# made up for the run, and kept in $GITHUB_ENV for the later steps; the API keys come from
# the repository's secrets, in the job's environment.
set -euo pipefail

token() { python3 -c "import secrets; print(secrets.token_urlsafe(24))"; }
# Masked in the log, exported for this script's steps, and written to $GITHUB_ENV for the
# job's later ones (a file of NAME=value lines, read as they are: the JSON keeps its quotes).
setenv() {
  echo "::add-mask::$2"  # hidden in the job's log, as a secret would be
  export "$1=$2"
  echo "$1=$2" >> "$GITHUB_ENV"
}
setenv GATEWAY_API_KEY "$(token)"
# The store's tokens are by store (merchant.yaml's `store`), the others' by merchant.
setenv STORE_MCP_TOKENS "{\"outdoor\":\"$(token)\"}"
for server in PROCESSOR CARRIER SUPPORT; do
  setenv "${server}_MCP_TOKENS" "{\"larkfield-outdoor\":\"$(token)\"}"
done

for db in store processor carrier support; do
  PGPASSWORD=chargeresolve psql -h localhost -p 5442 -U chargeresolve -d chargeresolve \
    -qc "CREATE DATABASE $db" 2>/dev/null || true
done

make seed

mkdir -p "$RUNNER_TEMP/logs"
start() {  # name, module, port
  nohup uv run uvicorn "$2:app" --port "$3" > "$RUNNER_TEMP/logs/$1.log" 2>&1 &
}
start gateway chargeresolve_gateway.main 8101
start store chargeresolve_store.main 8102
start processor chargeresolve_processor.main 8103
start carrier chargeresolve_carrier.main 8104
start support chargeresolve_support.main 8105

for port in 8101 8102 8103 8104 8105; do
  for _ in $(seq 1 60); do
    curl -sf "http://localhost:$port/healthz" > /dev/null && break
    sleep 1
  done
  curl -sf "http://localhost:$port/healthz" > /dev/null || {
    echo "The service on port $port didn't start:"; tail -n 30 "$RUNNER_TEMP"/logs/*.log; exit 1;
  }
done

make rules

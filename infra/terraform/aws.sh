#!/usr/bin/env bash
# Creates, checks, and destroys ChargeResolve's environments on AWS (make aws-*; DESIGN.md
# section 12.3). Locally it uses the AWS CLI profile `aws login` signed in
# (CHARGERESOLVE_AWS_PROFILE, default chargeresolve; never an AWS_PROFILE already in the
# shell), which Terraform reads too; in GitHub Actions, the credentials the
# job was given.
#
#   aws.sh shared                 the image repositories, API-keys secret, GitHub's roles, DNS zone, the site
#                                 analytics' secret and exports; once per account
#   aws.sh api-keys               copy the model API keys from .env into the shared secret
#   aws.sh push                   build the images for ARM and push them to ECR, tagged with the commit
#   aws.sh up <profile>           create or update an environment: databases, migrations, seed, the site
#                                 analytics restored, services, rules, and the disputes to try
#   aws.sh smoke <profile>        check it works (infra/smoke_test.py)
#   aws.sh open <profile> [scenario] [due-in]
#                                 open a dispute on its simulated processor, as make open-dispute locally
#   aws.sh status <profile>       its addresses and services
#   aws.sh version <profile>      the commit it runs (its API's /healthz), or nothing
#   aws.sh down <profile>         export the site analytics, destroy it, then check nothing billable is left
#
# AUTO_APPROVE=1 applies and destroys without Terraform's prompt.
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true ]]; then
  # Credentials exported into the shell would win over the profile, and expire. An
  # An AWS_PROFILE already in the shell is never used: only
  # CHARGERESOLVE_AWS_PROFILE, default chargeresolve.
  unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_CREDENTIAL_EXPIRATION
  export AWS_PROFILE="${CHARGERESOLVE_AWS_PROFILE:-chargeresolve}"
fi
export AWS_REGION="${AWS_REGION:-us-east-2}"
# The AWS CLI prints straight to the terminal, never through a pager (less).
export AWS_PAGER=""
cd "$(dirname "$0")"

account="$(aws sts get-caller-identity --query Account --output text)"
bucket="chargeresolve-tfstate-${account}"
echo "AWS account $account (${AWS_PROFILE:-GitHub Actions credentials}), $AWS_REGION" >&2
# The images' tag: IMAGE_TAG, or the commit plus a hash of uncommitted changes if there are any
# (ECR's tags can't be overwritten, and a commit's tag must mean that commit's code).
tag="${IMAGE_TAG:-$(git rev-parse --short HEAD)}"
if [[ -z "${IMAGE_TAG:-}" ]] && ! git diff --quiet HEAD; then
  tag="$tag-dirty-$(git diff HEAD | shasum | cut -c1-7)"
fi
approve=()
[[ "${AUTO_APPROVE:-}" == 1 ]] && approve=(-auto-approve)

init() { # <dir> <state key>
  terraform -chdir="$1" init -input=false -reconfigure \
    -backend-config="bucket=$bucket" -backend-config="key=$2" \
    -backend-config="region=$AWS_REGION" >/dev/null
}

env_vars() { # <profile>
  echo -var-file="../environments/$1.tfvars" -var="image_tag=$tag"
}

output() { # <profile> <name>
  terraform -chdir=env output -json "$2"
}

# The network one-off tasks run in, as `aws ecs run-task` takes it.
task_network() { # <profile>
  output "$1" task_network | python3 -c '
import json, sys
n = json.load(sys.stdin)
print(json.dumps({"awsvpcConfiguration": {"subnets": n["subnets"], "securityGroups": n["security_groups"], "assignPublicIp": n["assign_public_ip"]}}))'
}

# Runs a one-off task with the migrate image's task definition and another command; fails with
# the task's last log lines if it doesn't exit 0.
run_task() { # <profile> <description> <command...>
  local profile=$1 description=$2
  shift 2
  local cluster network taskdef command arn code
  cluster="$(output "$profile" cluster | tr -d '"')"
  taskdef="$(output "$profile" task_definitions | python3 -c "import json,sys; print(json.load(sys.stdin)['migrate'])")"
  network="$(task_network "$profile")"
  command="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@")"
  echo "$description..."
  arn="$(aws ecs run-task --cluster "$cluster" --task-definition "$taskdef" --launch-type FARGATE \
    --network-configuration "$network" \
    --overrides "{\"containerOverrides\": [{\"name\": \"migrate\", \"command\": $command}]}" \
    --query 'tasks[0].taskArn' --output text)"
  aws ecs wait tasks-stopped --cluster "$cluster" --tasks "$arn"
  code="$(aws ecs describe-tasks --cluster "$cluster" --tasks "$arn" \
    --query 'tasks[0].containers[0].exitCode' --output text)"
  if [[ "$code" != 0 ]]; then
    echo "$description failed (exit $code). Last log lines:"
    aws logs tail "/chargeresolve/$profile/migrate" --since 15m --format short | tail -20
    exit 1
  fi
}

# Runs the site analytics' export or restore (env/analytics.tf); returns 1, with the task's
# last log lines, unless each of its containers exited 0. Returns rather than exits, so
# make aws-down can ask what to do.
run_analytics_task() { # <profile> <export|restore> <description>
  local profile=$1 name=$2 description=$3
  local cluster network taskdef arn codes
  echo "$description..."
  cluster="$(output "$profile" cluster | tr -d '"')" || return 1
  taskdef="$(output "$profile" analytics_tasks | python3 -c "import json,sys; print(json.load(sys.stdin)['$name'])")" || return 1
  network="$(task_network "$profile")" || return 1
  arn="$(aws ecs run-task --cluster "$cluster" --task-definition "$taskdef" --launch-type FARGATE \
    --network-configuration "$network" --query 'tasks[0].taskArn' --output text)" || return 1
  aws ecs wait tasks-stopped --cluster "$cluster" --tasks "$arn" || return 1
  codes="$(aws ecs describe-tasks --cluster "$cluster" --tasks "$arn" \
    --query 'tasks[0].containers[].exitCode' --output text)" || return 1
  if [[ -n "$(tr -s ' \t' '\n\n' <<<"$codes" | grep -vx 0)" ]]; then
    echo "$description failed (exit codes: $codes). Last log lines:"
    aws logs tail "/chargeresolve/$profile/analytics" --since 15m --format short | tail -20
    return 1
  fi
  # What it did: exported, restored, or created the database empty.
  aws logs tail "/chargeresolve/$profile/analytics" --since 5m --format short |
    grep -E 'Exported|Restored|No export|Created|nothing to restore' | tail -2 || true
}

# Umami's admin password and ChargeResolve's website in it (infra/analytics_setup.py), through
# its public address; the password comes from the shared secret, never printed.
analytics_setup() { # <profile>
  local secret urls website_id
  secret="$(aws secretsmanager get-secret-value --secret-id chargeresolve/shared/analytics --query SecretString --output text)"
  # Terraform's outputs first: they're read from here (env/), not the repository's root.
  urls="$(output "$1" urls)"
  website_id="$(output "$1" analytics_website_id | tr -d '"')"
  (
    cd ../..
    UMAMI_ADMIN_PASSWORD="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["admin_password"])' "$secret")" \
      uv run python infra/analytics_setup.py \
      "$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["analytics"])' "$urls")" \
      "$website_id" \
      "$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["web"])' "$urls")"
  )
}

wait_stable() { # <profile>
  local cluster services
  cluster="$(output "$1" cluster | tr -d '"')"
  services="$(output "$1" services | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)))')"
  echo "Waiting for the services to be running and healthy..."
  # ECS takes at most 10 services a call.
  # shellcheck disable=SC2086
  xargs -n 10 <<<"$services" | while read -r batch; do
    aws ecs wait services-stable --cluster "$cluster" --services $batch
  done
  # Stable counts a task still in its health check grace (Keycloak takes up to 90 s to start),
  # so also wait until the load balancer has every target healthy.
  for group in $(output "$1" target_groups | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)))'); do
    aws elbv2 wait target-in-service --target-group-arn "$group"
  done
}

status() { # <profile>
  local cluster
  cluster="$(output "$1" cluster | tr -d '"')"
  output "$1" urls | python3 -c '
import json, sys
for name, url in json.load(sys.stdin).items():
    print(f"  {name:9} {url}")'
  echo "  grafana   $(output "$1" urls | python3 -c 'import json,sys; print(json.load(sys.stdin)["api"])')/grafana"
  echo "  inbox     $(output "$1" urls | python3 -c 'import json,sys; print(json.load(sys.stdin)["api"])')/mailpit"
  # ECS takes at most 10 services a call.
  output "$1" services | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)))' |
    xargs -n 10 | while read -r batch; do
      # shellcheck disable=SC2086
      aws ecs describe-services --cluster "$cluster" --services $batch \
        --query 'services[].[serviceName, runningCount, desiredCount]' --output text
    done | awk '{printf "  %-13s %s of %s running\n", $1, $2, $3}'
  echo "Demo users' password: aws secretsmanager get-secret-value --profile ${AWS_PROFILE:-chargeresolve} --region $AWS_REGION --secret-id chargeresolve/$1/demo-users --query SecretString --output text"
  echo "Mailpit's (user mailpit): aws secretsmanager get-secret-value --profile ${AWS_PROFILE:-chargeresolve} --region $AWS_REGION --secret-id chargeresolve/$1/mailpit --query SecretString --output text"
  echo "Umami's (user admin): aws secretsmanager get-secret-value --profile ${AWS_PROFILE:-chargeresolve} --region $AWS_REGION --secret-id chargeresolve/shared/analytics --query SecretString --output text"
}

case "${1:-}" in
  shared)
    init shared shared.tfstate
    terraform -chdir=shared apply -input=false -var="region=$AWS_REGION" ${approve[@]+"${approve[@]}"}
    ;;
  api-keys)
    (cd ../.. && uv run python infra/terraform/put_api_keys.py)
    ;;
  push)
    aws ecr get-login-password | docker login --username AWS --password-stdin \
      "$account.dkr.ecr.$AWS_REGION.amazonaws.com" >/dev/null
    registry="$account.dkr.ecr.$AWS_REGION.amazonaws.com"
    cd ../..
    for image in gateway store processor carrier support api worker migrate; do
      docker buildx build --platform linux/arm64 -f infra/docker/python.Dockerfile --target "$image" \
        --build-arg VERSION="$tag" -t "$registry/chargeresolve-$image:$tag" --push -q .
    done
    docker buildx build --platform linux/arm64 -f infra/docker/web.Dockerfile --target web \
      --build-arg VERSION="$tag" -t "$registry/chargeresolve-web:$tag" --push -q .
    docker buildx build --platform linux/arm64 -f infra/docker/observability.Dockerfile \
      --build-arg VERSION="$tag" -t "$registry/chargeresolve-observability:$tag" --push -q .
    echo "Pushed the ten images, tagged $tag"
    ;;
  up)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    # shellcheck disable=SC2046
    terraform -chdir=env apply -input=false $(env_vars "$profile") -var=running=false ${approve[@]+"${approve[@]}"}
    run_task "$profile" "Creating the simulated systems' databases" python -m chargeresolve_db.databases
    run_task "$profile" "Migrating the database" alembic -c libs/db/alembic.ini upgrade head
    run_task "$profile" "Loading the merchants" python -m chargeresolve_db.merchants
    run_task "$profile" "Seeding the simulated systems" python -m chargeresolve_processor.seed
    # Before Umami starts (in the observability task), so it starts on the kept counts.
    run_analytics_task "$profile" restore "Restoring the site analytics" || exit 1
    # Everything but the worker, so the seeded disputes are recorded before intake runs: it
    # would otherwise start a round on each.
    # shellcheck disable=SC2046
    terraform -chdir=env apply -input=false $(env_vars "$profile") -var=worker_running=false -auto-approve >/dev/null
    wait_stable "$profile"
    run_task "$profile" "Recording the seeded disputes" chargeresolve poll
    run_task "$profile" "Embedding the networks' rules" python -m chargeresolve_agents.retrieval
    # shellcheck disable=SC2046
    terraform -chdir=env apply -input=false $(env_vars "$profile") -auto-approve >/dev/null
    wait_stable "$profile"
    analytics_setup "$profile"
    # Five disputes for visitors to try (/try), one per reason code: intake starts their
    # rounds within two minutes (model calls, about $0.25). Not again while they still wait.
    run_task "$profile" "Opening the disputes to try" python -m chargeresolve_processor.open --to-try
    echo "Environment $profile is up:"
    status "$profile"
    ;;
  smoke)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    (cd ../.. && uv run python infra/smoke_test.py "$profile" "$(terraform -chdir=infra/terraform/env output -json urls)")
    ;;
  open)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    args=(python -m chargeresolve_processor.open --scenario "${3:-same_card_history}")
    [[ -n "${4:-}" ]] && args+=(--due-in "$4")
    run_task "$profile" "Opening a dispute" "${args[@]}"
    aws logs tail "/chargeresolve/$profile/migrate" --since 5m --format short | grep -E 'Opened' | tail -1
    ;;
  version)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    api="$(output "$profile" urls 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["api"])' 2>/dev/null || true)"
    [[ -n "$api" ]] && curl -sf "$api/healthz" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])' || true
    ;;
  status)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    if [[ "$(terraform -chdir=env output -json)" == "{}" ]]; then
      echo "Environment $profile isn't deployed (make aws-up PROFILE=$profile)."
      exit 0
    fi
    status "$profile"
    ;;
  down)
    profile="${2:?profile: demo, staging, or production}"
    init env "env/$profile.tfstate"
    # The site analytics' counts are kept (env/analytics.tf); if they can't be, ask first.
    if [[ "$(terraform -chdir=env output -json)" != "{}" ]] &&
      ! run_analytics_task "$profile" export "Exporting the site analytics"; then
      if [[ "${AUTO_APPROVE:-}" == 1 ]]; then
        echo "Not destroying $profile: the site analytics' export failed (above)."
        exit 1
      fi
      read -r -p "The site analytics' export failed. Destroy $profile anyway, losing its counts since the last export? Only 'yes' destroys: " answer
      if [[ "$answer" != yes ]]; then
        echo "Not destroyed."
        exit 1
      fi
    fi
    # shellcheck disable=SC2046
    terraform -chdir=env destroy -input=false $(env_vars "$profile") ${approve[@]+"${approve[@]}"}
    # What costs money, checked directly (AWS's tag listing lags behind deletions, and deleted
    # ECS clusters, services, and task definitions stay listed as inactive, which is free).
    name="chargeresolve-$profile"
    left="$(
      aws rds describe-db-instances --query "DBInstances[?DBInstanceIdentifier=='$name'].DBInstanceArn" --output text
      aws elasticache describe-replication-groups --query "ReplicationGroups[?ReplicationGroupId=='$name'].ARN" --output text
      aws elbv2 describe-load-balancers --query "LoadBalancers[?LoadBalancerName=='$name'].LoadBalancerArn" --output text
      aws cloudfront list-distributions --query "DistributionList.Items[?starts_with(Comment, '$name ')].ARN" --output text
      aws ec2 describe-vpcs --filters "Name=tag:Name,Values=$name" --query 'Vpcs[].VpcId' --output text
      aws ec2 describe-addresses --filters "Name=tag:Environment,Values=$profile" --query 'Addresses[].PublicIp' --output text
    )"
    left="$(tr '\t' '\n' <<<"$left" | grep -v '^None$' | grep . || true)"
    if [[ -n "$left" ]]; then
      echo "Still there for $profile:"
      echo "$left"
    else
      echo "Nothing billable is left for $profile (the database, Redis, load balancer, CloudFront, network)."
    fi
    ;;
  *)
    sed -n '2,17p' "$0"
    exit 1
    ;;
esac

# The services on ECS (DESIGN.md section 12.3): ChargeResolve's images from ECR, and Temporal,
# Keycloak, and Mailpit from their public images (the operations stack: observability.tf).
# Settings come from the environment and secrets, as locally (.env); each service finds the
# others by name in the private namespace, on its local port.

data "aws_ecr_repository" "image" {
  for_each = toset([
    "gateway", "store", "processor", "carrier", "support", "api", "worker", "migrate", "web",
    "observability",
  ])
  name = "chargeresolve-${each.key}"
}

locals {
  image = { for name, repo in data.aws_ecr_repository.image : name => "${repo.repository_url}:${var.image_tag}" }
  host = {
    for name in ["gateway", "store", "processor", "carrier", "support", "temporal", "mailpit", "observability"] :
    name => "${name}.${local.namespace}"
  }
  urls = module.ingress.urls

  # What every ChargeResolve service shares: logs as JSON lines for CloudWatch, and traces,
  # metrics, and logs to the operations task's collector, as locally.
  common_env = {
    CHARGERESOLVE_LOG_FORMAT    = "json"
    OTEL_EXPORTER_OTLP_ENDPOINT = "http://${local.host.observability}:4318"
  }

  # The API, the worker, and the one-off tasks reach the gateway, the MCP servers, and
  # Temporal, with the MCP servers' tokens (chargeresolve_agents.settings,
  # chargeresolve_adapters.settings).
  app_env = merge(local.common_env, {
    GATEWAY_URL      = "http://${local.host.gateway}:8101"
    STORE_URL        = "http://${local.host.store}:8102"
    PROCESSOR_URL    = "http://${local.host.processor}:8103"
    CARRIER_URL      = "http://${local.host.carrier}:8104"
    SUPPORT_URL      = "http://${local.host.support}:8105"
    TEMPORAL_ADDRESS = "${local.host.temporal}:7233"
    CONSOLE_ISSUER   = "${local.urls.auth}/realms/chargeresolve"
    MERCHANT         = var.merchant
  })
  app_secrets = {
    DATABASE_URL         = "${local.secret_ref.db}:chargeresolve_url::"
    GATEWAY_API_KEY      = "${local.secret_ref["gateway-key"]}:value::"
    STORE_MCP_TOKENS     = "${local.secret_ref.mcp}:store::"
    PROCESSOR_MCP_TOKENS = "${local.secret_ref.mcp}:processor::"
    CARRIER_MCP_TOKENS   = "${local.secret_ref.mcp}:carrier::"
    SUPPORT_MCP_TOKENS   = "${local.secret_ref.mcp}:support::"
  }
  app_secret_arns = [local.secret_ref.db, local.secret_ref["gateway-key"], local.secret_ref.mcp]

  service_defaults = {
    environment_name               = var.environment
    cluster_arn                    = aws_ecs_cluster.this.arn
    cpu_architecture               = var.cpu_architecture
    subnet_ids                     = module.network.service_subnet_ids
    security_group_ids             = [aws_security_group.services.id]
    assign_public_ip               = module.network.services_need_public_ip
    fargate_spot                   = var.fargate_spot
    service_discovery_namespace_id = aws_service_discovery_private_dns_namespace.this.id
    log_retention_days             = var.log_retention_days
  }
}

module "api" {
  source             = "../modules/ecs-service"
  name               = "api"
  image              = local.image.api
  cpu                = var.sizes.api.cpu
  memory             = var.sizes.api.memory
  port               = 8107
  desired_count      = var.running ? var.replicas : 0
  max_count          = var.max_replicas
  target_group_arn   = module.ingress.target_group_arns.api
  environment        = local.app_env
  secrets            = local.app_secrets
  secret_arns        = local.app_secret_arns
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "worker" {
  source             = "../modules/ecs-service"
  name               = "worker"
  image              = local.image.worker
  cpu                = var.sizes.worker.cpu
  memory             = var.sizes.worker.memory
  desired_count      = var.running && var.worker_running ? 1 : 0
  environment        = local.app_env
  secrets            = local.app_secrets
  secret_arns        = local.app_secret_arns
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# The one-off tasks (make aws-up): the migrations, the merchants, the simulated systems'
# databases and seed, and the networks' rules; never a running service.
module "migrate" {
  source        = "../modules/ecs-service"
  name          = "migrate"
  image         = local.image.migrate
  cpu           = 512
  memory        = 1024
  desired_count = 0
  environment   = local.app_env
  # And the simulated systems' databases, which the processor's seed writes to.
  secrets = merge(local.app_secrets, {
    STORE_DATABASE_URL     = "${local.secret_ref.db}:store_url::"
    PROCESSOR_DATABASE_URL = "${local.secret_ref.db}:processor_url::"
    CARRIER_DATABASE_URL   = "${local.secret_ref.db}:carrier_url::"
    SUPPORT_DATABASE_URL   = "${local.secret_ref.db}:support_url::"
  })
  secret_arns        = local.app_secret_arns
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "gateway" {
  source        = "../modules/ecs-service"
  name          = "gateway"
  image         = local.image.gateway
  cpu           = var.sizes.gateway.cpu
  memory        = var.sizes.gateway.memory
  port          = 8101
  desired_count = var.running ? var.replicas : 0
  max_count     = var.max_replicas
  environment = merge(local.common_env, {
    REDIS_URL = "rediss://${aws_elasticache_replication_group.this.primary_endpoint_address}:6379/0"
  }, var.bedrock_region != "" ? { BEDROCK_REGION = var.bedrock_region } : {})
  secrets = {
    DATABASE_URL      = "${local.secret_ref.db}:chargeresolve_url::"
    GATEWAY_API_KEY   = "${local.secret_ref["gateway-key"]}:value::"
    ANTHROPIC_API_KEY = "${local.secret_ref["api-keys"]}:anthropic_api_key::"
    VOYAGE_API_KEY    = "${local.secret_ref["api-keys"]}:voyage_api_key::"
  }
  secret_arns = [local.secret_ref.db, local.secret_ref["gateway-key"], local.secret_ref["api-keys"]]
  # The only service with AWS permissions for its code: calling Claude on Bedrock.
  task_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      Resource = [
        "arn:aws:bedrock:*::foundation-model/anthropic.*",
        "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/global.anthropic.*",
      ]
    }]
  })
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "store" {
  source        = "../modules/ecs-service"
  name          = "store"
  image         = local.image.store
  cpu           = var.sizes.store.cpu
  memory        = var.sizes.store.memory
  port          = 8102
  desired_count = var.running ? 1 : 0
  environment   = merge(local.common_env, {})
  secrets = {
    STORE_DATABASE_URL = "${local.secret_ref.db}:store_url::"
    STORE_MCP_TOKENS   = "${local.secret_ref.mcp}:store::"
  }
  secret_arns        = [local.secret_ref.db, local.secret_ref.mcp]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "processor" {
  source        = "../modules/ecs-service"
  name          = "processor"
  image         = local.image.processor
  cpu           = var.sizes.processor.cpu
  memory        = var.sizes.processor.memory
  port          = 8103
  desired_count = var.running ? 1 : 0
  environment   = merge(local.common_env, {})
  secrets = {
    PROCESSOR_DATABASE_URL = "${local.secret_ref.db}:processor_url::"
    PROCESSOR_MCP_TOKENS   = "${local.secret_ref.mcp}:processor::"
  }
  secret_arns        = [local.secret_ref.db, local.secret_ref.mcp]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "carrier" {
  source        = "../modules/ecs-service"
  name          = "carrier"
  image         = local.image.carrier
  cpu           = var.sizes.carrier.cpu
  memory        = var.sizes.carrier.memory
  port          = 8104
  desired_count = var.running ? 1 : 0
  environment   = merge(local.common_env, {})
  secrets = {
    CARRIER_DATABASE_URL = "${local.secret_ref.db}:carrier_url::"
    CARRIER_MCP_TOKENS   = "${local.secret_ref.mcp}:carrier::"
  }
  secret_arns        = [local.secret_ref.db, local.secret_ref.mcp]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "support" {
  source        = "../modules/ecs-service"
  name          = "support"
  image         = local.image.support
  cpu           = var.sizes.support.cpu
  memory        = var.sizes.support.memory
  port          = 8105
  desired_count = var.running ? 1 : 0
  environment   = merge(local.common_env, {})
  secrets = {
    SUPPORT_DATABASE_URL = "${local.secret_ref.db}:support_url::"
    SUPPORT_MCP_TOKENS   = "${local.secret_ref.mcp}:support::"
  }
  secret_arns        = [local.secret_ref.db, local.secret_ref.mcp]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "web" {
  source           = "../modules/ecs-service"
  name             = "web"
  image            = local.image.web
  cpu              = var.sizes.web.cpu
  memory           = var.sizes.web.memory
  port             = 3100
  desired_count    = var.running ? var.replicas : 0
  target_group_arn = module.ingress.target_group_arns.web
  environment = merge(
    {
      CHARGERESOLVE_API_URL = "http://api.${local.namespace}:8107"
      # The tour's links (/try): Grafana and the alerts' inbox, at the API's public address.
      CHARGERESOLVE_GRAFANA_URL = "${local.urls.api}/grafana/"
      CHARGERESOLVE_INBOX_URL   = "${local.urls.api}/mailpit/"
      # Site analytics: the home page's and the tour's visits, to Umami in the observability task.
      CHARGERESOLVE_ANALYTICS_WEBSITE_ID = local.analytics_website_id
      CHARGERESOLVE_ANALYTICS_URL        = "http://${local.host.observability}:${local.umami_port}"
      CONSOLE_OIDC_ISSUER                = "${local.urls.auth}/realms/chargeresolve"
      CONSOLE_OIDC_CLIENT_ID             = "chargeresolve-console"
    },
    # The demo's published password, shown on the tour.
    var.public_password != "" ? { CHARGERESOLVE_PUBLIC_PASSWORD = var.public_password } : {},
  )
  secrets = {
    CONSOLE_SESSION_SECRET     = "${local.secret_ref.console}:session_secret::"
    CONSOLE_OIDC_CLIENT_SECRET = "${local.secret_ref.console}:client_secret::"
  }
  secret_arns        = [local.secret_ref.console]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# Temporal's server with its schema set up on the RDS instance (it shares the database
# server and its backups), over TLS.
module "temporal" {
  source        = "../modules/ecs-service"
  name          = "temporal"
  image         = "temporalio/auto-setup:1.27.2"
  cpu           = var.sizes.temporal.cpu
  memory        = var.sizes.temporal.memory
  port          = 7233
  desired_count = var.running ? 1 : 0
  environment = {
    DB                                     = "postgres12"
    DB_PORT                                = "5432"
    POSTGRES_USER                          = "chargeresolve"
    POSTGRES_SEEDS                         = local.db_host
    POSTGRES_TLS_ENABLED                   = "true"
    POSTGRES_TLS_DISABLE_HOST_VERIFICATION = "true"
    SQL_TLS_ENABLED                        = "true"
    # Fewer connections than its defaults (20 per store, kept open while idle), which with
    # ChargeResolve's services took a db.t4g.micro (about 80) to its limit.
    SQL_MAX_CONNS          = "10"
    SQL_MAX_IDLE_CONNS     = "2"
    SQL_VIS_MAX_CONNS      = "5"
    SQL_VIS_MAX_IDLE_CONNS = "1"
  }
  secrets            = { POSTGRES_PWD = "${local.secret_ref.db}:password::" }
  secret_arns        = [local.secret_ref.db]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# The console's sign-in: the local realm with this environment's addresses and passwords
# (secrets.tf), imported at each start; served on the sign-in address, its admin console not.
module "keycloak" {
  source           = "../modules/ecs-service"
  name             = "keycloak"
  image            = "quay.io/keycloak/keycloak:26.0"
  cpu              = var.sizes.keycloak.cpu
  memory           = var.sizes.keycloak.memory
  port             = 8080
  desired_count    = var.running ? 1 : 0
  target_group_arn = module.ingress.target_group_arns.keycloak
  # Keycloak takes about a minute to start on half a vCPU (the realm import included).
  health_check_grace_seconds = 180
  entry_point                = ["/bin/bash", "-c"]
  command = [join(" && ", [
    "mkdir -p /opt/keycloak/data/import",
    "printf '%s' \"$CHARGERESOLVE_REALM\" > /opt/keycloak/data/import/chargeresolve-realm.json",
    "exec /opt/keycloak/bin/kc.sh start-dev --import-realm",
  ])]
  environment = {
    KC_HOSTNAME                 = local.urls.auth
    KC_HTTP_ENABLED             = "true"
    KC_PROXY_HEADERS            = "xforwarded"
    KC_BOOTSTRAP_ADMIN_USERNAME = "admin"
  }
  secrets = {
    KC_BOOTSTRAP_ADMIN_PASSWORD = "${local.secret_ref.keycloak}:admin_password::"
    CHARGERESOLVE_REALM         = "${local.secret_ref.keycloak}:realm::"
  }
  secret_arns        = [local.secret_ref.keycloak]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# The alerts' inbox (Alertmanager emails it): at <api address>/mailpit, with a password.
module "mailpit" {
  source             = "../modules/ecs-service"
  name               = "mailpit"
  image              = "axllent/mailpit:v1.21"
  cpu                = var.sizes.mailpit.cpu
  memory             = var.sizes.mailpit.memory
  port               = 8025
  desired_count      = var.running ? 1 : 0
  target_group_arn   = module.ingress.target_group_arns.mailpit
  environment        = { MP_WEBROOT = "mailpit" }
  secrets            = { MP_UI_AUTH = "${local.secret_ref.mailpit}:ui_auth::" }
  secret_arns        = [local.secret_ref.mailpit]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

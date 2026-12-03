# The operations stack on AWS (DESIGN.md section 11): the local stack as one task, whose
# containers reach each other on localhost. The services send traces, metrics, and logs to its
# collector at observability.<namespace>:4318 (services.tf); Grafana is at
# <api address>/grafana, signed in through Keycloak. The components run their public images,
# pinned as in infra/compose/docker-compose.yml; their configuration (infra/observability, and
# the local alert rules and dashboards) comes from ChargeResolve's observability image, whose
# container copies it into the shared volume first. Data lives in the task: it starts empty
# with each environment. No Langfuse on AWS: the rounds' traces are in Tempo (step 7's
# decision 2).
#
# Site analytics: Umami, in the same task, at its own address (analytics.<domain>), with its
# data in the `umami` database on the environment's Postgres; make aws-down exports it and
# make aws-up restores it (analytics.tf). The web app sends it the home page's and the tour's
# visits.

locals {
  observability_images = {
    collector    = "otel/opentelemetry-collector-contrib:0.120.0"
    prometheus   = "prom/prometheus:v3.15.1"
    alertmanager = "prom/alertmanager:v0.34.2"
    loki         = "grafana/loki:3.6.19"
    tempo        = "grafana/tempo:2.7.1"
    grafana      = "grafana/grafana:11.5.2"
    umami        = "ghcr.io/umami-software/umami:3.4.1"
  }
  # ChargeResolve's website in Umami, the same everywhere (locally too: the Makefile); added by
  # infra/analytics_setup.py when Umami is new.
  analytics_website_id = "0d5e8edf-8062-4aa3-9a94-2d3ab1678fee"
  umami_port           = 3103 # Grafana has 3000 in the task
  config_mount         = [{ sourceVolume = "config", containerPath = "/config", readOnly = true }]
  after_config         = [{ containerName = "config", condition = "SUCCESS" }]
  auth_oidc            = "${local.urls.auth}/realms/chargeresolve/protocol/openid-connect"

  observability_sidecars = [
    {
      # Copies the configuration and fills in Mailpit's address, then exits. As root: the
      # shared volume is root's.
      name        = "config"
      image       = local.image.observability
      essential   = false
      user        = "0"
      environment = [{ name = "MAILPIT_HOST", value = local.host.mailpit }]
      mountPoints = [{ sourceVolume = "config", containerPath = "/shared" }]
    },
    {
      name         = "collector"
      image        = local.observability_images.collector
      command      = ["--config=/config/otel-collector/config.yaml"]
      essential    = true
      portMappings = [{ containerPort = 4317, protocol = "tcp" }, { containerPort = 4318, protocol = "tcp" }]
      mountPoints  = local.config_mount
      dependsOn    = local.after_config
    },
    {
      name  = "prometheus"
      image = local.observability_images.prometheus
      command = [
        "--config.file=/config/prometheus/prometheus.yml",
        "--storage.tsdb.path=/prometheus",
        "--storage.tsdb.retention.time=7d",
      ]
      essential   = true
      mountPoints = local.config_mount
      dependsOn   = local.after_config
    },
    {
      name  = "alertmanager"
      image = local.observability_images.alertmanager
      command = [
        "--config.file=/config/alertmanager/alertmanager.yml",
        "--storage.path=/alertmanager",
        "--cluster.listen-address=", # one instance: no cluster
      ]
      essential   = true
      mountPoints = local.config_mount
      dependsOn   = local.after_config
    },
    {
      name        = "loki"
      image       = local.observability_images.loki
      command     = ["-config.file=/config/loki/loki.yaml"]
      essential   = true
      mountPoints = local.config_mount
      dependsOn   = local.after_config
    },
    {
      name        = "tempo"
      image       = local.observability_images.tempo
      command     = ["-config.file=/config/tempo/tempo.yaml"]
      essential   = true
      mountPoints = local.config_mount
      dependsOn   = local.after_config
    },
    {
      # Applies its migrations at each start, then serves.
      name         = "umami"
      image        = local.observability_images.umami
      essential    = true
      portMappings = [{ containerPort = local.umami_port, protocol = "tcp" }]
      environment = [
        { name = "PORT", value = tostring(local.umami_port) },
        { name = "HOSTNAME", value = "0.0.0.0" },
        { name = "DISABLE_TELEMETRY", value = "1" },
      ]
      secrets = [
        { name = "DATABASE_URL", valueFrom = "${local.secret_ref.db}:umami_url::" },
        { name = "DIRECT_DATABASE_URL", valueFrom = "${local.secret_ref.db}:umami_direct_url::" },
        { name = "APP_SECRET", valueFrom = "${local.secret_ref.analytics}:app_secret::" },
      ]
    },
  ]
}

# Grafana is the task's main container (the load balancer's target); the others are sidecars.
module "observability" {
  source           = "../modules/ecs-service"
  name             = "observability"
  image            = local.observability_images.grafana
  cpu              = var.sizes.observability.cpu
  memory           = var.sizes.observability.memory
  port             = 3000
  desired_count    = var.running ? 1 : 0
  target_group_arn = module.ingress.target_group_arns.grafana
  extra_targets = [{
    target_group_arn = module.ingress.target_group_arns.umami
    container_name   = "umami"
    container_port   = local.umami_port
  }]
  # The config container runs first, and Grafana loads the dashboards before it's healthy.
  health_check_grace_seconds = 180
  volumes                    = ["config"]
  mount_points               = local.config_mount
  depends_on_containers      = local.after_config
  sidecars                   = local.observability_sidecars
  environment = {
    GF_PATHS_PROVISIONING = "/config/grafana/provisioning"
    # Grafana opens on ChargeResolve's home: its dashboards, one click away.
    GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH = "/config/grafana/dashboards/home.json"
    GF_SERVER_ROOT_URL                        = "${local.urls.api}/grafana/"
    GF_SERVER_SERVE_FROM_SUB_PATH             = "true"
    GF_ANALYTICS_REPORTING_ENABLED            = "false"
    GF_ANALYTICS_CHECK_FOR_UPDATES            = "false"
    # Viewers may use Explore (traces, logs) and try changes on a dashboard, but save nothing;
    # the provisioned dashboards can't be changed anyway.
    GF_USERS_VIEWERS_CAN_EDIT = "true"
    # Sign-in through Keycloak only. Supervisors are Viewers; anyone else (analysts) is
    # refused, as from the console's dashboard.
    GF_AUTH_DISABLE_LOGIN_FORM                  = "true"
    GF_AUTH_OAUTH_AUTO_LOGIN                    = "true"
    GF_AUTH_GENERIC_OAUTH_ENABLED               = "true"
    GF_AUTH_GENERIC_OAUTH_NAME                  = "ChargeResolve"
    GF_AUTH_GENERIC_OAUTH_CLIENT_ID             = "grafana"
    GF_AUTH_GENERIC_OAUTH_SCOPES                = "openid profile email"
    GF_AUTH_GENERIC_OAUTH_AUTH_URL              = "${local.auth_oidc}/auth"
    GF_AUTH_GENERIC_OAUTH_TOKEN_URL             = "${local.auth_oidc}/token"
    GF_AUTH_GENERIC_OAUTH_API_URL               = "${local.auth_oidc}/userinfo"
    GF_AUTH_GENERIC_OAUTH_USE_PKCE              = "true"
    GF_AUTH_GENERIC_OAUTH_LOGIN_ATTRIBUTE_PATH  = "preferred_username"
    GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH   = "contains(groups[*], '/roles/supervisor') && 'Viewer' || ''"
    GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_STRICT = "true"
    GF_AUTH_GENERIC_OAUTH_ALLOW_SIGN_UP         = "true"
    GF_AUTH_SIGNOUT_REDIRECT_URL                = "${local.auth_oidc}/logout?client_id=grafana&post_logout_redirect_uri=${urlencode("${local.urls.api}/grafana/")}"
  }
  secrets = {
    GF_SECURITY_ADMIN_PASSWORD          = "${local.secret_ref.grafana}:admin_password::"
    GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET = "${local.secret_ref.grafana}:client_secret::"
  }
  secret_arns        = [local.secret_ref.grafana, local.secret_ref.db, local.secret_ref.analytics]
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

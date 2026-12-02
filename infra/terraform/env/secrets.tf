# The environment's secrets in Secrets Manager, all generated here. The model API keys are the
# account's shared secret (chargeresolve/shared/api-keys, the shared root), filled from .env by
# put_api_keys.py, so they never pass through Terraform's state. Each service's execution role
# reads only the secrets it uses (services.tf). Deleted at once with the environment, so a new
# one can reuse the names.

resource "random_password" "db" {
  length  = 32
  special = false # it goes into connection URLs
}

resource "random_password" "gateway_key" {
  length  = 48
  special = false
}

# The MCP servers' tokens: the store's by store name, the others' by merchant, as locally.
resource "random_password" "mcp" {
  for_each = toset(["store", "processor", "carrier", "support"])
  length   = 48
  special  = false
}

resource "random_password" "console_session" {
  length  = 48
  special = false
}

resource "random_password" "console_client" {
  length  = 32
  special = false
}

resource "random_password" "keycloak_admin" {
  length  = 32
  special = false
}

# One password for the demo users (sam, alex, kim), never the local `chargeresolve`.
resource "random_password" "demo_users" {
  length  = 20
  special = false
}

resource "random_password" "mailpit" {
  length  = 20
  special = false
}

# Grafana: its own admin, never used to sign in (sign-in is through Keycloak), and its
# Keycloak client's secret.
resource "random_password" "grafana_admin" {
  length  = 32
  special = false
}

resource "random_password" "grafana_client" {
  length  = 32
  special = false
}

locals {
  db_host = aws_db_instance.this.address
  db_url  = "postgresql+psycopg://chargeresolve:${random_password.db.result}@${local.db_host}:5432"
  # Plain postgresql:// for Umami and pg_dump / pg_restore (analytics.tf).
  db_libpq_url = "postgresql://chargeresolve:${random_password.db.result}@${local.db_host}:5432"
  store        = yamldecode(file("${path.module}/../../../config/merchants/${var.merchant}/merchant.yaml")).store # its store name
  # The local realm (users, groups, the console's client), with this environment's addresses
  # and passwords; without the local client that gives tokens for a password (DESIGN.md
  # section 10.8: never part of a deployment).
  local_realm = jsondecode(file("${path.module}/../../compose/keycloak/chargeresolve-realm.json"))
  realm = merge(local.local_realm, {
    clients = concat([
      for c in local.local_realm.clients : c.clientId != "chargeresolve-console" ? c : merge(c, {
        secret       = random_password.console_client.result
        redirectUris = ["${module.ingress.urls.web}/auth/callback"]
        attributes   = merge(c.attributes, { "post.logout.redirect.uris" = "${module.ingress.urls.web}/*" })
      }) if c.clientId != "chargeresolve-local"
      ], [{
        # Grafana, at <api address>/grafana: the users' groups in its ID token, for their
        # Grafana role (observability.tf).
        clientId                  = "grafana"
        name                      = "Grafana"
        enabled                   = true
        protocol                  = "openid-connect"
        publicClient              = false
        clientAuthenticatorType   = "client-secret"
        secret                    = random_password.grafana_client.result
        standardFlowEnabled       = true
        directAccessGrantsEnabled = false
        redirectUris              = ["${module.ingress.urls.api}/grafana/login/generic_oauth"]
        attributes                = { "post.logout.redirect.uris" = "${module.ingress.urls.api}/grafana/*" }
        protocolMappers = [{
          name           = "groups"
          protocol       = "openid-connect"
          protocolMapper = "oidc-group-membership-mapper"
          config = {
            "claim.name"           = "groups"
            "full.path"            = "true"
            "access.token.claim"   = "false"
            "id.token.claim"       = "true"
            "userinfo.token.claim" = "true"
          }
        }]
    }])
    users = [
      for u in local.local_realm.users : merge(u, {
        credentials = [{ type = "password", value = random_password.demo_users.result, temporary = false }]
      })
    ]
  })
  secrets = {
    db = {
      password          = random_password.db.result
      chargeresolve_url = "${local.db_url}/chargeresolve?sslmode=require"
      store_url         = "${local.db_url}/store?sslmode=require"
      processor_url     = "${local.db_url}/processor?sslmode=require"
      carrier_url       = "${local.db_url}/carrier?sslmode=require"
      support_url       = "${local.db_url}/support?sslmode=require"
      # Umami's database (site analytics): node-postgres's no-verify is libpq's require
      # (encrypted, the certificate not checked), which Umami's migrations (Prisma) and
      # pg_dump take.
      umami_url        = "${local.db_libpq_url}/umami?sslmode=no-verify"
      umami_direct_url = "${local.db_libpq_url}/umami?sslmode=require"
      postgres_url     = "${local.db_libpq_url}/postgres?sslmode=require"
    }
    gateway-key = { value = random_password.gateway_key.result }
    mcp = {
      store     = jsonencode({ (local.store) = random_password.mcp["store"].result })
      processor = jsonencode({ (var.merchant) = random_password.mcp["processor"].result })
      carrier   = jsonencode({ (var.merchant) = random_password.mcp["carrier"].result })
      support   = jsonencode({ (var.merchant) = random_password.mcp["support"].result })
    }
    console = {
      session_secret = random_password.console_session.result
      client_secret  = random_password.console_client.result
    }
    keycloak = {
      admin_password = random_password.keycloak_admin.result
      realm          = jsonencode(local.realm)
    }
    demo-users = { password = random_password.demo_users.result }
    mailpit    = { ui_auth = "mailpit:${random_password.mailpit.result}" }
    grafana = {
      admin_password = random_password.grafana_admin.result
      client_secret  = random_password.grafana_client.result
    }
  }
}

resource "aws_secretsmanager_secret" "this" {
  for_each                = local.secrets
  name                    = "chargeresolve/${var.environment}/${each.key}"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "this" {
  for_each      = local.secrets
  secret_id     = aws_secretsmanager_secret.this[each.key].id
  secret_string = jsonencode(each.value)
}

data "aws_secretsmanager_secret" "api_keys" {
  name = "chargeresolve/shared/api-keys"
}

# Umami's admin password and signing secret (the shared root: infra/terraform/shared).
data "aws_secretsmanager_secret" "analytics" {
  name = "chargeresolve/shared/analytics"
}

locals {
  # "<secret>:<key>" -> the reference ECS resolves to that value.
  secret_ref = merge(
    { for name, values in local.secrets : name => aws_secretsmanager_secret.this[name].arn },
    { api-keys = data.aws_secretsmanager_secret.api_keys.arn },
    { analytics = data.aws_secretsmanager_secret.analytics.arn },
  )
}

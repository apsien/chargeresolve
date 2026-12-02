# One ChargeResolve environment (DESIGN.md section 12.3): the network, the database and Redis,
# the ECS cluster with the services (services.tf), their secrets (secrets.tf), and the public
# addresses (domain.tf).

locals {
  name = "chargeresolve-${var.environment}"
  # The services find each other by name in a private DNS namespace (Cloud Map).
  namespace = "${var.environment}.chargeresolve.internal"
}

data "aws_caller_identity" "current" {}

module "network" {
  source          = "../modules/network"
  name            = local.name
  use_nat_gateway = var.use_nat_gateway
}

# --- Security groups -----------------------------------------------------------------------

# Every service: reachable from the load balancer and from the other services, nothing else.
resource "aws_security_group" "services" {
  name   = "${local.name}-services"
  vpc_id = module.network.vpc_id
  ingress {
    description     = "From the load balancer"
    from_port       = 0
    to_port         = 65535
    protocol        = "tcp"
    security_groups = [module.ingress.alb_security_group_id]
  }
  ingress {
    description = "From the other services"
    from_port   = 0
    to_port     = 65535
    protocol    = "tcp"
    self        = true
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "data" {
  name   = "${local.name}-data"
  vpc_id = module.network.vpc_id
  ingress {
    description     = "Postgres from the services"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.services.id]
  }
  ingress {
    description     = "Redis from the services"
    from_port       = 6379
    to_port         = 6379
    protocol        = "tcp"
    security_groups = [aws_security_group.services.id]
  }
}

# --- Database: RDS PostgreSQL with pgvector -------------------------------------------------

resource "aws_db_subnet_group" "this" {
  name       = local.name
  subnet_ids = module.network.private_subnet_ids
}

resource "aws_db_instance" "this" {
  identifier                 = local.name
  engine                     = "postgres"
  engine_version             = "17"
  instance_class             = var.db_instance_class
  allocated_storage          = 20
  storage_type               = "gp3"
  storage_encrypted          = true
  db_name                    = "chargeresolve"
  username                   = "chargeresolve"
  password                   = random_password.db.result
  multi_az                   = var.multi_az
  db_subnet_group_name       = aws_db_subnet_group.this.name
  vpc_security_group_ids     = [aws_security_group.data.id]
  publicly_accessible        = false
  backup_retention_period    = var.db_backup_retention_days
  auto_minor_version_upgrade = true
  apply_immediately          = true
  # On demand: destroyed with the environment, without a final snapshot.
  skip_final_snapshot = true
  deletion_protection = false
}

# --- Redis: ElastiCache, encrypted in transit -------------------------------------------------

resource "aws_elasticache_subnet_group" "this" {
  name       = local.name
  subnet_ids = module.network.private_subnet_ids
}

resource "aws_elasticache_replication_group" "this" {
  replication_group_id       = local.name
  description                = "ChargeResolve ${var.environment}: the gateway's rate limits and embedding cache"
  engine                     = "redis"
  engine_version             = "7.1"
  node_type                  = var.redis_node_type
  num_cache_clusters         = var.multi_az ? 2 : 1
  automatic_failover_enabled = var.multi_az
  multi_az_enabled           = var.multi_az
  subnet_group_name          = aws_elasticache_subnet_group.this.name
  security_group_ids         = [aws_security_group.data.id]
  transit_encryption_enabled = true
  at_rest_encryption_enabled = true
  apply_immediately          = true
}

# --- ECS cluster and service discovery ---------------------------------------------------------

resource "aws_ecs_cluster" "this" {
  name = local.name
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]
}

resource "aws_service_discovery_private_dns_namespace" "this" {
  name = local.namespace
  vpc  = module.network.vpc_id
}

# --- Public addresses ----------------------------------------------------------------------------

module "ingress" {
  source          = "../modules/ingress"
  name            = local.name
  vpc_id          = module.network.vpc_id
  subnet_ids      = module.network.public_subnet_ids
  names           = local.names
  redirect_names  = var.domain != "" ? var.redirect_names : []
  certificate_arn = var.domain != "" ? aws_acm_certificate_validation.this[0].certificate_arn : null
  targets = {
    web      = { port = 3100, health_path = "/auth/failed" }
    api      = { port = 8107, health_path = "/healthz" }
    keycloak = { port = 8080, health_path = "/realms/chargeresolve" }
    mailpit  = { port = 8025, health_path = "/mailpit/", health_codes = "200,401" }
    grafana  = { port = 3000, health_path = "/grafana/api/health" }
    umami    = { port = 3103, health_path = "/api/heartbeat" }
  }
}

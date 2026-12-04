# One environment of ChargeResolve (DESIGN.md section 12.3). The profiles
# (environments/*.tfvars) differ only in these variables.

variable "environment" {
  type = string # demo, staging, production
}

variable "region" {
  type = string
}

variable "image_tag" {
  type        = string
  description = "The images' tag in ECR: a commit."
}

variable "use_nat_gateway" {
  type = bool # services in private subnets behind NAT gateways (production)
}

variable "multi_az" {
  type = bool # the database's and Redis's standby in a second zone
}

variable "fargate_spot" {
  type = bool
}

variable "cpu_architecture" {
  type = string # ARM64 or X86_64
}

variable "running" {
  type        = bool
  default     = true
  description = "false: every service at zero tasks (make aws-up migrates and seeds before starting them)."
}

variable "worker_running" {
  type        = bool
  default     = true
  description = "false: the worker at zero tasks (make aws-up records the seeded disputes before it starts, so intake doesn't run a round on each)."
}

variable "replicas" {
  type = number # tasks per stateless service (the worker, Temporal, Keycloak, Mailpit, and the simulated systems run one)
}

variable "max_replicas" {
  type = number # the API and gateway add tasks on CPU up to this many; replicas: none added
}

variable "db_instance_class" {
  type = string
}

variable "db_backup_retention_days" {
  type = number
}

variable "redis_node_type" {
  type = string
}

variable "log_retention_days" {
  type = number
}

# The environment's own addresses: the console on `domain`, the API on api.<domain>, sign-in
# on auth.<domain>, site analytics on analytics.<domain>, all in the shared DNS zone. Empty: CloudFront's own names.
variable "domain" {
  type    = string
  default = ""
}

# Names that redirect to the console's address. Need a domain.
variable "redirect_names" {
  type    = list(string)
  default = []
}

variable "dns_zone" {
  type    = string
  default = "chargeresolve.appliedaieng.com"
}

variable "bedrock_region" {
  type        = string
  default     = ""
  description = "Empty: the gateway skips its Bedrock fallbacks (until the account may call Bedrock)."
}

# A password published on the demo: the users' (sam, alex, kim) and the alerts' inbox's, shown
# on the tour. Empty: all random.
variable "public_password" {
  type    = string
  default = ""

  validation {
    condition     = var.public_password == "" || var.environment == "demo"
    error_message = "public_password is published, so it's allowed only on the demo."
  }
}

# The merchant the environment runs: its systems are the simulated ones (the Stripe merchant
# isn't deployed: it needs Stripe's test keys).
variable "merchant" {
  type    = string
  default = "larkfield-outdoor"
}

# Service sizes: Fargate CPU units and MiB.
variable "sizes" {
  type = map(object({ cpu = number, memory = number }))
  default = {
    gateway   = { cpu = 256, memory = 512 }
    store     = { cpu = 256, memory = 512 }
    processor = { cpu = 256, memory = 512 }
    carrier   = { cpu = 256, memory = 512 }
    support   = { cpu = 256, memory = 512 }
    api       = { cpu = 512, memory = 1024 }
    worker    = { cpu = 512, memory = 1024 }
    web       = { cpu = 256, memory = 512 }
    temporal  = { cpu = 512, memory = 1024 }
    keycloak  = { cpu = 512, memory = 1024 }
    mailpit   = { cpu = 256, memory = 512 }
    # Six containers in one task (observability.tf).
    observability = { cpu = 1024, memory = 3072 }
  }
}

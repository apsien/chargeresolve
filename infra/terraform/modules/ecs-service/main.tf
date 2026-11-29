# One service on ECS Fargate: its task definition, its two IAM roles (the execution role reads
# only this service's secrets and pulls its image; the task role is what its code may do), its
# logs in CloudWatch, its name in the private DNS namespace, and optionally a load balancer
# target. One-off tasks (migrations, seeding) run this task definition with another command.

variable "name" {
  type = string
}

variable "environment_name" {
  type = string
}

variable "cluster_arn" {
  type = string
}

variable "image" {
  type = string
}

variable "entry_point" {
  type    = list(string)
  default = null
}

variable "command" {
  type    = list(string)
  default = null
}

variable "cpu" {
  type = number
}

variable "memory" {
  type = number
}

variable "cpu_architecture" {
  type = string # ARM64 or X86_64
}

variable "port" {
  type    = number
  default = null # the worker has none
}

variable "environment" {
  type    = map(string)
  default = {}
}

# Name -> Secrets Manager ARN (a JSON key as "<arn>:<key>::").
variable "secrets" {
  type    = map(string)
  default = {}
}

variable "secret_arns" {
  type        = list(string)
  description = "The secrets the execution role may read (the ARNs behind `secrets`)."
  default     = []
}

variable "task_policy_json" {
  type    = string
  default = null # no AWS permissions for the code
}

variable "subnet_ids" {
  type = list(string)
}

variable "security_group_ids" {
  type = list(string)
}

variable "assign_public_ip" {
  type = bool
}

variable "desired_count" {
  type = number
}

variable "fargate_spot" {
  type = bool
}

variable "max_count" {
  type    = number
  default = null # above desired_count: tasks are added and removed on CPU, up to this many
}

variable "target_group_arn" {
  type    = string
  default = null
}

# More load balancer targets in the task, for its sidecars (Umami in the observability task).
variable "extra_targets" {
  type = list(object({
    target_group_arn = string
    container_name   = string
    container_port   = number
  }))
  default = []
}

variable "health_check_grace_seconds" {
  type    = number
  default = 60 # how long a new task may fail the load balancer's checks while it starts
}

variable "service_discovery_namespace_id" {
  type = string
}

# More containers in the same task (the observability task's): container definitions as ECS
# takes them, without logConfiguration, which is added (to this service's log group).
variable "sidecars" {
  type    = any
  default = []
}

# Volumes the task's containers share (on the task's own storage, gone with it).
variable "volumes" {
  type    = list(string)
  default = []
}

# The main container's mountPoints and dependsOn, as ECS takes them.
variable "mount_points" {
  type    = any
  default = []
}

variable "depends_on_containers" {
  type    = any
  default = []
}

variable "log_retention_days" {
  type = number
}

data "aws_region" "current" {}

locals {
  full_name = "chargeresolve-${var.environment_name}-${var.name}"
}

resource "aws_cloudwatch_log_group" "this" {
  name              = "/chargeresolve/${var.environment_name}/${var.name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.full_name}-execution"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "read_secrets" {
  count = length(var.secret_arns) > 0 ? 1 : 0
  name  = "read-secrets"
  role  = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = var.secret_arns
    }]
  })
}

resource "aws_iam_role" "task" {
  name               = "${local.full_name}-task"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy" "task" {
  count  = var.task_policy_json != null ? 1 : 0
  name   = "task"
  role   = aws_iam_role.task.id
  policy = var.task_policy_json
}

resource "aws_ecs_task_definition" "this" {
  family                   = local.full_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }
  dynamic "volume" {
    for_each = var.volumes
    content {
      name = volume.value
    }
  }
  container_definitions = jsonencode(concat([merge({
    name         = var.name
    image        = var.image
    entryPoint   = var.entry_point
    command      = var.command
    essential    = true
    portMappings = var.port != null ? [{ containerPort = var.port, protocol = "tcp" }] : []
    environment  = [for k, v in var.environment : { name = k, value = v }]
    secrets      = [for k, v in var.secrets : { name = k, valueFrom = v }]
    stopTimeout  = 30 # the services finish in-flight work within 20 s of SIGTERM
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.this.name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = var.name
      }
    }
    },
    # Only when set, so the other services' task definitions stay as they were.
    length(var.mount_points) > 0 ? { mountPoints = var.mount_points } : {},
    length(var.depends_on_containers) > 0 ? { dependsOn = var.depends_on_containers } : {},
    )], [for sidecar in var.sidecars : merge(sidecar, {
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.this.name
          awslogs-region        = data.aws_region.current.region
          awslogs-stream-prefix = sidecar.name
        }
      }
  })]))
}

resource "aws_service_discovery_service" "this" {
  name = var.name
  dns_config {
    namespace_id   = var.service_discovery_namespace_id
    routing_policy = "MULTIVALUE"
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_ecs_service" "this" {
  name                   = var.name
  cluster                = var.cluster_arn
  task_definition        = aws_ecs_task_definition.this.arn
  desired_count          = var.desired_count
  enable_execute_command = false
  # Rolling deploys; a deployment whose tasks don't become healthy rolls back by itself.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  capacity_provider_strategy {
    capacity_provider = var.fargate_spot ? "FARGATE_SPOT" : "FARGATE"
    weight            = 1
  }
  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = var.security_group_ids
    assign_public_ip = var.assign_public_ip
  }
  service_registries {
    registry_arn = aws_service_discovery_service.this.arn
  }
  dynamic "load_balancer" {
    for_each = var.target_group_arn != null ? [1] : []
    content {
      target_group_arn = var.target_group_arn
      container_name   = var.name
      container_port   = var.port
    }
  }
  dynamic "load_balancer" {
    for_each = var.extra_targets
    content {
      target_group_arn = load_balancer.value.target_group_arn
      container_name   = load_balancer.value.container_name
      container_port   = load_balancer.value.container_port
    }
  }
  health_check_grace_period_seconds = var.target_group_arn != null ? var.health_check_grace_seconds : null
}

# Autoscaling on CPU: between desired_count and max_count, aiming at 60% average CPU.
# Only while the service runs; `make aws-up` and deploys set the count back to desired_count,
# from which it scales again.
locals {
  autoscaled = var.max_count != null && var.desired_count > 0 && coalesce(var.max_count, 0) > var.desired_count
}

resource "aws_appautoscaling_target" "this" {
  count              = local.autoscaled ? 1 : 0
  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = "service/${element(split("/", var.cluster_arn), 1)}/${aws_ecs_service.this.name}"
  min_capacity       = var.desired_count
  max_capacity       = var.max_count
}

resource "aws_appautoscaling_policy" "cpu" {
  count              = local.autoscaled ? 1 : 0
  name               = "${var.environment_name}-${var.name}-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.this[0].service_namespace
  scalable_dimension = aws_appautoscaling_target.this[0].scalable_dimension
  resource_id        = aws_appautoscaling_target.this[0].resource_id
  target_tracking_scaling_policy_configuration {
    target_value       = 60
    scale_out_cooldown = 60
    scale_in_cooldown  = 300
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

output "task_definition_arn" {
  value = aws_ecs_task_definition.this.arn
}

output "task_role_arn" {
  value = aws_iam_role.task.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.this.name
}

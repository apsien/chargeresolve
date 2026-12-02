# Keeping the site analytics' counts when the environment is destroyed, which deletes its
# database: two one-off tasks, run by infra/terraform/aws.sh.
#
# - export (make aws-down, before destroying): pg_dump of the `umami` database, uploaded to the
#   shared exports bucket as umami/<environment>.dump (infra/terraform/shared).
# - restore (make aws-up, before the services start): creates the `umami` database if it isn't
#   there and, only then, restores the latest export into it, if there is one. Umami applies
#   any newer migrations when it starts.
#
# Each task has two containers sharing a volume: Postgres's image for pg_dump and pg_restore,
# and the gateway's, whose Python has the AWS SDK, for the bucket.

data "aws_s3_bucket" "exports" {
  bucket = "chargeresolve-exports-${data.aws_caller_identity.current.account_id}"
}

data "aws_region" "current" {}

locals {
  analytics_export_key = "umami/${var.environment}.dump"
  analytics_dump       = "/backup/umami.dump"
  analytics_log_group  = "/chargeresolve/${var.environment}/analytics"

  # Postgres's tools, run through a shell (the image's entrypoint would start a server).
  analytics_postgres = {
    image      = "postgres:17"
    entryPoint = ["sh", "-c"]
    secrets = [
      { name = "UMAMI_URL", valueFrom = "${local.secret_ref.db}:umami_direct_url::" },
      { name = "POSTGRES_URL", valueFrom = "${local.secret_ref.db}:postgres_url::" },
    ]
  }
  # The bucket's side, as root: the shared volume is root's.
  analytics_transfer = {
    image      = local.image.gateway
    entryPoint = ["python", "-c"]
    user       = "0"
    environment = [
      { name = "AWS_REGION", value = data.aws_region.current.region },
      { name = "BUCKET", value = data.aws_s3_bucket.exports.bucket },
      { name = "KEY", value = local.analytics_export_key },
    ]
  }

  analytics_containers = {
    export = [
      merge(local.analytics_postgres, {
        name      = "dump"
        essential = false
        command   = ["pg_dump --format=custom --no-owner --no-privileges --file=\"$DUMP\" \"$UMAMI_URL\""]
      }),
      merge(local.analytics_transfer, {
        name      = "upload"
        essential = true
        command = [join("\n", [
          "import os, boto3",
          "boto3.client('s3').upload_file(os.environ['DUMP'], os.environ['BUCKET'], os.environ['KEY'])",
          "print('Exported to s3://' + os.environ['BUCKET'] + '/' + os.environ['KEY'])",
        ])]
        dependsOn = [{ containerName = "dump", condition = "SUCCESS" }]
      }),
    ]
    restore = [
      merge(local.analytics_transfer, {
        name      = "download"
        essential = false
        command = [join("\n", [
          "import os, boto3, botocore.exceptions",
          "try:",
          "    boto3.client('s3').download_file(os.environ['BUCKET'], os.environ['KEY'], os.environ['DUMP'])",
          "    print('Downloaded s3://' + os.environ['BUCKET'] + '/' + os.environ['KEY'])",
          "except botocore.exceptions.ClientError as e:",
          "    if e.response['Error']['Code'] not in ('404', 'NoSuchKey'):",
          "        raise",
          "    print('No export to restore')",
        ])]
      }),
      merge(local.analytics_postgres, {
        name      = "restore"
        essential = true
        command = [join("\n", [
          "set -e",
          "if [ -n \"$(psql \"$POSTGRES_URL\" -tAc \"select 1 from pg_database where datname = 'umami'\")\" ]; then",
          "  echo 'The umami database is there: nothing to restore'; exit 0",
          "fi",
          "psql \"$POSTGRES_URL\" -c 'create database umami'",
          "if [ -f \"$DUMP\" ]; then",
          "  pg_restore --no-owner --no-privileges --exit-on-error --dbname=\"$UMAMI_URL\" \"$DUMP\"",
          "  echo 'Restored the export'",
          "else",
          "  echo 'Created the umami database, empty'",
          "fi",
        ])]
        dependsOn = [{ containerName = "download", condition = "SUCCESS" }]
      }),
    ]
  }
}

resource "aws_cloudwatch_log_group" "analytics" {
  name              = local.analytics_log_group
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "analytics_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Pulls the images, writes the logs, and reads the database's addresses.
resource "aws_iam_role" "analytics_execution" {
  name               = "${local.name}-analytics-execution"
  assume_role_policy = data.aws_iam_policy_document.analytics_assume.json
}

resource "aws_iam_role_policy_attachment" "analytics_execution" {
  role       = aws_iam_role.analytics_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "analytics_execution" {
  name = "read-secrets"
  role = aws_iam_role.analytics_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [local.secret_ref.db]
    }]
  })
}

# The tasks' code: this environment's export only. Listing the bucket (for that key) tells a
# missing export (404) apart from a refused one.
resource "aws_iam_role" "analytics_task" {
  name               = "${local.name}-analytics-task"
  assume_role_policy = data.aws_iam_policy_document.analytics_assume.json
}

resource "aws_iam_role_policy" "analytics_task" {
  name = "export"
  role = aws_iam_role.analytics_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = ["${data.aws_s3_bucket.exports.arn}/${local.analytics_export_key}"]
      },
      {
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = [data.aws_s3_bucket.exports.arn]
        Condition = { StringEquals = { "s3:prefix" = [local.analytics_export_key] } }
      },
    ]
  })
}

resource "aws_ecs_task_definition" "analytics" {
  for_each                 = toset(["export", "restore"])
  family                   = "${local.name}-analytics-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.analytics_execution.arn
  task_role_arn            = aws_iam_role.analytics_task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }
  volume {
    name = "backup"
  }
  container_definitions = jsonencode([
    for container in local.analytics_containers[each.key] : merge(container, {
      environment = concat(lookup(container, "environment", []), [{ name = "DUMP", value = local.analytics_dump }])
      mountPoints = [{ sourceVolume = "backup", containerPath = "/backup" }]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.analytics.name
          awslogs-region        = data.aws_region.current.region
          awslogs-stream-prefix = each.key
        }
      }
    })
  ])
}

# What every environment shares and outlives them (DESIGN.md section 12.3): the image
# repositories (ECR), the model API keys (one secret, filled from .env by put_api_keys.py,
# never through Terraform's state), GitHub's access to the account, the DNS zone for
# ChargeResolve's addresses, and the site analytics' secret and exports. Applied once per account (make aws-shared); environments come and
# go without touching it.

terraform {
  required_version = "= 1.17.1"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "= 6.72.0" }
    random = { source = "hashicorp/random", version = "= 3.9.1" }
  }
  backend "s3" {
    key          = "shared.tfstate"
    use_lockfile = true
    encrypt      = true
  }
}

variable "region" {
  type = string
}

# The start of the repository's OIDC subject. GitHub's immutable form names the owner and the
# repository with their ids, so a renamed repository keeps its access and another one later
# created under the same name doesn't get it (gh api repos/<owner>/<repo>/actions/oidc/customization/sub).
variable "github_subject_prefix" {
  type    = string
  default = "repo:apsien@364947778/chargeresolve@1484248320"
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "chargeresolve" }
  }
}

data "aws_caller_identity" "current" {}

locals {
  images = [
    "gateway", "store", "processor", "carrier", "support", "stripe", "api", "worker", "migrate",
    "web", "observability",
  ]
}

resource "aws_ecr_repository" "image" {
  for_each             = toset(local.images)
  name                 = "chargeresolve-${each.key}"
  image_tag_mutability = "IMMUTABLE" # a commit's tag always means the same image (rollback)
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "keep_recent" {
  for_each   = aws_ecr_repository.image
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

# --- DNS --------------------------------------------------------------------------------------
# ChargeResolve's addresses live in their own zone, delegated from the domain's DNS (Namecheap)
# by four NS records for the host `chargeresolve`; the rest of the domain stays there.
# Environments add their records to it (infra/terraform/env/domain.tf).

variable "zone_name" {
  type    = string
  default = "chargeresolve.appliedaieng.com"
}

resource "aws_route53_zone" "chargeresolve" {
  name = var.zone_name
}

output "zone_name_servers" {
  description = "Add these as NS records for the delegated host at the domain's DNS provider."
  value       = aws_route53_zone.chargeresolve.name_servers
}

# Filled by put_api_keys.py: {"anthropic_api_key": ..., "voyage_api_key": ...}.
resource "aws_secretsmanager_secret" "api_keys" {
  name = "chargeresolve/shared/api-keys"
}

# --- Site analytics ----------------------------------------------------------------------------
# Umami runs in each environment (infra/terraform/env/observability.tf) and its counts outlive
# them: make aws-down exports its database here and make aws-up restores it, one export per
# environment (umami/<environment>.dump), replaced each time and kept 90 days after the last.
# Its admin's password and the secret it signs and hashes with are the same across
# environments and restores, so they're kept here too.

resource "aws_s3_bucket" "exports" {
  bucket = "chargeresolve-exports-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "exports" {
  bucket                  = aws_s3_bucket.exports.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "exports" {
  bucket = aws_s3_bucket.exports.id
  rule {
    id     = "expire"
    status = "Enabled"
    filter {}
    expiration {
      days = 90
    }
  }
}

resource "random_password" "umami_admin" {
  length  = 24
  special = false
}

resource "random_password" "umami_app_secret" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "analytics" {
  name = "chargeresolve/shared/analytics"
}

resource "aws_secretsmanager_secret_version" "analytics" {
  secret_id = aws_secretsmanager_secret.analytics.id
  secret_string = jsonencode({
    admin_password = random_password.umami_admin.result
    app_secret     = random_password.umami_app_secret.result
  })
}

# --- GitHub Actions, without stored keys (DESIGN.md section 12.4) ---------------------------
# A workflow gets short-lived credentials by presenting GitHub's OIDC token for its run. Two
# roles: pushing images, for runs on main; deploying, for the jobs of the staging and
# production GitHub environments only (the Deploy, Promote, and Destroy workflows).

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "github_trust" {
  for_each = {
    push   = ["${var.github_subject_prefix}:ref:refs/heads/main"]
    deploy = [for env in ["staging", "production"] : "${var.github_subject_prefix}:environment:${env}"]
  }
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = each.value
    }
  }
}

resource "aws_iam_role" "github_push" {
  name               = "chargeresolve-github-push"
  assume_role_policy = data.aws_iam_policy_document.github_trust["push"].json
}

resource "aws_iam_role_policy" "github_push" {
  name = "push-images"
  role = aws_iam_role.github_push.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload",
          "ecr:DescribeImages", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart",
        ]
        Resource = [for repo in aws_ecr_repository.image : repo.arn]
      },
    ]
  })
}

# Deploying runs Terraform for an environment, which creates nearly every kind of resource:
# AWS's PowerUserAccess (everything but IAM and the account's organization), plus IAM for
# ChargeResolve's environment roles only. Two hours, enough for production from scratch.
resource "aws_iam_role" "github_deploy" {
  name                 = "chargeresolve-github-deploy"
  assume_role_policy   = data.aws_iam_policy_document.github_trust["deploy"].json
  max_session_duration = 7200
}

resource "aws_iam_role_policy_attachment" "github_deploy" {
  role       = aws_iam_role.github_deploy.name
  policy_arn = "arn:aws:iam::aws:policy/PowerUserAccess"
}

# Only the environments' roles (chargeresolve-<environment>-<service>-…), never these GitHub
# roles, which the deploy role could otherwise widen.
resource "aws_iam_role_policy" "github_deploy_iam" {
  name = "environment-roles"
  role = aws_iam_role.github_deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:UpdateRole",
        "iam:UpdateAssumeRolePolicy", "iam:TagRole", "iam:UntagRole", "iam:ListRoleTags",
        "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:ListRolePolicies",
        "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:ListAttachedRolePolicies",
        "iam:ListInstanceProfilesForRole", "iam:PassRole",
      ]
      Resource = [
        for env in ["demo", "staging", "production"] :
        "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/chargeresolve-${env}-*"
      ]
    }]
  })
}

output "github_roles" {
  value = { push = aws_iam_role.github_push.arn, deploy = aws_iam_role.github_deploy.arn }
}

output "repositories" {
  value = { for name, repo in aws_ecr_repository.image : name => repo.repository_url }
}

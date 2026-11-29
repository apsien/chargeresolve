terraform {
  required_version = "= 1.17.1"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "= 6.72.0" }
    random = { source = "hashicorp/random", version = "= 3.9.1" }
  }
  # The bucket and key (one state per environment) come from `make aws-*` (-backend-config).
  backend "s3" {
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "chargeresolve", Environment = var.environment }
  }
}

# CloudFront's certificates must be in us-east-1.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
  default_tags {
    tags = { Project = "chargeresolve", Environment = var.environment }
  }
}

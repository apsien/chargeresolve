#!/usr/bin/env bash
# Creates the S3 bucket that holds Terraform's state, once per AWS account (make aws-bootstrap).
# Versioned, encrypted, never public; Terraform locks the state with S3 itself (use_lockfile).
# Safe to run again: each step leaves an existing bucket as it is.
set -euo pipefail

region="${AWS_REGION:?set AWS_REGION}"
export AWS_PAGER="" # straight to the terminal, never through a pager
account="$(aws sts get-caller-identity --query Account --output text)"
echo "AWS account $account ($AWS_PROFILE), $region"
bucket="chargeresolve-tfstate-${account}"

if aws s3api head-bucket --bucket "$bucket" 2>/dev/null; then
  echo "State bucket $bucket exists"
else
  aws s3api create-bucket --bucket "$bucket" --region "$region" \
    --create-bucket-configuration "LocationConstraint=$region" >/dev/null
  echo "Created state bucket $bucket"
fi
aws s3api put-bucket-versioning --bucket "$bucket" --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$bucket" --server-side-encryption-configuration \
  '{"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}'
aws s3api put-public-access-block --bucket "$bucket" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

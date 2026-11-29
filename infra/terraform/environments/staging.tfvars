# Staging: as demo, on regular Fargate (no Spot interruptions), where a commit is deployed
# before production (the Deploy to staging workflow).
environment              = "staging"
region                   = "us-east-2"
use_nat_gateway          = false
multi_az                 = false
fargate_spot             = false
cpu_architecture         = "ARM64"
replicas                 = 1
max_replicas             = 1
db_instance_class        = "db.t4g.micro"
db_backup_retention_days = 1
redis_node_type          = "cache.t4g.micro"
log_retention_days       = 7
domain                   = "staging.chargeresolve.appliedaieng.com"

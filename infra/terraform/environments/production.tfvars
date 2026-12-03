# Production: services in private subnets behind a NAT gateway per zone, two of each
# stateless service (up to six on CPU), the database and Redis with a standby in a second
# zone, backups.
environment              = "production"
region                   = "us-east-2"
use_nat_gateway          = true
multi_az                 = true
fargate_spot             = false
cpu_architecture         = "ARM64"
replicas                 = 2
max_replicas             = 6
db_instance_class        = "db.t4g.small"
db_backup_retention_days = 1 # 7 on a paid plan; AWS's free plan allows 1.
redis_node_type          = "cache.t4g.small"
log_retention_days       = 30
domain                   = "production.chargeresolve.appliedaieng.com"

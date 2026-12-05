# Demo: the cheapest that still runs the production architecture: one of each service on
# Fargate Spot (ARM), a single-zone database and Redis, no NAT gateways. Created on demand and
# destroyed after (make aws-up / aws-down PROFILE=demo). Its redirect names leave out
# chargeresolve.appliedaieng.com: that is the project page, on GitHub Pages (site/).
environment              = "demo"
region                   = "us-east-2"
use_nat_gateway          = false
multi_az                 = false
fargate_spot             = true
cpu_architecture         = "ARM64"
replicas                 = 1
max_replicas             = 1
db_instance_class        = "db.t4g.micro"
db_backup_retention_days = 1
redis_node_type          = "cache.t4g.micro"
log_retention_days       = 3
domain                   = "app.chargeresolve.appliedaieng.com"
redirect_names           = ["demo.chargeresolve.appliedaieng.com"]
public_password          = "try-chargeresolve" # published on the tour: the users' and the inbox's

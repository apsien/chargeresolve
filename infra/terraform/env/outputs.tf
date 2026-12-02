output "urls" {
  description = "The public addresses: the console, the API (Grafana and Mailpit under it), sign-in, site analytics."
  value       = module.ingress.urls
}

# What make aws-up needs to run the one-off tasks (migrations, seed, the rules) with the
# migrate image's task definition and the services' network.
output "cluster" {
  value = aws_ecs_cluster.this.name
}

output "task_definitions" {
  value = { migrate = module.migrate.task_definition_arn }
}

# The site analytics' export and restore (analytics.tf), and ChargeResolve's website in Umami.
output "analytics_tasks" {
  value = { for name, task in aws_ecs_task_definition.analytics : name => task.arn }
}

output "analytics_website_id" {
  value = local.analytics_website_id
}

output "task_network" {
  value = {
    subnets          = module.network.service_subnet_ids
    security_groups  = [aws_security_group.services.id]
    assign_public_ip = module.network.services_need_public_ip ? "ENABLED" : "DISABLED"
  }
}

output "target_groups" {
  description = "The load balancer's target groups, which make aws-up waits on until healthy."
  value       = values(module.ingress.target_group_arns)
}

output "services" {
  description = "The running services (not migrate, the one-off tasks' definition)."
  value = [
    "gateway", "store", "processor", "carrier", "support", "api", "worker", "web", "temporal",
    "keycloak", "mailpit", "observability",
  ]
}

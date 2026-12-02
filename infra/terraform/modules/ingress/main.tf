# A CloudFront distribution per public address (web, api, sign-in, analytics) in front of one load
# balancer: on the environment's own names with their certificate, or without a domain
# on CloudFront's *.cloudfront.net names. CloudFront passes the
# viewer's Host header on, so the load balancer routes by it; it accepts traffic only from
# CloudFront's addresses. Nothing is cached (the API and the console are dynamic).

variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "subnet_ids" {
  type = list(string)
}

# Name -> port and health check path of the services behind the load balancer.
variable "targets" {
  type = map(object({
    port         = number
    health_path  = string
    health_codes = optional(string, "200")
  }))
}

# Address (web, api, auth, analytics) -> its name, e.g. api.demo.chargeresolve.appliedaieng.com. Empty: the
# distributions' own *.cloudfront.net names.
variable "names" {
  type    = map(string)
  default = {}
}

# Other names that answer on the web address's distribution with a redirect to it, path
# and query kept, e.g. the zone's plain name pointing at the demo. On the certificate too.
variable "redirect_names" {
  type    = list(string)
  default = []
}

variable "certificate_arn" {
  type        = string
  default     = null
  description = "The ACM certificate (us-east-1) for the names."
}

data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}

data "aws_cloudfront_origin_request_policy" "all" {
  name = "Managed-AllViewerAndCloudFrontHeaders-2022-06"
}

resource "aws_security_group" "alb" {
  name   = "${var.name}-alb"
  vpc_id = var.vpc_id
  ingress {
    description     = "HTTP from CloudFront only"
    from_port       = 80
    to_port         = 80
    protocol        = "tcp"
    prefix_list_ids = [data.aws_ec2_managed_prefix_list.cloudfront.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_lb" "this" {
  name               = var.name
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = var.subnet_ids
  idle_timeout       = 120
}

resource "aws_lb_target_group" "this" {
  for_each = var.targets
  # At most 32 characters: chargeresolve-production-keycloak would be 33, so a name that long
  # starts with cr- instead (the others, demo's and staging's included, keep theirs).
  name = (length("${var.name}-${each.key}") <= 32 ? "${var.name}-${each.key}"
  : "${replace(var.name, "chargeresolve-", "cr-")}-${each.key}")
  port                 = each.value.port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 25 # the services finish in-flight requests within 20 s
  health_check {
    path                = each.value.health_path
    matcher             = each.value.health_codes
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Not found"
      status_code  = "404"
    }
  }
}

locals {
  # Public address -> the target its requests go to.
  addresses = { web = "web", api = "api", auth = "keycloak", analytics = "umami" }
  # The Host header each address's requests arrive with.
  host = {
    for address in keys(local.addresses) : address =>
    lookup(var.names, address, aws_cloudfront_distribution.this[address].domain_name)
  }
}

resource "aws_cloudfront_distribution" "this" {
  for_each        = local.addresses
  enabled         = true
  comment         = "${var.name} ${each.key}"
  price_class     = "PriceClass_100"
  is_ipv6_enabled = true
  aliases         = contains(keys(var.names), each.key) ? concat([var.names[each.key]], each.key == "web" ? var.redirect_names : []) : []
  origin {
    origin_id   = "alb"
    domain_name = aws_lb.this.dns_name
    custom_origin_config {
      http_port                = 80
      https_port               = 443
      origin_protocol_policy   = "http-only" # no certificate for the load balancer without a domain
      origin_ssl_protocols     = ["TLSv1.2"]
      origin_read_timeout      = 60
      origin_keepalive_timeout = 60
    }
  }
  default_cache_behavior {
    target_origin_id         = "alb"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all.id
    compress                 = false # compressing would hold back streamed events
  }
  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }
  viewer_certificate {
    cloudfront_default_certificate = var.certificate_arn == null
    acm_certificate_arn            = var.certificate_arn
    ssl_support_method             = var.certificate_arn != null ? "sni-only" : null
    minimum_protocol_version       = var.certificate_arn != null ? "TLSv1.2_2021" : null
  }
}

resource "aws_lb_listener_rule" "address" {
  for_each     = local.addresses
  listener_arn = aws_lb_listener.http.arn
  priority     = 100 + index(keys(local.addresses), each.key)
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this[each.value].arn
  }
  condition {
    host_header {
      values = [local.host[each.key]]
    }
  }
}

# The redirect names go to the web address, with their path and query.
resource "aws_lb_listener_rule" "redirect" {
  count        = length(var.redirect_names) > 0 ? 1 : 0
  listener_arn = aws_lb_listener.http.arn
  priority     = 30
  action {
    type = "redirect"
    redirect {
      host        = local.host["web"]
      protocol    = "HTTPS"
      port        = "443"
      status_code = "HTTP_301"
    }
  }
  condition {
    host_header {
      values = var.redirect_names
    }
  }
}

# Keycloak's admin console is not public.
resource "aws_lb_listener_rule" "no_keycloak_admin" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10
  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Not found"
      status_code  = "404"
    }
  }
  condition {
    host_header {
      values = [local.host["auth"]]
    }
  }
  condition {
    path_pattern {
      values = ["/admin*"]
    }
  }
}

# Mailpit's inbox (demo and staging), behind the api's address and its own password.
resource "aws_lb_listener_rule" "mailpit" {
  count        = contains(keys(var.targets), "mailpit") ? 1 : 0
  listener_arn = aws_lb_listener.http.arn
  priority     = 20
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this["mailpit"].arn
  }
  condition {
    host_header {
      values = [local.host["api"]]
    }
  }
  condition {
    path_pattern {
      values = ["/mailpit", "/mailpit/*"]
    }
  }
}

# Grafana, behind the api's address and Keycloak's sign-in.
resource "aws_lb_listener_rule" "grafana" {
  count        = contains(keys(var.targets), "grafana") ? 1 : 0
  listener_arn = aws_lb_listener.http.arn
  priority     = 21
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this["grafana"].arn
  }
  condition {
    host_header {
      values = [local.host["api"]]
    }
  }
  condition {
    path_pattern {
      values = ["/grafana", "/grafana/*"]
    }
  }
}

output "alb_security_group_id" {
  value = aws_security_group.alb.id
}

output "target_group_arns" {
  value = { for name, tg in aws_lb_target_group.this : name => tg.arn }
}

output "urls" {
  value = { for address, host in local.host : address => "https://${host}" }
}

# For the names' alias records: each distribution's own name and CloudFront's zone.
output "distributions" {
  value = {
    for address, d in aws_cloudfront_distribution.this :
    address => { domain_name = d.domain_name, zone_id = d.hosted_zone_id }
  }
}

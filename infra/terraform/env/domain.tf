# The environment's own addresses: a certificate for its four names, validated through
# the shared zone (infra/terraform/shared), and alias records pointing the names at the
# CloudFront distributions. Nothing here without a domain.

locals {
  names = var.domain == "" ? {} : {
    web  = var.domain
    api  = "api.${var.domain}"
    auth = "auth.${var.domain}"
    # Umami's dashboard (site analytics): it can't be served under a path such as /umami
    # without its own image, so it has an address of its own.
    analytics = "analytics.${var.domain}"
  }
}

data "aws_route53_zone" "this" {
  count = var.domain != "" ? 1 : 0
  name  = var.dns_zone
}

resource "aws_acm_certificate" "this" {
  count                     = var.domain != "" ? 1 : 0
  provider                  = aws.us_east_1
  domain_name               = local.names.web
  subject_alternative_names = concat([local.names.api, local.names.auth, local.names.analytics], var.redirect_names)
  validation_method         = "DNS"
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "validation" {
  for_each = var.domain == "" ? {} : {
    for option in aws_acm_certificate.this[0].domain_validation_options :
    option.domain_name => option
  }
  zone_id         = data.aws_route53_zone.this[0].zone_id
  name            = each.value.resource_record_name
  type            = each.value.resource_record_type
  records         = [each.value.resource_record_value]
  ttl             = 60
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "this" {
  count                   = var.domain != "" ? 1 : 0
  provider                = aws.us_east_1
  certificate_arn         = aws_acm_certificate.this[0].arn
  validation_record_fqdns = [for record in aws_route53_record.validation : record.fqdn]
}

resource "aws_route53_record" "address" {
  for_each = { for pair in setproduct(keys(local.names), ["A", "AAAA"]) : "${pair[0]}-${pair[1]}" => pair }
  zone_id  = data.aws_route53_zone.this[0].zone_id
  name     = local.names[each.value[0]]
  type     = each.value[1]
  alias {
    name                   = module.ingress.distributions[each.value[0]].domain_name
    zone_id                = module.ingress.distributions[each.value[0]].zone_id
    evaluate_target_health = false
  }
}

# The names that redirect to the console, on its distribution.
resource "aws_route53_record" "redirect" {
  for_each = var.domain == "" ? {} : { for pair in setproduct(var.redirect_names, ["A", "AAAA"]) : "${pair[0]}-${pair[1]}" => pair }
  zone_id  = data.aws_route53_zone.this[0].zone_id
  name     = each.value[0]
  type     = each.value[1]
  alias {
    name                   = module.ingress.distributions["web"].domain_name
    zone_id                = module.ingress.distributions["web"].zone_id
    evaluate_target_health = false
  }
}

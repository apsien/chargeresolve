# The project page: the zone's own name, chargeresolve.appliedaieng.com, served by GitHub Pages
# from site/ (.github/workflows/pages.yml), up whether or not an environment is. The environments
# leave this name alone (the demo's redirect_names don't include it).

# GitHub Pages' addresses for a custom domain at a zone's apex.
resource "aws_route53_record" "pages" {
  for_each = {
    A    = ["185.199.108.153", "185.199.109.153", "185.199.110.153", "185.199.111.153"]
    AAAA = ["2606:50c0:8000::153", "2606:50c0:8001::153", "2606:50c0:8002::153", "2606:50c0:8003::153"]
  }
  zone_id = aws_route53_zone.chargeresolve.zone_id
  name    = var.zone_name
  type    = each.key
  ttl     = 3600
  records = each.value
}

# The value GitHub gives when the domain is added to the account's verified domains (Settings →
# Pages), so no other account's Pages site can claim the name. Not a secret. Empty: no record.
variable "github_pages_verification" {
  type    = string
  default = "306f980a3bd2057d00b55806dea86d"
}

resource "aws_route53_record" "pages_verification" {
  count   = var.github_pages_verification != "" ? 1 : 0
  zone_id = aws_route53_zone.chargeresolve.zone_id
  name    = "_github-pages-challenge-apsien.${var.zone_name}"
  type    = "TXT"
  ttl     = 3600
  records = [var.github_pages_verification]
}

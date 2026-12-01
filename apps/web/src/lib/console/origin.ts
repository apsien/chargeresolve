// The console's own address, for its redirects (sign-in, sign-out) and the tour's links.

import type { NextRequest } from "next/server";

/** The address the browser used for this app: from the Host header, or the load balancer's
 * X-Forwarded-Host and X-Forwarded-Proto. On AWS, CloudFront reaches the load balancer over
 * plain HTTP and the load balancer says so in X-Forwarded-Proto, so CloudFront's own
 * CloudFront-Forwarded-Proto (the viewer's: https) comes first. A forged host can't take a
 * sign-in elsewhere: the identity provider accepts only its registered redirects. */
export function publicOrigin(request: NextRequest): string {
  return originOf(request.headers, request.nextUrl.origin);
}

/** The same, from a request's headers (a page has its headers, not the request). */
export function originOf(headers: Headers, fallback: string): string {
  const host = headers.get("x-forwarded-host") ?? headers.get("host");
  if (!host) {
    return fallback;
  }
  const proto =
    headers.get("cloudfront-forwarded-proto") ??
    headers.get("x-forwarded-proto") ??
    new URL(fallback).protocol.replace(":", "");
  return `${proto.split(",")[0].trim()}://${host.split(",")[0].trim()}`;
}

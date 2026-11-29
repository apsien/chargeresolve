// The console's own address, for its redirects (sign-in, sign-out).

import type { NextRequest } from "next/server";

/** The address the browser used for this app: from the Host header, or a proxy's
 * X-Forwarded-Host and X-Forwarded-Proto. A forged host can't take a sign-in elsewhere: the
 * identity provider accepts only its registered redirects. */
export function publicOrigin(request: NextRequest): string {
  const headers = request.headers;
  const fallback = request.nextUrl.origin;
  const host = headers.get("x-forwarded-host") ?? headers.get("host");
  if (!host) {
    return fallback;
  }
  const proto = headers.get("x-forwarded-proto") ?? new URL(fallback).protocol.replace(":", "");
  return `${proto.split(",")[0].trim()}://${host.split(",")[0].trim()}`;
}

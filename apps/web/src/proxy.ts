// Runs before every console page: the user must be signed in (otherwise off to sign in), and
// an access token about to expire is refreshed here, since pages can read cookies but not
// set them.

import { NextResponse, type NextRequest } from "next/server";

import { needsRefresh, refreshed } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import {
  COOKIE_OPTIONS,
  SESSION_COOKIE,
  SESSION_MAX_AGE,
  type Session,
  seal,
  unseal,
} from "@/lib/console/session";

export async function proxy(request: NextRequest) {
  const login = new URL("/auth/login", publicOrigin(request));
  login.searchParams.set("returnTo", request.nextUrl.pathname + request.nextUrl.search);
  let session = unseal<Session>(request.cookies.get(SESSION_COOKIE)?.value);
  if (session && needsRefresh(session)) {
    session = await refreshed(session);
    if (session) {
      // The page reads the new token from the request; the browser keeps it from the response.
      const sealed = seal(session);
      request.cookies.set(SESSION_COOKIE, sealed);
      const response = NextResponse.next({ request: { headers: request.headers } });
      response.cookies.set(SESSION_COOKIE, sealed, { ...COOKIE_OPTIONS, maxAge: SESSION_MAX_AGE });
      return response;
    }
  }
  return session ? NextResponse.next() : NextResponse.redirect(login);
}

export const config = { matcher: ["/console/:path*"] };

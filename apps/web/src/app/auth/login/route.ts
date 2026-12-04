// Starts a console sign-in: off to the identity provider, which comes back to /auth/callback.

import { NextResponse, type NextRequest } from "next/server";

import { authorizeUrl, callbackUrl, newLogin, safeReturnTo } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import { COOKIE_OPTIONS, LOGIN_MAX_AGE, type Login, loginCookie, seal } from "@/lib/console/session";

export async function GET(request: NextRequest) {
  const returnTo = safeReturnTo(request.nextUrl.searchParams.get("returnTo"));
  const { state, verifier, challenge } = newLogin();
  const url = await authorizeUrl(callbackUrl(publicOrigin(request)), state, challenge);
  const response = NextResponse.redirect(url);
  response.cookies.set(loginCookie(state)!, seal({ state, verifier, returnTo } satisfies Login), {
    ...COOKIE_OPTIONS,
    maxAge: LOGIN_MAX_AGE,
  });
  return response;
}

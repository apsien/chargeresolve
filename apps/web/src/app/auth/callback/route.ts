// The identity provider sends the user back here with a code, exchanged for their tokens.

import { NextResponse, type NextRequest } from "next/server";

import { callbackUrl, exchangeCode } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import {
  COOKIE_OPTIONS,
  ID_COOKIE,
  type Login,
  SESSION_COOKIE,
  SESSION_MAX_AGE,
  loginCookie,
  seal,
  unseal,
} from "@/lib/console/session";

export async function GET(request: NextRequest) {
  const params = request.nextUrl.searchParams;
  // This sign-in's own cookie, by the state it went out with.
  const cookie = loginCookie(params.get("state"));
  const login = cookie ? unseal<Login>(request.cookies.get(cookie)?.value) : null;
  const code = params.get("code");
  const failed = new URL("/auth/failed", publicOrigin(request));
  if (!cookie || !login || !code || params.get("state") !== login.state) {
    return NextResponse.redirect(failed);
  }
  let signedIn;
  try {
    signedIn = await exchangeCode(code, login.verifier, callbackUrl(publicOrigin(request)));
  } catch (error) {
    console.error("Console sign-in failed:", error);
    return NextResponse.redirect(failed);
  }
  const response = NextResponse.redirect(new URL(login.returnTo, publicOrigin(request)));
  const options = { ...COOKIE_OPTIONS, maxAge: SESSION_MAX_AGE };
  response.cookies.set(SESSION_COOKIE, seal(signedIn.session), options);
  if (signedIn.idToken) {
    response.cookies.set(ID_COOKIE, seal(signedIn.idToken), options);
  }
  response.cookies.delete(cookie);
  return response;
}

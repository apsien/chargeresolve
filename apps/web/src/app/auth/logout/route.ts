// Signs out of the console and of the identity provider, then back to the console, which
// (signed out) goes on to its sign-in page: ready for the next person.

import { NextResponse, type NextRequest } from "next/server";

import { signOutUrl } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import { ID_COOKIE, SESSION_COOKIE, unseal } from "@/lib/console/session";

export async function POST(request: NextRequest) {
  const consolePage = new URL("/console", publicOrigin(request));
  const idToken = unseal<string>(request.cookies.get(ID_COOKIE)?.value) ?? undefined;
  // Without the identity provider, at least the console's own session ends.
  const url = await signOutUrl(idToken, consolePage.href).catch(() => null);
  const response = NextResponse.redirect(url ?? consolePage, 303);
  response.cookies.delete(SESSION_COOKIE);
  response.cookies.delete(ID_COOKIE);
  return response;
}

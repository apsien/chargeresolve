// Console sign-in with the identity provider (Keycloak locally): the OpenID Connect
// authorization code flow with PKCE, done by the Next.js server as a confidential client.

import "server-only";

import { createHash, randomBytes } from "node:crypto";

import type { Session } from "./session";

const ISSUER = process.env.CONSOLE_OIDC_ISSUER ?? "http://localhost:8181/realms/chargeresolve";
const CLIENT_ID = process.env.CONSOLE_OIDC_CLIENT_ID ?? "chargeresolve-console";
// The local realm's secret (infra/compose/keycloak); set the real one anywhere else.
const CLIENT_SECRET = process.env.CONSOLE_OIDC_CLIENT_SECRET ?? "chargeresolve-console-local-secret";
const REFRESH_BEFORE_MS = 30_000; // refresh an access token this long before it expires

type Endpoints = {
  authorization_endpoint: string;
  token_endpoint: string;
  end_session_endpoint?: string;
};
type Tokens = { access_token: string; refresh_token: string; expires_in: number; id_token?: string };

let endpoints: Endpoints | null = null;

async function discover(): Promise<Endpoints> {
  if (!endpoints) {
    const response = await fetch(`${ISSUER}/.well-known/openid-configuration`);
    if (!response.ok) {
      throw new Error(`Couldn't reach the identity provider at ${ISSUER} (${response.status})`);
    }
    endpoints = (await response.json()) as Endpoints;
  }
  return endpoints;
}

export function newLogin(): { state: string; verifier: string; challenge: string } {
  const verifier = randomBytes(32).toString("base64url");
  return {
    state: randomBytes(16).toString("base64url"),
    verifier,
    challenge: createHash("sha256").update(verifier).digest("base64url"),
  };
}

export async function authorizeUrl(redirectUri: string, state: string, challenge: string) {
  const url = new URL((await discover()).authorization_endpoint);
  url.search = new URLSearchParams({
    client_id: CLIENT_ID,
    redirect_uri: redirectUri,
    response_type: "code",
    scope: "openid profile email",
    state,
    code_challenge: challenge,
    code_challenge_method: "S256",
  }).toString();
  return url;
}

export async function exchangeCode(code: string, verifier: string, redirectUri: string) {
  const tokens = await token({
    grant_type: "authorization_code",
    code,
    code_verifier: verifier,
    redirect_uri: redirectUri,
  });
  return { session: toSession(tokens), idToken: tokens.id_token };
}

/** A session with a fresh access token, or null if the identity provider ended it. */
export async function refreshed(current: Session): Promise<Session | null> {
  try {
    return toSession(
      await token({ grant_type: "refresh_token", refresh_token: current.refreshToken }),
    );
  } catch {
    return null;
  }
}

export function needsRefresh(current: Session): boolean {
  return current.expiresAt - Date.now() < REFRESH_BEFORE_MS;
}

export async function signOutUrl(idToken: string | undefined, returnTo: string) {
  const endpoint = (await discover()).end_session_endpoint;
  if (!endpoint) {
    return null;
  }
  const url = new URL(endpoint);
  url.search = new URLSearchParams({
    client_id: CLIENT_ID,
    post_logout_redirect_uri: returnTo,
    ...(idToken ? { id_token_hint: idToken } : {}),
  }).toString();
  return url;
}

async function token(body: Record<string, string>): Promise<Tokens> {
  const response = await fetch((await discover()).token_endpoint, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      Authorization: `Basic ${Buffer.from(`${CLIENT_ID}:${CLIENT_SECRET}`).toString("base64")}`,
    },
    body: new URLSearchParams(body),
    cache: "no-store",
  });
  if (!response.ok) {
    throw new Error(`The identity provider refused the token request (${response.status})`);
  }
  return (await response.json()) as Tokens;
}

function toSession(tokens: Tokens): Session {
  return {
    accessToken: tokens.access_token,
    refreshToken: tokens.refresh_token,
    expiresAt: Date.now() + tokens.expires_in * 1000,
  };
}

export function callbackUrl(origin: string): string {
  return `${origin}/auth/callback`;
}

/** Where to go after signing in: a console page, never another site. */
export function safeReturnTo(path: string | null | undefined): string {
  return path && /^\/console(\/|$|\?)/.test(path) ? path : "/console";
}

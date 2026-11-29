// The console's sign-in session, kept in encrypted http-only cookies so the browser never
// holds a token (DESIGN.md section 6.5). AES-256-GCM with a key from CONSOLE_SESSION_SECRET.
//   chargeresolve_console        the access and refresh tokens, and when the access token expires
//   chargeresolve_console_id     the ID token, only for signing out of the identity provider
//   chargeresolve_console_login  the state and PKCE verifier while a sign-in is under way

import "server-only";

import { createCipheriv, createDecipheriv, createHash, randomBytes } from "node:crypto";

export const SESSION_COOKIE = "chargeresolve_console";
export const ID_COOKIE = "chargeresolve_console_id";
export const LOGIN_COOKIE = "chargeresolve_console_login";
export const SESSION_MAX_AGE = 10 * 60 * 60; // the identity provider's session lasts this long
export const LOGIN_MAX_AGE = 10 * 60;

export type Session = { accessToken: string; refreshToken: string; expiresAt: number };
export type Login = { state: string; verifier: string; returnTo: string };

export const COOKIE_OPTIONS = {
  httpOnly: true,
  sameSite: "lax",
  secure: process.env.NODE_ENV === "production", // only over HTTPS in production
  path: "/",
} as const;

function key(): Buffer {
  const secret = process.env.CONSOLE_SESSION_SECRET;
  if (!secret || secret.length < 32) {
    throw new Error(
      "CONSOLE_SESSION_SECRET is not set (32 characters or more): add it to apps/web/.env.local",
    );
  }
  return createHash("sha256").update(secret).digest();
}

export function seal(value: unknown): string {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key(), iv);
  const data = Buffer.concat([cipher.update(JSON.stringify(value), "utf8"), cipher.final()]);
  return Buffer.concat([iv, cipher.getAuthTag(), data]).toString("base64url");
}

/** The sealed value, or null if it was altered or sealed with another secret. */
export function unseal<T>(sealed: string | undefined): T | null {
  if (!sealed) {
    return null;
  }
  try {
    const raw = Buffer.from(sealed, "base64url");
    const decipher = createDecipheriv("aes-256-gcm", key(), raw.subarray(0, 12));
    decipher.setAuthTag(raw.subarray(12, 28));
    const data = Buffer.concat([decipher.update(raw.subarray(28)), decipher.final()]);
    return JSON.parse(data.toString("utf8")) as T;
  } catch {
    return null;
  }
}

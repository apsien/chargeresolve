// The demo's published password (Terraform's public_password), shown on the tour in place of
// asking the host. Read per request: the same image runs in every environment, and only the
// demo's web service is given it.

export const CONSOLE_PHRASE = "the console password from your host";
export const INBOX_PHRASE = "the inbox password from your host";

export function publicPassword(): string | undefined {
  return process.env.CHARGERESOLVE_PUBLIC_PASSWORD || undefined;
}

/** The tour's text with the published password in place of asking the host, if there is one. */
export function withPublicPassword(guide: string, password: string | undefined): string {
  if (!password) return guide;
  const shown = `the password \`${password}\``;
  return guide.replaceAll(CONSOLE_PHRASE, shown).replaceAll(INBOX_PHRASE, shown);
}

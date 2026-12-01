import type { Page } from "@playwright/test";

// Signs in through the stand-in identity provider's form (tests/mock-api.mjs).
export async function signIn(page: Page, user: string, path = "/console") {
  await page.goto(path);
  await page.fill("#username", user);
  await page.click("#kc-login");
  // The page's scripts loaded, so its forms act in place rather than as plain posts.
  await page.waitForLoadState("networkidle");
}

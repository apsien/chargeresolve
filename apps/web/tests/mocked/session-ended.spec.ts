import { type Page, expect, test } from "@playwright/test";

import { signIn } from "./sign-in";

// The console when the identity provider's sign-in session has ended elsewhere (signed out
// from another app, or idle too long): it can't renew its tokens. As `robin`, whose tokens
// last 31 seconds, so the console renews them on every request (tests/mock-api.mjs). The
// tests share robin, so they run one after another.

const MOCK = "http://localhost:3159";
const QUEUE = "/console/larkfield-outdoor";

test.describe.configure({ mode: "serial", timeout: 120_000 });

async function endSession(page: Page, signedInElsewhereAs?: string) {
  await page.request.post(`${MOCK}/oidc/end-session?user=robin`);
  await page.context().clearCookies({ name: "mock_oidc_session" });
  if (signedInElsewhereAs) {
    await page.context().addCookies([
      { name: "mock_oidc_session", value: signedInElsewhereAs, domain: "localhost", path: "/oidc" },
    ]);
  }
}

test("the queue's own refresh, the session ended, goes to sign in", async ({ page }) => {
  await signIn(page, "robin", QUEUE);
  await expect(page.getByText("Robin Hale")).toBeVisible();

  await endSession(page);
  // The queue refreshes itself every 30 seconds.
  await expect(page.locator("#username")).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText("Sign-in didn't work")).toHaveCount(0);
});

test("the queue's own refresh, signed in as someone else elsewhere, follows them", async ({ page }) => {
  await signIn(page, "robin", QUEUE);
  await expect(page.getByText("Robin Hale")).toBeVisible();

  await endSession(page, "alex");
  await expect(page.getByText("Alex Morgan")).toBeVisible({ timeout: 60_000 });
  await expect(page).toHaveURL(QUEUE);
  await expect(page.getByText("Sign-in didn't work")).toHaveCount(0);
});

test("a move within the console, signed in as someone else elsewhere, follows them", async ({ page }) => {
  await signIn(page, "robin", QUEUE);
  await expect(page.getByText("Robin Hale")).toBeVisible();

  await endSession(page, "alex");
  // Past the last token's first second, when the console renews it (and can't).
  await page.waitForTimeout(2_000);
  await page.getByRole("link", { name: "All" }).click();
  await expect(page.getByText("Alex Morgan")).toBeVisible({ timeout: 30_000 });
  await expect(page).toHaveURL(`${QUEUE}?show=all`);
  await expect(page.getByText("Sign-in didn't work")).toHaveCount(0);
});

test("two sign-ins at once, in two tabs, both complete", async ({ page }) => {
  await signIn(page, "robin", QUEUE);
  const other = await page.context().newPage();
  await other.goto(QUEUE);
  await expect(other.getByText("Robin Hale")).toBeVisible();

  await endSession(page);
  // Past the last token's first second, when the console renews it (and can't).
  await page.waitForTimeout(2_000);
  // Each tab is sent to sign in; the second starts before the first completes.
  await page.goto(QUEUE);
  await expect(page.locator("#username")).toBeVisible();
  await other.goto(QUEUE);
  await expect(other.locator("#username")).toBeVisible();

  for (const tab of [page, other]) {
    await tab.fill("#username", "robin");
    await tab.click("#kc-login");
    await expect(tab.getByText("Robin Hale")).toBeVisible();
    await expect(tab.getByText("Sign-in didn't work")).toHaveCount(0);
  }
});

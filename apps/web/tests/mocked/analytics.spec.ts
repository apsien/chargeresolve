import { type Page, expect, test } from "@playwright/test";

import { signIn } from "./sign-in";

// Site analytics, with the stand-in for Umami's script (tests/mock-api.mjs), which records in
// window.counted what Umami's would send.

const counted = (page: Page) =>
  page.evaluate(() => (window as unknown as { counted?: string[] }).counted ?? []);

test("the home page and the tour are counted, through the app's own address", async ({ page }) => {
  const script = page.waitForRequest("**/stats/script.js");
  await page.goto("/");

  await script;
  await expect.poll(() => counted(page)).toEqual(["/"]);
  await expect(page.getByText("Visits to these pages are counted, without cookies")).toBeVisible();

  await page.goto("/try?utm_source=test-link");
  await expect.poll(() => counted(page)).toEqual(["/try"]);
  expect(await page.context().cookies()).toEqual([]);
});

test("the console and sign-in are not counted", async ({ page }) => {
  await page.goto("/");
  await expect.poll(() => counted(page)).toEqual(["/"]);

  // After moving on within the app, the filter drops what Umami's script would send.
  const kept = await page.evaluate(() => {
    const filter = (
      window as unknown as { chargeresolveAnalyticsFilter: (t: string, p: object) => object | null }
    ).chargeresolveAnalyticsFilter;
    return ["/console", "/console/larkfield-outdoor", "/auth/login", "/try", "/"].filter(
      (path) => filter("event", { url: `http://localhost:3150${path}` }) !== null,
    );
  });
  expect(kept).toEqual(["/try", "/"]);

  // The console's pages don't load it at all.
  await signIn(page, "sam");
  await expect(page.locator('script[src="/analytics.js"]')).toHaveCount(0);
});

test("/stats passes on Umami's script and reports, nothing else", async ({ request }) => {
  expect((await request.get("/stats/script.js")).status()).toBe(200);
  expect((await request.post("/stats/api/auth/login", { data: {} })).status()).toBe(404);
  expect((await request.get("/stats/api/websites")).status()).toBe(404);
  expect((await request.get("/stats/api/send")).status()).toBe(404);
});

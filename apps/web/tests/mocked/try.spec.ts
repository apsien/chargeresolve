import { expect, test } from "@playwright/test";

import { signIn } from "./sign-in";

// The demo's public pages (the home page and the tour) and the queue's sample disputes, against
// the stand-in API (tests/mock-api.mjs).

const MOCK_API = "http://localhost:3159";

test("the home page says what ChargeResolve is and leads to the tour, without signing in", async ({
  page,
}) => {
  await page.goto("/");

  await expect(page.getByRole("heading", { name: "ChargeResolve" })).toBeVisible();
  await page.getByRole("link", { name: "Take the tour" }).click();
  await expect(page).toHaveURL(/\/try$/);
  await expect(page.getByRole("heading", { name: "Try ChargeResolve" })).toBeVisible();
});

test("the tour links to this environment's own addresses", async ({ page }) => {
  await page.goto("/try");

  const console = page.getByRole("link", { name: "https://demo.chargeresolve.appliedaieng.com/console" });
  await expect(console).toHaveCount(0); // the demo's address, replaced
  await expect(page.locator('a[href="http://localhost:3150/console"]').first()).toBeVisible();
  await expect(page.locator('a[href="http://localhost:3101/"]').first()).toBeVisible(); // Grafana
  await expect(page.locator('a[href="http://localhost:8125/"]').first()).toBeVisible(); // the inbox
  await expect(page.locator('a[href^="https://api.demo."]')).toHaveCount(0);
});

test("the tour's sign-ins are the demo's: sam and alex, not the Stripe merchant's kim", async ({ page }) => {
  await page.goto("/try");

  const signIns = page.getByRole("table").filter({ hasText: "Sign-in" });
  await expect(signIns.getByRole("cell", { name: "sam", exact: true })).toBeVisible();
  await expect(signIns.getByRole("cell", { name: "alex", exact: true })).toBeVisible();
  await expect(page.getByText("kim", { exact: true })).toHaveCount(0);
});

test("an analyst opens sample disputes, up to the limit", async ({ page }) => {
  await page.request.post(`${MOCK_API}/test/samples/reset`);
  await signIn(page, "sam", "/console/larkfield-outdoor");
  const form = page.getByRole("form", { name: "Open a sample dispute" });

  await form.getByLabel("A customer's message tries to instruct the agents").check();
  await form.getByRole("button", { name: "Open" }).click();
  await expect(form.getByRole("status")).toContainText("Opened dp_0101");
  for (const id of ["dp_0102", "dp_0103"]) {
    await form.getByRole("button", { name: "Open" }).click();
    await expect(form.getByRole("status")).toContainText(`Opened ${id}`);
  }
  await form.getByRole("button", { name: "Open" }).click();

  await expect(form.getByRole("alert")).toContainText("still need a response: decide one first");
});

test("the Stripe merchant's queue offers no sample disputes", async ({ page }) => {
  await signIn(page, "kim");

  await expect(page.getByRole("heading", { name: "Larkfield Outdoor (Stripe)" })).toBeVisible();
  await expect(page.getByRole("form", { name: "Open a sample dispute" })).toHaveCount(0);
});

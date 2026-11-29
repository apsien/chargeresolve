import { type Page, expect, test } from "@playwright/test";

// The console against the stand-in identity provider and API (tests/mock-api.mjs).

const MOCK_API = "http://localhost:3159";

async function signIn(page: Page, user: string, path = "/console") {
  await page.goto(path);
  await page.fill("#username", user);
  await page.click("#kc-login");
  // The page's scripts loaded, so its forms act in place rather than as plain posts.
  await page.waitForLoadState("networkidle");
}

async function decisionsOn(page: Page, dispute: string) {
  const response = await page.request.get(`${MOCK_API}/test/decisions?dispute=${dispute}`);
  return (await response.json()) as { body: Record<string, unknown>; by: string }[];
}

test("asks to sign in, then shows the user and their merchants", async ({ page }) => {
  await signIn(page, "sam");

  await expect(page).toHaveURL("/console");
  await expect(page.locator('[data-slot="user"]')).toHaveText("Sam Rivera (analyst)");
  await expect(page.getByRole("link", { name: /Larkfield Outdoor \(Stripe\)/ })).toBeVisible();
  await page.getByRole("link", { name: /^Larkfield Outdoor Disputes/ }).click();
  await expect(page).toHaveURL("/console/larkfield-outdoor");
  // The tokens are in http-only cookies: page scripts can't read them.
  const cookies = await page.context().cookies();
  expect(cookies.find((c) => c.name === "chargeresolve_console")?.httpOnly).toBe(true);
  expect(await page.evaluate(() => document.cookie)).not.toContain("chargeresolve_console");
});

test("behind CloudFront, sign-in comes back to the HTTPS address", async ({ request }) => {
  // The load balancer behind CloudFront is reached over HTTP and says so; CloudFront's header wins.
  const response = await request.get("/auth/login", {
    headers: {
      host: "demo.example.com",
      "x-forwarded-proto": "http",
      "cloudfront-forwarded-proto": "https",
    },
    maxRedirects: 0,
  });

  const authorize = new URL(response.headers()["location"]);
  expect(authorize.searchParams.get("redirect_uri")).toBe("https://demo.example.com/auth/callback");
});

test("a user with one merchant goes straight to its disputes", async ({ page }) => {
  await signIn(page, "kim");

  await expect(page).toHaveURL("/console/larkfield-outdoor-stripe");
  await expect(page.getByRole("heading", { name: "Larkfield Outdoor (Stripe)" })).toBeVisible();
});

test("goes back to the page asked for after signing in", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor-stripe?show=all");

  await expect(page).toHaveURL("/console/larkfield-outdoor-stripe?show=all");
  await expect(page.getByRole("link", { name: "All" })).toHaveAttribute("aria-current", "page");
});

test("signing out ends the session and asks to sign in again", async ({ page }) => {
  await signIn(page, "sam");

  await page.getByRole("button", { name: "Sign out" }).click();

  await expect(page.locator("#username")).toBeVisible();
  expect((await page.context().cookies()).map((c) => c.name)).not.toContain("chargeresolve_console");
});

test("an altered session cookie means signing in again", async ({ page, context }) => {
  await context.addCookies([
    { name: "chargeresolve_console", value: "not-a-session", url: "http://localhost:3150" },
  ]);

  await page.goto("/console");

  await expect(page.locator("#username")).toBeVisible();
});

test("a user without a console role is told so", async ({ page }) => {
  await signIn(page, "nobody");

  await expect(page.locator("main").getByRole("alert")).toContainText("no console role");
});

test("another merchant's pages are not found", async ({ page }) => {
  await signIn(page, "kim");

  const response = await page.goto("/console/larkfield-outdoor");

  expect(response?.status()).toBe(404);
});

test("the queue lists disputes awaiting a decision soonest first, under a day in red", async ({ page }) => {
  await signIn(page, "kim", "/console/larkfield-outdoor-stripe");

  const rows = page.locator("tbody tr");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toHaveAttribute("data-dispute", "du_0001");
  await expect(rows.nth(1)).toHaveAttribute("data-dispute", "du_0002");
  await expect(rows.nth(0).locator('[data-slot="time-left"]')).toHaveAttribute("data-urgent", "true");
  await expect(rows.nth(0).locator('[data-slot="time-left"]')).toHaveText("10h 0m");
  await expect(rows.nth(1).locator('[data-slot="time-left"]')).not.toHaveAttribute("data-urgent");
  await expect(rows.nth(1)).toContainText("Awaiting approval");

  await page.getByRole("link", { name: "All" }).click();

  await expect(rows).toHaveCount(3);
  await expect(page.locator('tr[data-dispute="du_0003"]')).toContainText("Won");
});

test("the review page shows the draft beside its sources, and a source opens its record", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0007");

  await expect(page.locator('[data-slot="recommends"]')).toContainText("Fight");
  await expect(page.locator('[data-slot="requirements"]')).toContainText("Met: Delivered in city");
  const field = page.locator('[data-field="shipping_date"]');
  await expect(field).toContainText("Shipped on 3 November.");
  await expect(page.locator('[data-slot="review"]')).toContainText("Name the carrier in shipping_date.");
  await expect(page.locator('[data-slot="dropped"]')).toContainText("order:ord_9999");

  const source = field.locator('[data-source="tracking:ord_1001:1"]');
  await source.locator("summary").click();
  await expect(source.locator("pre")).toContainText('"status": "shipped"');
  // Only the choices the API offers.
  const decide = page.locator('[data-slot="decision"]');
  await expect(decide.getByRole("button")).toHaveText(["Approve and submit", "Edit", "Accept the dispute", "Drop"]);
});

test("approve submits the draft, recorded under the signed-in user", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0001");

  await page.getByRole("button", { name: "Approve and submit" }).click();

  await expect(page.locator('[data-slot="decided"]')).toContainText("the run is now submitted");
  await expect(page.locator('[data-slot="decision-made"]')).toContainText("Approved by sam");
  const sent = await decisionsOn(page, "dp_0001");
  expect(sent).toEqual([{ body: { action: "approve", reason: null, fields: null }, by: "sam", at: expect.any(String) }]);
});

test("an edit sends the analyst's fields and shows its warnings", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0002");

  await page.getByRole("button", { name: "Edit" }).click();
  await page.getByLabel("Shipping date", { exact: true }).fill("Shipped with Parcelwise on 3 November.");
  await page.getByLabel("Sources for shipping date").fill("tracking:ord_1001:1\ntracking:ord_1001:9");
  await page.getByRole("button", { name: "Save the edit and submit" }).click();

  await expect(page.locator('[data-slot="warnings"]')).toContainText("tracking:ord_1001:9, which no tool returned");
  const [sent] = await decisionsOn(page, "dp_0002");
  expect(sent.body).toEqual({
    action: "edit",
    reason: null,
    fields: {
      product_description: { text: "A two-person tent, model Ridgeline 2.", sources: ["order:ord_1001"] },
      shipping_date: {
        text: "Shipped with Parcelwise on 3 November.",
        sources: ["tracking:ord_1001:1", "tracking:ord_1001:9"],
      },
    },
  });
});

test("accept asks to confirm before it's sent", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0003");
  const decide = page.locator('[data-slot="decision"]');
  await expect(decide.getByRole("button")).toHaveText(["Accept the dispute", "Fight", "Drop"]);

  await page.getByRole("button", { name: "Accept the dispute" }).click();
  expect(await decisionsOn(page, "dp_0003")).toEqual([]);
  await page.getByRole("button", { name: "Yes, accept the dispute" }).click();

  await expect(page.locator('[data-slot="decided"]')).toContainText("the run is now accepted");
  expect((await decisionsOn(page, "dp_0003"))[0].body.action).toBe("accept");
});

test("fight on an accept recommendation sends the reason", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0004");

  await page.getByLabel("Reason").fill("The customer signed for it.");
  await page.getByRole("button", { name: "Fight" }).click();

  await expect(page.locator('[data-slot="decided"]')).toBeVisible();
  const [sent] = await decisionsOn(page, "dp_0004");
  expect(sent.body).toEqual({ action: "fight", reason: "The customer signed for it.", fields: null });
});

test("drop sends the reason", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0005");

  await page.getByLabel("Reason").fill("Duplicate of another dispute.");
  await page.getByRole("button", { name: "Drop" }).click();

  await expect(page.locator('[data-slot="decided"]')).toContainText("the run is now dropped");
  expect((await decisionsOn(page, "dp_0005"))[0].body).toEqual({
    action: "drop",
    reason: "Duplicate of another dispute.",
    fields: null,
  });
});

test("a refusal shows the API's message", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor/disputes/dp_0006");

  await page.getByRole("button", { name: "Approve and submit" }).click();

  await expect(page.locator('[data-slot="refused"]')).toHaveText(
    "dp_0006:run-1 isn't awaiting approval: it's submitted",
  );
});

test("an analyst isn't offered the dashboard and is told it needs the supervisor role", async ({ page }) => {
  await signIn(page, "sam", "/console/larkfield-outdoor");
  await expect(page.getByRole("navigation", { name: "Merchant views" }).getByRole("link")).toHaveText(["Disputes"]);

  await page.goto("/console/larkfield-outdoor/dashboard");

  await expect(page.locator('[data-slot="role-needed"]')).toHaveText(
    "The dashboard needs the supervisor role. You're signed in as an analyst.",
  );
});

test("a supervisor sees the dashboard and changes its period", async ({ page }) => {
  await signIn(page, "alex", "/console/larkfield-outdoor");
  await page.getByRole("link", { name: "Dashboard" }).click();

  await expect(page.locator('[data-slot="recovered"]')).toContainText("$252.00");
  await expect(page.locator('[data-slot="cost"]')).toContainText("$0.11");
  await expect(page.locator('[data-slot="wait-median"]')).toContainText("30m");
  await expect(page.locator('[data-slot="by-decider"]')).toContainText("Analyst");
  await expect(page.locator('[data-slot="outcomes"]')).toContainText("Won");

  await page.getByRole("link", { name: "7 days" }).click();

  await expect(page).toHaveURL("/console/larkfield-outdoor/dashboard?days=7");
  await expect(page.locator('[data-slot="recovered"]')).toContainText("$58.80");
});

import { defineConfig, devices } from "@playwright/test";

// The console against canned API answers (tests/mocked): a test server on :3150 with a
// stand-in API and identity provider on :3159 (tests/mock-api.mjs), for the calls the
// Next.js server makes. Apart from `make run-web`'s :3100, with its own build dir. No
// models, no cost.
const MOCK_API = "http://localhost:3159";

export default defineConfig({
  testDir: "tests/mocked",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? "github" : "list",
  use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:3150", trace: "retain-on-failure" },
  // The dev server compiles each page the first time it's asked for, which, with the tests in
  // parallel or on a slow runner, can take longer than the default 5 seconds.
  expect: { timeout: 15_000 },
  webServer: [
    { command: "node tests/mock-api.mjs", url: `${MOCK_API}/healthz`, reuseExistingServer: false },
    {
      command: "pnpm exec next dev --port 3150",
      url: "http://localhost:3150/auth/failed",
      reuseExistingServer: false,
      timeout: 120_000,
      env: {
        CHARGERESOLVE_API_URL: MOCK_API,
        NEXT_DIST_DIR: ".next-test",
        CONSOLE_OIDC_ISSUER: `${MOCK_API}/oidc`,
        CONSOLE_SESSION_SECRET: "test-session-secret-0123456789abcdef",
        CHARGERESOLVE_ANALYTICS_WEBSITE_ID: "test-website",
        CHARGERESOLVE_ANALYTICS_URL: `${MOCK_API}/umami`,
        // As on the demo, so the tour shows it (tests/mocked/try.spec.ts).
        CHARGERESOLVE_PUBLIC_PASSWORD: "test-public-password",
      },
    },
  ],
});

import { defineConfig, devices } from "@playwright/test"

// The M1 Console owner starts/stops its own Vite process on the checked task port.
export default defineConfig({
  testDir: ".",
  testMatch: "console-dsh-investigation.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  reporter: "line",
  outputDir: "../test-results/dsh-m1-contract-fixture",
  use: {baseURL: "http://127.0.0.1:4187", channel: "chromium", trace: "retain-on-failure"},
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
})

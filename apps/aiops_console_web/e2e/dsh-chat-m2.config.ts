import { defineConfig, devices } from "@playwright/test"

// Supervisor-authorized isolated fixture window; its Vite is started and stopped explicitly.
export default defineConfig({
  testDir: ".",
  testMatch: ["console-dsh-chat-m2.spec.ts", "console-dsh-analysis.spec.ts", "console-chat-management.spec.ts"],
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 60_000,
  reporter: "line",
  outputDir: "../test-results/dsh-m2-contract-fixture",
  use: {baseURL: "http://127.0.0.1:4189", trace: "retain-on-failure"},
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
})

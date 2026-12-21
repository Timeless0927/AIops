import { defineConfig, devices } from "@playwright/test"
import { fileURLToPath } from "node:url"

const runLabel = (process.env.LEGACY_CHAT_EXIT_RUN ?? `run-${new Date().toISOString().replace(/[:.]/g, "-")}-${process.pid}`)
  .trim()
  .replace(/[^a-zA-Z0-9._-]+/g, "-") || `run-${process.pid}`

export default defineConfig({
  testDir: ".",
  testMatch: "legacy-chat-exit.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 60_000,
  reporter: "line",
  outputDir: `../test-results/legacy-chat-exit-${runLabel}`,
  use: {baseURL: "http://127.0.0.1:4517", serviceWorkers: "block", trace: "retain-on-failure"},
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
  webServer: {
    command: `${process.execPath} e2e/legacy-chat-exit-vite.mjs`,
    cwd: fileURLToPath(new URL("../", import.meta.url)),
    url: "http://127.0.0.1:4517",
    reuseExistingServer: false,
    timeout: 30_000,
  },
})

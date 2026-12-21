import { defineConfig, devices } from "@playwright/test"
import { fileURLToPath } from "node:url"

export default defineConfig({
  testDir: ".",
  testMatch: "console-dsh-readiness-live.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 180_000,
  expect: {timeout: 15_000},
  reporter: "line",
  outputDir: "../../../.scratch/dsh-readiness/console-evidence/real-k8s-stage2",
  use: {
    baseURL: "http://127.0.0.1:4173",
    // Live login contains local credentials: retain only sanitized request records.
    trace: "off",
    screenshot: "only-on-failure",
  },
  projects: [{name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}}],
  webServer: {
    command: "node e2e/dsh-readiness-vite.mjs",
    cwd: fileURLToPath(new URL("../", import.meta.url)),
    url: "http://127.0.0.1:4173",
    reuseExistingServer: false,
    timeout: 30_000,
  },
})

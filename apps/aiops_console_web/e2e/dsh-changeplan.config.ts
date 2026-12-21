import { defineConfig, devices } from "@playwright/test"
import { fileURLToPath } from "node:url"

const runId = process.env.AIOPS_DSH_CHANGEPLAN_RUN ?? `run-${Date.now()}-${process.pid}`
if (!/^[a-zA-Z0-9_-]+$/.test(runId)) throw new Error("Invalid ChangePlan evidence run name")
process.env.AIOPS_DSH_CHANGEPLAN_RUN = runId
const evidence = fileURLToPath(new URL(`../../../.scratch/dsh-changeplan/.state/${runId}/`, import.meta.url))

export default defineConfig({
  testDir: ".",
  testMatch: "console-dsh-changeplan.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 45_000,
  reporter: [["line"], ["json", {outputFile: `${evidence}/playwright-report.json`}]],
  outputDir: `${evidence}/browser`,
  use: {
    baseURL: "http://127.0.0.1:4321",
    serviceWorkers: "block",
    acceptDownloads: false,
    trace: "retain-on-failure",
  },
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
  webServer: {
    command: "exec node e2e/dsh-changeplan-vite.mjs",
    cwd: fileURLToPath(new URL("../", import.meta.url)),
    url: "http://127.0.0.1:4321",
    reuseExistingServer: false,
    gracefulShutdown: {signal: "SIGTERM", timeout: 5000},
    timeout: 30_000,
    stdout: "pipe",
    stderr: "pipe",
  },
})

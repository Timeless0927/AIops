import { defineConfig, devices } from "@playwright/test"
import { fileURLToPath } from "node:url"

const evidence = fileURLToPath(new URL("../../../.scratch/dsh-handoff/.state/console-evidence/", import.meta.url))
const runId = process.env.AIOPS_DSH_HANDOFF_RUN ?? `run-${Date.now()}`
if (!/^[a-zA-Z0-9_-]+$/.test(runId)) throw new Error("Invalid handoff evidence run name")

// This configuration only discovers the new handoff flow after its contract is frozen.
export default defineConfig({
  testDir: ".",
  testMatch: "console-dsh-handoff.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 60_000,
  reporter: [["line"], ["json", {outputFile: `${evidence}/playwright-report-${runId}.json`}]],
  outputDir: `${evidence}/browser-${runId}`,
  use: {
    baseURL: "http://127.0.0.1:4319",
    serviceWorkers: "block",
    trace: "retain-on-failure",
    acceptDownloads: false,
  },
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
  webServer: {
    command: "node e2e/dsh-handoff-vite.mjs",
    cwd: fileURLToPath(new URL("../", import.meta.url)),
    url: "http://127.0.0.1:4319",
    reuseExistingServer: false,
    timeout: 30_000,
    stdout: "pipe",
    stderr: "pipe",
  },
})

import { defineConfig } from "@playwright/test"
import { fileURLToPath } from "node:url"

const port = Number(process.env.UI4_POLICY_PORT)
const results = process.env.UI4_POLICY_RESULTS
const dist = process.env.UI4_POLICY_DIST
if (!Number.isInteger(port) || port < 1024 || !results || !dist) throw new Error("Owned UI4_POLICY_PORT, UI4_POLICY_RESULTS and UI4_POLICY_DIST are required")

export default defineConfig({
  testDir: ".", testMatch: "console-remediation-policy-approvals.spec.ts", workers: 1, fullyParallel: false,
  retries: 0, forbidOnly: true, timeout: 40000, globalTimeout: 180000,
  reporter: [["line"], ["json", {outputFile: `${results}/report.json`}]], outputDir: results,
  use: {baseURL: `http://127.0.0.1:${port}`, screenshot: "only-on-failure", trace: "retain-on-failure"},
  webServer: {
    cwd: fileURLToPath(new URL("..", import.meta.url)),
    command: `node node_modules/vite/bin/vite.js preview --host 0.0.0.0 --port ${port} --strictPort --outDir "${dist}"`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false, timeout: 20000,
    gracefulShutdown: {signal: "SIGTERM", timeout: 5000},
  },
  projects: [
    {name: "desktop-1440", use: {viewport: {width: 1440, height: 900}}},
    {name: "mobile-390", use: {viewport: {width: 390, height: 844}}},
  ],
})

import { defineConfig } from "@playwright/test"
const port = Number(process.env.UI2_PORT)
if (!Number.isInteger(port) || port < 1024) throw new Error("UI2_PORT must name an owned free port")
export default defineConfig({
  testDir: ".", testMatch: "console-tool-facts.spec.ts", workers: 1, fullyParallel: false, retries: 0, forbidOnly: true,
  timeout: 45000, reporter: [["line"], ["json", {outputFile: process.env.UI2_RESULTS + "/report.json"}]],
  outputDir: process.env.UI2_RESULTS,
  use: {baseURL: "http://127.0.0.1:" + port, trace: "retain-on-failure", screenshot: "only-on-failure"},
  projects: [
    {name: "desktop-1440", use: {browserName: "chromium", viewport: {width: 1440, height: 900}}},
    {name: "mobile-390", use: {browserName: "chromium", viewport: {width: 390, height: 844}}},
  ],
})

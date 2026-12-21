import { defineConfig } from "@playwright/test"

const port = Number(process.env.UI3_PORT)
const results = process.env.UI3_RESULTS
if (!Number.isInteger(port) || port < 1024 || !results) throw new Error("UI3_PORT and UI3_RESULTS must identify the owned fixture window")
export default defineConfig({
  testDir: ".", testMatch: "resource-type-registration.spec.ts", workers: 1, fullyParallel: false,
  retries: 0, forbidOnly: true, timeout: 60000,
  reporter: [["line"], ["json", {outputFile: results + "/report.json"}]], outputDir: results,
  use: {baseURL: "http://127.0.0.1:" + port},
  projects: [
    {name: "desktop-1440", use: {viewport: {width: 1440, height: 900}}},
    {name: "mobile-390", use: {viewport: {width: 390, height: 844}}},
  ],
})

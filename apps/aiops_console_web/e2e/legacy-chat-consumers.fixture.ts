import { test as base, expect, type Download, type Page, type Route } from "@playwright/test"
import { readFile, writeFile } from "node:fs/promises"
import { createHash } from "node:crypto"

type Audit = {
  unexpected: string[]
  expectedHttp: {method: string; path: string; status: number; observed: boolean; console: string[]}[]
  requests: string[]
  downloadTransfers: {url: string; method: "GET"; path: string; requestfailed: string; failure: null; bytes: number; sha256: string}[]
}
const audits = new WeakMap<Page, Audit>()

// Only deliberate negative responses are allowed to produce a resource console error.
export function expectHttpError(page: Page, method: string, path: string, status: number) {
  audits.get(page)!.expectedHttp.push({method, path, status, observed: false, console: []})
}

// Chromium reports a navigation handed to its download manager as ERR_ABORTED.
// Reclassify exactly one event only after the real download has completed with exact bytes.
export async function verifyDownloadTransfer(page: Page, download: Download, path: string, expectedBytes: Buffer) {
  const url = new URL(path, page.url()).href
  expect(download.url()).toBe(url)
  expect(await download.failure()).toBeNull()
  expect(await readFile((await download.path())!)).toEqual(expectedBytes)
  const audit = audits.get(page)!
  const event = `requestfailed:GET:${url}:net::ERR_ABORTED`
  await expect.poll(() => audit.unexpected.filter((item) => item === event).length).toBe(1)
  audit.unexpected.splice(audit.unexpected.indexOf(event), 1)
  audit.downloadTransfers.push({url, method: "GET", path, requestfailed: event, failure: null,
    bytes: expectedBytes.length, sha256: createHash("sha256").update(expectedBytes).digest("hex")})
}

export const test = base.extend<{browserAudit: void}>({
  browserAudit: [async ({page}, use, info) => {
    const audit: Audit = {unexpected: [], expectedHttp: [], requests: [], downloadTransfers: []}
    audits.set(page, audit)
    page.on("pageerror", (error) => audit.unexpected.push(`pageerror:${error.message}`))
    page.on("request", (request) => {
      const path = new URL(request.url()).pathname
      if (/^\/(api|auth)(\/|$)/.test(path)) audit.requests.push(`${request.method()} ${path}`)
    })
    page.on("requestfailed", (request) => audit.unexpected.push(`requestfailed:${request.method()}:${request.url()}:${request.failure()?.errorText}`))
    page.on("response", (response) => {
      if (response.status() < 400) return
      const request = response.request(), path = new URL(response.url()).pathname
      const allowed = audit.expectedHttp.find((item) => !item.observed && item.method === request.method() && item.path === path && item.status === response.status())
      if (allowed) allowed.observed = true
      else audit.unexpected.push(`http:${request.method()}:${path}:${response.status()}`)
    })
    page.on("console", (message) => {
      if (message.type() !== "error") return
      const location = message.location().url
      const allowed = audit.expectedHttp.find((item) => !item.console.length
        && location && new URL(location).pathname === item.path
        && message.text().startsWith("Failed to load resource: the server responded with a status of " + item.status))
      if (allowed) allowed.console.push(message.text())
      else audit.unexpected.push(`console:${message.text()}:${location}`)
    })
    await use()
    if (!page.isClosed()) {
      await page.screenshot({path: info.outputPath("final.png"), fullPage: true})
      await page.close()
    }
    const body = JSON.stringify(audit, null, 2)
    await writeFile(info.outputPath("browser-audit.json"), body)
    await info.attach("browser-audit", {body, contentType: "application/json"})
    expect(audit.unexpected, "unexpected browser or HTTP errors").toEqual([])
    expect(audit.expectedHttp.every((item) => item.observed), "all declared fault responses must be exercised").toBe(true)
  }, {auto: true}],
})

export { expect }

export async function json(route: Route, body: object, status = 200) {
  await route.fulfill({status, contentType: "application/json", body: JSON.stringify(body)})
}

export async function unexpected(route: Route) {
  const request = route.request()
  if (/^\/(api|auth)(\/|$)/.test(new URL(request.url()).pathname)) {
    return json(route, {error: {code: "fixture_route_missing", message: `${request.method()} ${request.url()}`}}, 599)
  }
  await route.continue()
}

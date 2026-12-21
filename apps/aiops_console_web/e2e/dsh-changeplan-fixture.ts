import { expect, test as base, type Request, type Route } from "@playwright/test"
import { mkdir, writeFile } from "node:fs/promises"

type RequestRecord = {method: string; origin: string; path: string; kind: string}
export type ChangePlanFixtureApi = {
  handle: (handler: (route: Route) => Promise<boolean>) => void
  requests: RequestRecord[]
  checkpoint: (name: string) => Promise<void>
}

// This boundary owns isolation and evidence only; scenarios own API contracts.
export const test = base.extend<{fixtureApi: ChangePlanFixtureApi}>({
  fixtureApi: [async ({context, page, baseURL}, use, info) => {
    if (baseURL !== "http://127.0.0.1:4321") throw new Error("Use the isolated dsh-changeplan configuration")
    const requests: RequestRecord[] = []
    const blocked: RequestRecord[] = []
    const pageErrors: string[] = []
    const consoleErrors: string[] = []
    const requestErrors: Array<RequestRecord & {error: string | null}> = []
    const httpErrors: Array<RequestRecord & {status: number}> = []
    const checkpoints: Array<{name: string; requests: number; writes: number}> = []
    let handler: ((route: Route) => Promise<boolean>) | undefined
    const describe = (request: Request): RequestRecord => {
      const url = new URL(request.url())
      return {method: request.method(), origin: url.origin, path: url.pathname + url.search, kind: request.resourceType()}
    }
    page.on("pageerror", (error) => pageErrors.push(error.message))
    page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()) })
    context.on("requestfailed", (request) => requestErrors.push({...describe(request), error: request.failure()?.errorText ?? null}))
    context.on("response", (response) => {
      if (response.status() >= 400) httpErrors.push({...describe(response.request()), status: response.status()})
    })
    const strictGate = () => {
      expect(pageErrors, "Uncaught page errors").toEqual([])
      expect(consoleErrors, "Browser console errors").toEqual([])
      expect(requestErrors, "Failed browser requests, including cancellation").toEqual([])
      expect(httpErrors, "Browser HTTP errors").toEqual([])
      expect(blocked, "Uncontrolled browser requests").toEqual([])
    }
    const guard = async (route: Route) => {
      const record = describe(route.request())
      requests.push(record)
      if (record.origin !== baseURL) {
        blocked.push(record)
        return route.abort("blockedbyclient")
      }
      if (/^\/(api|auth)(\/|$)/.test(new URL(route.request().url()).pathname)) {
        if (handler && await handler(route)) return
        blocked.push(record)
        return route.abort("blockedbyclient")
      }
      return route.continue()
    }
    await context.route("**/*", guard)
    await mkdir(info.outputDir, {recursive: true})
    try {
      await use({
        requests,
        handle: (respond) => { handler = respond },
        checkpoint: async (name) => {
          const label = name.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 100)
          checkpoints.push({name, requests: requests.length, writes: requests.filter((request) => !["GET", "HEAD", "OPTIONS"].includes(request.method)).length})
          await page.screenshot({path: info.outputPath(`${String(checkpoints.length).padStart(2, "0")}-${label}.png`), fullPage: true})
          const dimensions = await page.evaluate(() => ({viewport: innerWidth, content: document.documentElement.scrollWidth}))
          expect(dimensions.content, "Horizontal overflow").toBeLessThanOrEqual(dimensions.viewport)
          strictGate()
        },
      })
    } finally {
      await page.screenshot({path: info.outputPath("final.png"), fullPage: true}).catch(() => undefined)
      await writeFile(info.outputPath("fixture-runner.json"), JSON.stringify({
        controlledApiFixture: true, realBackend: false, externalModel: false,
        test: info.title, project: info.project.name, status: info.status,
        strictPassed: ![pageErrors, consoleErrors, requestErrors, httpErrors, blocked].some((errors) => errors.length),
        checkpoints, requests, blocked, pageErrors, consoleErrors, requestErrors, httpErrors,
      }, null, 2) + "\n")
      strictGate()
    }
  }, {auto: true}],
})

export { expect }

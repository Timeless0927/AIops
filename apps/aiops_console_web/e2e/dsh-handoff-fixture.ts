import { expect, test as base, type Route } from "@playwright/test"
import { mkdir, writeFile } from "node:fs/promises"

type RequestRecord = {method: string; origin: string; path: string; kind: string}
export type FixtureApi = {
  handle: (handler: (route: Route) => Promise<boolean>) => void
  requests: RequestRecord[]
  checkpoint: (name: string) => Promise<void>
}

// No business routes or DTOs belong here. Each contract-specific test supplies them.
export const test = base.extend<{fixtureApi: FixtureApi}>({
  fixtureApi: [async ({context, page, baseURL}, use, info) => {
    if (baseURL !== "http://127.0.0.1:4319") throw new Error("Use the isolated dsh-handoff configuration")
    const requests: RequestRecord[] = []
    const blocked: RequestRecord[] = []
    const pageErrors: string[] = []
    const consoleErrors: string[] = []
    let handler: ((route: Route) => Promise<boolean>) | undefined
    let step = 0
    const onPageError = (error: Error) => { pageErrors.push(error.message) }
    const onConsole = (message: {type: () => string; text: () => string}) => {
      if (message.type() === "error") consoleErrors.push(message.text())
    }
    page.on("pageerror", onPageError)
    page.on("console", onConsole)
    const guard = async (route: Route) => {
      const request = route.request()
      const url = new URL(request.url())
      const record = {method: request.method(), origin: url.origin, path: url.pathname + url.search, kind: request.resourceType()}
      requests.push(record)
      if (url.origin !== baseURL) {
        blocked.push(record)
        return route.abort("blockedbyclient")
      }
      if (/^\/(api|auth)(\/|$)/.test(url.pathname)) {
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
          await page.screenshot({path: info.outputPath(`${String(++step).padStart(2, "0")}-${label}.png`), fullPage: true})
          const dimensions = await page.evaluate(() => ({viewport: innerWidth, content: document.documentElement.scrollWidth}))
          expect(dimensions.content, "Horizontal overflow").toBeLessThanOrEqual(dimensions.viewport)
          expect(pageErrors, "Uncaught page errors").toEqual([])
          expect(consoleErrors, "Browser console errors").toEqual([])
          expect(blocked, "Uncontrolled browser requests").toEqual([])
        },
      })
    } finally {
      await writeFile(info.outputPath("fixture-runner.json"), JSON.stringify({
        test: info.title, project: info.project.name, status: info.status,
        requests, blocked, pageErrors, consoleErrors,
      }, null, 2) + "\n")
      await context.unroute("**/*", guard)
      page.off("pageerror", onPageError)
      page.off("console", onConsole)
      expect(pageErrors, "Uncaught page errors").toEqual([])
      expect(consoleErrors, "Browser console errors").toEqual([])
      expect(blocked, "Uncontrolled browser requests").toEqual([])
    }
  }, {auto: true}],
})

export { expect }

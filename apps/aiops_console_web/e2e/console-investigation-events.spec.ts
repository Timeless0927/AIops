import { expect, test, type Page, type Request, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type StreamRecord = {id: number; url: string; closed: boolean; closeCalls: number}
type StreamLog = {kind: string; id: number; type?: string; at: number}
type StreamAdapter = {
  records: StreamRecord[]; log: StreamLog[]
  emit: (id: number, type: string, data: unknown) => boolean
}
declare global { interface Window { investigationEventsAdapter: StreamAdapter } }
type Event = components["schemas"]["InvestigationEvent"]
type Network = {id: number; method: string; path: string; start: number; terminal?: string; status?: number; body?: string; bytes?: number; bodyError?: string}

// Public EventSource seam only: the actual Workbench and its actual QueryClient run unchanged.
async function fixture(page: Page, info: TestInfo, initial: "completed" | "running") {
  const network: Network[] = [], errors: unknown[] = [], consoleMessages: unknown[] = [], uncontrolled: string[] = []
  const byRequest = new Map<Request, Network>(), bodyJobs = new Set<Promise<void>>()
  const close: unknown[] = [], checkpoints: unknown[] = []
  let current = "a", status = initial, revision = 1
  const events = new Map<string, Event[]>(), counts = new Map<string, number>()
  const cursor = (id: string) => id === "a" ? 41 : id === "b" ? 71 : 91
  const incident: components["schemas"]["Incident"] = {id: "events-incident", title: "调查事件消费者", severity: "high", status: "active", lifecycle_state: "firing", binding_status: "bound", origin: "alert", cluster_id: "fixture", cluster_name: "Fixture", environment: "test", namespace: "fixture", alertname: "Unavailable", workload_name: "app", service_name: "Service", team_name: "Team", signal_count: 1, diagnosis_outcome: null, evidence_gate_status: null, evidence_revision: 1, resolved_at: null, reopened_at: null, created_at: 1, updated_at: 1}
  const workbench = (): components["schemas"]["WorkbenchResponse"] => ({request_id: "fixture", incident,
    resource_context: {cluster_id: "fixture", cluster_name: "Fixture", environment: "test", runtime_status: "online", namespace: "fixture", workload_kind: "Deployment", workload_name: "app", deployment_target_id: "target", service_id: "service", service_name: "Service", team_id: "team", resource_binding_id: "binding", binding_revision: 1},
    investigation: {id: current, sequence: 1, status, model_revision: null, created_at: 1, updated_at: 1},
    alert_signals: [], evidence_steps: [], judgment: null, recommended_actions: [], change_requests: [], recovery_observation: null,
    responsibility: {status: "assigned", team_id: "team", team_name: "Team"}, actor_capabilities: ["view_incident"], snapshot_revision: String(revision), event_cursor: cursor(current)})
  page.on("console", message => {
    consoleMessages.push({type: message.type(), text: message.text(), at: Date.now()})
    if (message.type() === "error") errors.push({kind: "console", text: message.text(), location: message.location()})
  })
  page.on("pageerror", error => errors.push({kind: "pageerror", message: error.message, stack: error.stack}))
  page.on("request", request => {
    const row = {id: network.length + 1, method: request.method(), path: new URL(request.url()).pathname, start: Date.now()}
    network.push(row); byRequest.set(request, row)
  })
  page.on("requestfinished", request => { const row = byRequest.get(request); if (row) row.terminal = "finished" })
  page.on("requestfailed", request => {
    const row = byRequest.get(request); if (row) row.terminal = "failed"
    errors.push({kind: "requestfailed", id: row?.id, error: request.failure()?.errorText})
  })
  page.on("response", response => {
    const row = byRequest.get(response.request()); if (!row) return
    row.status = response.status()
    if (row.status !== 200) errors.push({kind: "http", id: row.id, status: row.status})
    const job = (async () => {
      try { row.bytes = (await response.body()).length; row.body = "complete" }
      catch (error) { row.body = "failed"; row.bodyError = String(error); errors.push({kind: "body", id: row.id, error: String(error)}) }
    })()
    bodyJobs.add(job); void job.finally(() => bodyJobs.delete(job))
  })
  await page.addInitScript(() => {
    const records: StreamRecord[] = [], log: StreamLog[] = [], instances: ControlledEventSource[] = []
    class ControlledEventSource extends EventTarget {
      readonly id: number; readonly url: string; readonly withCredentials = false
      readonly CONNECTING = 0; readonly OPEN = 1; readonly CLOSED = 2
      readyState = 0
      onopen: ((event: globalThis.Event) => void) | null = null
      onerror: ((event: globalThis.Event) => void) | null = null
      onmessage: ((event: MessageEvent) => void) | null = null
      constructor(url: string | URL) {
        super(); this.id = records.length; this.url = String(url)
        records.push({id: this.id, url: this.url, closed: false, closeCalls: 0}); instances.push(this)
        log.push({kind: "construct", id: this.id, at: performance.now()})
        queueMicrotask(() => { if (!records[this.id].closed) { this.readyState = 1; this.onopen?.(new globalThis.Event("open")) } })
      }
      close() {
        records[this.id].closed = true; records[this.id].closeCalls++; this.readyState = 2
        log.push({kind: "close", id: this.id, at: performance.now()})
      }
    }
    window.investigationEventsAdapter = {records, log, emit(id, type, data) {
      const record = records[id]
      if (!record || record.closed) { log.push({kind: "suppressed-after-close", id, type, at: performance.now()}); return false }
      log.push({kind: "deliver", id, type, at: performance.now()})
      instances[id].dispatchEvent(new MessageEvent(type, {data: JSON.stringify(data)})); return true
    }}
    Object.defineProperty(window, "EventSource", {value: ControlledEventSource, configurable: true})
  })
  await page.route("**/*", async route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== new URL(info.project.use.baseURL!).origin) { uncontrolled.push(url.origin); return route.abort() }
    if (!/^\/(api|auth)\//.test(url.pathname)) return route.continue()
    if (request.method() !== "GET") { uncontrolled.push(request.method() + " " + url.pathname); return route.abort() }
    counts.set(url.pathname, (counts.get(url.pathname) ?? 0) + 1)
    const json = (value: unknown) => route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify(value)})
    if (url.pathname === "/api/v1/actor") return json({actor: {id: "fixture", username: "fixture", display_name: "Fixture", roles: ["sre"], capabilities: ["view_incident"], is_platform_administrator: false}})
    if (url.pathname === "/api/v1/incidents") return json({incidents: [incident]})
    if (url.pathname === "/api/v1/resources") return json({can_administer: false, clusters: [], services: [], resource_targets: [], resource_candidates: []})
    if (url.pathname === "/api/v1/resource-types") return json({resource_types: []})
    if (url.pathname === "/api/v1/incidents/events-incident/workbench") return json(workbench())
    const match = /^\/api\/v1\/investigations\/([abc])\/(analysis|events)$/.exec(url.pathname)
    if (match?.[2] === "analysis") return json({analysis: {investigation_id: match[1], applicable: true, engine: "dsh", start_policy: "explicit", execution: "completed", cursor: "revision-" + revision, resource_target: null, latest_submission: null, allowed_actions: [], error_code: null, result_projected: true, legacy_terminal: null}})
    if (match?.[2] === "events") return json({events: events.get(match[1]) ?? [], next_cursor: cursor(match[1]), has_more: false})
    uncontrolled.push(url.pathname); return route.abort()
  })
  const streams = () => page.evaluate(() => window.investigationEventsAdapter.records)
  const emit = (id: number, type: string, data: unknown) => page.evaluate(({id, type, data}) => window.investigationEventsAdapter.emit(id, type, data), {id, type, data})
  const settle = async () => {
    await expect.poll(() => network.filter(row => !row.terminal || row.body !== "complete").length).toBe(0)
    await page.evaluate(() => document.fonts.ready)
    await Promise.all([...bodyJobs]); expect(errors).toEqual([]); expect(uncontrolled).toEqual([])
  }
  const capture = async (label: string) => {
    await settle()
    const adapter = await page.evaluate(() => ({records: window.investigationEventsAdapter.records, log: window.investigationEventsAdapter.log}))
    checkpoints.push({label, at: Date.now(), adapter, counts: [...counts]})
    await page.screenshot({path: info.outputPath(label + ".png"), fullPage: false})
  }
  const refresh = async () => {
    revision++
    await page.getByRole("button", {name: "刷新分析状态", exact: true}).click()
    await settle()
  }
  return {streams, emit, settle, capture, refresh,
    set: (id: string, next: "completed" | "running") => { current = id; status = next },
    count: (path: string) => counts.get(path) ?? 0,
    persist: (id: string, event: Event) => events.set(id, [event]),
    finish: async () => {
      let adapter: unknown
      try {
        await settle(); adapter = await page.evaluate(() => ({records: window.investigationEventsAdapter.records, log: window.investigationEventsAdapter.log}))
        close.push({phase: "before", at: Date.now(), pending: network.filter(row => !row.terminal), bodyJobs: bodyJobs.size})
        const start = Date.now(); await page.context().close(); await Promise.all([...bodyJobs])
        close.push({phase: "after", at: Date.now(), elapsed: Date.now() - start, pending: network.filter(row => !row.terminal), bodyJobs: bodyJobs.size})
        expect(Date.now() - start).toBeLessThanOrEqual(5000)
        await new Promise(resolve => setTimeout(resolve, 100))
      } catch (error) { errors.push({kind: "close-or-final-observation", error: String(error)}); throw error }
      finally {
        await writeFile(info.outputPath("consumer-evidence.json"), JSON.stringify({fixture: true, realGatewaySSE: false, network, errors, consoleMessages, uncontrolled, close, checkpoints, adapter, bodyJobs: bodyJobs.size}, null, 2))
      }
      expect(errors).toEqual([]); expect(uncontrolled).toEqual([])
      expect(network.every(row => row.method === "GET" && row.terminal === "finished" && row.body === "complete")).toBe(true)
    },
  }
}

test("Investigation events: terminal guard, snapshot cursor, deduplication and terminal close", async ({page}, info) => {
  const state = await fixture(page, info, "completed")
  try {
    await page.goto("/incidents/events-incident")
    await expect(page.getByRole("heading", {name: "证据步骤（Evidence Steps）", exact: true})).toBeVisible()
    await state.capture("01-terminal-no-source"); expect(await state.streams()).toEqual([])
    state.set("a", "running"); await state.refresh()
    await expect.poll(async () => (await state.streams()).length).toBe(1)
    expect((await state.streams())[0].url).toBe("/api/v1/investigations/a/events/stream?after=41")
    const workbenchReads = state.count("/api/v1/incidents/events-incident/workbench"), analysisReads = state.count("/api/v1/investigations/a/analysis")
    const event: Event = {id: 42, investigation_id: "a", type: "diagnosis.output", actor_id: null, payload: {diagnosis: {summary: "deduplicated-event-42"}}, created_at: 1}
    state.persist("a", event); expect(await state.emit(0, "investigation", event)).toBe(true); expect(await state.emit(0, "investigation", event)).toBe(true)
    await expect(page.getByRole("button", {name: /deduplicated-event-42/})).toHaveCount(1)
    await expect.poll(() => state.count("/api/v1/incidents/events-incident/workbench")).toBeGreaterThan(workbenchReads)
    await expect.poll(() => state.count("/api/v1/investigations/a/analysis")).toBeGreaterThan(analysisReads)
    await state.capture("02-event-cache-and-refresh")
    state.set("a", "completed"); expect(await state.emit(0, "terminal", {status: "completed"})).toBe(true)
    await expect.poll(async () => (await state.streams())[0].closed).toBe(true)
    await state.capture("03-terminal-close"); expect(await state.streams()).toHaveLength(1)
    expect(await state.emit(0, "investigation", {...event, id: 43})).toBe(false)
    expect(await state.streams()).toHaveLength(1)
  } finally { await state.finish() }
})

test("Investigation events: permission denial, investigation switch and navigation close isolate old messages", async ({page}, info) => {
  const state = await fixture(page, info, "running")
  try {
    await page.goto("/incidents/events-incident")
    await expect.poll(async () => (await state.streams()).length).toBe(1)
    expect(await state.emit(0, "permission_denied", {})).toBe(true)
    await expect.poll(async () => (await state.streams())[0].closed).toBe(true)
    expect(await state.emit(0, "investigation", {id: 42, payload: {summary: "late-denied"}})).toBe(false)
    await state.capture("01-permission-closed"); expect(await state.streams()).toHaveLength(1)
    state.set("b", "running"); await state.refresh()
    await expect.poll(async () => (await state.streams()).filter(row => !row.closed).map(row => row.url)).toEqual(["/api/v1/investigations/b/events/stream?after=71"])
    const b = (await state.streams()).find(row => row.url.includes("/b/"))!
    state.set("c", "running"); await state.refresh()
    await expect.poll(async () => (await state.streams()).find(row => row.id === b.id)?.closed).toBe(true)
    await expect.poll(async () => (await state.streams()).filter(row => !row.closed).map(row => row.url)).toEqual(["/api/v1/investigations/c/events/stream?after=91"])
    expect(await state.emit(b.id, "investigation", {id: 72, investigation_id: "b", type: "diagnosis.output", payload: {diagnosis: {summary: "late-old-investigation"}}, created_at: 1})).toBe(false)
    await expect(page.getByRole("button", {name: /late-old-investigation|late-denied/})).toHaveCount(0)
    await state.capture("02-investigation-switch")
    await page.getByRole("button", {name: "切换侧栏", exact: true}).click()
    await page.getByRole("link", {name: "事件", exact: true}).first().click()
    await expect(page).toHaveURL(/\/incidents$/)
    await expect.poll(async () => (await state.streams()).every(row => row.closed)).toBe(true)
    const c = (await state.streams()).find(row => row.url.includes("/c/"))!
    expect(await state.emit(c.id, "investigation", {payload: {summary: "late-after-navigation"}})).toBe(false)
    await expect(page.getByText("late-after-navigation", {exact: true})).toHaveCount(0)
    await state.capture("03-navigation-closed")
  } finally { await state.finish() }
})

import { expect, test, type Browser, type Page, type Request, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import { createHash } from "node:crypto"
import type { components } from "../src/api/schema"

type Workbench = components["schemas"]["WorkbenchResponse"]
type Action = Workbench["recommended_actions"][number]
const incidentId = "ui4-recovery-fixture"
const path = `/api/v1/incidents/${incidentId}/workbench`
const unsafe = '<img src=x onerror="window.ui4Unsafe=true">https://untrusted.invalid/' + "长字段".repeat(100)
const registered: Action = {
  id: "registered", version: 1, summary: "模型建议：先评估影响", change_intent: "controlled_restart",
  target: {cluster_id: "old-cluster", namespace: "old-space", workload_kind: "Deployment", workload_name: "old-name",
    deployment_target_id: "target-frozen", resource_binding_id: "binding-frozen", binding_revision: 3},
  evidence_step_ids: [], safeguards: ["核实可用性"], gate: {status: "complete", reasons: []},
  hash: "a".repeat(64), stale: false, expires_at: 2_000_000_000,
  action_reference: {action_revision: "k8s_deployment_restart@1", arguments: {}},
  action_display: {label: "登记重启", description: "登记说明：" + "冻结登记说明".repeat(60), argument_fields: [],
    impact_template: "重启 {target.identity.workload_name}", post_check: "观察 rollout，此说明不是检查结果"},
  resource_target: {target_id: "target-frozen", resource_type: "k8s.deployment@1", environment: "prod",
    service_id: "service-frozen", team_id: "team-frozen", binding_id: "binding-frozen", binding_revision: 3,
    identity: {cluster_id: "cluster-frozen", namespace: "shop-frozen", workload_kind: "Deployment", workload_name: "checkout-frozen"}},
  action_constraints: {risk: "mutate", reversible: false, rollback: "none", post_check: "annotation_and_rollout"},
}
const guidance: Action = {...registered, id: "guidance", summary: "普通指导模型说明", action_reference: null,
  action_display: null, resource_target: null, action_constraints: null,
  gate: {status: "incomplete", reasons: ["缺少日志证据"]}, stale: true}

function snapshot(degraded: boolean): Workbench {
  // The unknown-format row deliberately tests a damaged/future response, not a valid registration.
  const badDisplay = {...registered.action_display!, description: unsafe,
    argument_fields: [{field: "note", label: "未知格式", format: "unknown"}]} as unknown as NonNullable<Action["action_display"]>
  return {
    request_id: "ui4-fixture", incident: {id: incidentId, title: "UI4 建议显示 fixture", severity: "high", status: "active",
      lifecycle_state: "firing", binding_status: "bound", origin: "alert", cluster_id: "cluster-fixture", cluster_name: "目录集群名称",
      environment: "prod", namespace: "shop", alertname: "DeploymentUnavailable", workload_name: "checkout",
      service_name: "目录服务名称", team_name: "目录团队名称", signal_count: 1, diagnosis_outcome: "diagnosed",
      evidence_gate_status: "complete", evidence_revision: 1, resolved_at: null, reopened_at: null, created_at: 1, updated_at: 1},
    resource_context: {cluster_id: "cluster-fixture", cluster_name: "目录集群名称", environment: "prod", runtime_status: "online",
      namespace: "shop", workload_kind: "Deployment", workload_name: "checkout", deployment_target_id: "target-fixture",
      service_id: "service-fixture", service_name: "目录服务名称", team_id: "team-fixture", resource_binding_id: "binding-fixture", binding_revision: 1},
    alert_signals: [], investigation: null, evidence_steps: [], judgment: null,
    recommended_actions: degraded ? [{...registered, action_display: badDisplay, action_constraints: null,
      action_reference: {...registered.action_reference!, arguments: {note: unsafe}},
      gate: {status: "incomplete", reasons: ["缺少独立证据"]}}, guidance] : [registered, guidance],
    change_requests: [], recovery_observation: null, responsibility: {status: "assigned", team_id: "team-fixture", team_name: "目录团队名称"},
    actor_capabilities: ["manage_investigation"], snapshot_revision: "1234567890abcdef", event_cursor: 0,
  }
}


type Change = components["schemas"]["ChangeRequest"]
type Submission = components["schemas"]["ChangePlanningSubmission"]
const submission: Submission = {input_id: "input-original", change_request_id: "change-original", action: "submit",
  admission: "uncertain", model_revision: "model-1", error_code: "dispatch_uncertain"}
const change: Change = {id: submission.change_request_id, incident_id: incidentId, submitted_by: "fixture-sre",
  desired_outcome: registered.summary, context: "原提交", status: "planning",
  active_phase: {id: "phase-1", sequence: 1, status: "planning", created_at: 1, updated_at: 1},
  active_revision: null, revisions: [], events: [], created_at: 1, updated_at: 1, phase_review: null,
  planning: {engine: "dsh", execution: "unknown", latest_submission: submission, result_projected: false,
    error_code: "dispatch_uncertain", allowed_actions: [], poll_after_ms: null}}
const createPath = `/api/v1/incidents/${incidentId}/change-requests`
const section = (page: Page) => page.getByRole("region", {name: "建议动作（Recommended Actions）", exact: true})
const createButton = (page: Page) => section(page).getByRole("button", {name: "创建变更请求（Change Request）", exact: true}).first()
const composer = (page: Page) => page.getByRole("region", {name: "变更请求", exact: true})
const outcome = (page: Page) => composer(page).getByRole("textbox", {name: "期望结果", exact: true})
type Entry = {id: number; method: string; url: string; payload: string | null; csrf?: string; expectedHttp?: number;
  status?: number; console: string[]; body?: {bytes: number; sha256: string; file: string}; finished?: boolean; bodyError?: string}
type Mode = "normal" | "receipt" | "unknown" | "rejected"
async function fixture(browser: Browser, info: TestInfo, mode: Mode,
  run: (page: Page, control: {entries: Entry[]; release: () => void; stale: (value: boolean) => void;
    manage: (value: boolean) => void; readStatus: (value: number) => void}) => Promise<void>) {
  const context = await browser.newContext({baseURL: info.project.use.baseURL, viewport: info.project.use.viewport,
    serviceWorkers: "block"})
  const page = await context.newPage(), entries: Entry[] = [], requests = new Map<Request, Entry>()
  const errors: object[] = [], pageerrors: string[] = [], failed: object[] = [], blocked: string[] = [], bodies: Promise<void>[] = []
  let drainError: string | null = null, preCloseComplete = false
  let release = () => {}, stale = false, manage = true, readStatus = 200, posts = 0, saved = false, firstError: string | null = null
  const hold = new Promise<void>((resolve) => { release = resolve })
  page.on("request", (request) => {
    const entry: Entry = {id: entries.length + 1, method: request.method(), url: request.url(), payload: request.postData(),
      csrf: request.headers()["x-csrf-token"], console: []}
    entries.push(entry); requests.set(request, entry)
  })
  page.on("response", (response) => {
    const entry = requests.get(response.request())!
    entry.status = response.status()
    bodies.push((async () => {
      try {
        const failure = await response.finished(); if (failure) throw failure
        const body = await response.body(), file = info.outputPath(`body-${entry.id}.bin`)
        await writeFile(file, body)
        entry.body = {bytes: body.length, sha256: createHash("sha256").update(body).digest("hex"), file}; entry.finished = true
      } catch (error) { entry.bodyError = String(error) }
    })())
  })
  page.on("pageerror", (error) => pageerrors.push(error.message))
  page.on("requestfailed", (request) => failed.push({id: requests.get(request)?.id, error: request.failure()}))
  page.on("console", (message) => {
    if (message.type() !== "error") return
    const match = message.text().match(/^Failed to load resource: the server responded with a status of (401|403|409|500|503) \(.*\)$/)
    const entry = match && [...entries].reverse().find((item) => item.url === message.location().url
      && item.expectedHttp === Number(match[1]) && item.console.length === 0)
    if (entry) entry.console.push(message.text())
    else errors.push({text: message.text(), location: message.location()})
  })
  await context.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), entry = requests.get(request)!
    const abort = () => { blocked.push(`${request.method()} ${request.url()}`); return route.abort() }
    if (url.origin !== new URL(info.project.use.baseURL!).origin) return abort()
    const json = (body: object, status = 200) => {
      if (status >= 400) entry.expectedHttp = status
      return route.fulfill({status, contentType: "application/json", headers: {"X-Request-ID": `ui4-${entry.id}`},
        body: JSON.stringify(body)})
    }
    const error = (status: number, code: string, receipt = false) => json({request_id: `ui4-${entry.id}`, status: "failed",
      error: {code, message: "controlled fixture rejection"}, ...(receipt ? {change_request_id: change.id, submission} : {})}, status)
    if (request.method() === "POST" && url.pathname === createPath) {
      posts++
      const body = request.postDataJSON() as components["schemas"]["ChangeRequestCreate"]
      expect(body).toEqual({desired_outcome: registered.summary,
        context: `Recommendation ${registered.id} v${registered.version}.\nEvidence steps: none\nSafeguards: 核实可用性`,
        idempotency_key: expect.any(String)})
      expect(body.idempotency_key.length).toBeGreaterThan(0)
      expect(entry.csrf).toBe("fixture-csrf")
      if (mode === "normal" && posts === 1) await hold
      if (mode === "rejected") return error(posts === 1 ? 403 : 409, posts === 1 ? "forbidden" : "planning_conflict")
      if (mode === "unknown" && posts === 1) return error(500, "upstream_error")
      saved = true
      if (mode === "receipt") return error(503, "dispatch_uncertain", true)
      const response: components["schemas"]["ChangeRequestResponse"] = {request_id: `ui4-${entry.id}`, change_request: change, submission}
      return json(response)
    }
    if (request.method() !== "GET") return abort()
    if (!/^\/(api|auth)\//.test(url.pathname)) return route.continue()
    if (url.pathname === "/api/v1/actor") return json({actor: {id: "fixture-sre", username: "fixture-sre", display_name: "UI4 fixture",
      roles: ["sre"], capabilities: manage ? ["view_incident", "manage_investigation"] : ["view_incident"], is_platform_administrator: false}})
    if (url.pathname === "/auth/csrf") return json({csrf_token: "fixture-csrf"})
    if (url.pathname === path) {
      if (readStatus !== 200) return error(readStatus, "unauthorized")
      const workbench = snapshot(false)
      workbench.recommended_actions = [{...registered, stale, gate: {status: "incomplete", reasons: ["缺少独立证据"]}}]
      workbench.actor_capabilities = manage ? ["manage_investigation"] : []
      workbench.change_requests = saved ? [change] : []
      return json(workbench)
    }
    if (url.pathname === "/api/v1/resource-types") return json({request_id: "types", resource_types: []})
    if (url.pathname === "/api/v1/changes") return json({request_id: "list", change_requests: [], pending_count: 0})
    if (url.pathname === `/api/v1/changes/${change.id}`) {
      const detail: components["schemas"]["ChangeCenterDetailResponse"] = {request_id: "detail", change_request: change,
        incident: {id: incidentId, title: "UI4 建议显示 fixture", severity: "high", lifecycle_state: "firing"},
        environment: "prod", attention: null, can_manage: manage, evidence_references: []}
      return json(detail)
    }
    return abort()
  })
  try {
    await page.goto(`/incidents/${incidentId}`)
    await expect(createButton(page)).toBeEnabled()
    await run(page, {entries, release, stale: (value) => {stale = value}, manage: (value) => {manage = value}, readStatus: (value) => {readStatus = value}})
    await page.waitForLoadState("networkidle")
  } catch (error) {
    firstError = String(error)
    if (!page.isClosed()) await page.screenshot({path: info.outputPath("first-failure.png"), fullPage: true}).catch(() => undefined)
    throw error
  } finally {
    release()
    try {
      // Releasing the held POST can start a later invalidation GET. Drain the live
      // request ledger, not a snapshot of the current body promises, before close.
      await page.waitForLoadState("networkidle", {timeout: 8000})
      await expect.poll(() => entries.every((entry) => entry.finished && !entry.bodyError), {timeout: 8000}).toBe(true)
      await Promise.all(bodies)
      preCloseComplete = true
    } catch (error) { drainError = String(error) }
    await context.close()
    await Promise.all(bodies)
    const ledger = {fixture: true, realGateway: false, closed: true, firstError, drainError, preCloseComplete,
      entries, errors, pageerrors, failed, blocked,
      posts: entries.filter((entry) => entry.method === "POST"), expectedHttp: entries.filter((entry) => entry.expectedHttp)}
    const file = info.outputPath("closed-network-ledger.json")
    await writeFile(file, JSON.stringify(ledger, null, 2)); await info.attach("closed-network-ledger", {path: file, contentType: "application/json"})
    if (!firstError) {
      expect(drainError, "drain pending responses before close").toBeNull()
      expect(preCloseComplete).toBe(true)
      expect(errors, "unattributed console after close").toEqual([]); expect(pageerrors).toEqual([])
      expect(failed).toEqual([]); expect(blocked).toEqual([])
      expect(entries.filter((entry) => !entry.finished || entry.bodyError), "all complete response bodies").toEqual([])
      expect(entries.filter((entry) => entry.status! >= 400).map((entry) => [entry.expectedHttp, entry.status]))
        .toEqual(entries.filter((entry) => entry.expectedHttp).map((entry) => [entry.expectedHttp, entry.expectedHttp]))
      const expected = {normal: [], receipt: [503], unknown: [500], rejected: [403, 409, 401]}[mode]
      expect(entries.filter((entry) => entry.expectedHttp).map((entry) => entry.status)).toEqual(expected)
      expect(entries.filter((entry) => entry.expectedHttp).map((entry) => entry.console.length)).toEqual(expected.map(() => 1))
      expect(entries.filter((entry) => entry.method !== "GET" && entry.url !== new URL(createPath, info.project.use.baseURL).href)).toEqual([])
    }
  }
}
async function capture(page: Page, info: TestInfo, name: string, heldPost = false) {
  if (!heldPost) await page.waitForLoadState("networkidle")
  await page.evaluate(async () => {await document.fonts.ready})
  expect(await page.evaluate(() => [...document.fonts].filter((font) => font.status === "error").length)).toBe(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(info.project.use.viewport!.width)
  await page.screenshot({path: info.outputPath(`${name}.png`), fullPage: true})
}
const posts = (entries: Entry[]) => entries.filter((entry) => entry.method === "POST")
async function closedControls(page: Page) {
  await expect(page.getByRole("button", {name: "重试规划", exact: true})).toHaveCount(0)
  await expect(page.getByRole("button", {name: /批准|执行/})).toHaveCount(0)
  await expect(section(page)).toContainText("缺少独立证据")
  await expect(section(page)).toContainText("自动执行关闭")
}

test("recovery normal: shared pending blocks duplicates; success is intent only", async ({browser}, info) => {
  await fixture(browser, info, "normal", async (page, control) => {
    await expect(outcome(page)).toHaveAccessibleName("期望结果")
    const beforeFill = await outcome(page).evaluate((element: HTMLTextAreaElement) => ({
      labels: [...element.labels!].map((label) => ({text: label.textContent, associated: label.control === element})),
      value: element.value,
    }))
    await outcome(page).fill("另一个意图")
    await expect(outcome(page)).toHaveAccessibleName("期望结果")
    await expect.poll(() => outcome(page).evaluate((element) => element.textContent)).toBe("另一个意图")
    const afterFill = await outcome(page).evaluate((element: HTMLTextAreaElement) => ({
      labels: [...element.labels!].map((label) => ({text: label.textContent, associated: label.control === element})),
      value: element.value,
    }))
    expect(beforeFill.labels).toHaveLength(1); expect(afterFill.labels).toHaveLength(1)
    expect(afterFill.labels[0].associated).toBe(true)
    expect(afterFill.labels[0].text).toContain("另一个意图")
    const oldExactLabelCount = await composer(page).getByLabel("期望结果", {exact: true}).count()
    expect(oldExactLabelCount).toBe(0)
    await writeFile(info.outputPath("label-accessibility.json"), JSON.stringify({beforeFill, afterFill, oldExactLabelCount,
      roleName: "textbox / 期望结果", aria: await outcome(page).ariaSnapshot()}, null, 2))
    await createButton(page).click()
    await expect(createButton(page)).toBeDisabled()
    await expect(composer(page).getByRole("button", {name: "创建变更请求", exact: true})).toBeDisabled()
    await expect(outcome(page)).toBeDisabled()
    expect(posts(control.entries)).toHaveLength(1)
    await capture(page, info, "01-shared-pending", true)
    control.release()
    await expect(composer(page)).toContainText(registered.summary)
    await expect(createButton(page)).toBeEnabled()
    await closedControls(page); await capture(page, info, "02-saved-intent")
    expect(posts(control.entries)).toHaveLength(1)
  })
})

test("recovery receipt: safe durable ID permits GET only and server actions remain closed", async ({browser}, info) => {
  await fixture(browser, info, "receipt", async (page, control) => {
    await createButton(page).click()
    const link = section(page).getByRole("link", {name: "查看已保存的变更请求"})
    await expect(link).toBeVisible(); await expect(createButton(page)).toBeDisabled()
    await expect(section(page).getByRole("button", {name: "重取原提交回执"})).toHaveCount(0)
    const before = control.entries.filter((entry) => entry.url.endsWith(path)).length
    await section(page).getByRole("button", {name: "刷新变更状态"}).click()
    await expect.poll(() => control.entries.filter((entry) => entry.url.endsWith(path)).length).toBeGreaterThan(before)
    await capture(page, info, "01-safe-receipt")
    await link.click(); await expect(page).toHaveURL(new RegExp(`/changes/${change.id}$`))
    await expect(page.getByRole("heading", {name: registered.summary, exact: true})).toBeVisible()
    await expect(page.getByRole("button", {name: "重试规划", exact: true})).toHaveCount(0)
    await expect(page.getByRole("button", {name: /批准|执行/})).toHaveCount(0)
    await capture(page, info, "02-get-only-detail")
    await page.getByRole("link", {name: "UI4 建议显示 fixture", exact: true}).click()
    await expect(createButton(page)).toBeDisabled(); await closedControls(page)
    expect(posts(control.entries)).toHaveLength(1)
    expect(control.entries.some((entry) => entry.method === "GET" && entry.url.endsWith(`/changes/${change.id}`))).toBe(true)
  })
})

test("recovery unknown: remount retains immutable payload/key; explicit retrieval only", async ({browser}, info) => {
  await fixture(browser, info, "unknown", async (page, control) => {
    await createButton(page).click()
    await expect(section(page).getByRole("button", {name: "重取原提交回执"})).toBeVisible()
    await expect(createButton(page)).toBeDisabled()
    await expect(outcome(page)).toBeDisabled()
    await section(page).getByRole("button", {name: "刷新变更状态"}).click()
    await capture(page, info, "01-unknown-no-auto-replay")
    expect(posts(control.entries)).toHaveLength(1)
    // Use existing SPA navigation; the public mutation cache survives route remounts.
    await page.locator('a[href="/changes"]').first().click()
    await expect(page).toHaveURL(/\/changes$/)
    await page.waitForLoadState("networkidle")
    await page.goBack(); await expect(createButton(page)).toBeDisabled()
    await expect(outcome(page)).toBeDisabled()
    expect(posts(control.entries)).toHaveLength(1)
    await section(page).getByRole("button", {name: "重取原提交回执"}).click()
    await expect(composer(page)).toContainText(registered.summary)
    await expect(createButton(page)).toBeEnabled()
    const actual = posts(control.entries)
    expect(actual).toHaveLength(2); expect(actual[1].payload).toBe(actual[0].payload)
    await closedControls(page); await capture(page, info, "02-original-intent-retrieved")
  })
})

test("recovery rejected: explicit 403/409, stale and permission guards; read-only 401 recovery", async ({browser}, info) => {
  await fixture(browser, info, "rejected", async (page, control) => {
    await createButton(page).click()
    await expect(section(page).getByRole("alert")).toBeVisible(); await expect(createButton(page)).toBeEnabled()
    await expect(section(page).getByRole("button", {name: "重取原提交回执"})).toHaveCount(0)
    await capture(page, info, "01-definite-403")
    expect(posts(control.entries)).toHaveLength(1)
    await createButton(page).click()
    await expect(section(page)).toContainText("问题版本已变化")
    await expect(createButton(page)).toBeEnabled()
    const actual = posts(control.entries)
    expect(actual).toHaveLength(2)
    expect(JSON.parse(actual[0].payload!).idempotency_key).not.toBe(JSON.parse(actual[1].payload!).idempotency_key)
    control.stale(true); await section(page).getByRole("button", {name: "刷新变更状态"}).click()
    await expect(section(page)).toContainText("已过期"); await expect(createButton(page)).toBeDisabled()
    await capture(page, info, "02-stale-409")
    control.manage(false); await page.reload()
    await expect(section(page)).toBeVisible(); await expect(section(page).getByRole("button")).toHaveCount(0)
    await page.waitForLoadState("networkidle")
    control.readStatus(401); await page.reload()
    await expect(page.getByText("无法加载事件", {exact: true})).toBeVisible(); await expect(section(page)).toHaveCount(0)
    await capture(page, info, "03-denied-read")
    control.readStatus(200); await page.reload()
    await expect(section(page)).toBeVisible(); await expect(section(page).getByRole("button")).toHaveCount(0)
    await capture(page, info, "04-read-recovered-no-permission")
    expect(posts(control.entries)).toHaveLength(2)
  })
})

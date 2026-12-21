import { expect, test, type Browser, type Page, type Request, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Workbench = components["schemas"]["WorkbenchResponse"]
type Action = Workbench["recommended_actions"][number]
const incidentId = "ui4-display-fixture"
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
    actor_capabilities: [], snapshot_revision: "1234567890abcdef", event_cursor: 0,
  }
}

type Entry = {id: number; method: string; url: string; expectedHttp?: number; status?: number; console: string[]}
async function fixture(browser: Browser, info: TestInfo, degraded: boolean,
  run: (page: Page, setStatus: (status: number) => void) => Promise<void>) {
  const context = await browser.newContext({baseURL: info.project.use.baseURL, viewport: info.project.use.viewport,
    serviceWorkers: "block"})
  const page = await context.newPage()
  const entries: Entry[] = [], errors: string[] = [], pageerrors: string[] = [], failed: object[] = [], blocked: string[] = []
  const requests = new Map<Request, Entry>()
  let status = 200, firstError: string | null = null, closed = false
  page.on("request", (request) => {
    const entry: Entry = {id: entries.length + 1, method: request.method(), url: request.url(), console: []}
    entries.push(entry); requests.set(request, entry)
  })
  page.on("response", (response) => { const entry = requests.get(response.request()); if (entry) entry.status = response.status() })
  page.on("pageerror", (error) => pageerrors.push(error.message))
  page.on("requestfailed", (request) => failed.push({id: requests.get(request)?.id, url: request.url(), error: request.failure()}))
  page.on("console", (message) => {
    if (message.type() !== "error") return
    const match = message.text().match(/^Failed to load resource: the server responded with a status of (401|500) \(.*\)$/)
    const entry = match && [...entries].reverse().find((item) => item.url === message.location().url
      && item.expectedHttp === Number(match[1]) && item.console.length === 0)
    if (entry) entry.console.push(message.text())
    else errors.push(JSON.stringify({text: message.text(), location: message.location()}))
  })
  await context.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), entry = requests.get(request)!
    if (url.origin !== new URL(info.project.use.baseURL!).origin || request.method() !== "GET") {
      blocked.push(`${request.method()} ${request.url()}`); return route.abort()
    }
    if (!/^\/(api|auth)\//.test(url.pathname)) return route.continue()
    const json = (body: object, code = 200) => route.fulfill({status: code, contentType: "application/json",
      headers: {"X-Request-ID": `ui4-${entry.id}`}, body: JSON.stringify(body)})
    if (url.pathname === "/api/v1/actor") return json({actor: {id: "fixture-sre", username: "fixture-sre", display_name: "UI4 fixture",
      roles: ["sre"], capabilities: ["view_incident"], is_platform_administrator: false}})
    if (url.pathname === path) {
      if (status !== 200) { entry.expectedHttp = status; return json({request_id: `ui4-${entry.id}`,
        error: {code: status === 401 ? "unauthorized" : "recommendation_display_failed", message: "fixture rejection"}}, status) }
      return json(snapshot(degraded))
    }
    if (url.pathname === "/api/v1/resource-types") return json({request_id: "types", resource_types: []})
    blocked.push(`${request.method()} ${request.url()}`); return route.abort()
  })
  try {
    await page.goto(`/incidents/${incidentId}`)
    await run(page, (value) => { status = value })
  } catch (error) {
    firstError = String(error)
    if (!page.isClosed()) await page.screenshot({path: info.outputPath("first-failure.png"), fullPage: true}).catch(() => undefined)
    throw error
  } finally {
    await context.close(); closed = true
    const httpErrors = entries.filter((entry) => entry.status !== undefined && entry.status >= 400)
    const ledger = {fixture: true, realGateway: false, closed, firstError, entries, errors, pageerrors, failed, blocked, httpErrors}
    const file = info.outputPath("closed-network-ledger.json")
    await writeFile(file, JSON.stringify(ledger, null, 2))
    await info.attach("closed-network-ledger", {path: file, contentType: "application/json"})
    if (!firstError) {
      expect(errors, "unattributed console errors after close").toEqual([])
      expect(pageerrors, "page errors after close").toEqual([])
      expect(failed, "requestfailed after close").toEqual([])
      expect(blocked, "unapproved requests or writes").toEqual([])
      expect(httpErrors.map((entry) => [entry.expectedHttp, entry.status])).toEqual(degraded ? [[401, 401], [500, 500]] : [])
      expect(entries.filter((entry) => entry.method !== "GET")).toEqual([])
    }
  }
}
async function capture(page: Page, info: TestInfo, name: string) {
  await page.waitForLoadState("networkidle")
  await page.screenshot({path: info.outputPath(`${name}.png`), fullPage: true})
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(info.project.use.viewport!.width)
}
const section = (page: Page) => page.getByRole("region", {name: "建议动作（Recommended Actions）", exact: true})

test("UI4 display: frozen registered action and guidance", async ({browser}, info) => {
  await fixture(browser, info, false, async (page) => {
    const recommendations = section(page), action = recommendations.getByRole("article").first()
    await expect(action).toContainText("checkout-frozen")
    for (const value of ["Target ID", "team-frozen", "service-frozen", "Binding revision", "不可逆", "未提供回滚", "无参数",
      "重启 {target.identity.workload_name}", "模型说明", "模型建议：先评估影响", "自动执行关闭", "证据完整"]) await expect(action).toContainText(value)
    await expect(action).not.toContainText("目录服务名称")
    await expect(action).not.toContainText("old-name")
    await expect(recommendations).toContainText("未获取可核对的冻结目标")
    await expect(recommendations).toContainText("普通指导，未关联登记动作")
    await expect(recommendations).toContainText("已过期")
    await expect(recommendations.getByRole("button")).toHaveCount(0)
    const expand = action.locator("details").first().locator("summary")
    await expand.focus(); await expect(expand).toBeFocused(); await expand.press("Enter")
    await expect(action.locator("details").first()).toHaveAttribute("open", "")
    await capture(page, info, "01-frozen-five-fields")
    await page.reload(); await expect(action).toContainText("checkout-frozen")
    await capture(page, info, "02-refreshed")
  })
})

test("UI4 display: unavailable metadata and denied reads stay closed", async ({browser}, info) => {
  await fixture(browser, info, true, async (page, setStatus) => {
    const recommendations = section(page)
    await expect(recommendations).toContainText("无法应用显示说明")
    for (const value of ["风险与恢复信息未知", "缺少独立证据", "证据不足，不能据此批准或执行", "原建议范围（旧字段）"]) await expect(recommendations).toContainText(value)
    await expect(recommendations.locator("img,script,iframe,a[href^='http']")).toHaveCount(0)
    expect(await page.evaluate(() => (window as Window & {ui4Unsafe?: boolean}).ui4Unsafe)).toBeUndefined()
    await expect(recommendations.getByRole("button")).toHaveCount(0)
    await capture(page, info, "01-closed-degradation")
    for (const code of [401, 500]) {
      setStatus(code); await page.reload()
      await expect(page.getByText("无法加载事件", {exact: true})).toBeVisible()
      await expect(recommendations).toHaveCount(0)
      await capture(page, info, `02-rejected-${code}`)
    }
    setStatus(200); await page.reload(); await expect(recommendations).toContainText("无法应用显示说明")
    await capture(page, info, "03-recovered-read")
  })
})

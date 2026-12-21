import { expect, test, type Page, type Route, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Policy = components["schemas"]["RemediationPolicy"]
type ReadResponse = components["schemas"]["RemediationPolicyReadResponse"]
const route = "/governance/remediation-policies"
const api = "/api/v1/remediation-policies"
const stamp = "2026-11-01T00:00:00Z"
const automation: ReadResponse["automation"] = {execution_available: false, platform_limits: null, usage: null, reason: "automation_unavailable"}
const policy: Policy = {
  id: "policy-alpha", created_by: "drafter", created_at: stamp, state: "disabled", seq: 5, revision: 2,
  revisions: [1, 2].map((revision) => ({policy_id: "policy-alpha", revision, content_hash: String(revision).repeat(64), created_by: "drafter", fresh_auth_ref: `draft-auth-${revision}`, reason: `revision-${revision}-reason`, created_at: stamp,
    content_json: {
      action: {tool_revision: "k8s_deployment_restart@1", arguments: {}},
      target_selector: {resource_type: "k8s.deployment@1", environment: "test", match: {cluster_id: "cluster-alpha", namespace: "payments", workload_kind: "Deployment", workload_name: null}},
      trigger: {alert_sources: [{source_id: "alert-alpha", auth_revision: 1}], alertnames: ["Unavailable"], service_ids: ["checkout"]},
      conditions: [{evidence: {tool_revision: "k8s_deployment_status@1", arguments: {}}, path: "data.ready_replicas", op: "lt", value: 2}],
      evidence_max_age_seconds: 60, limits: {per_resource: {max: 1, window_seconds: 1800}, per_policy: {max: 3, window_seconds: 3600}, failure_budget: 1},
      valid_from: stamp, expires_at: "2026-11-20T00:00:00Z",
    }})),
  events: [{policy_id: "policy-alpha", seq: 1, state: "draft", revision: 1, actor_type: "user", actor_id: "drafter", fresh_auth_ref: "event-auth", reason: "first draft", created_at: stamp},
    {policy_id: "policy-alpha", seq: 5, state: "disabled", revision: 2, actor_type: "system", actor_id: null, fresh_auth_ref: null, reason: "failure_budget_exhausted", created_at: stamp}],
  approvals: [{id: "approval-alpha", policy_id: "policy-alpha", revision: 1, content_hash: "1".repeat(64), approver_id: "former-approver", authority_ids_json: ["past-authority"], fresh_auth_ref: "approval-auth", reason: "approved bounded revision", idempotency_key: "approval-key", approved_at: stamp, valid_from: stamp, expires_at: "2026-11-20T00:00:00Z", revoked_at: "2026-11-02T00:00:00Z", revoked_by: "current-operator", revoke_reason: "withdrawn"}],
}
const displays: ReadResponse["registered_actions"] = [1, 2].map((revision) => ({policy_id: policy.id, revision, tool_revision: "k8s_deployment_restart@1", constraints: {risk: "mutate", reversible: false, rollback: "none", post_check: "annotation_and_rollout"}, action_display: {
  label: `登记动作 revision ${revision}`, description: "Only a registered display", argument_fields: [], impact_template: "Restart {{target.name}}", post_check: "Observe rollout",
}}))

type Scenario = "normal" | "empty-missing" | "long" | 401 | 403 | 404 | 500
type AuthFixture = {identity: string; actorStatus?: 401; policyStatus?: 401 | 403 | 404; actorGate?: Promise<void>; policyGate?: Promise<void>}
type Exchange = {identity: string; method: string; url: string; path: string; requestBody: string | null; expectedStatus: number; status?: number; responseBody?: string}

async function observe(page: Page, identity: string, scenario: Scenario, info: TestInfo, auth?: AuthFixture) {
  const exchanges: Exchange[] = []
  const errors: {text: string; url: string}[] = []
  const failures: string[] = []
  const unexpected: string[] = []
  const pending: Promise<void>[] = []
  const inflight = new Set<string>()
  page.on("request", (request) => inflight.add(request.url()))
  page.on("requestfinished", (request) => inflight.delete(request.url()))
  const origin = `http://127.0.0.1:${process.env.UI4_POLICY_PORT}`
  const send = async (request: Route, body: object, expectedStatus: number) => {
    const req = request.request()
    exchanges.push({identity: auth?.identity ?? identity, method: req.method(), url: req.url(), path: new URL(req.url()).pathname,
      requestBody: req.postData(), expectedStatus})
    await (new URL(req.url()).pathname === "/api/v1/actor" ? auth?.actorGate : auth?.policyGate)
    await request.fulfill({status: expectedStatus, contentType: "application/json", body: JSON.stringify(body)})
  }
  page.on("console", (message) => {if (message.type() === "error") errors.push({text: message.text(), url: message.location().url})})
  page.on("pageerror", (error) => failures.push(`pageerror: ${error.message}`))
  page.on("requestfailed", (request) => failures.push(`requestfailed: ${request.method()} ${request.url()} ${request.failure()?.errorText}`))
  page.on("response", (response) => {
    if (!new URL(response.url()).pathname.startsWith("/api/")) return
    pending.push((async () => {
      const entry = exchanges.find((item) => item.url === response.url() && item.status === undefined)
      if (!entry) {unexpected.push(`unmatched response ${response.url()}`); return}
      entry.status = response.status()
      entry.responseBody = (await response.body()).toString("utf8")
    })())
  })
  await page.route("**/*", async (request) => {
    const req = request.request(), url = new URL(req.url())
    if (url.origin !== origin || req.method() !== "GET") {
      unexpected.push(`${req.method()} ${req.url()}`); return request.abort()
    }
    if (url.pathname === "/api/v1/actor" && auth?.actorStatus) return send(request, {service: "aiops-k8s-gateway", status: "failed", request_id: `${auth.identity}-actor-401`, error: {code: "unauthorized", message: "Session expired"}}, 401)
    const reader = auth?.identity ?? identity
    if (url.pathname === "/api/v1/actor") return send(request, {request_id: `${reader}-actor`, actor: {
      id: reader, username: reader, display_name: reader, roles: identity === "administrator" ? ["platform_administrator"] : ["sre"], capabilities: [], is_platform_administrator: identity === "administrator",
    }}, 200)
    if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/auth/")) {
      if (![api, `${api}/${policy.id}`, `${api}/${policy.id}/revisions/1`, `${api}/${policy.id}/revisions/2`].includes(url.pathname) || url.search) {
        unexpected.push(`undeclared API ${req.url()}`); return request.abort()
      }
      const rejection = auth?.policyStatus ?? (typeof scenario === "number" ? scenario : undefined)
      if (rejection !== undefined) return send(request, {service: "aiops-k8s-gateway", status: "failed", request_id: `${reader}-${rejection}`,
        error: {code: rejection === 404 ? "policy_not_found" : rejection === 500 ? "policy_read_failed" : rejection === 401 ? "unauthorized" : "forbidden", message: "Expected identity-bound fixture rejection"}}, rejection)
      const selected = url.pathname.endsWith("/revisions/1") ? 1 : url.pathname.endsWith("/revisions/2") ? 2 : undefined
      const chosen = selected === undefined ? structuredClone(policy) : {...structuredClone(policy), revision: selected,
        revisions: policy.revisions.filter((item) => item.revision === selected), events: policy.events.filter((item) => item.revision === selected), approvals: policy.approvals.filter((item) => item.revision === selected)}
      const registered = scenario === "empty-missing" ? [] : structuredClone(displays).filter((item) => selected === undefined || item.revision === selected)
      if (scenario === "long") {
        registered.forEach((item) => {
          item.action_display.label = "<script>window.policyInjected=true</script>" + "长字段".repeat(40)
          item.action_display.description = "长字段".repeat(160)
        })
        chosen.revisions[0].reason = "preserved-long-reason-" + "边界".repeat(180)
      }
      return send(request, {request_id: `${reader}-policy-${selected ?? "current"}`, automation,
        registered_actions: registered, ...(url.pathname === api ? {remediation_policies: scenario === "empty-missing" ? [] : [chosen]} : {remediation_policy: chosen})}, 200)
    }
    await request.continue()
  })
  let shot = 0
  return {
    exchanges,
    async screenshot(label: string) {
      await page.screenshot({path: info.outputPath(`${identity}-${++shot}-${label}.png`), fullPage: true})
    },
    async finish() {
      try {
      await expect.poll(() => inflight.size).toBe(0)
      await Promise.all(pending)
      const unapprovedErrors = errors.filter((error) => !exchanges.some((item) => item.expectedStatus >= 400 && item.status === item.expectedStatus
        && item.url === error.url && error.text === `Failed to load resource: the server responded with a status of ${item.expectedStatus} (${item.expectedStatus === 401 ? "Unauthorized" : item.expectedStatus === 403 ? "Forbidden" : item.expectedStatus === 404 ? "Not Found" : "Internal Server Error"})`))
      await writeFile(info.outputPath(`${identity}-http.json`), JSON.stringify({identity, scenario, exchanges, errors, failures, unexpected, unapprovedErrors}, null, 2))
      expect(exchanges.length).toBeGreaterThan(0)
      for (const item of exchanges) {
        expect(item.method).toBe("GET"); expect(item.requestBody).toBeNull()
        expect(item.status, `${identity}: ${item.path}`).toBe(item.expectedStatus)
        expect(item.responseBody).toBeDefined()
      }
      expect(unexpected).toEqual([]); expect(failures).toEqual([]); expect(unapprovedErrors).toEqual([])
      } finally {
        await page.context().close()
        await writeFile(info.outputPath(`${identity}-close.json`), JSON.stringify({identity, closed: true, unfinishedRequests: [...inflight], mutationRequests: exchanges.filter((item) => item.method !== "GET").length}))
      }
    },
  }
}

test("reader: list, current, historical revision and reload retain read-only facts", async ({page}, info) => {
  const log = await observe(page, "namespace-reader", "normal", info)
  try {
    await page.goto(route)
    await expect(page.getByRole("link", {name: policy.id, exact: true})).toBeVisible()
    await log.screenshot("list")
    await page.getByRole("link", {name: policy.id, exact: true}).click()
    await expect(page.getByText("登记动作 revision 2", {exact: true})).toBeVisible()
    await expect(page.getByText("该 namespace 内 Deployment", {exact: true})).toBeVisible()
    await page.getByText("展开完整策略内容", {exact: true}).click()
    await expect(page.getByRole("region", {name: "策略内容"})).toContainText("per_resource")
    await log.screenshot("current")
    await page.getByRole("link", {name: "revision 1", exact: true}).click()
    await expect(page.getByText("登记动作 revision 1", {exact: true})).toBeVisible()
    await expect(page.getByText(/不是该 revision 当时的状态/)).toBeVisible()
    await page.getByText("批准记录 approval-alpha · revision 1", {exact: true}).click()
    await expect(page.getByRole("region", {name: "人类批准历史记录"})).toContainText("former-approver")
    await log.screenshot("history")
    await page.reload()
    await expect(page).toHaveURL(/revision=1$/)
    await expect(page.getByText("登记动作 revision 1", {exact: true})).toBeVisible()
    await expect(page.getByText("自动执行关闭", {exact: true})).toBeVisible()
    await expect(page.getByRole("link", {name: "返回修复策略列表"})).toBeVisible()
    await expect(page.getByRole("button", {name: /启用|执行|创建/})).toHaveCount(0)
    await log.screenshot("reload")
  } finally {await log.finish()}
})

test("administrator: empty list and missing display preserve unavailable fields", async ({page}, info) => {
  const log = await observe(page, "administrator", "empty-missing", info)
  try {
    await page.goto(route)
    await expect(page.getByText("暂无可见修复策略", {exact: true})).toBeVisible()
    await log.screenshot("empty")
    await page.goto(`${route}/${policy.id}`)
    await expect(page.getByRole("region", {name: "登记动作说明"})).toContainText("未提供")
    const status = page.getByRole("region", {name: "自动执行状态"})
    await expect(status).toContainText("平台硬限未提供")
    await expect(status).toContainText("实际用量未提供")
    await expect(page.getByRole("button", {name: /启用|执行|创建/})).toHaveCount(0)
    await log.screenshot("missing")
  } finally {await log.finish()}
})

test("each denied identity keeps its exact 401, 403, 404 or 500 response", async ({browser, baseURL}, info) => {
  for (const [identity, status] of [["expired-reader", 401], ["unprivileged-reader", 403], ["hidden-scope-reader", 404], ["administrator-read-failure", 500]] as const) {
    const context = await browser.newContext({baseURL, viewport: info.project.use.viewport})
    const page = await context.newPage()
    const log = await observe(page, identity, status, info)
    try {
      await page.goto(`${route}/${policy.id}`)
      await expect(page.getByRole("alert")).toContainText(`${identity}-${status}`)
      await expect(page.getByText("暂无可见修复策略", {exact: true})).toHaveCount(0)
      expect(log.exchanges.filter((item) => item.path !== "/api/v1/actor")).toHaveLength(1)
      await log.screenshot(`expected-${status}`)
    } finally {
      try {await log.finish()} finally {await context.close()}
    }
  }
})

test("long untrusted text stays inert, keyboard reachable and inside the viewport", async ({page}, info) => {
  const log = await observe(page, "long-text-reader", "long", info)
  try {
    await page.goto(`${route}/${policy.id}`)
    await expect(page.getByRole("region", {name: "登记动作说明"})).toContainText("<script>window.policyInjected=true</script>")
    expect(await page.evaluate(() => Object.hasOwn(window, "policyInjected"))).toBe(false)
    await page.getByRole("link", {name: "当前版本", exact: true}).focus()
    await page.keyboard.press("Tab")
    await expect(page.getByRole("link", {name: "revision 1", exact: true})).toBeFocused()
    await page.keyboard.press("Enter")
    await expect(page).toHaveURL(/revision=1$/)
    await expect(page.getByText(/不是该 revision 当时的状态/)).toBeVisible()
    await page.getByText("展开完整 revision 记录", {exact: true}).focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("details[open]")).toContainText("preserved-long-reason")
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await log.screenshot("keyboard-long-text")
  } finally {await log.finish()}
})


test("B1: actor checks, switches, revocation and recovery never reuse prior policy content", async ({page}, info) => {
  const auth: AuthFixture = {identity: "reader-A"}
  const log = await observe(page, "actor-switch", "normal", info, auth)
  const privateText = page.getByText("revision-1-reason", {exact: true})
  const recheck = async () => {
    const response = page.waitForResponse((res) => new URL(res.url()).pathname === "/api/v1/actor")
    await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")))
    return response
  }
  const reads = () => log.exchanges.filter((item) => item.path.startsWith(api)).length
  let releaseActor = () => {}, releasePolicy = () => {}
  try {
    await page.goto(`${route}/${policy.id}`)
    await expect(page.getByText("登记动作 revision 2", {exact: true})).toBeVisible()
    await page.getByRole("link", {name: "revision 1", exact: true}).click()
    await expect(privateText).toBeVisible()
    const before = reads()
    auth.actorGate = new Promise<void>((resolve) => {releaseActor = resolve})
    auth.policyGate = new Promise<void>((resolve) => {releasePolicy = resolve})
    auth.identity = "reader-B"; auth.policyStatus = 404
    const checking = recheck()
    await expect(page.getByRole("status")).toContainText("正在读取修复策略")
    await expect(privateText).toHaveCount(0)
    await log.screenshot("identity-check-hides-policy")
    releaseActor(); const checked = await checking; auth.actorGate = undefined
    expect((await checked.json()).actor.id).toBe("reader-B")
    if (info.project.name === "desktop-1440") await expect(page.getByText("reader-B", {exact: true}).first()).toBeVisible()
    await expect.poll(reads).toBe(before + 1)
    await expect(privateText).toHaveCount(0)
    await log.screenshot("reader-B-pending-no-reader-A")
    releasePolicy(); auth.policyGate = undefined
    await expect(page.getByRole("alert")).toContainText("reader-B-404")
    await log.screenshot("reader-B-denied")

    // Returning to A must not surface A's historical cache, even while its GET waits.
    auth.identity = "reader-A"; auth.policyStatus = 403
    auth.policyGate = new Promise<void>((resolve) => {releasePolicy = resolve})
    await recheck()
    await expect.poll(reads).toBe(before + 2)
    await expect(privateText).toHaveCount(0)
    releasePolicy(); auth.policyGate = undefined
    await expect(page.getByRole("alert")).toContainText("reader-A-403")
    await log.screenshot("returning-reader-A-denied-no-cache")

    auth.policyStatus = undefined
    await recheck(); await expect(privateText).toBeVisible()
    auth.policyStatus = 401
    await recheck()
    await expect(page.getByRole("alert")).toContainText("reader-A-401")
    await expect(privateText).toHaveCount(0)
    await log.screenshot("same-reader-policy-401-no-cache")
    auth.policyStatus = undefined
    await recheck(); await expect(privateText).toBeVisible()
    auth.actorStatus = 401
    await recheck()
    await expect(page.getByRole("heading", {name: "登录", exact: true})).toBeVisible()
    await expect(privateText).toHaveCount(0)
    await log.screenshot("actor-401-login-no-policy")
    auth.actorStatus = undefined; auth.policyStatus = 404
    await recheck()
    await expect(page.getByRole("alert")).toContainText("reader-A-404")
    await expect(privateText).toHaveCount(0)
    await log.screenshot("reauthenticated-same-reader-no-cache")
  } finally {
    releaseActor(); releasePolicy(); auth.actorGate = undefined; auth.policyGate = undefined
    await log.finish()
  }
})

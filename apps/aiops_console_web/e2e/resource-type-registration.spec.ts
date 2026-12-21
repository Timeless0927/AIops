import { expect, test, type Route } from "@playwright/test"
import { writeFile } from "node:fs/promises"

const prefix = "/api/v1/admin/resource-types"
const draft = {type_id: "synthetic.device", version: 1, location: "provider", discovery: "manual", environment_source: "binding",
  identity_schema: {type: "object", properties: {device: {type: "string", minLength: 1}}, required: ["device"], additionalProperties: false},
  identity_key: ["device"], fingerprint_projection: "baseline_v1", fingerprint_fields: [], instance_anchor: null,
  display: {label: "网络设备", icon: "network", category: "网络", title: "设备 {identity.device}", subtitle: "{environment} / {team_name}",
    list_fields: [], detail_fields: [{field: "identity.device", label: "设备名称", format: "mono"}]}}
const makeRegistration = (id = "synthetic.device") => ({...draft, type_id: id, type_revision: id + "@1", created_by: "fixture-admin",
  created_at: 1700000000, state: "draft", seq: 1,
  events: [{seq: 1, state: "draft", actor_id: "fixture-admin", fresh_auth_ref: "fresh-draft", reason: "fixture draft", created_at: 1700000000}]})

test("resource type draft, fresh approval, immutable events and local preview stay governed", async ({browser, baseURL}, info) => {
  const context = await browser.newContext({baseURL, viewport: info.project.use.viewport, serviceWorkers: "block"})
  await context.tracing.start({screenshots: true, snapshots: true})
  const page = await context.newPage()
  const consoles: {type: string; text: string; url: string}[] = []
  const pageErrors: string[] = [], requestFailures: {url: string; error: string}[] = [], routeErrors: string[] = []
  const requests: {method: string; path: string; body: unknown}[] = [], responses: {method: string; url: string; status: number}[] = []
  const expectedHTTP: {url: string; status: number; code: string}[] = []
  const origin = new URL(baseURL!).origin
  page.on("console", (message) => consoles.push({type: message.type(), text: message.text(), url: message.location().url}))
  page.on("pageerror", (error) => pageErrors.push(error.message))
  page.on("requestfailed", (request) => requestFailures.push({url: request.url(), error: request.failure()?.errorText ?? "unknown"}))
  page.on("response", (response) => responses.push({method: response.request().method(), url: response.url(), status: response.status()}))
  let registration: ReturnType<typeof makeRegistration> | null = null
  let fresh = false, approveAttempts = 0, reauths = 0, writes = 0, cleanupError: string | null = null
  let conflict = makeRegistration("synthetic.conflict"), unknown = makeRegistration("synthetic.unknown")
  const json = (route: Route, value: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify(value)})
  const reject = (route: Route, status: number, code: string) => {
    expectedHTTP.push({url: route.request().url(), status, code})
    return json(route, {request_id: "fixture-rejected", error: {code, message: code}}, status)
  }
  await context.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method()
    if (url.origin !== origin) { routeErrors.push("external request " + request.url()); return route.abort("blockedbyclient") }
    if (!path.startsWith("/api/") && !path.startsWith("/auth/")) {
      if (method === "GET") return route.continue()
      routeErrors.push("unexpected asset mutation " + method + " " + path); return route.abort("blockedbyclient")
    }
    const body = request.postData() ? request.postDataJSON() : null
    requests.push({method, path, body})
    if (method !== "GET" && request.headers()["x-csrf-token"] !== "fixture-csrf") {
      routeErrors.push("missing csrf " + method + " " + path); return route.abort("blockedbyclient")
    }
    if (method === "GET") {
      if (path === "/api/v1/actor") return json(route, {actor: {id: "fixture-admin", username: "admin", display_name: "管理员",
        roles: ["platform_administrator"], capabilities: [], is_platform_administrator: true}})
      if (path === "/api/v1/admin/users") return json(route, {users: [], teams: [], team_memberships: [], role_bindings: []})
      if (path === "/api/v1/admin/connector-enrollments") return json(route, {connector_enrollments: [], clusters: []})
      if (path === "/api/v1/admin/resource-catalog") return json(route, {discovery_candidates: [], services: [], deployment_targets: [], resource_targets: [], resource_bindings: []})
      if (path === "/auth/csrf") return json(route, {csrf_token: "fixture-csrf"})
      if (path === prefix) return json(route, {request_id: "list", resource_types: [...(registration ? [registration] : []), conflict, unknown]})
      if (decodeURIComponent(path) === prefix + "/synthetic.device@1" && registration) return json(route, {request_id: "detail", resource_type: registration})
      if (decodeURIComponent(path) === prefix + "/synthetic.conflict@1") return json(route, {request_id: "detail", resource_type: conflict})
      if (decodeURIComponent(path) === prefix + "/synthetic.unknown@1") return json(route, {request_id: "detail", resource_type: unknown})
    }
    if (method === "POST" && path === "/auth/reauth") {
      expect(body).toEqual({password: "fixture-password"}); fresh = true; reauths++; return json(route, {})
    }
    if (method === "POST" && path === prefix) {
      expect(body).toEqual({...draft, reason: "登记合成设备"}); expect(registration).toBeNull()
      registration = makeRegistration(); writes++; return json(route, {request_id: "draft", resource_type: registration}, 201)
    }
    if (method === "POST" && decodeURIComponent(path) === prefix + "/synthetic.device@1/approve") {
      approveAttempts++; expect(body).toEqual({expected_seq: 1, reason: "批准准确版本"})
      if (!fresh) return reject(route, 403, "fresh_auth_required")
      expect(registration?.state).toBe("draft")
      registration = {...registration!, state: "approved", seq: 2, events: [...registration!.events,
        {seq: 2, state: "approved", actor_id: "fixture-admin", fresh_auth_ref: "fresh-approve", reason: body.reason, created_at: 1700000001}]}
      writes++; return json(route, {request_id: "approve", resource_type: registration})
    }
    if (method === "POST" && decodeURIComponent(path) === prefix + "/synthetic.conflict@1/approve") {
      expect(body).toEqual({expected_seq: 1, reason: "核对并发冲突"})
      conflict = {...conflict, state: "revoked", seq: 2, events: [...conflict.events,
        {seq: 2, state: "revoked", actor_id: "other-admin", fresh_auth_ref: "fresh-other", reason: "concurrent", created_at: 1700000002}]}
      return reject(route, 409, "resource_type_conflict")
    }
    if (method === "POST" && decodeURIComponent(path) === prefix + "/synthetic.unknown@1/approve") {
      expect(body).toEqual({expected_seq: 1, reason: "核对未知结果"})
      return reject(route, 500, "resource_write_failed")
    }
    routeErrors.push("unapproved API " + method + " " + path); return route.abort("blockedbyclient")
  })
  const screenshot = (name: string) => page.screenshot({path: info.outputPath(name + ".png"), fullPage: true})
  const submitAction = async (reason: string) => {
    await page.getByLabel("变更原因").fill(reason)
    await page.getByRole("button", {name: "确认执行", exact: true}).click()
  }
  const checkWidth = async () => expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  try {
    await page.goto("/admin?section=ai&tab=resource-types")
    await expect(page.getByRole("heading", {name: "资源类型登记", exact: true})).toBeVisible()
    await screenshot("01-entry"); await checkWidth()
    await page.getByLabel("登记配置 JSON").fill("{")
    await page.getByRole("button", {name: "起草资源类型", exact: true}).click()
    await expect(page.getByRole("alert")).toBeVisible()
    expect(writes).toBe(0)
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify(draft, null, 2))
    await page.getByLabel("样例 identity / environment / context JSON").fill(JSON.stringify({identity: {device: "<script>device</script>"}, environment: "test", context: {team_name: "运维", service_name: "网关"}}))
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click()
    await expect(page.getByLabel("本地样例渲染结果")).toContainText("设备 <script>device</script>")
    expect(await page.locator("script").filter({hasText: "device</script>"}).count()).toBe(0)
    await page.getByLabel("样例 identity / environment / context JSON").focus()
    await page.keyboard.press("Tab")
    await expect(page.getByRole("button", {name: "生成本地预览", exact: true})).toBeFocused()
    await page.keyboard.press("Enter")
    await screenshot("02-preview"); await checkWidth()
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify({...draft, display: {...draft.display, icon: "not-a-console-icon"}}))
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click()
    await expect(page.getByLabel("本地样例渲染结果")).toContainText("暂无匹配的有效显示说明")
    await screenshot("03-fallback")
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify(draft))
    await page.getByRole("button", {name: "起草资源类型", exact: true}).click()
    await submitAction("登记合成设备")
    await expect(page.getByRole("dialog")).toHaveCount(0)
    await expect(page).toHaveURL(/resource_type=synthetic.device%401/)
    await expect(page.getByLabel("登记状态事件")).toContainText("fresh-draft")
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click()
    await submitAction("批准准确版本")
    await expect(page.getByLabel("当前密码")).toBeVisible()
    await screenshot("04-fresh-auth-required")
    await page.getByLabel("当前密码").fill("fixture-password")
    await page.getByRole("button", {name: "重新认证并重试", exact: true}).click()
    await expect(page.getByRole("dialog")).toHaveCount(0)
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await expect(page.getByLabel("登记状态事件")).toContainText("fresh-approve")
    await expect(page.getByLabel("登记状态事件").locator("li")).toHaveCount(2)
    await expect(page.getByText("已批准（未启用）", {exact: true})).toBeVisible()
    await page.getByText("冻结配置（只读）", {exact: true}).click()
    await screenshot("05-approved"); await checkWidth()
    await page.reload()
    await expect(page.getByLabel("登记状态事件").locator("li")).toHaveCount(2)
    expect(writes).toBe(2); expect(approveAttempts).toBe(2); expect(reauths).toBe(1)
    await page.getByRole("button", {name: /synthetic.conflict@1/}).click()
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeEnabled()
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click()
    await submitAction("核对并发冲突")
    await expect(page.getByRole("dialog")).toContainText("resource_type_conflict")
    await screenshot("06-cas-conflict")
    const conflicts = () => requests.filter((r) => r.method === "POST" && decodeURIComponent(r.path).includes("synthetic.conflict"))
    await page.getByRole("button", {name: "确认执行", exact: true}).click()
    await expect(page.getByRole("dialog")).toContainText("此动作结果须核对")
    expect(conflicts()).toHaveLength(1)
    await page.getByRole("button", {name: "取消", exact: true}).click()
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await page.getByRole("button", {name: "只读刷新登记", exact: true}).click()
    await expect(page.getByLabel("登记状态事件")).toContainText("concurrent")
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await page.getByRole("button", {name: /synthetic.unknown@1/}).click()
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeEnabled()
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click()
    await submitAction("核对未知结果")
    await expect(page.getByRole("dialog")).toContainText("resource_write_failed")
    await page.getByRole("button", {name: "确认执行", exact: true}).click()
    await expect(page.getByRole("dialog")).toContainText("此动作结果须核对")
    expect(requests.filter((r) => r.method === "POST" && decodeURIComponent(r.path).includes("synthetic.unknown"))).toHaveLength(1)
    await page.getByRole("button", {name: "取消", exact: true}).click()
    await screenshot("07-result-requires-review"); await checkWidth()
    expect(writes).toBe(2)
    expect(requests.filter((r) => r.method === "POST" && r.path !== "/auth/reauth")).toHaveLength(5)
    await page.waitForLoadState("networkidle")
  } finally {
    try { await context.tracing.stop({path: info.outputPath("trace.zip")}) } catch (error) { cleanupError = String(error) }
    try { await context.close() } catch (error) { cleanupError = String(error) }
    const expectedConsole = (message: typeof consoles[number]) => message.type === "error" && expectedHTTP.some((http) =>
      http.url === message.url && message.text === "Failed to load resource: the server responded with a status of " + http.status + " (" + ({403: "Forbidden", 409: "Conflict", 500: "Internal Server Error"}[http.status]) + ")")
    const unexpectedConsole = consoles.filter((message) => ["error", "warning"].includes(message.type) && !expectedConsole(message))
    const unexpectedHTTP = responses.filter((response) => response.status >= 400 && !expectedHTTP.some((http) => http.url === response.url && http.status === response.status))
    await writeFile(info.outputPath("observations.json"), JSON.stringify({closed: true, consoles, pageErrors, requestFailures, routeErrors,
      requests, responses, expectedHTTP, unexpectedConsole, unexpectedHTTP, cleanupError, writes, approveAttempts, reauths}, null, 2))
    expect({unexpectedConsole, unexpectedHTTP, pageErrors, requestFailures, routeErrors, cleanupError}).toEqual({
      unexpectedConsole: [], unexpectedHTTP: [], pageErrors: [], requestFailures: [], routeErrors: [], cleanupError: null,
    })
  }
})

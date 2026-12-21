import { expect, test, type Route } from "@playwright/test"
import { writeFile } from "node:fs/promises"

// Actual React Query/browser timers; only HTTP responses are controlled.
test("model verification stays paused after a failed read and one successful manual refresh", async ({page}, testInfo) => {
  const requests: Array<{method: string; path: string; status: number}> = []
  const pageErrors: string[] = []
  let verification: "verified" | "verifying" = "verified"
  let readsSinceTest = 0
  let failNextPoll = false
  const json = (route: Route, body: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "model-polling-fixture", ...body})})
  page.on("pageerror", (error) => pageErrors.push(error.message))
  await page.route("**/*", async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === "/api/v1/actor") return json(route, {actor: {id: "model-admin", username: "model-admin", display_name: "模型管理员", roles: ["platform_administrator"], capabilities: [], is_platform_administrator: true}})
    if (path === "/auth/csrf") return json(route, {csrf_token: "model-polling-csrf"})
    if (path === "/api/v1/admin/users") return json(route, {users: [], teams: [], team_memberships: [], role_bindings: []})
    if (path === "/api/v1/admin/connector-enrollments") return json(route, {connector_enrollments: [], clusters: []})
    if (path === "/api/v1/admin/resource-catalog") return json(route, {discovery_candidates: [], services: [], deployment_targets: [], resource_bindings: []})
    if (path.startsWith("/api/v1/admin/model-provider")) {
      if (path.endsWith("/test")) {
        expect(request.method()).toBe("POST")
        expect(request.postDataJSON()).toEqual({expected_revision: "model:revision-1", reason: "显式验证模型"})
        verification = "verifying"
        readsSinceTest = 0
        failNextPoll = true
        requests.push({method: request.method(), path, status: 202})
        return json(route, {verification: {operation_id: "verify:explicit", revision: "model:revision-1", state: "verifying"}}, 202)
      }
      expect(request.method()).toBe("GET")
      readsSinceTest += 1
      if (failNextPoll && readsSinceTest === 2) {
        failNextPoll = false
        requests.push({method: "GET", path, status: 503})
        return json(route, {error: {code: "owner_unavailable", message: "synthetic upstream failure"}}, 503)
      }
      requests.push({method: "GET", path, status: 200})
      return json(route, {model_provider: {
        readiness: verification === "verified" ? "ready" : "not_ready", configuration_revision: "model:revision-1",
        configuration: {endpoint: "https://models.example.test/v1", endpoint_scope: "external", model: "polling-fixture", timeout_seconds: 30, credential_configured: true},
        verification: {operation_id: "verify:explicit", state: verification, revision: "model:revision-1", checked_at: null, reason_code: null},
        availability: {state: "available", observed_at: null, reason_code: null},
        runtime: {state: verification === "verified" ? "ready" : "activating", active_model_revision: verification === "verified" ? "model:revision-1" : null, runtime_epoch: "polling-fixture"},
      }})
    }
    if (path.startsWith("/api/") || path.startsWith("/auth/")) throw new Error(`Unexpected fixture request: ${request.method()} ${path}`)
    return route.continue()
  })
  await page.goto("/admin?section=ai&tab=model")
  await expect(page.getByText("已验证", {exact: true})).toBeVisible()
  const testModel = async () => {
    await page.getByRole("button", {name: "测试", exact: true}).click()
    const dialog = page.getByRole("dialog", {name: "测试 Model Provider"})
    await dialog.getByLabel("变更原因").fill("显式验证模型")
    await dialog.getByRole("button", {name: "确认执行"}).click()
    await expect(page.getByText("验证中", {exact: true})).toBeVisible()
  }
  await testModel()
  await expect(page.getByText("无法读取模型配置", {exact: true})).toBeVisible()
  const afterError = requests.length
  await page.waitForTimeout(2200)
  expect(requests).toHaveLength(afterError)

  await page.getByRole("button", {name: "刷新状态", exact: true}).click()
  await expect(page.getByText("验证中", {exact: true})).toBeVisible()
  await expect(page.getByText("已停止自动刷新", {exact: true})).toBeVisible()
  expect(requests).toHaveLength(afterError + 1)
  await page.waitForTimeout(2200)
  expect(requests).toHaveLength(afterError + 1)
  expect(requests.filter(({method}) => method !== "GET")).toHaveLength(1)

  verification = "verified"
  await page.getByRole("button", {name: "刷新状态", exact: true}).click()
  await expect(page.getByText("已验证", {exact: true})).toBeVisible()
  await testModel()
  const beforeResumedPoll = requests.length
  await expect(page.getByText("无法读取模型配置", {exact: true})).toBeVisible()
  expect(requests).toHaveLength(beforeResumedPoll + 1)
  expect(requests.filter(({method}) => method !== "GET")).toHaveLength(2)
  expect(pageErrors).toEqual([])
  const evidencePath = testInfo.outputPath("model-provider-polling-requests.json")
  await writeFile(evidencePath, JSON.stringify({fixture: true, actualReactQuery: true, realBrowserTimers: true, pausedObservationMs: 2200, passed: true, requests}, null, 2))
  await testInfo.attach("model-provider-polling-requests", {path: evidencePath, contentType: "application/json"})
})

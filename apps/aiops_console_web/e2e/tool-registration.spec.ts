import { expect, test, type Route, type Request } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Registration = components["schemas"]["ToolRegistration"]
const prefix = "/api/v1/admin/tool-registrations"
const draft = {
  "tool_id": "ui3_status_sample",
  "version": 1,
  "provider_kind": "builtin",
  "provider_ref": {
    "adapter": "k8s.deployment_status",
    "adapter_version": 1
  },
  "input_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {}
  },
  "input_limits": null,
  "output_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "uid": {
        "type": "string"
      },
      "resource_version": {
        "type": "string"
      },
      "generation": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "observed_generation": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "updated_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "ready_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "available_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "unavailable_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "conditions": {
        "type": "array",
        "items": {
          "type": "object",
          "additionalProperties": false,
          "properties": {
            "type": {
              "type": "string"
            },
            "reason": {
              "type": "string"
            },
            "message": {
              "type": "string"
            },
            "status": {
              "type": "string",
              "enum": [
                "True",
                "False",
                "Unknown"
              ]
            },
            "last_transition_time": {
              "oneOf": [
                {
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ]
            }
          },
          "required": [
            "type",
            "reason",
            "message",
            "status",
            "last_transition_time"
          ]
        }
      }
    },
    "required": [
      "uid",
      "resource_version",
      "generation",
      "observed_generation",
      "replicas",
      "updated_replicas",
      "ready_replicas",
      "available_replicas",
      "unavailable_replicas",
      "conditions"
    ]
  },
  "risk": "read",
  "resource_types": [
    "k8s.deployment@1"
  ],
  "max_result_bytes": 32768,
  "timeout_seconds": 12,
  "description": "Read status of the bound resource",
  "display": {
    "title": "状态样例",
    "sections": [
      {
        "type": "kv",
        "fields": [
          {
            "path": "data.ready_replicas",
            "label": "Ready replicas",
            "format": "number"
          }
        ]
      },
      {
        "type": "table",
        "rows": "data.conditions[]",
        "columns": [
          {
            "path": "type",
            "label": "Condition",
            "format": "text"
          },
          {
            "path": "status",
            "label": "Status",
            "format": "badge"
          }
        ],
        "severity": [
          {
            "when": {
              "path": "status",
              "op": "eq",
              "value": "False"
            },
            "level": "critical"
          }
        ]
      }
    ]
  },
  "action_display": null
} satisfies Omit<components["schemas"]["ToolRegistrationRequest"], "reason">
const sample = {
  "data": {
    "ready_replicas": 2,
    "conditions": [
      {
        "type": "<script>local</script>xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "reason": "Synthetic",
        "message": "local sample",
        "status": "False",
        "last_transition_time": null
      }
    ]
  },
  "gaps": [
    "本地合成样例，不是已接受事实"
  ],
  "observed_at": "2026-11-05T01:00:00Z"
}
const makeRegistration = (id = draft.tool_id): Registration => ({...draft, tool_id: id, tool_revision: id + "@1",
  created_by: "fixture-admin", created_at: 1700000000, state: "draft", seq: 1,
  events: [{seq: 1, state: "draft", actor_id: "fixture-admin", fresh_auth_ref: "fresh-draft", reason: "fixture draft", created_at: 1700000000}]})

test("tool registration preserves approval, CAS and local preview boundaries", async ({browser, baseURL}, info) => {
  const context = await browser.newContext({baseURL, viewport: info.project.use.viewport, serviceWorkers: "block"})
  await context.tracing.start({screenshots: true, snapshots: true})
  const page = await context.newPage(), origin = new URL(baseURL!).origin
  const consoles: {type: string; text: string; url: string}[] = [], pageErrors: string[] = [], routeErrors: string[] = []
  const requestFailures: {id: number; url: string; error: string}[] = []
  const requests: {id: number; method: string; url: string; body: string | null; finished?: boolean}[] = []
  const responses: {id: number; method: string; url: string; status: number; body: string | null; bodyError?: string}[] = []
  const expectedHTTP: {id: number; url: string; status: number; code: string}[] = []
  const identities = new Map<Request, number>(), bodyReads = new Set<Promise<void>>()
  context.on("request", (request) => {
    identities.set(request, requests.length + 1)
    requests.push({id: requests.length + 1, method: request.method(), url: request.url(), body: request.postData()})
  })
  context.on("requestfinished", (request) => { const row = requests.find((r) => r.id === identities.get(request)); if (row) row.finished = true })
  context.on("requestfailed", (request) => requestFailures.push({id: identities.get(request) ?? -1, url: request.url(), error: request.failure()?.errorText ?? "unknown"}))
  context.on("response", (response) => {
    const row: typeof responses[number] = {id: identities.get(response.request()) ?? -1, method: response.request().method(), url: response.url(), status: response.status(), body: null}
    responses.push(row)
    const read = response.body().then((body) => { row.body = body.toString("utf8") }, (error) => { row.bodyError = String(error) })
    bodyReads.add(read); void read.finally(() => bodyReads.delete(read))
  })
  context.on("page", (other) => { if (other !== page) routeErrors.push("unexpected page") })
  page.on("console", (message) => consoles.push({type: message.type(), text: message.text(), url: message.location().url}))
  page.on("pageerror", (error) => pageErrors.push(error.message))
  let registration: Registration | null = null, conflict = makeRegistration("ui3_conflict"), unknown = makeRegistration("ui3_unknown")
  const mutation: Registration = {...makeRegistration("ui3_existing_action"), risk: "mutate", state: "approved", seq: 2,
    provider_ref: {adapter: "k8s.deployment_restart", adapter_version: 1},
    events: [...makeRegistration("ui3_existing_action").events, {seq: 2, state: "approved", actor_id: "fixture-admin", fresh_auth_ref: "fresh-existing-approve", reason: "Existing approval", created_at: 1700000001}],
    action_display: {label: "已有动作", description: "Existing action", argument_fields: [], impact_template: "Existing action"},
    governed_action: {idempotency: "execution_id" as const, outcome_query: "existing_outcome@1", preflight: "server_dry_run" as const,
      post_check: "annotation_and_rollout" as const, rollback: "none" as const, reversible: false as const, execution_timeout_seconds: 300}}
  let fresh = false, approveAttempts = 0, reauths = 0, writes = 0, closed = false
  const json = (route: Route, value: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify(value)})
  const reject = (route: Route, status: number, code: string) => {
    expectedHTTP.push({id: identities.get(route.request()) ?? -1, url: route.request().url(), status, code})
    return json(route, {request_id: "fixture-rejected", error: {code, message: code}}, status)
  }
  await context.route("**/*", async (route) => {
    try {
      const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method(), decoded = decodeURIComponent(path)
      if (url.origin !== origin) throw new Error("external request " + request.url())
      if (!path.startsWith("/api/") && !path.startsWith("/auth/")) {
        if (method === "GET") return await route.continue()
        throw new Error("asset mutation " + method + " " + path)
      }
      const body = request.postData() ? request.postDataJSON() : null
      if (method !== "GET") expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
      if (method === "GET") {
        if (path === "/api/v1/actor") return await json(route, {actor: {id: "fixture-admin", username: "admin", display_name: "管理员", roles: ["platform_administrator"], capabilities: [], is_platform_administrator: true}})
        if (path === "/api/v1/admin/users") return await json(route, {users: [], teams: [], team_memberships: [], role_bindings: []})
        if (path === "/api/v1/admin/connector-enrollments") return await json(route, {connector_enrollments: [], clusters: []})
        if (path === "/api/v1/admin/resource-catalog") return await json(route, {discovery_candidates: [], services: [], deployment_targets: [], resource_targets: [], resource_bindings: []})
        if (path === "/auth/csrf") return await json(route, {csrf_token: "fixture-csrf"})
        if (path === prefix) return await json(route, {request_id: "list", tool_registrations: [...(registration ? [registration] : []), conflict, unknown, mutation]})
        const value = [registration, conflict, unknown, mutation].find((r) => r && decoded === prefix + "/" + r.tool_revision)
        if (value) return await json(route, {request_id: "detail", tool_registration: value})
      }
      if (method === "POST" && path === "/auth/reauth") {
        expect(body).toEqual({password: "fixture-password"}); fresh = true; reauths++; return await json(route, {})
      }
      if (method === "POST" && path === prefix) {
        expect(body).toEqual({...draft, reason: "登记工具样例"}); expect(registration).toBeNull()
        registration = makeRegistration(); writes++; return await json(route, {request_id: "draft", tool_registration: registration}, 201)
      }
      if (method === "POST" && decoded === prefix + "/ui3_status_sample@1/approve") {
        approveAttempts++; expect(body).toEqual({expected_seq: 1, reason: "批准准确版本"})
        if (!fresh) return await reject(route, 403, "fresh_auth_required")
        expect(registration?.state).toBe("draft")
        registration = {...registration!, state: "approved", seq: 2, events: [...registration!.events,
          {seq: 2, state: "approved", actor_id: "fixture-admin", fresh_auth_ref: "fresh-approve", reason: body.reason, created_at: 1700000001}]}
        writes++; return await json(route, {request_id: "approve", tool_registration: registration})
      }
      if (method === "POST" && decoded === prefix + "/ui3_conflict@1/approve") {
        expect(body).toEqual({expected_seq: 1, reason: "核对并发冲突"})
        conflict = {...conflict, state: "revoked", seq: 2, events: [...conflict.events,
          {seq: 2, state: "revoked", actor_id: "other-admin", fresh_auth_ref: "fresh-other", reason: "concurrent", created_at: 1700000002}]}
        return await reject(route, 409, "tool_conflict")
      }
      if (method === "POST" && decoded === prefix + "/ui3_unknown@1/approve") {
        expect(body).toEqual({expected_seq: 1, reason: "核对未知结果"})
        return await reject(route, 500, "tool_write_failed")
      }
      throw new Error("unapproved API " + method + " " + path)
    } catch (error) { routeErrors.push(String(error)); await route.abort("blockedbyclient") }
  })
  const screenshot = (name: string) => page.screenshot({path: info.outputPath(name + ".png"), fullPage: true})
  const submitAction = async (reason: string) => { await page.getByLabel("变更原因").fill(reason); await page.getByRole("button", {name: "确认执行", exact: true}).click() }
  const preview = page.getByLabel("本地样例渲染结果")
  const layoutChecks: unknown[] = []
  const checkWidth = async () => {
    const result = await page.locator('[data-slot="card"]').evaluateAll((cards) => {
      const issues: string[] = []
      for (const card of cards) {
        const boundary = card.getBoundingClientRect()
        for (const element of card.querySelectorAll('[data-slot="card-content"] > p, form > p, [data-slot="field-label"], [data-slot="card-title"], textarea')) {
          const box = element.getBoundingClientRect(), label = element.getAttribute("id") ?? element.textContent?.slice(0, 45)
          if (box.left < boundary.left - 1 || box.right > boundary.right + 1) issues.push("card boundary: " + label)
          if (!(element instanceof HTMLTextAreaElement)) {
            const range = document.createRange(); range.selectNodeContents(element)
            for (const rect of range.getClientRects()) {
              if (rect.left < boundary.left - 1 || rect.right > boundary.right + 1) issues.push("clipped text: " + label)
            }
          }
        }
      }
      return {documentFits: document.documentElement.scrollWidth <= innerWidth, issues}
    })
    layoutChecks.push(result); expect(result).toEqual({documentFits: true, issues: []})
  }
  const checkEditorScroll = async () => {
    for (const name of ["登记配置 JSON", "样例 data / gaps / observed_at JSON"]) {
      const editor = page.getByLabel(name)
      const result = await editor.evaluate((node) => {
        const el = node as HTMLTextAreaElement, style = getComputedStyle(el)
        const original = {left: el.scrollLeft, top: el.scrollTop}
        const value = el.value
        el.scrollLeft = el.scrollWidth; el.scrollTop = el.scrollHeight
        const reached = {horizontal: el.scrollWidth <= el.clientWidth + 1 || el.scrollLeft >= el.scrollWidth - el.clientWidth - 2,
          vertical: el.scrollHeight <= el.clientHeight + 1 || el.scrollTop >= el.scrollHeight - el.clientHeight - 2,
          bounded: ["auto", "scroll"].includes(style.overflowX) && ["auto", "scroll"].includes(style.overflowY), unchanged: el.value === value}
        el.scrollLeft = original.left; el.scrollTop = original.top
        return reached
      })
      layoutChecks.push({editor: name, result}); expect(result).toEqual({horizontal: true, vertical: true, bounded: true, unchanged: true})
    }
  }
  try {
    await page.goto("/admin?section=ai&tab=tool-registrations")
    await expect(page.getByRole("heading", {name: "工具登记", level: 3, exact: true})).toBeVisible()
    await screenshot("01-entry"); await checkWidth(); await checkEditorScroll()
    expect(JSON.parse(await page.getByLabel("登记配置 JSON").inputValue())).toEqual(draft)
    await page.getByLabel("登记配置 JSON").fill("{"); await page.getByRole("button", {name: "起草工具", exact: true}).click()
    await expect(page.getByRole("alert")).toBeVisible(); expect(writes).toBe(0)
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify(draft))
    await page.getByLabel("样例 data / gaps / observed_at JSON").fill(JSON.stringify(sample))
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click()
    await expect(preview).toContainText("local-preview-synthetic"); await expect(preview).toContainText("严重")
    await expect(preview).toContainText("<script>local</script>")
    expect(await page.locator("script").filter({hasText: "<script>local</script>"}).count()).toBe(0)
    await page.getByLabel("样例 data / gaps / observed_at JSON").focus(); await page.keyboard.press("Tab")
    await expect(page.getByRole("button", {name: "生成本地预览", exact: true})).toBeFocused(); await page.keyboard.press("Enter")
    await screenshot("02-local-preview"); await checkWidth(); await checkEditorScroll()
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify({...draft, display: {...draft.display, title: "{data.constructor}"}}))
    await expect(preview).toHaveCount(0); await page.getByRole("button", {name: "生成本地预览", exact: true}).click()
    await expect(preview).toContainText("已回退为有界文本"); await screenshot("03-fallback")
    await page.getByLabel("登记配置 JSON").fill(JSON.stringify(draft)); await expect(preview).toHaveCount(0)
    await page.getByLabel("样例 data / gaps / observed_at JSON").fill(JSON.stringify({...sample, source: {ref: "claimed-real-source"}}))
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click()
    await expect(page.getByRole("alert").filter({hasText: "来源固定为本地合成"})).toBeVisible(); await expect(preview).toHaveCount(0)
    await page.getByLabel("样例 data / gaps / observed_at JSON").fill(JSON.stringify(sample))
    await page.getByRole("button", {name: "起草工具", exact: true}).click(); await submitAction("登记工具样例")
    await expect(page.getByRole("dialog")).toHaveCount(0); await expect(page).toHaveURL(/tool_revision=ui3_status_sample%401/)
    await expect(page.getByLabel("登记状态事件")).toContainText("fresh-draft")
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click(); await submitAction("批准准确版本")
    await expect(page.getByLabel("当前密码")).toBeVisible(); await screenshot("04-fresh-auth-required")
    await page.getByLabel("当前密码").fill("fixture-password"); await page.getByRole("button", {name: "重新认证并重试", exact: true}).click()
    await expect(page.getByRole("dialog")).toHaveCount(0)
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await expect(page.getByLabel("登记状态事件").locator("li")).toHaveCount(2)
    await expect(page.getByLabel("登记状态事件")).toContainText("fresh-approve")
    await expect(page.getByText("已批准（未启用）", {exact: true})).toBeVisible()
    await page.getByText("冻结配置（只读）", {exact: true}).click(); await screenshot("05-approved"); await checkWidth(); await checkEditorScroll()
    await page.getByRole("button", {name: "预览选中 revision", exact: true}).click(); await expect(preview).toHaveCount(0)
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click(); await expect(preview).toContainText("ui3_status_sample@1")
    await page.getByRole("button", {name: /ui3_existing_action@1/}).click(); await expect(preview).toHaveCount(0)
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await expect(page.getByText("mutate", {exact: true})).toBeVisible()
    await page.getByRole("button", {name: /ui3_status_sample@1/}).click(); await expect(preview).toHaveCount(0)
    await page.getByRole("button", {name: /ui3_existing_action@1/}).click(); await expect(preview).toHaveCount(0)
    await page.getByRole("button", {name: "预览编辑中配置", exact: true}).click(); await expect(preview).toHaveCount(0)
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click(); await expect(preview).toContainText("ui3_status_sample@1")
    await page.getByRole("button", {name: "预览选中 revision", exact: true}).click(); await expect(preview).toHaveCount(0)
    await page.getByRole("button", {name: "生成本地预览", exact: true}).click(); await expect(preview).toContainText("ui3_existing_action@1")
    await screenshot("06-preview-source-switch"); await checkWidth(); await checkEditorScroll()
    await page.reload(); await expect(preview).toHaveCount(0); expect(writes).toBe(2); expect(approveAttempts).toBe(2); expect(reauths).toBe(1)
    await page.getByRole("button", {name: /ui3_conflict@1/}).click()
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeEnabled()
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click(); await submitAction("核对并发冲突")
    await expect(page.getByRole("dialog")).toContainText("tool_conflict"); await screenshot("07-cas-conflict")
    await page.getByRole("button", {name: "确认执行", exact: true}).click(); await expect(page.getByRole("dialog")).toContainText("此动作结果须核对")
    expect(requests.filter((r) => r.method === "POST" && decodeURIComponent(r.url).includes("ui3_conflict"))).toHaveLength(1)
    await page.getByRole("button", {name: "取消", exact: true}).click()
    await expect(page.getByRole("button", {name: "批准此 revision", exact: true})).toBeDisabled()
    await page.getByRole("button", {name: "只读刷新登记", exact: true}).click(); await expect(page.getByLabel("登记状态事件")).toContainText("concurrent")
    await page.getByRole("button", {name: /ui3_unknown@1/}).click()
    await page.getByRole("button", {name: "批准此 revision", exact: true}).click(); await submitAction("核对未知结果")
    await expect(page.getByRole("dialog")).toContainText("tool_write_failed")
    await page.getByRole("button", {name: "确认执行", exact: true}).click(); await expect(page.getByRole("dialog")).toContainText("此动作结果须核对")
    expect(requests.filter((r) => r.method === "POST" && decodeURIComponent(r.url).includes("ui3_unknown"))).toHaveLength(1)
    await page.getByRole("button", {name: "取消", exact: true}).click(); await screenshot("08-result-requires-review"); await checkWidth()
    expect(writes).toBe(2)
    expect(requests.filter((r) => r.method === "POST" && new URL(r.url).pathname !== "/auth/reauth")).toHaveLength(5)
    expect(requests.some((r) => /\/(enable|disable|revoke|analysis|facts|execute)(?:\/|\?|$)/.test(r.url))).toBe(false)
    await page.waitForLoadState("networkidle"); await Promise.all([...bodyReads])
  } finally {
    const cleanupErrors: string[] = []
    try { await context.tracing.stop({path: info.outputPath("trace.zip")}) } catch (error) { cleanupErrors.push(String(error)) }
    try { await context.close(); closed = true } catch (error) { cleanupErrors.push(String(error)) }
    await Promise.all([...bodyReads])
    const expectedMessages = [...expectedHTTP]
    const unexpectedConsole = consoles.filter((message) => {
      if (!["error", "warning"].includes(message.type)) return false
      const index = expectedMessages.findIndex((http) => http.url === message.url && message.type === "error" && message.text ===
        "Failed to load resource: the server responded with a status of " + http.status + " (" + ({403: "Forbidden", 409: "Conflict", 500: "Internal Server Error"}[http.status]) + ")")
      if (index < 0) return true
      expectedMessages.splice(index, 1); return false
    })
    const unexpectedHTTP = responses.filter((response) => response.status >= 400 && !expectedHTTP.some((http) =>
      http.id === response.id && http.url === response.url && http.status === response.status && response.body !== null && JSON.parse(response.body).error?.code === http.code))
    const missingHTTP = expectedHTTP.filter((http) => !responses.some((response) => response.id === http.id && response.status === http.status))
    const bodyErrors = responses.filter((r) => r.bodyError), unfinished = requests.filter((r) => !r.finished)
    await writeFile(info.outputPath("observations.json"), JSON.stringify({closed, layoutChecks, requests, responses, expectedHTTP, consoles, pageErrors,
      requestFailures, routeErrors, unexpectedConsole, unexpectedHTTP, missingHTTP, bodyErrors, unfinished, cleanupErrors, writes, approveAttempts, reauths}, null, 2))
    expect({closed, unexpectedConsole, unexpectedHTTP, missingHTTP, bodyErrors, unfinished, pageErrors, requestFailures, routeErrors, cleanupErrors}).toEqual({
      closed: true, unexpectedConsole: [], unexpectedHTTP: [], missingHTTP: [], bodyErrors: [], unfinished: [], pageErrors: [], requestFailures: [], routeErrors: [], cleanupErrors: [],
    })
  }
})

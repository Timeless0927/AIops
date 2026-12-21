import { createHash } from "node:crypto"
import { writeFile } from "node:fs/promises"
import { chromium, expect, test, type Request, type Route } from "@playwright/test"

type Scope = {resource_type: string; match: Record<string, string | null>}

const k8s: Scope[] = [{resource_type: "k8s.deployment@1", match: {cluster_id: "cluster-a", namespace: null, workload_kind: null, workload_name: null}}]
const generic: Scope[] = [{resource_type: "synthetic.netdevice@1", match: {device: null, site: "east"}}]
const narrow: Scope[] = [{resource_type: "k8s.deployment@1", match: {cluster_id: "cluster-a", namespace: "payments", workload_kind: "Deployment", workload_name: "web"}}]
const policy = [{name: "query_metrics", version: "prometheus-query-v1", read_only: true}]

function integration(id: string, scopes: Scope[]) {
  return {id, name: id, endpoint: "https://fixture.invalid", credential_configured: false,
    capabilities: policy, scopes, enabled: true, revision: "scope-r1",
    verification: {state: "unverified", reason_code: null, verified_revision: null},
    health: {status: "unknown", checked_at: null, error: null}, capability_snapshot: null,
    verified_capability_snapshot: null, capability_changed: false, created_at: 1, updated_at: 1}
}

function skill(id: string, scopes: Scope[]) {
  return {id, name: id, enabled: false, active_version: null, latest_version: 1,
    versions: [{version: 1, instruction: "Read device health", workflow: [], scopes,
      required_mcp: [], created_by: "admin", reason: "reviewed", created_at: 1,
      dependency: {state: "ready", reason_code: null}}],
    availability: {state: "disabled", reason_code: "skill_disabled"}, created_at: 1, updated_at: 1}
}

test("registry writers and readers use canonical scopes within the existing K8s editor boundary", async ({baseURL}, info) => {
  const browser = await chromium.launch()
  const context = await browser.newContext({viewport: info.project.use.viewport})
  const page = await context.newPage()
  const requests = new Map<Request, {id: number; url: string; method: string; status?: number; body?: string; bodySha256?: string; finished?: boolean; failed?: string}>()
  const errors: string[] = [], consoleErrors: string[] = [], close: string[] = []
  const callbacks = new Set<Promise<void>>()
  const mutations: {path: string; body: Record<string, unknown>; csrf: string | undefined}[] = []
  const allowedErrors: {path: string; status: number; code: string}[] = []
  const integrations = [integration("generic-mcp", generic), integration("mixed-mcp", [...generic, ...k8s]), integration("narrow-mcp", narrow)]
  const skills = [skill("generic-skill", generic), skill("mixed-skill", [...generic, ...k8s]), skill("narrow-skill", narrow)]
  let fresh = false, denyCSRF = true, denyCAS = true
  const record = (work: () => Promise<void>) => {
    const pending = work().catch((error) => { errors.push(String(error)) })
    callbacks.add(pending)
    void pending.finally(() => callbacks.delete(pending))
  }
  page.on("request", (request) => requests.set(request, {id: requests.size + 1, url: request.url(), method: request.method()}))
  page.on("requestfinished", (request) => record(async () => {
    const entry = requests.get(request)!
    const response = await request.response()
    if (!response) throw new Error("Finished request has no response: " + entry.url)
    entry.status = response.status()
    const body = await response.body()
    entry.body = body.toString("base64")
    entry.bodySha256 = createHash("sha256").update(body).digest("hex")
    entry.finished = true
  }))
  page.on("requestfailed", (request) => { requests.get(request)!.failed = request.failure()?.errorText ?? "unknown" })
  page.on("pageerror", (error) => errors.push(error.message))
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()) })
  page.on("close", () => close.push("page"))
  context.on("close", () => close.push("context"))
  browser.on("disconnected", () => close.push("browser"))
  const respond = (route: Route, value: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify(value)})
  const deny = (route: Route, status: number, code: string) => {
    allowedErrors.push({path: new URL(route.request().url()).pathname, status, code})
    return respond(route, {error: {code, message: code}}, status)
  }
  const snapshot = async (name: string) => {
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await page.screenshot({path: info.outputPath(name + ".png"), fullPage: true})
  }
  const confirm = async () => {
    await page.getByLabel("变更原因", {exact: true}).fill("fixture reviewed scope")
    await page.getByRole("button", {name: "确认执行", exact: true}).click()
  }
  const article = (id: string) => page.getByRole("article").filter({has: page.getByRole("heading", {name: id, exact: true})})
  try {
    await page.route("**/*", async (route) => {
      const request = route.request(), url = new URL(request.url()), path = url.pathname
      if (url.origin !== new URL(baseURL!).origin) { errors.push("External request: " + url); return route.abort() }
      if (path === "/api/v1/actor") return respond(route, {actor: {id: "admin", username: "admin", display_name: "管理员",
        roles: ["platform_administrator"], capabilities: [], is_platform_administrator: true}})
      if (path === "/api/v1/admin/users") return respond(route, {users: [], teams: [], team_memberships: [], role_bindings: []})
      if (path === "/api/v1/admin/connector-enrollments") return respond(route, {connector_enrollments: [], clusters: []})
      if (path === "/api/v1/admin/resource-catalog") return respond(route, {discovery_candidates: [], services: [], deployment_targets: [], resource_targets: [], resource_bindings: []})
      if (path === "/api/v1/admin/audit") return respond(route, {audit: []})
      if (path === "/auth/csrf") return respond(route, {csrf_token: "fixture-csrf"})
      if (path === "/auth/reauth") { fresh = true; return respond(route, {authenticated: true}) }
      if (request.method() === "GET" && path === "/api/v1/admin/mcp-integrations") return respond(route, {mcp_integrations: integrations})
      if (request.method() === "GET" && path === "/api/v1/admin/skills") return respond(route, {skills})
      if (path.startsWith("/api/v1/admin/") && ["POST", "PATCH"].includes(request.method())) {
        const body = request.postDataJSON() as Record<string, unknown>
        mutations.push({path, body, csrf: request.headers()["x-csrf-token"]})
        if (path === "/api/v1/admin/mcp-integrations" && !fresh) return deny(route, 403, "fresh_auth_required")
        if (path === "/api/v1/admin/mcp-integrations/k8s-mcp" && denyCSRF) { denyCSRF = false; return deny(route, 403, "csrf_invalid") }
        if (path === "/api/v1/admin/mcp-integrations/generic-mcp" && denyCAS) { denyCAS = false; return deny(route, 409, "revision_conflict") }
        const configuration = Object.fromEntries(Object.entries(body).filter(([key]) => !["reason", "credential", "expected_revision"].includes(key)))
        if (path === "/api/v1/admin/mcp-integrations") {
          const item = {...integration("k8s-mcp", k8s), ...configuration}
          integrations.push(item as typeof integrations[number])
          return respond(route, {mcp_integration: item}, 201)
        }
        if (request.method() === "PATCH") {
          const index = integrations.findIndex((item) => path.endsWith("/" + item.id))
          if (index < 0) { errors.push("Unknown patch " + path); return route.abort() }
          integrations[index] = {...integrations[index], ...configuration, revision: "scope-r2"} as typeof integrations[number]
          return respond(route, {mcp_integration: integrations[index]})
        }
        if (path === "/api/v1/admin/skills") {
          const item = {...skill("k8s-skill", k8s), name: String(body.name)}
          item.versions[0] = {...item.versions[0], ...body} as typeof item.versions[number]
          skills.push(item)
          return respond(route, {skill: item}, 201)
        }
        if (path === "/api/v1/admin/skills/k8s-skill/versions") {
          const item = skills.find((item) => item.id === "k8s-skill")!
          item.versions.push({...item.versions[0], ...body, version: 2} as typeof item.versions[number])
          item.latest_version = 2
          return respond(route, {skill: item}, 201)
        }
      }
      if (path.startsWith("/api/") || path.startsWith("/auth/")) { errors.push("Unexpected API: " + path); return route.abort() }
      return route.continue()
    })
    await page.goto(baseURL + "/admin?section=ai&tab=mcp")
    await expect(page.getByRole("heading", {name: "已注册 Integration", exact: true})).toBeVisible()
    await snapshot("01-canonical-read")
    for (const id of ["generic-mcp", "mixed-mcp", "narrow-mcp"]) {
      await article(id).getByRole("button", {name: "编辑", exact: true}).click()
      await expect(page.getByRole("button", {name: "保存并重新验证", exact: true})).toBeDisabled()
      await snapshot("02-readonly-" + id)
      await page.getByRole("dialog").getByRole("button", {name: "关闭", exact: true}).click()
    }
    await page.getByRole("button", {name: "注册 MCP Integration", exact: true}).click()
    await page.getByLabel("名称", {exact: true}).fill("k8s-mcp")
    await page.getByLabel("Endpoint", {exact: true}).fill("https://fixture.invalid")
    await page.getByRole("checkbox", {name: "Prometheus metrics prometheus-query-v1"}).check()
    await page.getByRole("textbox", {name: "Cluster 1", exact: true}).fill(" cluster-a ")
    await page.getByRole("button", {name: "注册", exact: true}).focus()
    await expect(page.getByRole("button", {name: "注册", exact: true})).toBeFocused()
    await snapshot("03-k8s-create-keyboard")
    await page.keyboard.press("Enter")
    await confirm()
    await expect(page.getByRole("button", {name: "重新认证并重试", exact: true})).toBeVisible()
    await snapshot("04-fresh-auth")
    await page.getByLabel("当前密码", {exact: true}).fill("fixture-password")
    await page.getByRole("button", {name: "重新认证并重试", exact: true}).click()
    await expect(article("k8s-mcp")).toBeVisible()
    await article("k8s-mcp").getByRole("button", {name: "编辑", exact: true}).click()
    await page.getByRole("textbox", {name: "Namespace 1", exact: true}).fill(" payments ")
    await page.getByRole("button", {name: "保存并重新验证", exact: true}).click()
    await confirm()
    await expect(page.getByText("csrf_invalid", {exact: true}).first()).toBeVisible()
    await snapshot("05-csrf-denial")
    await page.getByRole("button", {name: "取消", exact: true}).click()
    await article("k8s-mcp").getByRole("button", {name: "编辑", exact: true}).click()
    await page.getByRole("button", {name: "保存并重新验证", exact: true}).click()
    await confirm()
    await expect(page.getByLabel("变更原因", {exact: true})).toHaveCount(0)
    await article("generic-mcp").getByRole("button", {name: "停用", exact: true}).click()
    await confirm()
    await expect(page.getByText("revision_conflict", {exact: true}).first()).toBeVisible()
    await snapshot("06-cas-denial")
    await page.getByRole("button", {name: "取消", exact: true}).click()
    await article("generic-mcp").getByRole("button", {name: "停用", exact: true}).click()
    await confirm()
    await expect(article("generic-mcp").getByRole("button", {name: "启用", exact: true})).toBeVisible()
    await snapshot("07-lossless-toggle")
    await page.goto(baseURL + "/admin?section=ai&tab=skills")
    await expect(page.getByRole("heading", {name: "已注册 Skill", exact: true})).toBeVisible()
    for (const id of ["generic-skill", "mixed-skill", "narrow-skill"]) {
      await article(id).getByRole("button", {name: "创建新版本", exact: true}).click()
      await expect(page.getByRole("button", {name: "保存版本", exact: true})).toBeDisabled()
      await snapshot("08-readonly-" + id)
      await page.getByRole("dialog").getByRole("button", {name: "关闭", exact: true}).click()
    }
    await page.getByRole("button", {name: "创建 Skill", exact: true}).click()
    await page.getByLabel("名称", {exact: true}).fill("k8s-skill")
    await page.getByLabel("Instruction", {exact: true}).fill("Read deployment health")
    await page.getByRole("textbox", {name: "Skill Cluster 1", exact: true}).fill(" cluster-a ")
    await page.getByRole("button", {name: "创建", exact: true}).click()
    await confirm()
    await expect(article("k8s-skill")).toBeVisible()
    await article("k8s-skill").getByRole("button", {name: "创建新版本", exact: true}).click()
    await page.getByRole("textbox", {name: "Skill Namespace 1", exact: true}).fill(" payments ")
    await page.getByRole("button", {name: "保存版本", exact: true}).click()
    await confirm()
    await expect(article("k8s-skill").getByText("最新 v2", {exact: true})).toBeVisible()
    await snapshot("09-version-history")
    const beforeReload = mutations.length
    await page.reload()
    await expect(article("k8s-skill").getByText("最新 v2", {exact: true})).toBeVisible()
    await snapshot("10-reload-readonly")
    expect(mutations).toHaveLength(beforeReload)
    expect(mutations).toHaveLength(8)
    for (const mutation of mutations) {
      expect(mutation.csrf).toBe("fixture-csrf")
      expect(mutation.body).not.toHaveProperty("allowed_scope")
      expect(mutation.body).not.toHaveProperty("applicable_scope")
    }
    expect(mutations[0].body.scopes).toEqual(k8s)
    expect(mutations[1].body.scopes).toEqual(k8s)
    expect(mutations[2].body.scopes).toEqual([{...k8s[0], match: {...k8s[0].match, namespace: "payments"}}])
    expect(mutations[4].body).toMatchObject({scopes: generic, expected_revision: "scope-r1", enabled: false})
    expect(mutations[5].body.scopes).toEqual(generic)
    expect(mutations[6].body.scopes).toEqual(k8s)
    expect(mutations[7].body.scopes).toEqual([{...k8s[0], match: {...k8s[0].match, namespace: "payments"}}])
  } finally {
    await Promise.all([...callbacks])
    await page.close()
    await context.close()
    await browser.close()
    await Promise.all([...callbacks])
    const entries = [...requests.values()]
    await writeFile(info.outputPath("observation.json"), JSON.stringify({requests: entries, mutations, allowedErrors, errors, consoleErrors, close}, null, 2))
    expect(errors).toEqual([])
    expect(entries.filter((entry) => entry.failed || !entry.finished || entry.body === undefined)).toEqual([])
    expect(entries.filter((entry) => entry.status! >= 400).map((entry) => ({path: new URL(entry.url).pathname, status: entry.status})))
      .toEqual(allowedErrors.map(({path, status}) => ({path, status})))
    expect(consoleErrors).toEqual(allowedErrors.map(({status}) => `Failed to load resource: the server responded with a status of ${status} (${status === 403 ? "Forbidden" : "Conflict"})`))
    expect(close).toEqual(["page", "context", "browser"])
  }
})

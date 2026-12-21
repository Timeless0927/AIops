import {expect, test, type Request, type Route} from "@playwright/test"
import {writeFile} from "node:fs/promises"
import type {components} from "../src/api/schema"

type Plugin = components["schemas"]["DshPlugin"]
type Source = components["schemas"]["DshPluginSource"]
const sourcesPath = "/api/v1/admin/dsh-plugin-sources", pluginsPath = "/api/v1/admin/dsh-plugins"
const bitmap = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII="
const declarations = {categories: {ops: {title: {en: "Operations", zh: "运维"}}}, labels: {reviewed: {title: "已审查"}}, sortKeys: {rank: {title: "优先级", order: "desc" as const}}}
const revision = "a".repeat(64)
const sourceFixture: Source = {id: "fixture-source", url: "https://market.invalid/index.json", title: "团队索引", description: null, metadata: declarations, enabled: true, last_status: "ready", last_error: null, last_fetched_at: 1700000000, created_at: 1700000000, updated_at: 1700000000}
const pluginFixture: Plugin = {id: "fixture-source:@fixture/bitmap", source_id: "fixture-source", source_url: sourceFixture.url, source_title: sourceFixture.title, name: "@fixture/bitmap", title: "位图插件", description: "<script>window.pluginExecuted=true</script>", author: "Fixture", homepage: "https://homepage.invalid/plugin#readme", repository: {url: "https://repository.invalid/o/r"}, icon: bitmap, metadata_format: "format1", index_metadata: declarations, metadata: {category: "ops", labels: ["reviewed"], keywords: ["", "重复", "重复"], sortKeys: {rank: 2}}, availability: "listed", created_at: 1700000000, updated_at: 1700000000, versions: [{version: "1.2.3", publish_timestamp: 1700000000, source: {type: "npm"}, engines: {dsh: "^0.2.0 || >=1 <2"}, revision_hash: revision, approval: {state: "unapproved", actor_id: null, reason: null, updated_at: null}}]}

test("Plugin snapshots, safe images and exact-version administration", async ({browser, baseURL}, info) => {
  const context = await browser.newContext({baseURL, viewport: info.project.use.viewport, serviceWorkers: "block"})
  await context.tracing.start({screenshots: true, snapshots: true})
  const page = await context.newPage(), origin = new URL(baseURL!).origin
  const identities = new Map<Request, number>(), reads = new Set<Promise<void>>()
  const requests: {id: number; method: string; url: string; body: string | null; finished?: boolean}[] = []
  const responses: {id: number; url: string; status: number; body: string | null; encoding: string; bodyError?: string}[] = []
  const expectedHTTP: {id: number; url: string; status: number; code: string}[] = []
  const consoles: {type: string; text: string; url: string}[] = []
  const pageErrors: string[] = [], failures: string[] = [], routeErrors: string[] = [], cleanupErrors: string[] = []
  context.on("request", request => {const id = requests.length + 1; identities.set(request, id); requests.push({id, method: request.method(), url: request.url(), body: request.postData()})})
  context.on("requestfinished", request => {const row = requests.find(r => r.id === identities.get(request)); if (row) row.finished = true})
  context.on("requestfailed", request => failures.push(`${identities.get(request)} ${request.url()} ${request.failure()?.errorText}`))
  context.on("response", response => {
    const encoding = response.url().includes("/api/") || response.url().includes("/auth/") ? "utf8" : "base64"
    const row: typeof responses[number] = {id: identities.get(response.request()) ?? -1, url: response.url(), status: response.status(), body: null, encoding}; responses.push(row)
    const read = response.body().then(body => {row.body = body.toString(encoding)}, error => {row.bodyError = String(error)})
    reads.add(read); void read.finally(() => reads.delete(read))
  })
  page.on("console", message => consoles.push({type: message.type(), text: message.text(), url: message.location().url}))
  page.on("pageerror", error => pageErrors.push(error.message))
  context.on("page", other => {if (other !== page) routeErrors.push("unexpected page")})
  let source = structuredClone(sourceFixture), current = structuredClone(pluginFixture)
  const remote: Plugin = {...structuredClone(pluginFixture), id: "remote", name: "@fixture/remote", title: "远端图标插件", icon: "https://cdn.invalid/remote.png"}
  const svg: Plugin = {...structuredClone(pluginFixture), id: "svg", name: "@fixture/svg", title: "SVG图标插件", icon: "data:image/svg+xml;base64,PHN2ZyBvbmxvYWQ9ImFsZXJ0KDEpIj48L3N2Zz4="}
  const legacy: Plugin = {...structuredClone(pluginFixture), id: "legacy", name: "@fixture/legacy", title: "历史插件", metadata_format: "legacy", index_metadata: null, metadata: {labels: "opaque-value", old: {retained: true}}, icon: null}
  let fresh = false, approveAttempts = 0, reauths = 0, refreshes = 0, writes = 0, closed = false
  const json = (route: Route, value: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify(value)})
  const reject = (route: Route, status: number, code: string) => {expectedHTTP.push({id: identities.get(route.request()) ?? -1, url: route.request().url(), status, code}); return json(route, {status: "failed", request_id: `fixture-${code}`, error: {code, message: code}}, status)}
  await context.route("**/*", async route => {
    try {
      const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method()
      if (url.origin !== origin) throw new Error(`external request ${url}`)
      if (!path.startsWith("/api/") && !path.startsWith("/auth/")) {if (method !== "GET") throw new Error(`asset mutation ${method} ${path}`); return await route.continue()}
      const body = request.postData() ? request.postDataJSON() : null
      if (method !== "GET") expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
      if (method === "GET") {
        if (path === "/api/v1/actor") return await json(route, {actor: {id: "fixture-admin", username: "admin", display_name: "管理员", roles: ["platform_administrator"], capabilities: [], is_platform_administrator: true}})
        if (path === "/api/v1/admin/users") return await json(route, {users: [], teams: [], team_memberships: [], role_bindings: []})
        if (path === "/api/v1/admin/connector-enrollments") return await json(route, {connector_enrollments: [], clusters: []})
        if (path === "/api/v1/admin/resource-catalog") return await json(route, {discovery_candidates: [], services: [], deployment_targets: [], resource_targets: [], resource_bindings: []})
        if (path === "/auth/csrf") return await json(route, {csrf_token: "fixture-csrf"})
        if (path === "/api/v1/admin/audit") return await json(route, {request_id: "fixture-audit", audit: []})
        if (path === sourcesPath) return await json(route, {request_id: "fixture-sources", sources: [source]})
        if (path === pluginsPath) return await json(route, {request_id: "fixture-plugins", plugins: [current, remote, svg, legacy]})
      }
      if (method === "POST" && path === "/auth/reauth") {expect(body).toEqual({password: "fixture-password"}); fresh = true; reauths++; return await json(route, {})}
      if (method === "POST" && decodeURIComponent(path) === `${pluginsPath}/${current.id}/approve`) {
        approveAttempts++; expect(body).toEqual({version: "1.2.3", approved: true, expected_revision: revision, reason: "审核准确版本"})
        if (!fresh) return await reject(route, 403, "fresh_auth_required")
        current.versions[0].approval = {state: "approved", actor_id: "fixture-admin", reason: body.reason, updated_at: 1700000001}
        writes++; return await json(route, {request_id: "fixture-approved", plugin: current})
      }
      if (method === "POST" && path === `${sourcesPath}/${source.id}/refresh`) {
        refreshes++; expect(body).toEqual({reason: refreshes === 1 ? "更新展示快照" : "保留失败快照"})
        if (refreshes === 2) {source = {...source, last_status: "failed", last_error: "invalid_index"}; return await reject(route, 400, "invalid_index")}
        const next = {...declarations, labels: {reviewed: {title: "重新审查"}}}
        source = {...source, metadata: next}; current = {...current, index_metadata: next, icon: "data:image/png;base64,aGVsbG8="}
        current.versions[0].revision_hash = "b".repeat(64)
        current.versions[0].approval = {state: "revoked", actor_id: "system", reason: "索引展示变化", updated_at: 1700000002}
        writes++; return await json(route, {request_id: "fixture-refreshed", source})
      }
      throw new Error(`undeclared API ${method} ${path}`)
    } catch (error) {routeErrors.push(String(error)); await route.abort("blockedbyclient")}
  })
  const shot = (name: string) => page.screenshot({path: info.outputPath(name + ".png"), fullPage: true})
  const layout: unknown[] = []
  const checkWidth = async () => {const value = await page.evaluate(() => ({width: innerWidth, scrollWidth: document.documentElement.scrollWidth})); layout.push(value); expect(value.scrollWidth).toBeLessThanOrEqual(value.width)}
  const submit = async (reason: string) => {await page.getByLabel("变更原因").fill(reason); await page.getByRole("button", {name: "确认执行", exact: true}).click()}
  try {
    await page.goto("/admin?section=ai&tab=dsh-plugins")
    await expect(page.getByRole("heading", {name: "位图插件", exact: true})).toBeVisible()
    const article = page.getByRole("article").filter({has: page.getByRole("heading", {name: "位图插件", exact: true})})
    await expect(article.getByRole("img", {name: "插件图标：位图插件", exact: true})).toBeVisible()
    await expect.poll(() => article.locator("img").evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)).toBe(true)
    await expect(article.getByText("分类：运维", {exact: true})).toBeVisible(); await expect(article.getByText("标签：已审查", {exact: true})).toBeVisible()
    await expect(page.getByRole("img", {name: "插件图标占位：远端图标插件"})).toBeVisible(); await expect(page.getByRole("img", {name: "插件图标占位：SVG图标插件"})).toBeVisible()
    await expect(page.getByText("历史元数据快照", {exact: false})).toBeVisible()
    expect(await page.locator('a[href^="https://homepage.invalid"], a[href^="https://repository.invalid"], img[src^="https:"], img[src^="data:image/svg"], iframe').count()).toBe(0)
    expect(await page.evaluate(() => Object.hasOwn(window, "pluginExecuted"))).toBe(false)
    await checkWidth(); await shot("01-snapshots")
    await article.getByText("元数据快照", {exact: true}).focus(); await page.keyboard.press("Enter")
    await expect(article.locator("details")).toHaveAttribute("open", ""); await expect(article.locator("pre")).toContainText('"rank": 2')
    await checkWidth(); await shot("02-keyboard-metadata")
    await article.getByRole("button", {name: "允许版本", exact: true}).click(); await expect(page.getByRole("dialog")).toContainText("不表示已安装或加载")
    await shot("03-approval-confirmation"); await submit("审核准确版本")
    await expect(page.getByLabel("当前密码")).toBeVisible(); await shot("04-fresh-auth")
    await page.getByLabel("当前密码").fill("fixture-password"); await page.getByRole("button", {name: "重新认证并重试", exact: true}).click()
    await expect(page.getByRole("dialog")).toHaveCount(0); await expect(article.getByText("已允许", {exact: true})).toBeVisible(); await shot("05-approved")
    await page.getByRole("button", {name: "刷新", exact: true}).click(); await submit("更新展示快照")
    await expect(page.getByRole("dialog")).toHaveCount(0); await expect(article.getByText("标签：重新审查", {exact: true})).toBeVisible()
    await expect(article.getByText("已撤销", {exact: true})).toBeVisible(); await expect(article.getByRole("img", {name: "插件图标占位：位图插件", exact: true})).toBeVisible()
    await checkWidth(); await shot("06-refreshed-fallback")
    await page.getByRole("button", {name: "刷新", exact: true}).click(); await submit("保留失败快照")
    await expect(page.getByRole("dialog")).toContainText("invalid_index"); await shot("07-refresh-failed"); await page.getByRole("button", {name: "取消", exact: true}).click()
    await page.reload(); await expect(page.getByText("读取失败", {exact: true})).toBeVisible(); await expect(article.getByText("标签：重新审查", {exact: true})).toBeVisible()
    await page.getByRole("article").filter({has: page.getByRole("heading", {name: "历史插件", exact: true})}).getByText("元数据快照", {exact: true}).click()
    await expect(page.getByText('"opaque-value"', {exact: false})).toBeVisible(); await checkWidth(); await shot("08-retained-snapshots")
    expect({approveAttempts, reauths, refreshes, writes}).toEqual({approveAttempts: 2, reauths: 1, refreshes: 2, writes: 2})
  } finally {
    await Promise.all([...reads]); await page.waitForLoadState("networkidle").catch(error => cleanupErrors.push(String(error))); await Promise.all([...reads])
    try {await context.tracing.stop({path: info.outputPath("trace.zip")})} catch (error) {cleanupErrors.push(String(error))}
    try {await context.close(); closed = true} catch (error) {cleanupErrors.push(String(error))}
    await Promise.all([...reads])
    const remaining = [...expectedHTTP], consoleExceptions: {requestId: number; message: string}[] = []
    const unexpectedConsole = consoles.filter(message => {
      if (!["error", "warning"].includes(message.type)) return false
      const index = remaining.findIndex(row => row.url === message.url && message.type === "error" && message.text === `Failed to load resource: the server responded with a status of ${row.status} (${row.status === 403 ? "Forbidden" : "Bad Request"})`)
      if (index < 0) return true
      consoleExceptions.push({requestId: remaining[index].id, message: message.text}); remaining.splice(index, 1); return false
    })
    const unexpectedHTTP = responses.filter(row => row.status >= 400 && !expectedHTTP.some(expected => expected.id === row.id && expected.url === row.url && expected.status === row.status && row.body !== null && JSON.parse(row.body).error?.code === expected.code))
    const missingHTTP = expectedHTTP.filter(expected => !responses.some(row => row.id === expected.id && row.status === expected.status))
    const bodyErrors = responses.filter(row => row.bodyError), unfinished = requests.filter(row => !row.finished), external = requests.filter(row => new URL(row.url).origin !== origin)
    const businessMutations = requests.filter(row => row.method !== "GET" && !["/auth/reauth", `${sourcesPath}/${source.id}/refresh`, `${pluginsPath}/${encodeURIComponent(current.id)}/approve`].includes(new URL(row.url).pathname))
    await writeFile(info.outputPath("observations.json"), JSON.stringify({closed, layout, requests, responses, expectedHTTP, consoleExceptions, consoles, unexpectedConsole, unexpectedHTTP, missingHTTP, bodyErrors, unfinished, external, businessMutations, pageErrors, failures, routeErrors, cleanupErrors, approveAttempts, reauths, refreshes, writes}, null, 2))
    expect({closed, unexpectedConsole, unexpectedHTTP, missingHTTP, bodyErrors, unfinished, external, businessMutations, pageErrors, failures, routeErrors, cleanupErrors}).toEqual({closed: true, unexpectedConsole: [], unexpectedHTTP: [], missingHTTP: [], bodyErrors: [], unfinished: [], external: [], businessMutations: [], pageErrors: [], failures: [], routeErrors: [], cleanupErrors: []})
  }
})

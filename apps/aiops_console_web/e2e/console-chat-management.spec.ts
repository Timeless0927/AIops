import type { Page } from "@playwright/test"
import { expect, expectHttpError, json, test, unexpected } from "./legacy-chat-consumers.fixture"

const session = {
  id: "chat-t02",
  engine: "dsh" as const,
  title: "checkout 错误率排查",
  created_at: 1,
  updated_at: 2,
  expires_at: null,
  message_count: 0,
  selected_scope: null,
  pinned: false,
  archived: false,
  title_manual: false,
  event_cursor: 2,
  current_branch_head_id: null as string | null,
  messages: [],
}

async function mockGateway(page: Page) {
  let authenticated = false
  const sessions = new Map([[session.id, structuredClone(session)]])
  const deleted = new Set<string>()
  const createKeys = new Set<string>()
  let createRequests = 0
  await page.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url()), method = request.method()
    const match = url.pathname.match(/^\/api\/v1\/chat\/sessions\/([^/]+)(?:\/(.*))?$/)
    const current = match ? sessions.get(match[1]) : undefined
    if (url.pathname === "/api/v1/actor" && method === "GET") {
      if (!authenticated) expectHttpError(page, method, url.pathname, 401)
      return authenticated
        ? json(route, {request_id: "actor:t02", actor: {id: "user:t02", username: "operator", display_name: "值班工程师", roles: ["sre"], capabilities: [], is_platform_administrator: false}})
        : json(route, {request_id: "actor:t02", error: {code: "unauthorized", message: "请先登录"}}, 401)
    }
    if (url.pathname === "/auth/login" && method === "POST") {
      expect(request.postDataJSON()).toEqual({username: "operator", password: "test-password", session_mode: "cookie"})
      authenticated = true
      return json(route, {request_id: "login:t02", actor_id: "user:t02"})
    }
    if (url.pathname === "/auth/csrf" && method === "GET") return json(route, {request_id: "csrf:t02", csrf_token: "csrf:t02"})
    if (url.pathname.startsWith("/api/")) expect(authenticated, "authenticated session owner user:t02").toBe(true)
    if (url.pathname === "/api/v1/incidents" && method === "GET") return json(route, {request_id: "incidents:t02", incidents: []})
    if (url.pathname === "/api/v1/resource-types") return json(route, {resource_types: []})
    if (url.pathname === "/api/v1/resources" && method === "GET") return json(route, {request_id: "resources:t02", can_administer: false, clusters: [], services: [], resource_targets: [], resource_candidates: []})
    if (url.pathname === "/api/v1/chat/sessions" && request.method() === "POST") {
      expect(request.postDataJSON()).toEqual({engine: "dsh", idempotency_key: expect.any(String)})
      const {idempotency_key} = request.postDataJSON()
      expect(idempotency_key.length).toBeGreaterThan(0)
      expect(createKeys.has(idempotency_key), "each explicit successful create starts a new request").toBe(false)
      expect(request.headers()["x-csrf-token"]).toBe("csrf:t02")
      createKeys.add(idempotency_key)
      createRequests += 1
      const current = {...structuredClone(session), engine: "dsh" as const, id: `chat-empty-${createRequests}`, title: "新对话", updated_at: 3, message_count: 0, current_branch_head_id: null, event_cursor: 0, messages: []}
      sessions.set(current.id, current)
      return json(route, {request_id: "chat:create:t02", chat_session: current}, 201)
    }
    if (url.pathname === "/api/v1/chat/sessions" && request.method() === "GET") {
      const query = url.searchParams.get("query") ?? ""
      const filter = url.searchParams.get("filter") ?? "all"
      expect(["all", "normal", "pinned", "archived"]).toContain(filter)
      const visible = [...sessions.values()].filter((item) => {
        const matches = !query || item.title.includes(query)
        return matches && (filter === "archived" ? item.archived : !item.archived && (filter !== "pinned" || item.pinned) && (filter !== "normal" || !item.pinned))
      })
      return json(route, {request_id: "chat-list:t02", chat_sessions: visible})
    }
    if (current && !match?.[2] && request.method() === "GET") {
      return json(route, {request_id: "chat:get:t02", chat_session: current})
    }
    if (current && match?.[2] === "attachments" && method === "GET") return json(route, {request_id: "attachments:t02", attachments: []})
    if (current?.engine === "dsh" && match?.[2] === "analysis" && method === "GET") return json(route, {analysis: {chat_session_id: current.id, engine: "dsh", resource_target: null, execution: "not_started", cursor: null, profile_digest: null, model_revision: null}})
    if (url.pathname === "/api/v1/model-provider/status" && method === "GET") return json(route, {model: {readiness: "not_ready", configuration: "absent", configuration_revision: null, verification: {state: "unverified"}, availability: {state: "unavailable"}, runtime: {state: "unconfigured", active_model_revision: null, runtime_epoch: "fixture"}}})
    if (current && !match?.[2] && request.method() === "PATCH") {
      const body = request.postDataJSON() as {title?: string; pinned?: boolean; archived?: boolean}
      expect(body).toEqual({idempotency_key: expect.any(String), ...Object.fromEntries(Object.entries(body).filter(([key]) => ["title", "pinned", "archived"].includes(key)))})
      expect(Object.keys(body).filter((key) => key !== "idempotency_key")).toHaveLength(1)
      expect(request.headers()["x-csrf-token"]).toBe("csrf:t02")
      const updated = {...current, ...(body.title ? {title: body.title, title_manual: true} : {}), ...(typeof body.pinned === "boolean" ? {pinned: body.pinned} : {}), ...(typeof body.archived === "boolean" ? {archived: body.archived, pinned: body.archived ? false : current.pinned} : {})}
      sessions.set(current.id, updated)
      return json(route, {request_id: "chat:update:t02", chat_session: updated})
    }
    if (current && !match?.[2] && request.method() === "DELETE") {
      expect(request.postDataJSON()).toEqual({idempotency_key: expect.any(String)})
      expect(request.headers()["x-csrf-token"]).toBe("csrf:t02")
      sessions.delete(current.id)
      deleted.add(current.id)
      return json(route, {request_id: "chat:delete:t02", chat_session_id: current.id, deleted: true})
    }
    if (match && deleted.has(match[1]) && !match[2] && method === "GET") {
      expectHttpError(page, method, url.pathname, 404)
      return json(route, {error: {code: "chat_session_not_found", message: "not found"}}, 404)
    }
    await unexpected(route)
  })
  return () => createRequests
}

test("AI 对话会话管理主流程", async ({page}, testInfo) => {
  await mockGateway(page)
  await page.goto("/login")
  await page.getByLabel("用户名").fill("operator")
  await page.getByLabel("密码").fill("test-password")
  await page.getByRole("button", {name: "登录"}).click()
  await expect(page).not.toHaveURL(/\/login$/)
  await page.evaluate(() => document.fonts.ready)
  await page.goto("/chat/chat-t02")
  await expect(page.getByRole("heading", {name: "checkout 错误率排查", exact: true})).toBeVisible()
  await expect(page.getByRole("region", {name: "对话状态"}).getByText("尚未开始", {exact: true})).toBeVisible()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeVisible()
  if (testInfo.project.name.startsWith("mobile")) await page.getByRole("button", {name: "打开会话栏"}).click()

  await page.getByRole("button", {name: "操作 checkout 错误率排查"}).click()
  await page.getByRole("menuitem", {name: "重命名"}).click()
  await page.getByRole("textbox", {name: "重命名 AI 对话"}).fill("支付服务排障")
  await page.getByRole("textbox", {name: "重命名 AI 对话"}).press("Enter")
  await expect(page.getByText("支付服务排障", {exact: true}).last()).toBeVisible()

  await page.getByRole("button", {name: "操作 支付服务排障"}).click()
  await page.getByRole("menuitem", {name: "置顶"}).click()
  await expect(page.getByLabel("已置顶").last()).toBeVisible()

  const search = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/chat/sessions" && new URL(response.url()).searchParams.get("query") === "支付服务")
  await page.getByLabel("搜索 AI 对话").last().fill("支付服务")
  await search
  await expect(page.getByRole("heading", {name: "支付服务排障", exact: true})).toBeVisible()
  if (testInfo.project.name.startsWith("mobile") && !await page.getByRole("button", {name: "操作 支付服务排障"}).isVisible()) await page.getByRole("button", {name: "打开会话栏"}).click()
  await expect(page.getByText("支付服务排障", {exact: true}).last()).toBeVisible()

  await page.getByRole("button", {name: "操作 支付服务排障"}).click()
  await page.getByRole("menuitem", {name: "归档会话"}).click()
  await page.getByRole("combobox", {name: "筛选 AI 对话"}).click()
  const archived = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/chat/sessions" && new URL(response.url()).searchParams.get("filter") === "archived")
  await page.getByRole("option", {name: "已归档"}).click()
  await archived
  await expect(page.getByRole("heading", {name: "支付服务排障", exact: true})).toBeVisible()
  if (testInfo.project.name.startsWith("mobile") && !await page.getByRole("button", {name: "操作 支付服务排障"}).isVisible()) await page.getByRole("button", {name: "打开会话栏"}).click()
  await expect(page.getByText("支付服务排障", {exact: true}).last()).toBeVisible()
  await page.screenshot({path: testInfo.outputPath("chat-archived.png"), fullPage: true})

  await page.getByRole("button", {name: "操作 支付服务排障"}).click()
  await page.getByRole("menuitem", {name: "恢复会话"}).click()
  await page.getByRole("combobox", {name: "筛选 AI 对话"}).click()
  await page.getByRole("option", {name: "正常会话"}).click()
  await expect(page.getByText("支付服务排障", {exact: true}).last()).toBeVisible()

  await page.getByRole("button", {name: "操作 支付服务排障"}).click()
  await page.getByRole("menuitem", {name: "永久删除"}).click()
  await expect(page.getByRole("alertdialog")).toContainText("无法恢复")
  await page.getByRole("button", {name: "永久删除"}).last().click()
  await expect(page).toHaveURL(/\/chat$/)
  await expect(page.getByRole("button", {name: "操作 支付服务排障"})).toHaveCount(0)

  const dimensions = await page.evaluate(() => ({viewport: window.innerWidth, page: document.documentElement.scrollWidth}))
  expect(dimensions.page).toBeLessThanOrEqual(dimensions.viewport)
  await page.screenshot({path: testInfo.outputPath("chat-management.png"), fullPage: true})
})

test("显式新建不再用旧消息数量推断会话为空", async ({page}, testInfo) => {
  const createRequests = await mockGateway(page)
  const finishedReads = (id: string) => Promise.all([
    `/api/v1/chat/sessions/${id}/analysis`, "/api/v1/model-provider/status",
  ].map((path) => page.waitForResponse((response) => response.request().method() === "GET"
    && new URL(response.url()).pathname === path && response.status() === 200)
    .then(async (response) => expect(await response.finished()).toBeNull())))
  await page.goto("/login")
  await page.getByLabel("用户名").fill("operator")
  await page.getByLabel("密码").fill("test-password")
  await page.getByRole("button", {name: "登录"}).click()
  await expect(page).not.toHaveURL(/\/login$/)
  await page.evaluate(() => document.fonts.ready)
  await page.goto("/chat/chat-t02")
  if (testInfo.project.name.startsWith("mobile")) await page.getByRole("button", {name: "打开会话栏"}).click()

  const firstReads = finishedReads("chat-empty-1")
  await page.getByRole("button", {name: "新建对话"}).click()
  await firstReads
  await expect(page).toHaveURL(/\/chat\/chat-empty-1$/)
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeVisible()
  await expect(page.getByRole("button", {name: "刷新状态与历史"})).toBeEnabled()
  await expect(page.getByRole("region", {name: "对话状态"}).getByText("尚未开始", {exact: true})).toBeVisible()
  await expect(page.locator("article")).toHaveCount(0)
  if (testInfo.project.name.startsWith("mobile")) await page.getByRole("button", {name: "打开会话栏"}).click()
  const secondReads = finishedReads("chat-empty-2")
  await page.getByRole("button", {name: "新建对话"}).click()
  await secondReads

  await expect.poll(createRequests).toBe(2)
  await expect(page).toHaveURL(/\/chat\/chat-empty-2$/)
  await expect(page.getByRole("heading", {name: "新对话", exact: true})).toBeVisible()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeVisible()
  await expect(page.getByRole("button", {name: "刷新状态与历史"})).toBeEnabled()
  await expect(page.getByRole("region", {name: "对话状态"}).getByText("尚未开始", {exact: true})).toBeVisible()
  await expect(page.locator("article")).toHaveCount(0)
  await expect(page.getByText("当前错误率正常。", {exact: true})).toHaveCount(0)
})

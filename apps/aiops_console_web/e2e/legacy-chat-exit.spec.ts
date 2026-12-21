import { expect, test, type Page, type Route, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"

type Fixture = Awaited<ReturnType<typeof fixture>>

const incident = {id: "incident-legacy", title: "checkout 错误率升高"}

function legacySession(id: string, sending = false) {
  const messages = sending
    ? [
        {id: "legacy-question", role: "user", status: "completed", content: "旧问题", parent_id: null, reply_to_id: null, branch_index: 1, branch_count: 1, is_current_branch: true, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 2, updated_at: 2},
        {id: "sending-answer", role: "assistant", status: "sending", content: "流式片段", parent_id: "legacy-question", reply_to_id: "legacy-question", branch_index: 1, branch_count: 1, is_current_branch: true, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 3, updated_at: 3},
      ]
    : [
        {id: "legacy-question", role: "user", status: "completed", content: "旧问题", parent_id: null, reply_to_id: null, branch_index: 1, branch_count: 1, is_current_branch: true, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 1, updated_at: 1, attachments: [{id: "sent-attachment", session_id: id, filename: "已发送.log", content_type: "text/plain", size: 4, sha256: "a".repeat(64), status: "ready", parse_state: "ready", extraction_sha256: "a".repeat(64), model_use_status: "included", rejection_code: null, message_id: "legacy-question", input_id: null, created_at: 1, updated_at: 1}]},
        {id: "failed-answer", role: "assistant", status: "failed", content: "503：旧回答失败", parent_id: "legacy-question", reply_to_id: "legacy-question", branch_index: 1, branch_count: 2, is_current_branch: true, error_code: "model_unavailable", mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 2, updated_at: 2},
        {id: "branch-answer", role: "assistant", status: "completed", content: "旧答案", parent_id: "legacy-question", reply_to_id: "legacy-question", branch_index: 1, branch_count: 2, is_current_branch: false, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: {status: "completed", stopping_reason: "knowledge_answered"}, skill_versions: [], created_at: 3, updated_at: 3},
        {id: "other-branch", role: "assistant", status: "completed", content: "另一旧分支", parent_id: "legacy-question", reply_to_id: "legacy-question", branch_index: 2, branch_count: 2, is_current_branch: false, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: {status: "completed", stopping_reason: "knowledge_answered"}, skill_versions: [], created_at: 4, updated_at: 4},
      ]
  return {id, engine: "diagnosis", title: sending ? "旧会话生成中" : "旧会话历史", created_at: 1, updated_at: 4, expires_at: null, message_count: messages.length, selected_scope: null, pinned: false, archived: false, title_manual: false, current_branch_head_id: sending ? "sending-answer" : "failed-answer", event_cursor: 4, messages}
}

function dshSession(id = "new-dsh") {
  return {id, engine: "dsh", title: "新对话", created_at: 5, updated_at: 5, expires_at: null, message_count: 0, selected_scope: null, pinned: false, archived: false, title_manual: false, current_branch_head_id: null, event_cursor: 0, messages: []}
}

async function json(route: Route, body: object, status = 200) {
  await route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "legacy-ui-fixture", ...body})})
}

async function fixture(page: Page, {firstCreateFails = false} = {}) {
  const legacy = legacySession("legacy-ui")
  const sending = legacySession("legacy-sending", true)
  let created = false
  let createAttempts = 0
  let createKey: string | null = null
  const oldRequests: string[] = []
  let deniedStatus: 0 | 401 | 404 = 0
  let holdRead: Promise<void> | null = null
  let releaseRead: (() => void) | undefined
  let pendingReads = 0
  let inputCount = 0
  let activeDsh = dshSession()
  let analysis: Record<string, unknown> = {chat_session_id: activeDsh.id, engine: "dsh", resource_target: null, execution: "not_started", cursor: null, profile_digest: null, model_revision: null}
  const errors: string[] = [], expectedConsoleErrors: string[] = [], inputs: Record<string, unknown>[] = [], requests: object[] = []
  const expectedHttp: {path: string; status: number}[] = []
  let expectedServiceUnavailableResponses = 0
  const expectedServiceUnavailableConsoleError = "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
  const sessions = () => created ? [activeDsh, legacy, sending] : [legacy, sending]
  const current = (id: string) => id === legacy.id ? legacy : id === sending.id ? sending : activeDsh
  const answer = () => ({seq: 1, type: "answer", time: "2026-10-30T00:00:01Z", display: {summary: "dsh 回答", text: "dsh 回答完成"}})
  await page.on("pageerror", (error) => errors.push(`pageerror:${error.message}`))
  await page.on("console", (message) => {
    if (message.type() !== "error") return
    const text = message.text()
    const path = message.location().url ? new URL(message.location().url).pathname : ""
    if (expectedHttp.some((item) => item.path === path && text.startsWith(`Failed to load resource: the server responded with a status of ${item.status}`))) {
      expectedConsoleErrors.push(`console:${path}:${text}`)
      return
    }
    if (expectedServiceUnavailableResponses > 0 && text === expectedServiceUnavailableConsoleError) {
      expectedServiceUnavailableResponses -= 1
      expectedConsoleErrors.push(`console:${text}`)
      return
    }
    errors.push(`console:${text}`)
  })
  await page.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method()
    if (!path.startsWith("/api/") && !path.startsWith("/auth/")) return route.continue()
    requests.push({path, method, body: request.postData()})
    if (path === "/api/v1/actor") return json(route, {actor: {id: "fixture-user", username: "operator", display_name: "测试用户", roles: ["sre"], capabilities: ["manage_investigation"], is_platform_administrator: false}})
    if (path === "/auth/csrf") return json(route, {csrf_token: "fixture-csrf"})
    if (path === "/api/v1/resource-types") return json(route, {resource_types: []})
    if (path === "/api/v1/resources") return json(route, {can_administer: false, clusters: [], services: [], resource_targets: [], resource_candidates: []})
    if (path === "/api/v1/incidents") return json(route, {incidents: [incident]})
    if (path === "/api/v1/model-provider/status") return json(route, {model: {readiness: "ready", configuration: "present", configuration_revision: "model:fixture", verification: {state: "verified", reason_code: null}, availability: {state: "available", reason_code: null}, runtime: {state: "ready", active_model_revision: "model:fixture", runtime_epoch: "fixture"}}})
    if (path === "/api/v1/chat/sessions" && method === "GET") return json(route, {chat_sessions: sessions()})
    if (path === "/api/v1/chat/sessions" && method === "POST") {
      const body = request.postDataJSON() as {engine: string; idempotency_key: string}
      expect(body).toEqual({engine: "dsh", idempotency_key: expect.any(String)})
      createAttempts += 1
      if (createAttempts === 1) createKey = body.idempotency_key
      if (firstCreateFails && createAttempts === 1) {
        expectedServiceUnavailableResponses += 1
        return json(route, {error: {code: "upstream_unavailable", message: "fixture 503"}}, 503)
      }
      if (firstCreateFails && createAttempts === 2) expect(body.idempotency_key).toBe(createKey)
      if (firstCreateFails && createAttempts > 2) expect(body.idempotency_key).not.toBe(createKey)
      created = true
      activeDsh = dshSession()
      analysis = {chat_session_id: activeDsh.id, engine: "dsh", resource_target: null, execution: "not_started", cursor: null, profile_digest: null, model_revision: null}
      return json(route, {chat_session: activeDsh}, 201)
    }
    const match = path.match(/^\/api\/v1\/chat\/sessions\/([^/]+)(?:\/(.*))?$/)
    if (match) {
      const id = decodeURIComponent(match[1]), suffix = match[2] ?? "", session = current(id)
      if (suffix === "" && method === "GET") {
        if (holdRead) { pendingReads += 1; await holdRead }
        if (deniedStatus) {
          expectedHttp.push({path, status: deniedStatus})
          return json(route, {error: {code: deniedStatus === 401 ? "forbidden" : "chat_session_not_found", message: "not found"}}, deniedStatus)
        }
        return json(route, {chat_session: session})
      }
      if (session.engine !== "dsh") {
        oldRequests.push(`${method} ${path}`)
        return json(route, {error: {code: "legacy_forbidden", message: "No legacy subroute is allowed"}}, 599)
      }
      if (suffix === "attachments" && method === "GET") return json(route, {attachments: []})
      if (suffix === "analysis" && method === "GET") return json(route, {analysis})
      if (suffix === "analysis/history" && method === "GET") return json(route, {history: {chat_session_id: activeDsh.id, events: inputCount ? [{seq: 0, type: "input", time: "2026-10-30T00:00:00Z", display: {summary: "新问题", text: "新问题"}}, answer()] : [], next_cursor: null, has_more: false}})
      if (suffix === "analysis/inputs" && method === "POST") {
        expect(id).toBe(activeDsh.id)
        const body = request.postDataJSON() as Record<string, unknown>
        inputs.push(body); inputCount += 1
        expect(body.action).toBe("message")
        expect(body.attachment_ids).toEqual([])
        analysis = {...analysis, execution: "completed", cursor: "cursor-1", profile_digest: "d".repeat(64), model_revision: "model:fixture", latest_submission: {input_id: "input-1", chat_session_id: activeDsh.id, model_revision: "model:fixture", action: "message", admission: "submitted"}}
        return json(route, {submission: analysis.latest_submission}, 202)
      }
    }
    errors.push(`unexpected:${method}:${path}`)
    return json(route, {error: {code: "fixture_route_missing", message: "unexpected fixture route"}}, 599)
  })
  return {errors, expectedConsoleErrors, inputs, requests, oldRequests, expectedHttp, deny: (status: 0 | 401 | 404) => { deniedStatus = status }, hold: () => { holdRead = new Promise((resolve) => { releaseRead = resolve }) }, release: () => { releaseRead?.(); holdRead = null }, pendingReads: () => pendingReads, counts: () => ({createAttempts, inputCount}), key: () => createKey, pendingExpectedConsoleErrors: () => expectedServiceUnavailableResponses, activeDsh: () => activeDsh}
}

async function finish(page: Page, state: Fixture, info: TestInfo, name: string) {
  await page.screenshot({path: info.outputPath(name), fullPage: true})
  const browserErrors = JSON.stringify({
    unexpectedBrowserErrors: state.errors, requests: state.requests, oldRequests: state.oldRequests, expectedHttp: state.expectedHttp, inputs: state.inputs,
    expectedConsoleErrors: state.expectedConsoleErrors,
    pendingExpectedConsoleErrors: state.pendingExpectedConsoleErrors(),
  }, null, 2)
  await writeFile(info.outputPath(`${name}-browser-errors.json`), browserErrors)
  await info.attach(`${name}-browser-errors`, {body: browserErrors, contentType: "application/json"})
  expect(state.oldRequests).toEqual([])
  expect(state.errors).toEqual([])
  expect(state.pendingExpectedConsoleErrors()).toBe(0)
}

test("legacy sessions are unavailable with no old content, SSE, attachments or operations and responsive navigation remains", async ({page}, info) => {
  const state = await fixture(page)
  for (const id of ["legacy-ui", "legacy-sending"]) {
    await page.goto(`/chat/${id}`)
    await expect(page.getByRole("region", {name: "旧会话不可用"})).toBeVisible()
    await expect(page.getByRole("button", {name: "在新对话中提问", exact: true})).toBeEnabled()
    for (const text of ["旧问题", "旧答案", "503：旧回答失败", "流式片段", "已发送.log", "未发送.log"]) await expect(page.getByText(text, {exact: true})).toHaveCount(0)
    await expect(page.locator("article")).toHaveCount(0)
    await expect(page.getByRole("textbox", {name: "输入消息"})).toHaveCount(0)
    await expect(page.getByRole("button", {name: /^(发送|停止生成|上一分支|下一分支|编辑|重新生成|转交事件调查|选择附件)$/})).toHaveCount(0)
    expect(state.counts()).toEqual({createAttempts: 0, inputCount: 0})
    expect(state.oldRequests).toEqual([])
    if ((page.viewportSize()?.width ?? 0) < 768) {
      await page.getByRole("button", {name: "打开会话栏", exact: true}).click()
      await expect(page.getByRole("navigation", {name: "AI 对话会话"}).last()).toBeVisible()
      await expect(page.getByRole("textbox", {name: "搜索 AI 对话"}).last()).toBeVisible()
      await page.keyboard.press("Escape")
    } else {
      await page.getByRole("button", {name: "折叠会话栏"}).click()
      await expect(page.getByRole("button", {name: "展开会话栏"})).toBeVisible()
      await page.getByRole("button", {name: "展开会话栏"}).click()
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await finish(page, state, info, `${id}-unavailable.png`)
  }
})

test("ownership GET refusal hides cached native content and composer during a held switch and after 401 or 404", async ({page}, info) => {
  const state = await fixture(page)
  await page.goto("/chat/legacy-ui")
  await page.getByRole("button", {name: "在新对话中提问", exact: true}).click()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeEnabled()
  await page.getByRole("textbox", {name: "输入消息"}).fill("新问题")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByText("dsh 回答完成", {exact: true})).toBeVisible()
  for (const status of [401, 404] as const) {
    state.deny(0)
    if ((page.viewportSize()?.width ?? 0) < 768) await page.getByRole("button", {name: "打开会话栏", exact: true}).click()
    await page.getByRole("button", {name: "旧会话历史 旧会话不可用", exact: true}).click()
    await expect(page.getByRole("region", {name: "旧会话不可用"})).toBeVisible()
    state.deny(status)
    state.hold()
    if ((page.viewportSize()?.width ?? 0) < 768) await page.getByRole("button", {name: "打开会话栏", exact: true}).click()
    await page.getByRole("button", {name: "新对话 dsh 诊断", exact: true}).click()
    await expect(page).toHaveURL(/\/chat\/new-dsh$/)
    await expect.poll(state.pendingReads).toBeGreaterThan(0)
    for (const phase of ["loading", "denied"]) {
      if (phase === "denied") { state.release(); await expect(page.getByRole("alert")).toBeVisible() }
      await expect(page.getByText("dsh 回答完成", {exact: true})).toHaveCount(0)
      await expect(page.getByRole("textbox", {name: "输入消息"})).toHaveCount(0)
      await expect(page.getByRole("region", {name: "旧会话不可用"})).toHaveCount(0)
      await expect(page.getByRole("button", {name: /^(发送|选择附件|停止生成|转交事件调查)$/})).toHaveCount(0)
      await finish(page, state, info, `${status}-${phase}.png`)
    }
  }
})

test("migration create keeps its key, opens generic dsh, and separates explicit Deployment creation", async ({page}, info) => {
  const state = await fixture(page, {firstCreateFails: true})
  await page.goto("/chat/legacy-ui")
  await page.getByRole("button", {name: "在新对话中提问", exact: true}).click()
  await expect(page).toHaveURL(/\/chat\/legacy-ui$/)
  await expect(page.getByRole("region", {name: "旧会话不可用"})).toBeVisible()
  expect(state.counts().createAttempts).toBe(1)
  await expect.poll(() => state.expectedConsoleErrors.length).toBe(1)
  expect(state.expectedConsoleErrors).toEqual([`console:Failed to load resource: the server responded with a status of 503 (Service Unavailable)`])
  expect(state.pendingExpectedConsoleErrors()).toBe(0)
  await expect(page.getByRole("alert")).toContainText("只恢复本次创建")
  await finish(page, state, info, "03-create-failure.png")
  await page.getByRole("button", {name: "在新对话中提问", exact: true}).click()
  await expect(page).toHaveURL(/\/chat\/new-dsh$/)
  expect(state.counts().createAttempts).toBe(2)
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeVisible()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toHaveValue("")
  expect(state.inputs).toHaveLength(0)
  await finish(page, state, info, "04-empty-generic-dsh.png")
  await page.reload()
  expect(state.inputs).toHaveLength(0)
  await page.getByRole("textbox", {name: "输入消息"}).fill("新问题")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByText("dsh 回答完成", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(1)
  await finish(page, state, info, "05-explicit-new-question.png")
  await page.reload()
  expect(state.inputs).toHaveLength(1)
  await page.goto("/chat/legacy-ui")
  expect(state.inputs).toHaveLength(1)
  await page.goto("/chat")
  if ((page.viewportSize()?.width ?? 0) < 768) {
    const mobileSessionToggle = page.getByRole("button", {name: "打开会话栏", exact: true})
    await expect(mobileSessionToggle).toBeVisible()
    await mobileSessionToggle.click()
  }
  await page.getByRole("button", {name: "新建诊断会话", exact: true}).click()
  await expect(page).toHaveURL(/\/chat\/new-dsh\?mode=deployment$/)
  expect(state.counts().createAttempts).toBe(3)
  await finish(page, state, info, "03-create-entry-separation.png")
})

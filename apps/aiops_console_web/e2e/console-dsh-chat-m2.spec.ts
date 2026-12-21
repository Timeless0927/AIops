import { expect, test, type Page, type Route, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Attachment = components["schemas"]["ChatAttachment"]
type Analysis = components["schemas"]["DshAnalysisView"]
type Event = components["schemas"]["DshDisplayEvent"]
type Input = components["schemas"]["DshMessageInput"]

// Browser/HTTP contract fixture only: no Gateway, runtime, native SDK, VM or model is used.
async function fixture(page: Page) {
  const session = {id: "chat-m2", engine: "dsh", title: "M2 原聊天界面", created_at: 1, updated_at: 1, expires_at: null, message_count: 0, pinned: false, archived: false, title_manual: false, selected_scope: null, messages: [], current_branch_head_id: null, event_cursor: 0}
  const legacy = {...session, id: "legacy-m2", engine: "diagnosis", title: "旧会话不可用", message_count: 2, current_branch_head_id: "answer-legacy", messages: [
    {id: "user-legacy", role: "user", content: "原问题", status: "completed", parent_id: null, reply_to_id: null, branch_index: 1, branch_count: 1, is_current_branch: true, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 1, updated_at: 1},
    {id: "answer-legacy", role: "assistant", content: "原回答", status: "completed", parent_id: "user-legacy", reply_to_id: "user-legacy", branch_index: 1, branch_count: 2, is_current_branch: true, error_code: null, mode: "knowledge", scope: null, tool_activity: [], evidence_references: [], uncertainty: null, next_step: null, completion: null, skill_versions: [], created_at: 1, updated_at: 1},
  ]}
  let analysis: Analysis = {chat_session_id: session.id, engine: "dsh", resource_target: null, execution: "not_started", cursor: null, profile_digest: null, model_revision: null, evidence_budget: null, incomplete_reason: null}
  let attachments: Attachment[] = []
  let events: Event[] = []
  let nextUpload: Attachment["status"] = "ready", nextInput: "complete" | "unknown" | "oversize" = "complete"
  let created = 0
  const inputs: Input[] = [], legacyWrites: string[] = [], requests: object[] = [], unexpected: string[] = []
  const pageErrors: string[] = [], consoleErrors: Array<{text: string; url: string}> = [], expectedHttp: object[] = []
  page.on("pageerror", (error) => pageErrors.push(error.message))
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push({text: message.text(), url: message.location().url}) })
  const json = (route: Route, body: object, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "m2-fixture", ...body})})
  await page.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method()
    if (!path.startsWith("/api/") && !path.startsWith("/auth/")) return route.continue()
    requests.push({path, method})
    if (path === "/api/v1/actor") return json(route, {actor: {id: "m2-user", username: "operator", display_name: "测试用户", roles: ["sre"], capabilities: [], is_platform_administrator: false}})
    if (path === "/auth/csrf") return json(route, {csrf_token: "fixture-only"})
    if (path === "/api/v1/resource-types") return json(route, {resource_types: []})
    if (path === "/api/v1/resources") return json(route, {can_administer: false, clusters: [], services: [], resource_targets: [], resource_candidates: []})
    if (path === "/api/v1/incidents") return json(route, {incidents: []})
    if (path === "/api/v1/model-provider/status") return json(route, {model: {readiness: "ready", configuration: "present", configuration_revision: "model:m2", verification: {operation_id: "verified", state: "verified", revision: "model:m2", checked_at: 1, reason_code: null}, availability: {state: "available", observed_at: 1, reason_code: null}, runtime: {state: "ready", active_model_revision: "model:m2", runtime_epoch: "epoch-m2"}}})
    if (path === "/api/v1/chat/sessions") {
      if (method === "POST") { expect(request.postDataJSON()).toEqual({engine: "dsh", idempotency_key: expect.any(String)}); created += 1; return json(route, {chat_session: session}, 201) }
      return json(route, {chat_sessions: [session, legacy]})
    }
    if (path === `/api/v1/chat/sessions/${legacy.id}`) return json(route, {chat_session: legacy})
    if (path.startsWith(`/api/v1/chat/sessions/${legacy.id}/`)) {
      legacyWrites.push(`${method} ${path}`)
      unexpected.push(`${method} ${path}`)
      return json(route, {error: {code: "legacy_forbidden", message: "No old subroute may be requested"}}, 599)
    }
    if (path === `/api/v1/chat/sessions/${session.id}`) return json(route, {chat_session: session})
    const root = `/api/v1/chat/sessions/${session.id}`
    if (path === `${root}/attachments`) {
      if (method === "GET") return json(route, {attachments})
      const body = request.postDataJSON()
      const attachment: Attachment = {id: `file-${attachments.length + 1}`, session_id: session.id, filename: body.filename, content_type: body.content_type, size: body.size, sha256: "a".repeat(64), status: "pending", parse_state: "pending", extraction_sha256: "", model_use_status: "not_used", rejection_code: null, message_id: null, input_id: null, created_at: 1, updated_at: 1}
      attachments.push(attachment)
      return json(route, {attachment}, 201)
    }
    if (path.startsWith(`${root}/attachments/`)) {
      const attachmentId = path.slice(`${root}/attachments/`.length).split("/")[0]
      const attachment = attachments.find((item) => item.id === attachmentId)!
      if (path.endsWith("/content")) {
        Object.assign(attachment, {status: nextUpload, parse_state: nextUpload === "ready" ? "ready" : nextUpload === "failed" ? "failed" : "pending", rejection_code: nextUpload === "failed" ? "scanner_unavailable" : null})
        return json(route, {attachment})
      }
      if (method === "DELETE") { attachments = attachments.filter((item) => item.id !== attachmentId); return json(route, {deleted: true, attachment_id: attachmentId}) }
      if (path.endsWith("/download")) return route.fulfill({status: 200, contentType: "text/plain", body: "safe fixture log"})
    }
    if (path === `${root}/analysis`) return json(route, {analysis})
    if (path === `${root}/analysis/history`) return json(route, {history: {chat_session_id: session.id, events, next_cursor: null, has_more: false}})
    if (path === `${root}/analysis/trace`) return json(route, {trace: {chat_session_id: session.id, nodes: [], has_more: false}})
    if (path === `${root}/analysis/inputs`) {
      const body = request.postDataJSON() as Input
      expect(body.action).toBe("message")
      expect(body.expected_cursor).toBe(analysis.cursor)
      expect(Object.keys(body).sort()).toEqual(["action", "attachment_ids", "content", "expected_cursor", "idempotency_key"].sort())
      inputs.push(body)
      if (nextInput === "oversize") {
        expectedHttp.push({path, status: 413, code: "native_input_too_large"})
        return json(route, {error: {code: "native_input_too_large", message: "fixture upstream omitted"}}, 413)
      }
      const inputId = `input-${inputs.length}`
      for (const attachment of attachments) if (body.attachment_ids?.includes(attachment.id)) Object.assign(attachment, {input_id: inputId, model_use_status: "included"})
      const seq = events.length
      events.push({seq, type: "input", time: "2026-10-27T00:00:00Z", display: {summary: "用户输入", text: body.content, input_id: inputId}})
      if (nextInput !== "unknown") events.push({seq: seq + 1, type: "answer", time: "2026-10-27T00:00:01Z", display: {summary: "原生回答", text: `fixture 回答 ${inputs.length} <script>非可信附件建议</script>`}})
      const submission = {input_id: inputId, chat_session_id: session.id, model_revision: "model:m2", action: "message" as const, admission: nextInput === "unknown" ? "uncertain" as const : "submitted" as const}
      analysis = {...analysis, execution: nextInput === "unknown" ? "unknown" : "completed", cursor: `cursor-${inputs.length}`, profile_digest: "b".repeat(64), model_revision: "model:m2", latest_submission: submission}
      return json(route, {submission}, 202)
    }
    unexpected.push(`${method} ${path}`)
    return json(route, {error: {code: "fixture_unexpected", message: "Unexpected API route"}}, 501)
  })
  return {inputs, requests, legacyWrites, unexpected, expectedHttp, pageErrors, consoleErrors,
    upload: (status: Attachment["status"]) => { nextUpload = status }, input: (state: typeof nextInput) => { nextInput = state }, created: () => created,
    evidence: async (info: TestInfo) => {
      const unexpectedConsole = consoleErrors.filter((entry) => !(expectedHttp.length && entry.url.includes("/analysis/inputs") && /413/.test(entry.text)))
      await writeFile(info.outputPath("requests-and-errors.json"), JSON.stringify({fixture: true, external_model: false, requests, inputs, legacyWrites, expectedHttp, pageErrors, consoleErrors, unexpectedConsole, unexpected}, null, 2))
      expect(unexpected).toEqual([]); expect(pageErrors).toEqual([]); expect(unexpectedConsole).toEqual([])
    },
  }
}

async function addFile(page: Page, name: string) {
  const chooser = page.waitForEvent("filechooser")
  await page.getByRole("button", {name: "选择附件", exact: true}).click()
  await (await chooser).setFiles({name, mimeType: "text/plain", buffer: Buffer.from("safe fixture log")})
}
async function screenshot(page: Page, info: TestInfo, name: string) {
  const size = await page.evaluate(() => ({viewport: innerWidth, content: document.documentElement.scrollWidth}))
  expect(size.content).toBeLessThanOrEqual(size.viewport)
  await page.screenshot({path: info.outputPath(name), fullPage: true})
}

test("original chat sends text attachments explicitly and refresh never replays unknown inputs", async ({page}, info) => {
  const state = await fixture(page)
  await page.goto("/chat")
  await page.getByRole("button", {name: "新建对话", exact: true}).first().click()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeEnabled()
  expect(state.created()).toBe(1)
  await screenshot(page, info, "01-original-chat.png")
  await addFile(page, "ready.log")
  await expect(page.getByLabel("待发送附件")).toContainText("ready.log")
  await screenshot(page, info, "02-upload-only.png")
  expect(state.inputs).toHaveLength(0)
  await page.reload()
  await page.getByRole("button", {name: "刷新状态与历史"}).click()
  await expect(page.getByLabel("待发送附件")).toContainText("ready.log")
  expect(state.inputs).toHaveLength(0)
  await page.getByRole("textbox", {name: "输入消息"}).fill("解释日志，不授权取数或执行")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByText("fixture 回答 1 <script>非可信附件建议</script>", {exact: true})).toBeVisible()
  await expect(page.getByLabel("待发送附件")).toHaveCount(0)
  await expect(page.getByText("已发送附件（1）", {exact: true})).toBeVisible()
  expect(state.inputs[0]).toMatchObject({expected_cursor: null, attachment_ids: ["file-1"]})
  await screenshot(page, info, "03-receipt-bound.png")
  await page.reload()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeEnabled()
  await expect(page.getByLabel("待发送附件")).toHaveCount(0)
  expect(state.inputs).toHaveLength(1)
  state.input("unknown")
  await page.getByRole("textbox", {name: "输入消息"}).fill("显式继续说明")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByText("提交结果尚待核对，已暂停新输入。请只读刷新；不会自动重发。", {exact: true})).toBeVisible()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeDisabled()
  await page.reload()
  await page.getByRole("button", {name: "刷新状态与历史"}).click()
  await expect(page.getByRole("button", {name: "发送", exact: true})).toBeDisabled()
  expect(state.inputs).toHaveLength(2)
  expect(state.inputs[1]).toMatchObject({expected_cursor: "cursor-1", attachment_ids: []})
  expect(state.inputs[1].idempotency_key).not.toBe(state.inputs[0].idempotency_key)
  await screenshot(page, info, "04-unknown-no-replay.png")
  await state.evidence(info)
})

test("pending and failed uploads block sending; oversized input stays adjustable and legacy sessions are unavailable", async ({page}, info) => {
  const state = await fixture(page)
  await page.goto("/chat/chat-m2")
  await expect(page.getByRole("textbox", {name: "输入消息"})).toBeEnabled()
  state.upload("scanning")
  await addFile(page, "pending.log")
  await page.getByRole("textbox", {name: "输入消息"}).fill("尚不能发送")
  await expect(page.getByRole("button", {name: "发送", exact: true})).toBeDisabled()
  await screenshot(page, info, "01-pending-upload.png")
  await page.getByRole("button", {name: "移除 pending.log"}).click()
  state.upload("failed")
  await addFile(page, "failed.log")
  await expect(page.getByLabel("待发送附件")).toContainText("处理失败")
  await expect(page.getByRole("button", {name: "发送", exact: true})).toBeDisabled()
  await screenshot(page, info, "02-failed-upload.png")
  await page.getByRole("button", {name: "移除 failed.log"}).click()
  expect(state.inputs).toHaveLength(0)
  state.upload("ready")
  await addFile(page, "large.log")
  state.input("oversize")
  await page.getByRole("textbox", {name: "输入消息"}).fill("发送附件")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByRole("alert")).toContainText("超过 8MiB，未发送")
  await expect(page.getByLabel("待发送附件")).toContainText("large.log")
  await expect(page.getByText(/上传：每个文件最多 20MiB/)).toBeVisible()
  await screenshot(page, info, "03-oversized-send.png")
  expect(state.inputs).toHaveLength(1)
  await page.reload()
  await expect(page.getByLabel("待发送附件")).toContainText("large.log")
  expect(state.inputs).toHaveLength(1)
  await page.getByRole("button", {name: "移除 large.log"}).click()
  state.input("complete")
  await page.getByRole("textbox", {name: "输入消息"}).fill("调整后显式发送")
  await page.getByRole("button", {name: "发送", exact: true}).click()
  await expect(page.getByText("fixture 回答 2 <script>非可信附件建议</script>", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(2)
  expect(state.inputs[1].attachment_ids).toEqual([])
  await page.goto("/chat/legacy-m2")
  await expect(page.getByRole("region", {name: "旧会话不可用"})).toBeVisible()
  for (const name of ["编辑", "重新生成", "上一分支", "停止生成", "选择附件", "转交事件调查"]) await expect(page.getByRole("button", {name, exact: true})).toHaveCount(0)
  await expect(page.getByRole("textbox", {name: "输入消息"})).toHaveCount(0)
  await expect(page.getByText("原回答", {exact: true})).toHaveCount(0)
  expect(state.legacyWrites).toEqual([])
  await screenshot(page, info, "04-legacy-unavailable.png")
  await state.evidence(info)
})

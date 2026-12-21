import { expect, test, type Page, type Route } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

// Browser contract fixture only. Real Gateway → HTTPS runtime → dsh acceptance is recorded separately.
async function fixture(page: Page) {
  const target = {deployment_target_id: "target-fixture", service_id: "service-fixture", cluster_id: "cluster-fixture", namespace: "fixture", workload_kind: "Deployment", workload_name: "checkout-fixture"}
  const session = {id: "chat-dsh-fixture", engine: "dsh", title: "dsh 诊断 fixture", created_at: 1, updated_at: 1, expires_at: null, message_count: 0, pinned: false, archived: false, title_manual: false, selected_scope: null, messages: [], current_branch_head_id: null, event_cursor: 0}
  const resourceTarget: components["schemas"]["DshResourceTarget"] = {target_id: target.deployment_target_id, resource_type: "k8s.deployment@1", identity: {cluster_id: target.cluster_id, namespace: target.namespace, workload_kind: target.workload_kind, workload_name: target.workload_name}, environment: "test", service_id: target.service_id, team_id: "team-fixture", context: {team_name: "fixture 团队", service_name: "checkout", cluster_name: target.cluster_id}}
  const resourceTypes = [{type_revision: "k8s.deployment@1", location: "cluster", identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server", category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name} / {environment}", list_fields: [], detail_fields: []}}]
  let analysis: components["schemas"]["DshAnalysisView"] = {chat_session_id: session.id, engine: "dsh", resource_target: null, execution: "not_started", cursor: null, profile_digest: null, model_revision: null, evidence_budget: null, incomplete_reason: null}
  let modelReady = true
  let modelRevision = "model:fixture-1"
  let created = false
  let denied = false
  let catalogVisible = true
  const inputs: Array<Record<string, unknown>> = []
  const legacy: string[] = []
  const reads: string[] = []
  const event = (seq: number) => ({seq, type: seq === 0 ? "input" : "answer", time: "2026-10-26T00:00:00Z", display: {summary: `原生 fixture 事件 ${seq}`, text: "<script>window.fixtureUnsafe=true</script>"}})
  const json = (route: Route, body: unknown, status = 200) => route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "browser-fixture", ...body as object})})
  await page.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === "/api/v1/actor") return json(route, {actor: {id: "actor-fixture", username: "fixture", display_name: "测试用户", roles: ["sre"], capabilities: [], is_platform_administrator: false}})
    if (url.pathname === "/auth/csrf") return json(route, {csrf_token: "fixture-csrf"})
    if (url.pathname === "/api/v1/model-provider/status") return json(route, {model: {
      readiness: modelReady ? "ready" : "not_ready", configuration: "present", configuration_revision: modelRevision,
      verification: {operation_id: "model-verify", state: "verified", revision: modelRevision, checked_at: 1, reason_code: null},
      availability: {state: modelReady ? "available" : "unavailable", observed_at: 1, reason_code: modelReady ? null : "authentication_failed"},
      runtime: {state: modelReady ? "ready" : "unavailable", active_model_revision: modelReady ? modelRevision : null, runtime_epoch: "fixture-epoch"},
    }})
    if (url.pathname === "/api/v1/resource-types") return json(route, {resource_types: resourceTypes})
    if (url.pathname === "/api/v1/resources") return json(route, {can_administer: false, clusters: [], services: [], resource_targets: catalogVisible ? [{...resourceTarget, availability: "available"}] : [], resource_candidates: []})
    if (url.pathname === "/api/v1/incidents") return json(route, {incidents: []})
    if (url.pathname === "/api/v1/chat/sessions") {
      if (request.method() === "POST") {
        expect(request.postDataJSON()).toEqual({idempotency_key: expect.any(String), engine: "dsh"})
        created = true
        return json(route, {chat_session: session}, 201)
      }
      return json(route, {chat_sessions: created ? [session] : []})
    }
    if (url.pathname === `/api/v1/chat/sessions/${session.id}`) return json(route, {chat_session: session})
    if (url.pathname === `/api/v1/chat/sessions/${session.id}/attachments` && request.method() === "GET") return json(route, {attachments: []})
    if (url.pathname.startsWith(`/api/v1/chat/sessions/${session.id}/analysis`)) {
      if (request.method() === "GET") reads.push(url.pathname + url.search)
      if (denied) return json(route, {error: {code: "not_found", message: "not found"}}, 404)
      if (url.pathname.endsWith("/facts") && request.method() === "GET") {
        expect(url.searchParams.get("view")).toBe("history")
        expect(url.searchParams.get("ids")).toBe("fact-fixture")
        const observedAt = "2026-10-26T00:00:00Z"
        const facts: components["schemas"]["DshFactsResponse"] = {
          request_id: "browser-fixture",
          facts: [{tool_revision: "k8s.deployment_status@1", fact: {
            fact_id: "fact-fixture", tool_revision: "k8s.deployment_status@1", resource_type: resourceTarget.resource_type,
            target_id: resourceTarget.target_id, binding_fingerprint: "fixture-binding", observed_at: observedAt,
            source: {provider_kind: "builtin", ref: "k8s.deployment_status@1"}, gaps: [], data: {},
          }, display: {title: "Deployment 状态", sections: []}}],
          fact_context: {input_operation_id: null, references: [{fact_id: "fact-fixture", origin_input_id: null, observed_at: observedAt, relation: "unknown"}]},
        }
        return json(route, facts)
      }
      if (url.pathname.endsWith("/inputs")) {
        const body = request.postDataJSON() as Record<string, unknown>
        inputs.push(body)
        expect(body).not.toHaveProperty("actor_id")
        expect(body).not.toHaveProperty("native_id")
        if (body.action === "confirm_query") return json(route, {error: {code: "cluster_not_ready", message: "fixture connector offline"}}, 409)
        if (body.action === "start") {
          expect(body).toEqual({action: "start", idempotency_key: expect.any(String), content: "分析该资源当前状态", deployment_target_id: target.deployment_target_id, query_type: "k8s.deployment_status.v1"})
          analysis = {...analysis, resource_target: resourceTarget, cursor: "cursor-1", profile_digest: "a".repeat(64), model_revision: modelRevision, execution: "interrupted", result: {text: "fixture 原生结果 <img src=x onerror=alert(1)>", fact_refs: ["fact-fixture"], fact_context: {input_operation_id: null, references: [{fact_id: "fact-fixture", origin_input_id: null, observed_at: null, relation: "unknown"}]}}}
        } else {
          expect(body).toEqual({action: "continue", idempotency_key: expect.any(String), content: expect.any(String), expected_cursor: "cursor-1"})
          analysis = {...analysis, execution: "completed", cursor: "cursor-2", model_revision: modelRevision}
        }
        return json(route, {submission: {input_id: `input-${inputs.length}`, chat_session_id: session.id, model_revision: modelRevision, action: body.action, admission: "submitted"}}, 202)
      }
      if (url.pathname.endsWith("/history")) {
        expect(analysis.cursor).not.toBeNull()
        const second = url.searchParams.has("after")
        return json(route, {history: {chat_session_id: session.id, events: second ? [event(1), event(2)] : [event(0), event(1)], next_cursor: second ? null : "page+/=", has_more: !second}})
      }
      if (url.pathname.endsWith("/trace")) return json(route, {trace: {chat_session_id: session.id, nodes: [{seq: 0, parent_seq: null, kind: "input", summary: "fixture 原生轨迹"}], has_more: true}})
      return json(route, {analysis})
    }
    if (url.pathname.startsWith(`/api/v1/chat/sessions/${session.id}/`)) {
      legacy.push(url.pathname)
      return json(route, {error: {code: "engine_mismatch", message: "legacy forbidden"}}, 409)
    }
    await route.continue()
  })
  return {inputs, legacy, reads, hideCatalog: () => { catalogVisible = false }, revoke: () => { denied = true }, changeModel: (revision: string, ready = true) => { modelRevision = revision; modelReady = ready }}
}

test("dsh uses explicit inputs, frozen targets and read-only history, with no legacy execution", async ({page}, testInfo) => {
  const errors: string[] = []
  const httpConsole: {text: string; path: string}[] = []
  const httpResponses: {status: number; path: string}[] = []
  page.on("response", (response) => {
    if (response.status() >= 400) httpResponses.push({status: response.status(), path: new URL(response.url()).pathname})
  })
  page.on("pageerror", (error) => errors.push(error.message))
  page.on("console", (message) => {
    if (message.type() !== "error") return
    const path = message.location().url ? new URL(message.location().url).pathname : ""
    const status = path === "/api/v1/chat/sessions/chat-dsh-fixture/analysis/inputs" ? 409
      : path === "/api/v1/chat/sessions/chat-dsh-fixture/analysis" ? 404 : null
    const expected = status === 409 ? "409 (Conflict)" : "404 (Not Found)"
    if (status && message.text() === `Failed to load resource: the server responded with a status of ${expected}`) {
      httpConsole.push({text: message.text(), path})
    } else errors.push(message.text())
  })
  const checkpoint = async (name: string) => {
    await page.screenshot({path: testInfo.outputPath(`${name}.png`), fullPage: true})
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Horizontal overflow").toBe(true)
    expect(errors, "Browser console/page errors").toEqual([])
  }
  const state = await fixture(page)
  await page.goto("/chat")
  if (testInfo.project.name.startsWith("mobile")) await page.getByRole("button", {name: "打开会话栏"}).click()
  await page.getByRole("button", {name: "新建诊断会话", exact: true}).click()
  await expect(page.getByRole("heading", {name: "dsh 诊断 fixture"})).toBeVisible()
  await expect(page.getByText("尚未开始", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(0)
  await expect(page.getByText("最近实际接受输入的模型版本：尚未接受输入", {exact: true})).toBeVisible()
  expect(state.reads.some((path) => path.includes("/history"))).toBe(false)
  await checkpoint("01-not-started-no-input")
  const resourceChoice = page.getByRole("combobox", {name: "诊断资源"})
  await resourceChoice.focus()
  await resourceChoice.press("Enter")
  await page.getByRole("option", {name: "cluster-fixture / fixture / Deployment / checkout-fixture"}).click()
  await expect(page.getByLabel("读取范围与诊断输入").getByText("cluster-fixture / fixture / Deployment / checkout-fixture", {exact: true})).toBeVisible()
  await checkpoint("02-keyboard-live-target-selected")
  await page.getByRole("button", {name: "读取此 Deployment 状态并开始诊断", exact: true}).click()
  await expect(page.getByText("已中断", {exact: true})).toBeVisible()
  await expect(page.getByText("fixture 原生结果 <img src=x onerror=alert(1)>", {exact: true})).toBeVisible()
  await expect(page.getByText("最近实际接受输入的模型版本：model:fixture-1", {exact: true})).toBeVisible()
  await expect(page.getByRole("textbox", {name: "输入消息"})).toHaveCount(0)
  await expect(page.getByRole("button", {name: "选择附件"})).toHaveCount(0)
  await checkpoint("03-frozen-target-result")
  await page.getByRole("button", {name: "加载更多历史", exact: true}).click()
  await expect(page.getByText("原生 fixture 事件 2", {exact: true})).toBeVisible()
  await expect(page.getByText("原生 fixture 事件 1", {exact: true})).toHaveCount(1)
  await page.getByRole("button", {name: "查看事件 0 的轨迹", exact: true}).click()
  await expect(page.getByText("fixture 原生轨迹", {exact: true})).toBeVisible()
  await expect(page.getByText(/轨迹有省略/)).toBeVisible()
  await checkpoint("04-history-trace")
  state.hideCatalog()
  state.changeModel("model:fixture-2")
  await page.reload()
  await expect(page.getByText("已冻结读取目标", {exact: true})).toBeVisible()
  await expect(page.getByText("cluster-fixture / fixture / Deployment / checkout-fixture", {exact: true})).toBeVisible()
  await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
  await expect(page.getByText("原生 fixture 事件 0", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(1)
  await expect(page.getByText("dsh 当前激活版本：model:fixture-2", {exact: true})).toBeVisible()
  await expect(page.getByText("最近实际接受输入的模型版本：model:fixture-1", {exact: true})).toBeVisible()
  await checkpoint("05-frozen-target-after-reload")
  await page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true}).click()
  await expect(page.getByText("已完成", {exact: true})).toBeVisible()
  expect(state.inputs.map((input) => input.action)).toEqual(["start", "continue"])
  await expect(page.getByText("最近实际接受输入的模型版本：model:fixture-2", {exact: true})).toBeVisible()
  await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
  await page.getByRole("button", {name: "取消", exact: true}).click()
  expect(state.inputs).toHaveLength(2)
  await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
  await expect(page.getByRole("dialog")).toContainText("cluster-fixture / fixture / Deployment / checkout-fixture")
  await page.getByRole("button", {name: "确认读取并继续", exact: true}).click()
  await expect(page.getByRole("alert")).toContainText("Connector 尚未验证或已离线")
  await page.waitForTimeout(2300)
  expect(state.inputs.map((input) => input.action)).toEqual(["start", "continue", "confirm_query"])
  expect(state.inputs[2]).toEqual({action: "confirm_query", idempotency_key: expect.any(String), content: expect.any(String), expected_cursor: "cursor-2", query_type: "k8s.deployment_status.v1"})
  await expect(page.getByText("原生 fixture 事件 0", {exact: true})).toBeVisible()
  expect(state.legacy).toEqual([])
  await expect(page.getByLabel("dsh 诊断", {exact: true}).locator("img")).toHaveCount(0)
  expect(await page.evaluate(() => (window as Window & {fixtureUnsafe?: boolean}).fixtureUnsafe)).toBeUndefined()
  await checkpoint("06-query-failure-keeps-history")
  state.changeModel("model:fixture-2", false)
  await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
  await expect(page.getByText("dsh 模型：不可用", {exact: true})).toBeVisible()
  await expect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toBeDisabled()
  await expect(page.getByText("原生 fixture 事件 0", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(3)
  await checkpoint("07-model-unavailable")
  state.revoke()
  await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
  await expect(page.getByRole("alert").first()).toContainText("当前无权访问")
  await expect(page.getByText(/fixture 原生结果/)).toHaveCount(0)
  await expect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toHaveCount(0)
  expect(state.inputs).toHaveLength(3)
  await checkpoint("08-access-revoked")
  expect(httpResponses).toEqual([
    {status: 409, path: "/api/v1/chat/sessions/chat-dsh-fixture/analysis/inputs"},
    {status: 404, path: "/api/v1/chat/sessions/chat-dsh-fixture/analysis"},
  ])
  expect(httpConsole.map(({path}) => path)).toEqual(httpResponses.map(({path}) => path))
  const evidencePath = testInfo.outputPath("browser-contract-fixture-requests.json")
  await writeFile(evidencePath, JSON.stringify({fixture: true, inputs: state.inputs, legacy: state.legacy, reads: state.reads, errors, httpResponses, httpConsole}, null, 2))
  await testInfo.attach("browser-contract-fixture-requests", {path: evidencePath, contentType: "application/json"})
})

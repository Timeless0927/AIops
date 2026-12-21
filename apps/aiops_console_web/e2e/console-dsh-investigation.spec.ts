import { expect, test, type Page, type Route, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Analysis = components["schemas"]["DshInvestigationAnalysis"]
type Input = components["schemas"]["DshInvestigationInput"]
type Workbench = components["schemas"]["WorkbenchResponse"]
type InvestigationEvent = components["schemas"]["InvestigationEvent"]
const incidentId = "incident-m1-fixture"
const investigationId = "investigation-m1-fixture"
const analysisPath = `/api/v1/investigations/${investigationId}/analysis`
// Current Gateway receipt contract; no model or tool execution is performed by this fixture.
const submissionMetadata: Pick<components["schemas"]["DshInvestigationSubmission"], "expected_result_schema" | "evidence_generation" | "producer_digest" | "publication"> = {
  expected_result_schema: "investigation.v2", evidence_generation: "gateway_attempt_v1",
  producer_digest: "d00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c", publication: "pending",
}

// Browser contract fixture only: no real Gateway, Connector, runtime or model requests.
async function fixture(page: Page, legacy = false) {
  const errors: string[] = []
  page.on("pageerror", (error) => errors.push(error.message))
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()) })
  const target: components["schemas"]["DshReadTarget"] = {deployment_target_id: "target-fixture", service_id: "service-fixture", cluster_id: "cluster-fixture", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout-fixture"}
  const resourceTarget = {target_id: target.deployment_target_id, resource_type: "k8s.deployment@1", identity: {cluster_id: target.cluster_id, namespace: target.namespace, workload_kind: target.workload_kind, workload_name: target.workload_name}, environment: "test" as const, service_id: target.service_id, team_id: "team-fixture", context: {team_name: "fixture 团队", service_name: "checkout", cluster_name: target.cluster_id}}
  const resourceTypes = [{type_revision: "k8s.deployment@1", location: "cluster", identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server", category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name} / {environment}", list_fields: [], detail_fields: []}}]
  let analysis: Analysis = {investigation_id: investigationId, applicable: !legacy, engine: legacy ? "diagnosis" : "dsh", start_policy: legacy ? null : "automatic_alert", execution: "not_started", cursor: null, resource_target: legacy ? null : resourceTarget, latest_submission: null, allowed_actions: [], error_code: null, result_projected: false, legacy_terminal: null}
  const incident: Workbench["incident"] = {id: incidentId, title: "M1 fixture 告警事件", severity: "high", status: "active", lifecycle_state: "firing", binding_status: "bound", origin: "alert", cluster_id: target.cluster_id, cluster_name: "fixture 集群", environment: "test", namespace: target.namespace, alertname: "DeploymentUnavailable", workload_name: target.workload_name, service_name: "checkout", team_name: "fixture 团队", signal_count: 1, diagnosis_outcome: null, evidence_gate_status: null, evidence_revision: 1, resolved_at: null, reopened_at: null, created_at: 1, updated_at: 1}
  const workbench: Workbench = {
    request_id: "fixture", incident,
    resource_context: {cluster_id: target.cluster_id, cluster_name: "fixture 集群", environment: "test", runtime_status: "online", namespace: target.namespace, workload_kind: "Deployment", workload_name: target.workload_name, deployment_target_id: target.deployment_target_id, service_id: target.service_id, service_name: "checkout", team_id: "team-fixture", resource_binding_id: "binding-fixture", binding_revision: 1},
    alert_signals: [], investigation: {id: investigationId, sequence: 1, status: legacy ? "completed" : "queued", model_revision: null, created_at: 1, updated_at: 1},
    evidence_steps: [], judgment: null, recommended_actions: [], change_requests: [], recovery_observation: null,
    responsibility: {status: "assigned", team_id: "team-fixture", team_name: "fixture 团队"}, actor_capabilities: ["manage_investigation"], snapshot_revision: "1", event_cursor: 1,
  }
  const events: InvestigationEvent[] = [{id: 1, investigation_id: investigationId, type: "human_input.assertion", actor_id: "fixture-user", payload: {content: "保留的历史注释"}, created_at: 1}]
  const inputs: Input[] = []
  const writes: string[] = []
  const reads: string[] = []
  const unknownRequests: string[] = []
  let uncertainNext = false
  const json = (route: Route, body: object) => route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify({request_id: "m1-browser-contract-fixture", ...body})})
  await page.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (!url.pathname.startsWith("/api/") && !url.pathname.startsWith("/auth/")) return route.continue()
    if (request.method() === "GET") reads.push(url.pathname)
    else writes.push(`${request.method()} ${url.pathname}`)
    if (url.pathname === "/api/v1/actor") return json(route, {actor: {id: "fixture-user", username: "fixture-sre", display_name: "fixture 用户", roles: ["sre"], capabilities: [], is_platform_administrator: false}})
    if (url.pathname === "/api/v1/resource-types") return json(route, {resource_types: resourceTypes})
    if (url.pathname === "/auth/csrf") return json(route, {csrf_token: "fixture-csrf"})
    if (url.pathname === "/api/v1/incidents") return json(route, {incidents: [incident]})
    if (url.pathname === `/api/v1/incidents/${incidentId}/workbench`) return json(route, workbench)
    if (url.pathname === `/api/v1/investigations/${investigationId}/events`) return json(route, {events, next_cursor: events.at(-1)!.id, has_more: false})
    if (url.pathname.endsWith("/events/stream")) return route.fulfill({status: 200, contentType: "text/event-stream", body: "event: terminal\ndata: {}\n\n"})
    if (url.pathname === analysisPath) return json(route, {analysis})
    if (url.pathname === `${analysisPath}/inputs`) {
      const body: Input = request.postDataJSON()
      expect(request.method()).toBe("POST")
      expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
      expect(Object.keys(body).sort()).toEqual(["action", "content", "expected_cursor", "idempotency_key"])
      expect(body.content.length).toBeGreaterThan(0)
      expect(body.content.length).toBeLessThanOrEqual(3000)
      expect(body.expected_cursor).toBe(analysis.cursor)
      inputs.push(body)
      const admission = uncertainNext ? "uncertain" : "submitted"
      analysis = {...analysis, execution: uncertainNext ? "unknown" : "running", result_projected: false, allowed_actions: [], latest_submission: {...submissionMetadata, input_id: `fixture-input-${inputs.length}`, investigation_id: investigationId, action: body.action, admission, error_code: uncertainNext ? "dispatch_uncertain" : null}}
      workbench.investigation!.status = uncertainNext ? "failed" : "running"
      return route.fulfill({status: 202, contentType: "application/json", body: JSON.stringify({request_id: "fixture-input", submission: analysis.latest_submission})})
    }
    if (url.pathname.endsWith("/human-input")) {
      const body = request.postDataJSON()
      const event: InvestigationEvent = {id: events.length + 1, investigation_id: investigationId, type: "human_input.assertion", actor_id: "fixture-user", payload: {content: body.content}, created_at: 2}
      events.push(event)
      return json(route, {event})
    }
    unknownRequests.push(`${request.method()} ${url.pathname}`)
    return json(route, {})
  })
  function publish(summary: string, cursor = "cursor-1") {
    const latest: NonNullable<Analysis["latest_submission"]> = analysis.latest_submission ?? {...submissionMetadata, input_id: "automatic-fixture", investigation_id: investigationId, action: "start", admission: "submitted", error_code: null}
    analysis = {...analysis, execution: "completed", cursor, result_projected: true, error_code: null, allowed_actions: ["continue", "confirm_query"], latest_submission: {...latest, publication: "published"}}
    workbench.investigation!.status = "completed"
    workbench.judgment = {summary, valid: true, evidence_gate_status: "incomplete", next_evidence_guidance: ["本轮仅有 Deployment 状态"]}
    workbench.evidence_steps = [{id: `evidence-${cursor}`, sequence: 1, purpose: "读取 Deployment 状态", source: "k8s", scope: {cluster_id: target.cluster_id, namespace: target.namespace, workload_kind: "Deployment", workload_name: target.workload_name}, state: "succeeded", result: "已取得副本状态", impact: "Gateway 取得的事实", evidence_references: ["fixture-fact"], missing_guidance: null, observed_at: 1, expires_at: 9999999999, attempt_started_at: null, attempt_finished_at: null}]
    workbench.recommended_actions = [{id: `action-${cursor}`, version: 1, summary: "fixture 建议需审批", change_intent: "generic", target: {...target, resource_binding_id: "binding-fixture", binding_revision: 1}, evidence_step_ids: [workbench.evidence_steps[0].id], safeguards: ["先核实证据"], gate: {status: "incomplete", reasons: ["本轮缺少指标与日志"]}, hash: "fixture-hash", stale: false, expires_at: 9999999999, action_reference: null, action_display: null, resource_target: null, action_constraints: null}]
    events.push({id: events.length + 1, investigation_id: investigationId, type: "diagnosis.output", actor_id: "alert_automation", payload: {diagnosis: {summary}}, created_at: 2})
    workbench.event_cursor = events.at(-1)!.id
    workbench.snapshot_revision = cursor
  }
  return {
    inputs, writes, reads, errors, unknownRequests, publish,
    set: (changes: Partial<Analysis>) => { analysis = {...analysis, ...changes} },
    uncertain: () => { uncertainNext = true },
    evidence: async (testInfo: TestInfo) => {
      expect(errors).toEqual([])
      expect(unknownRequests).toEqual([])
      const path = testInfo.outputPath("requests.json")
      await writeFile(path, JSON.stringify({fixture: true, realBackend: false, inputs, writes, reads, errors, unknownRequests}, null, 2))
      await testInfo.attach("contract-fixture-requests", {path, contentType: "application/json"})
    },
  }
}

const panel = (page: Page) => page.getByRole("region", {name: "告警分析", exact: true})
async function capture(page: Page, testInfo: TestInfo, name: string) {
  await page.screenshot({path: testInfo.outputPath(`${name}.png`), fullPage: true})
  const dimensions = await page.evaluate(() => ({viewport: innerWidth, content: document.documentElement.scrollWidth}))
  expect(dimensions.content).toBeLessThanOrEqual(dimensions.viewport)
}

test("automatic analysis, published results and explicit actions remain on the original Workbench", async ({page}, testInfo) => {
  const state = await fixture(page)
  await page.goto(`/incidents/${incidentId}`)
  await expect(panel(page)).toContainText("等待首次自动分析")
  await expect(page.getByText("保留的历史注释", {exact: true})).toBeVisible()
  await expect(page.getByRole("button", {name: "调查控制", exact: true})).toHaveCount(0)
  expect(state.writes).toEqual([])
  await capture(page, testInfo, "01-waiting-auto")
  state.set({execution: "running", latest_submission: {...submissionMetadata, input_id: "automatic-fixture", investigation_id: investigationId, action: "start", admission: "submitted", error_code: null}})
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await expect(panel(page)).toContainText("首次自动分析中")
  await expect(panel(page)).toContainText("已接受不代表分析已完成")
  expect(state.writes).toEqual([])
  await capture(page, testInfo, "02-automatic-running")
  await page.getByRole("button", {name: "提供反馈", exact: true}).click()
  await expect(page.getByRole("dialog")).toContainText("反馈仅保留为业务注释，不会自动触发模型或取数")
  await page.getByRole("textbox", {name: "Human Input", exact: true}).fill("显式保留的人工注释")
  await page.getByRole("button", {name: "提交反馈", exact: true}).click()
  await expect(page.getByText("显式保留的人工注释", {exact: true})).toBeVisible()
  expect(state.inputs).toHaveLength(0)
  expect(state.writes).toEqual([`POST /api/v1/investigations/${investigationId}/human-input`])
  state.publish("首次 fixture 分析判断")
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await expect(panel(page)).toContainText("分析结果已更新")
  await expect(page.getByRole("region", {name: "当前判断", exact: true})).toContainText("首次 fixture 分析判断")
  await expect(page.getByRole("region", {name: "证据步骤（Evidence Steps）"})).toContainText("已取得副本状态")
  await expect(page.getByText("fixture 建议需审批", {exact: true})).toBeVisible()
  await capture(page, testInfo, "03-result-projection")
  await panel(page).getByRole("textbox", {name: "分析补充说明"}).fill("请核对当前副本状态")
  await panel(page).getByRole("button", {name: "继续分析（不重新查询）", exact: true}).click()
  await expect.poll(() => state.inputs.length).toBe(1)
  expect(state.inputs[0]).toEqual({action: "continue", idempotency_key: expect.any(String), content: "请核对当前副本状态", expected_cursor: "cursor-1"})
  await expect(page.getByRole("heading", {name: "上次判断（本次尚无新结果）", exact: true})).toBeVisible()
  await expect(panel(page)).toContainText("不能视为本次分析结论")
  await capture(page, testInfo, "04-old-result-during-continue")
  state.publish("继续后的 fixture 分析判断", "cursor-2")
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await expect(page.getByRole("region", {name: "当前判断", exact: true})).toContainText("继续后的 fixture 分析判断")
  await panel(page).getByRole("button", {name: "重新查询 Deployment 状态", exact: true}).click()
  await expect(page.getByRole("dialog")).toContainText("cluster-fixture / shop / Deployment / checkout-fixture")
  await capture(page, testInfo, "05-query-confirmation")
  await page.getByRole("button", {name: "取消", exact: true}).click()
  expect(state.inputs).toHaveLength(1)
  state.uncertain()
  await panel(page).getByRole("button", {name: "重新查询 Deployment 状态", exact: true}).click()
  await page.getByRole("button", {name: "确认查询并继续", exact: true}).click()
  await expect(panel(page)).toContainText("执行结果不明")
  expect(state.inputs[1]).toEqual({action: "confirm_query", idempotency_key: expect.any(String), content: expect.any(String), expected_cursor: "cursor-2"})
  await expect(panel(page).getByRole("button", {name: /继续分析|重新查询 Deployment/})).toHaveCount(0)
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await page.reload()
  await expect(panel(page)).toContainText("执行结果不明")
  await page.getByRole("link", {name: "返回事件列表", exact: true}).click()
  await page.getByRole("link", {name: /M1 fixture 告警事件/}).click()
  await expect(panel(page)).toContainText("执行结果不明")
  expect(state.inputs).toHaveLength(2)
  expect(new Set(state.inputs.map((input) => input.idempotency_key)).size).toBe(2)
  await expect(page.getByText("保留的历史注释", {exact: true})).toBeVisible()
  await capture(page, testInfo, "06-unknown-readonly-remount")
  await state.evidence(testInfo)
})

test("failed initial input recovers only after a confirmed nullable-cursor query; uncertain states stay read only", async ({page}, testInfo) => {
  const state = await fixture(page)
  state.set({execution: "failed", cursor: null, error_code: "runtime_busy", allowed_actions: ["confirm_query"], latest_submission: {...submissionMetadata, input_id: "initial-rejected", investigation_id: investigationId, action: "start", admission: "rejected", error_code: "runtime_busy"}})
  await page.goto(`/incidents/${incidentId}`)
  await expect(panel(page)).toContainText("分析服务正忙，本次操作未启动")
  await expect(panel(page).getByRole("button", {name: "继续分析（不重新查询）", exact: true})).toBeDisabled()
  await panel(page).getByRole("button", {name: "重新查询 Deployment 状态", exact: true}).click()
  expect(state.inputs).toHaveLength(0)
  await capture(page, testInfo, "01-null-cursor-confirmation")
  await page.getByRole("button", {name: "确认查询并继续", exact: true}).click()
  await expect.poll(() => state.inputs.length).toBe(1)
  expect(state.inputs[0].expected_cursor).toBeNull()
  expect(state.inputs[0].action).toBe("confirm_query")
  for (const admission of ["reserved", "uncertain"] as const) {
    state.set({execution: admission === "reserved" ? "not_started" : "unknown", latest_submission: {...submissionMetadata, input_id: admission, investigation_id: investigationId, action: "confirm_query", admission, error_code: null}, allowed_actions: []})
    await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
    await expect(panel(page)).toContainText(admission === "reserved" ? "操作已登记" : "提交结果尚不确定")
    await expect(panel(page).getByRole("textbox")).toHaveCount(0)
    await capture(page, testInfo, `02-${admission}`)
    expect(state.inputs).toHaveLength(1)
  }
  state.set({execution: "interrupted", cursor: "interrupted-cursor", error_code: "native_interrupted", latest_submission: {...submissionMetadata, input_id: "interrupted", investigation_id: investigationId, action: "confirm_query", admission: "submitted", error_code: null}, allowed_actions: []})
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await expect(panel(page)).toContainText("分析中断")
  await expect(panel(page)).toContainText("当前没有可用的继续或查询操作")
  await expect(panel(page).getByRole("button", {name: "重新查询 Deployment 状态", exact: true})).toBeDisabled()
  state.set({error_code: "untrusted_ingress"})
  await panel(page).getByRole("button", {name: "刷新分析状态"}).click()
  await expect(panel(page)).toContainText("告警入口尚未完成可信认证")
  expect(state.inputs).toHaveLength(1)
  await state.evidence(testInfo)
})

test("old Investigation history and controls remain available without adding analysis inputs", async ({page}, testInfo) => {
  const state = await fixture(page, true)
  state.publish("旧调查历史判断")
  state.set({applicable: false, engine: "diagnosis", execution: "not_started", cursor: null, resource_target: null, latest_submission: null, allowed_actions: [], error_code: null, result_projected: false, legacy_terminal: null})
  await page.goto(`/incidents/${incidentId}`)
  await expect(page.getByRole("button", {name: "调查控制", exact: true})).toBeVisible()
  await expect(panel(page)).toHaveCount(0)
  await expect(page.getByRole("region", {name: "当前判断", exact: true})).toContainText("旧调查历史判断")
  await page.getByRole("button", {name: "调查控制", exact: true}).click()
  await expect(page.getByRole("button", {name: "重新调查", exact: true})).toBeVisible()
  expect(state.writes).toEqual([])
  await capture(page, testInfo, "01-legacy-history-controls")
  await state.evidence(testInfo)
})

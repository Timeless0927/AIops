import { writeFile } from "node:fs/promises"
import type { TestInfo } from "@playwright/test"
import type { components } from "../src/api/schema"
import type { DshAnalysis, DshEvent, DshHandoffRef } from "../src/chat/dsh-client"
import type { ChatAttachment, ChatHandoff, ChatSession } from "../src/chat/chat-client"
import type { InvestigationAnalysis, InvestigationAnalysisInput } from "../src/incidents/investigation-analysis-client"
import type { FixtureApi } from "./dsh-handoff-fixture"
import { expect } from "./dsh-handoff-fixture"

// Current Gateway receipt contract; no model or tool execution is performed by this fixture.
const submissionMetadata: Pick<components["schemas"]["DshInvestigationSubmission"], "expected_result_schema" | "evidence_generation" | "producer_digest" | "publication"> = {
  expected_result_schema: "investigation.v2", evidence_generation: "gateway_attempt_v1",
  producer_digest: "d00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c", publication: "pending",
}

export const sourceId = "handoff-source"
export const userRef: DshHandoffRef = {input_id: "completed-input", seq: 1, role: "user"}
export const answerRef: DshHandoffRef = {input_id: "completed-input", seq: 2, role: "assistant"}
const target: components["schemas"]["DshReadTarget"] = {deployment_target_id: "bound-deployment", service_id: "fixture-service", cluster_id: "fixture-cluster", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"}
const resourceTarget: components["schemas"]["DshResourceTarget"] = {target_id: target.deployment_target_id, resource_type: "k8s.deployment@1", identity: {cluster_id: target.cluster_id, namespace: target.namespace, workload_kind: target.workload_kind, workload_name: target.workload_name}, environment: "test", service_id: target.service_id, team_id: "fixture-team", context: {team_name: "fixture 团队", service_name: "checkout", cluster_name: target.cluster_id}}
const resourceTypes = [{type_revision: "k8s.deployment@1", location: "cluster", identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server", category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name} / {environment}", list_fields: [], detail_fields: []}}]
const incident = (id: string, title: string): components["schemas"]["Incident"] => ({
  id, title, severity: "high", status: "active", lifecycle_state: "firing", binding_status: "bound", origin: "alert",
  cluster_id: target.cluster_id, cluster_name: "fixture 集群", environment: "test", namespace: target.namespace,
  alertname: "DeploymentUnavailable", workload_name: target.workload_name, service_name: "checkout", team_name: "fixture 团队", signal_count: 1,
  diagnosis_outcome: null, evidence_gate_status: null, evidence_revision: 0, resolved_at: null, reopened_at: null, created_at: 1, updated_at: 1,
})
const file: ChatAttachment = {id: "completed-file", session_id: sourceId, filename: "release.log", content_type: "text/plain", size: 40, sha256: "a".repeat(64), status: "ready", parse_state: "ready", extraction_sha256: "b".repeat(64), model_use_status: "included", rejection_code: null, message_id: null, input_id: userRef.input_id, created_at: 1, updated_at: 1}
const session = (id: string): ChatSession => ({id, engine: "dsh", title: id === sourceId ? "待转交的 dsh 对话" : "另一个 dsh 对话", created_at: 1, updated_at: 1, expires_at: null, message_count: 7, selected_scope: null, pinned: false, archived: false, title_manual: false,})

export function handoffScenario(api: FixtureApi) {
  const events: DshEvent[] = [
    {seq: 1, type: "input", time: "2026-10-29T00:00:00Z", display: {summary: "输入", text: "发布后错误率升高 <script>非可信输入</script>", input_id: "display-is-not-the-ref"}, handoff: userRef},
    {seq: 2, type: "answer", time: "2026-10-29T00:00:01Z", display: {summary: "回答", text: "请核对发布窗口与错误率。"}, handoff: answerRef},
    {seq: 3, type: "input", time: "2026-10-29T00:00:02Z", display: {summary: "未完成输入", text: "此输入结果 unknown", input_id: "incomplete-input"}},
    {seq: 4, type: "answer", time: "2026-10-29T00:00:03Z", display: {summary: "未完成回答", text: "此回答没有完成证明"}},
    {seq: 5, type: "status", time: "2026-10-29T00:00:04Z", display: {summary: "图片投递不完整，不可转交"}},
    {seq: 6, type: "tool_result", time: "2026-10-29T00:00:05Z", display: {summary: "工具投影不可转交"}},
  ]
  const more: DshEvent = {seq: 7, type: "answer", time: "2026-10-29T00:00:06Z", display: {summary: "另一已完成回合", text: "另一个已完成回答"}, handoff: {input_id: "another-completed-input", seq: 7, role: "assistant"}}
  const source: DshAnalysis = {chat_session_id: sourceId, engine: "dsh", resource_target: null, execution: "unknown", cursor: "native-history", profile_digest: "a".repeat(64), model_revision: "fixture-old-model", evidence_budget: null, incomplete_reason: null}
  let canManage = true
  let targetAvailable = true
  const handoffs: Array<Extract<components["schemas"]["ChatHandoffRequest"], {native_selection: unknown}>> = []
  const receipts = new Map<string, ChatHandoff>()
  const inputs: InvestigationAnalysisInput[] = []
  const investigations = new Map<string, InvestigationAnalysis>()
  const workbenches = new Map<string, components["schemas"]["WorkbenchResponse"]>()
  const humanEvents = new Map<string, components["schemas"]["InvestigationEvent"][]>()
  const respond = async (route: Parameters<Parameters<FixtureApi["handle"]>[0]>[0], body: object, status = 200) => {
    await route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "dsh-handoff-controlled-fixture", ...body})})
    return true
  }
  api.handle(async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    if (path === "/api/v1/actor" && request.method() === "GET") return respond(route, {actor: {id: "fixture-user", username: "fixture-sre", display_name: "fixture 用户", roles: ["sre"], capabilities: canManage ? ["manage_investigation", "view_incident"] : ["view_incident"], is_platform_administrator: false}})
    if (path === "/auth/csrf" && request.method() === "GET") return respond(route, {csrf_token: "fixture-csrf"})
    if (path === "/api/v1/resource-types") return respond(route, {resource_types: resourceTypes})
    if (path === "/api/v1/resources" && request.method() === "GET") return respond(route, {can_administer: false, clusters: [], services: [], resource_targets: [{...resourceTarget, availability: "available"}], resource_candidates: [{...resourceTarget, candidate_id: "unbound-deployment", target_id: null, team_id: null, service_id: null, context: {...resourceTarget.context, team_name: null, service_name: null}, binding_state: "unbound", availability: "unbound"}]})
    if (path === "/api/v1/incidents" && request.method() === "GET") return respond(route, {incidents: [incident("existing-dsh", "已有 dsh 事件"), incident("existing-legacy", "已有 legacy 事件")]})
    if (path === "/api/v1/model-provider/status" && request.method() === "GET") return respond(route, {model: {readiness: "not_ready", configuration: "absent", configuration_revision: null, verification: {state: "unverified", operation_id: null, revision: null, checked_at: null, reason_code: "not_configured"}, availability: {state: "unknown", observed_at: null, reason_code: "not_configured"}, runtime: {state: "unconfigured", active_model_revision: null, runtime_epoch: null}}})
    if (path === "/api/v1/chat/sessions" && request.method() === "GET") return respond(route, {chat_sessions: [session(sourceId), session("other-chat")]})
    const chat = path.match(/^\/api\/v1\/chat\/sessions\/([^/]+)(.*)$/)
    if (chat && request.method() === "GET") {
      const [, id, suffix] = chat
      if (!suffix) return respond(route, {chat_session: session(id)})
      if (suffix === "/attachments") return respond(route, {attachments: id === sourceId ? [file, {...file, id: "other-file", filename: "other-input.log", input_id: "other-input"}] : []})
      if (suffix === "/analysis") return respond(route, {analysis: {...source, chat_session_id: id}})
      if (suffix === "/analysis/history") return respond(route, {history: {chat_session_id: id, events: id === sourceId ? url.searchParams.has("after") ? [more] : events : [{...events[0], display: {summary: "另一个会话的输入", text: "另一个会话的已完成内容"}, handoff: {input_id: "other-chat-input", seq: 1, role: "user"}}], next_cursor: id === sourceId && !url.searchParams.has("after") ? "page-2" : null, has_more: id === sourceId && !url.searchParams.has("after")}})
    }
    if (path === `/api/v1/chat/sessions/${sourceId}/handoffs` && request.method() === "POST") {
      const body: components["schemas"]["ChatHandoffRequest"] = request.postDataJSON()
      expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
      expect(Object.keys(body).sort()).toEqual(["idempotency_key", "native_selection", "target"])
      if (!("native_selection" in body)) throw new Error("The dsh UI submitted a legacy request")
      expect(body.native_selection.length).toBeGreaterThan(0)
      expect(body.native_selection.length).toBeLessThanOrEqual(20)
      expect(new Set(body.native_selection.map((ref) => ref.seq)).size).toBe(body.native_selection.length)
      for (const ref of body.native_selection) expect([...events, more].some((event) => JSON.stringify(event.handoff) === JSON.stringify(ref))).toBe(true)
      handoffs.push(body)
      const previous = receipts.get(body.idempotency_key)
      if (previous) return respond(route, {handoff: {...previous, idempotent: true}})
      const incidentId = body.target.type === "existing_incident" ? body.target.incident_id : "new-user-incident"
      const investigationId = `${incidentId}-investigation`
      if (body.target.type === "user_created_incident") expect(body.target.scope).toEqual({cluster_id: target.cluster_id, deployment_target_id: target.deployment_target_id})
      const receipt: ChatHandoff = {id: `handoff-${receipts.size + 1}`, chat_session_id: sourceId, target_type: body.target.type, incident_id: incidentId, investigation_id: investigationId, selected_message_ids: [], selected_native_selection: body.native_selection, execution_policy: "human_input_only", created_at: 1, idempotent: false}
      receipts.set(body.idempotency_key, receipt)
      const legacy = incidentId === "existing-legacy"
      const created = body.target.type === "user_created_incident"
      investigations.set(investigationId, {investigation_id: investigationId, applicable: !legacy, engine: legacy ? "diagnosis" : "dsh", start_policy: legacy ? null : created ? "explicit" : "automatic_alert", execution: created ? "not_started" : "interrupted", cursor: created ? null : "existing-cursor", resource_target: legacy ? null : resourceTarget, latest_submission: null, allowed_actions: created ? ["confirm_query"] : [], error_code: null, result_projected: false, legacy_terminal: null})
      humanEvents.set(investigationId, body.native_selection.map((ref, index) => ({id: index + 1, investigation_id: investigationId, type: "human_input.assertion", actor_id: "fixture-user", payload: {content: [...events, more].find((event) => event.seq === ref.seq)!.display.text, source: "chat_handoff", input_id: ref.input_id, seq: ref.seq, role: ref.role, attachments: ref.role === "user" ? [{source_attachment_id: file.id, retained_reference_id: "retained-file", filename: file.filename, content_type: file.content_type, size: file.size, sha256: file.sha256}] : []}, created_at: 1})))
      workbenches.set(incidentId, {
        request_id: "fixture", incident: {...incident(incidentId, body.target.type === "user_created_incident" ? body.target.problem_summary : `目标 ${incidentId}`), origin: created ? "user" : "alert"},
        resource_context: {...target, cluster_name: "fixture 集群", environment: "test", runtime_status: "online", service_name: "checkout", team_id: "fixture-team", resource_binding_id: "fixture-binding", binding_revision: 1},
        alert_signals: [], investigation: {id: investigationId, sequence: 1, status: created ? "queued" : "running", model_revision: null, created_at: 1, updated_at: 1},
        evidence_steps: [], judgment: null, recommended_actions: [], change_requests: [], recovery_observation: null,
        responsibility: {status: "assigned", team_id: "fixture-team", team_name: "fixture 团队"}, actor_capabilities: ["manage_investigation"], snapshot_revision: "1", event_cursor: body.native_selection.length,
      })
      return respond(route, {handoff: receipt}, 201)
    }
    const workbench = path.match(/^\/api\/v1\/incidents\/([^/]+)\/workbench$/)
    if (workbench && request.method() === "GET" && workbenches.has(workbench[1])) return respond(route, workbenches.get(workbench[1])!)
    const investigation = path.match(/^\/api\/v1\/investigations\/([^/]+)\/(.*)$/)
    if (investigation && investigations.has(investigation[1])) {
      const [, id, suffix] = investigation
      const analysis = investigations.get(id)!
      if (suffix === "events" && request.method() === "GET") return respond(route, {events: humanEvents.get(id), next_cursor: humanEvents.get(id)!.length, has_more: false})
      if (suffix === "events/stream" && request.method() === "GET") { await route.fulfill({status: 200, contentType: "text/event-stream", body: "event: terminal\ndata: {}\n\n"}); return true }
      if (suffix === "analysis" && request.method() === "GET") return respond(route, {analysis: analysis.start_policy === "explicit" && !analysis.latest_submission && !targetAvailable ? {...analysis, resource_target: null, allowed_actions: [], error_code: "scope_changed"} : analysis})
      if (suffix === "analysis/inputs" && request.method() === "POST") {
        const body: InvestigationAnalysisInput = request.postDataJSON()
        expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
        expect(Object.keys(body).sort()).toEqual(["action", "content", "expected_cursor", "idempotency_key"])
        expect(body).toMatchObject({action: "confirm_query", expected_cursor: null})
        expect(analysis.start_policy).toBe("explicit")
        expect(targetAvailable).toBe(true)
        inputs.push(body)
        const submission = {...submissionMetadata, input_id: "explicit-analysis-input", investigation_id: id, action: body.action, admission: "submitted" as const, error_code: null}
        investigations.set(id, {...analysis, execution: "running", latest_submission: submission, allowed_actions: []})
        return respond(route, {submission}, 202)
      }
    }
    return false
  })
  return {
    handoffs, inputs, receipts,
    deployment: () => { source.resource_target = resourceTarget },
    revoke: () => { canManage = false },
    scopeAvailable: (value: boolean) => { targetAvailable = value },
    evidence: (info: TestInfo) => writeFile(info.outputPath("scenario.json"), JSON.stringify({controlledApiFixture: true, realBackend: false, modelVerified: false, handoffs, inputs, receipts: [...receipts.values()]}, null, 2) + "\n"),
  }
}

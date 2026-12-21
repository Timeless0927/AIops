import type { Route } from "@playwright/test"
import type { ChangeCenterDetail, ChangeCenterSummary, ChangeRequest, ChangeRequestInput } from "../src/changes/change-client"
import { expect } from "./dsh-changeplan-fixture"
import type { Incident, Workbench } from "../src/incidents/incident-client"
import type { ChangePlanFixtureApi } from "./dsh-changeplan-fixture"

export const incidentId = "changeplan-fixture-incident"
export const changeRequestId = "changeplan-fixture-request"
export const desiredOutcome = "恢复 checkout 的稳定容量"
export const question = "需要保持多少个副本？"

// Existing read contract only. Native planning fields await the supervisor's freeze.
export function changePlanReadScenario(api: ChangePlanFixtureApi, canManage = false) {
  const revision: NonNullable<ChangeRequest["active_revision"]> = {
    id: "read-revision-1", number: 1, status: "needs_input", question,
    plan: null, validation: null, created_at: 1, superseded_at: null,
  }
  const changeRequest: ChangeRequest = {
    id: changeRequestId, incident_id: incidentId, submitted_by: "fixture-user",
    desired_outcome: desiredOutcome, context: "保留的旧规划记录", status: "needs_input",
    planning: {engine: "diagnosis", execution: null, latest_submission: null, result_projected: null, error_code: "legacy_planning_read_only", allowed_actions: [], poll_after_ms: null},
    active_phase: {id: "read-phase-1", sequence: 1, status: "needs_input", created_at: 1, updated_at: 2},
    active_revision: revision, revisions: [revision],
    events: [{id: 1, type: "change_request.needs_input", actor_id: null, payload: {}, created_at: 2}],
    created_at: 1, updated_at: 2,
  }
  const incident: Incident = {
    id: incidentId, title: "Checkout 容量事件", severity: "high", status: "active",
    lifecycle_state: "firing", binding_status: "bound", origin: "alert",
    cluster_id: "fixture-cluster", cluster_name: "隔离 fixture 集群", environment: "test",
    namespace: "fixture-shop", alertname: "DeploymentUnavailable", workload_name: "checkout",
    service_name: "checkout", team_name: "fixture 团队", signal_count: 0,
    diagnosis_outcome: null, evidence_gate_status: null, evidence_revision: 0,
    resolved_at: null, reopened_at: null, created_at: 1, updated_at: 2,
  }
  const summary: ChangeCenterSummary = {
    id: changeRequestId, incident, desired_outcome: desiredOutcome, status: "needs_input",
    environment: "test", attention: "input", updated_at: 2,
  }
  const detail: ChangeCenterDetail = {
    incident, environment: "test", attention: "input", can_manage: canManage,
    evidence_references: ["fixture://evidence/retained"], change_request: changeRequest,
  }
  const workbench: Workbench = {
    request_id: "changeplan-controlled-fixture", incident,
    resource_context: {
      cluster_id: incident.cluster_id, cluster_name: incident.cluster_name, environment: "test",
      runtime_status: "online", namespace: incident.namespace, workload_kind: "Deployment",
      workload_name: "checkout", deployment_target_id: "fixture-deployment", service_id: "fixture-service",
      service_name: "checkout", team_id: "fixture-team", resource_binding_id: "fixture-binding", binding_revision: 1,
    },
    investigation: null, alert_signals: [], evidence_steps: [], judgment: null,
    recommended_actions: [], change_requests: [changeRequest], recovery_observation: null,
    responsibility: {status: "assigned", team_id: "fixture-team", team_name: "fixture 团队"},
    actor_capabilities: canManage ? ["view_incident", "manage_investigation"] : ["view_incident"], snapshot_revision: "1", event_cursor: 0,
  }
  let managed: ChangeRequest | null = null
  const posts: Array<{path: string; body: Record<string, unknown>}> = []
  const receipts = new Map<string, {request_id: string; change_request: ChangeRequest; submission: ChangeRequest["planning"]["latest_submission"]}>()
  const respond = async (route: Route, body: object, status = 200) => {
    await route.fulfill({status, contentType: "application/json", body: JSON.stringify({request_id: "changeplan-controlled-fixture", ...body})})
    return true
  }
  const attention = (request: ChangeRequest) => request.planning.allowed_actions.includes("input") ? "input" as const
    : request.planning.allowed_actions.includes("retry") ? "retry" as const : null
  const update = (planning: Partial<ChangeRequest["planning"]>, status?: ChangeRequest["status"]) => {
    if (!managed) throw new Error("Create a fixture request first")
    managed = {...managed, planning: {...managed.planning, ...planning}, ...(status ? {status, active_phase: {...managed.active_phase, status}} : {})}
  }
  api.handle(async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (request.method() === "GET") {
      if (path === "/api/v1/actor") return respond(route, {actor: {id: "fixture-user", username: "fixture-reader", display_name: "fixture 用户", roles: canManage ? ["sre"] : [], capabilities: workbench.actor_capabilities, is_platform_administrator: false}})
      if (path === "/auth/csrf") return respond(route, {csrf_token: "fixture-csrf"})
      if (path === "/api/v1/changes") {
        const summaries: ChangeCenterSummary[] = [{...summary, attention: null}]
        if (managed) summaries.push({...summary, id: managed.id, desired_outcome: managed.desired_outcome, status: managed.status, attention: attention(managed)})
        return respond(route, {change_requests: summaries, pending_count: summaries.filter((item) => item.attention !== null).length})
      }
      if (path === `/api/v1/changes/${changeRequestId}`) return respond(route, {...detail, attention: null})
      if (managed && path === `/api/v1/changes/${managed.id}`) return respond(route, {...detail, change_request: managed, attention: attention(managed)})
      if (path === `/api/v1/incidents/${incidentId}/workbench`) return respond(route, {...workbench, change_requests: [changeRequest, ...(managed ? [managed] : [])]})
    }
    if (request.method() === "POST") {
      const body = request.postDataJSON() as Record<string, unknown>
      const create = path === `/api/v1/incidents/${incidentId}/change-requests`
      const action = create ? "submit" : path.endsWith("/input") ? "input" : path.endsWith("/retry") ? "retry" : null
      if (!action) return false
      expect(canManage).toBe(true)
      expect(request.headers()["x-csrf-token"]).toBe("fixture-csrf")
      expect(typeof body.idempotency_key).toBe("string")
      posts.push({path, body})
      const previous = receipts.get(String(body.idempotency_key))
      if (previous) return respond(route, {...previous, change_request: managed})
      if (!create) {
        expect(managed?.planning.allowed_actions).toContain(action)
        if (action === "input") expect((body as ChangeRequestInput).expected_revision_id).toBe(managed?.active_revision?.id)
      }
      const submission: NonNullable<ChangeRequest["planning"]["latest_submission"]> = {
        input_id: `attempt-${receipts.size + 1}`, change_request_id: "created-request", action,
        admission: "submitted", model_revision: "fixture-model", error_code: null,
      }
      managed = {
        ...(managed ?? changeRequest), id: "created-request", desired_outcome: create ? String(body.desired_outcome) : managed!.desired_outcome,
        context: create ? String(body.context) : managed!.context,
        status: "planning", active_phase: {...changeRequest.active_phase, id: "created-phase", status: "planning"},
        active_revision: managed?.active_revision ?? null,
        planning: {engine: "dsh", execution: "running", latest_submission: submission, result_projected: false, error_code: null, allowed_actions: [], poll_after_ms: 1000},
      }
      const receipt = {request_id: "changeplan-controlled-fixture", change_request: managed, submission}
      receipts.set(String(body.idempotency_key), receipt)
      return respond(route, receipt, create ? 201 : 200)
    }
    return false
  })
  return {
    posts, receipts,
    current: () => managed,
    unknown: () => update({execution: "unknown", poll_after_ms: null, allowed_actions: [], error_code: "dispatch_uncertain"}),
    invalid: () => update({execution: "completed", result_projected: false, poll_after_ms: null, allowed_actions: ["retry"], error_code: "invalid_plan"}),
    needsInput: (id = "created-question-1") => {
      update({execution: "completed", result_projected: true, poll_after_ms: null, allowed_actions: ["input"], error_code: null}, "needs_input")
      const next = {...revision, id, number: managed!.revisions.length + 1}
      managed = {...managed!, active_revision: next, revisions: [...managed!.revisions, next]}
    },
    validating: () => {
      update({execution: "completed", result_projected: true, poll_after_ms: null, allowed_actions: [], error_code: null}, "validating")
      const next: NonNullable<ChangeRequest["active_revision"]> = {
        ...revision, id: "created-draft", number: 3, status: "validating", question: null,
        plan: {summary: "扩容 checkout 到 3 副本", changes: [{operation: "patch", target: {api_version: "apps/v1", kind: "Deployment", namespace: "fixture-shop", name: "checkout"}, payload: [{op: "replace", path: "/spec/replicas", value: 3}], post_checks: [{type: "json_pointer", path: "/spec/replicas", operator: "eq", value: 3}]}]},
        validation: {status: "pending", changes: []},
      }
      managed = {...managed!, active_revision: next, revisions: [...managed!.revisions, next]}
    },
  }
}

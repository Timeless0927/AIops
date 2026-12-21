import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter, Route, Routes } from "react-router"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it } from "vitest"
import { ApiError } from "@/api/transport"
import type { PolicyReadResponse } from "./remediation-policy-client"
import { RemediationPolicyPage, RemediationPolicyView } from "./remediation-policy-page"

const content: PolicyReadResponse["remediation_policy"]["revisions"][number]["content_json"] = {
  action: {tool_revision: "k8s_deployment_restart@1", arguments: {}},
  target_selector: {resource_type: "k8s.deployment@1", environment: "test", match: {
    cluster_id: "cluster-alpha", namespace: "payments", workload_kind: "Deployment", workload_name: null}},
  trigger: {alert_sources: [{source_id: "alert-alpha", auth_revision: 3}], alertnames: ["Unavailable"], service_ids: ["checkout"]},
  conditions: [{evidence: {tool_revision: "k8s_status@1", arguments: {}}, path: "data.ready_replicas", op: "lt", value: 2}],
  evidence_max_age_seconds: 60, limits: {per_resource: {max: 1, window_seconds: 1800}, per_policy: {max: 3, window_seconds: 3600}, failure_budget: 1},
  valid_from: "2026-11-02T00:00:00Z", expires_at: "2026-11-03T00:00:00Z",
}
const data: PolicyReadResponse = {
  request_id: "policy-read-1", automation: {execution_available: false, platform_limits: null, usage: null, reason: "automation_unavailable"},
  registered_actions: [{policy_id: "rp-1", revision: 1, tool_revision: "k8s_deployment_restart@1", constraints: {risk: "mutate", reversible: false, rollback: "none", post_check: "annotation_and_rollout"},
    action_display: {label: "旧版登记动作", description: "selected revision display", argument_fields: [], impact_template: "原文 {{target.name}}"}},
    {policy_id: "rp-1", revision: 2, tool_revision: "k8s_deployment_restart@1", constraints: {risk: "mutate", reversible: false, rollback: "none", post_check: "annotation_and_rollout"},
      action_display: {label: "当前登记动作", description: "another revision", argument_fields: [], impact_template: "another template"}}],
  remediation_policy: {id: "rp-1", created_by: "admin-1", created_at: "2026-11-01T00:00:00Z", state: "disabled", seq: 5, revision: 1,
    revisions: [{policy_id: "rp-1", revision: 1, content_json: content, content_hash: "a".repeat(64), created_by: "drafter-1", fresh_auth_ref: "draft-auth-1", reason: "original reason", created_at: "2026-11-01T00:00:00Z"}],
    events: [{policy_id: "rp-1", seq: 2, state: "draft", revision: 1, actor_type: "user", actor_id: "admin-1", fresh_auth_ref: "event-auth-1", reason: "reviewed", created_at: "2026-11-01T01:00:00Z"}],
    approvals: [{id: "approval-1", policy_id: "rp-1", revision: 1, content_hash: "a".repeat(64), approver_id: "past-approver", authority_ids_json: ["historical-authority"], fresh_auth_ref: "approve-auth-1", reason: "review frozen policy", idempotency_key: "approval-key", approved_at: "2026-11-01T02:00:00Z", valid_from: content.valid_from, expires_at: content.expires_at, revoked_at: "2026-11-02T02:00:00Z", revoked_by: "revoker-2", revoke_reason: "withdrawn"}]},
}
const render = (props: Parameters<typeof RemediationPolicyView>[0]) => renderToStaticMarkup(<MemoryRouter><RemediationPolicyView {...props} /></MemoryRouter>)

describe("Remediation Policy view", () => {
  it("reads the exact revision and all policy, event and approval facts without granting authority", () => {
    const html = render({data, policyId: "rp-1", revision: 1})
    for (const text of ["旧版登记动作", "cluster-alpha", "payments", "该 namespace 内 Deployment", "alert-alpha", "auth_revision", "data.ready_replicas", "per_policy", "original reason", "past-approver", "historical-authority", "revoker-2", "withdrawn", "draft-auth-1", "自动执行关闭", "mutate", "annotation_and_rollout", "平台硬限", "实际用量", "未提供"]) expect(html).toContain(text)
    expect(html).toContain("以下生命周期与 seq 是当前值，不是该 revision 当时的状态")
    expect(html).toContain("当前生命周期：已停用")
    expect(html).toContain("原文 {{target.name}}")
    expect(html).not.toContain("当前登记动作")
    expect(html).not.toContain("action_hash")
    expect(html).not.toContain("<button")
    expect(html).not.toContain("当前可批准")
  })

  it("lists only the returned policies and links to the current revision", () => {
    const html = render({data: {request_id: "list", automation: data.automation, registered_actions: [], remediation_policies: [data.remediation_policy]}})
    expect(html).toContain('href="/governance/remediation-policies/rp-1"')
    expect(html).toContain("当前 revision")
    expect(html).toContain(content.expires_at)
    expect(render({data: {request_id: "empty", automation: data.automation, registered_actions: [], remediation_policies: []}})).toContain("暂无可见修复策略")
  })

  it("keeps missing display and null budgets unavailable instead of fabricating zero or risk", () => {
    const html = render({data: {...data, registered_actions: []}, policyId: "rp-1"})
    expect(html).toContain("风险 / 可逆性 / 回滚（结构化资料）")
    expect(html).toContain("未提供")
    expect(html).not.toContain("当前登记动作")
    expect(html).not.toContain("平台硬限</dt><dd><span class=\"min-w-0 whitespace-pre-wrap break-all\">0")
  })

  it("escapes long untrusted display text and preserves the complete record", () => {
    const label = "<script>alert('untrusted')</script>" + "长".repeat(500)
    const html = render({data: {...data, registered_actions: [{...data.registered_actions[0], action_display: {...data.registered_actions[0].action_display, label}}]}, policyId: "rp-1"})
    expect(html).toContain("&lt;script&gt;")
    expect(html).not.toContain("<script>")
    expect(html).toContain("长".repeat(500))
    expect(html).toContain("展开完整策略内容")
    expect(html).toContain("whitespace-pre-wrap break-all")
  })

  it("separates loading and identified errors from empty success or old data", () => {
    expect(render({loading: true})).toContain('role="status"')
    for (const status of [401, 403, 404, 500]) {
      const html = render({data, policyId: "rp-1", error: new ApiError(status, "denied", "failure", `request-${status}`)})
      expect(html).toContain(`request-${status}`)
      expect(html).toContain('role="alert"')
      expect(html).not.toContain("original reason")
      expect(html).not.toContain("暂无可见修复策略")
    }
  })
})


describe("Remediation Policy actor-bound query", () => {
  it("isolates list, current and historical cache by actor and successful identity check", () => {
    for (const [path, policyId, revision] of [
      ["/governance/remediation-policies", null, null],
      ["/governance/remediation-policies/rp-1", "rp-1", null],
      ["/governance/remediation-policies/rp-1?revision=1", "rp-1", 1],
    ] as const) {
      const client = new QueryClient({defaultOptions: {queries: {staleTime: Infinity}}})
      client.setQueryData(["remediation-policies", "reader-A", 100, policyId, revision], policyId ? data : {
        request_id: "list", automation: data.automation, registered_actions: [], remediation_policies: [data.remediation_policy],
      })
      const page = (actorId: string, actorUpdatedAt: number, actorValidating = false) => renderToStaticMarkup(
        <QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><Routes>
          <Route path="/governance/remediation-policies/:policyId?" element={
            <RemediationPolicyPage actorId={actorId} actorUpdatedAt={actorUpdatedAt} actorValidating={actorValidating} />
          } />
        </Routes></MemoryRouter></QueryClientProvider>,
      )
      expect(page("reader-A", 100)).toContain("rp-1")
      for (const html of [page("reader-A", 100, true), page("reader-B", 101), page("reader-A", 102)]) {
        expect(html).toContain("正在读取修复策略")
        expect(html).not.toContain("original reason")
        expect(html).not.toContain('href="/governance/remediation-policies/rp-1"')
      }
      client.clear()
    }
  })
})

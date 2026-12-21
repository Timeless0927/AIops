import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { MemoryRouter, Route, Routes } from "react-router"

import type { ToolFactsState } from "@/resources/tool-facts"
import type { AcceptedFact } from "@/resources/fact-display"
import type { InvestigationEvent, Workbench } from "@/incidents/incident-client"
import { EvidenceStepsSection, InvestigationEventAccordion, WorkbenchPrototypePage } from "@/prototype/workbench-page"

const step: Workbench["evidence_steps"][number] = {
  id: "step-1", sequence: 1, purpose: "读取 Deployment 状态", source: "k8s",
  scope: {cluster_id: "prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"},
  state: "running", result: null, impact: "尚不能判断副本是否正常", evidence_references: [], missing_guidance: "取证在途，尚无观测",
  observed_at: null, expires_at: null, attempt_started_at: 1730000000, attempt_finished_at: null,
}

it("keeps manual outcome confirmation available alongside an active Investigation without management authority", () => {
  const workbench: Workbench = {request_id: "fixture", snapshot_revision: "2", event_cursor: 0,
    incident: {id: "user-case", title: "用户报告", severity: "medium", status: "active", origin: "user", signal_count: 0, revision: 2,
      lifecycle_state: "firing", binding_status: "bound", cluster_id: "cluster", cluster_name: "Cluster", environment: "test", namespace: "shop",
      alertname: "", workload_name: "checkout", service_name: "Checkout", team_name: "Shop", diagnosis_outcome: null, evidence_gate_status: null,
      evidence_revision: 0, resolved_at: null, reopened_at: null, created_at: 1000, updated_at: 1000, manual_resolution_id: null, resolution_revision: null},
    resource_context: {cluster_id: "cluster", cluster_name: "Cluster", environment: "test", runtime_status: "online", namespace: "shop",
      workload_kind: "Deployment", workload_name: "checkout", deployment_target_id: "target", service_id: "service", service_name: "Checkout",
      team_id: "team", resource_binding_id: "binding", binding_revision: 1},
    alert_signals: [], evidence_steps: [step], investigation: {id: "active", status: "running", sequence: 1, model_revision: null, created_at: 1000, updated_at: 1000},
    actor_capabilities: [], judgment: null, recommended_actions: [], change_requests: [], recovery_observation: null,
    responsibility: {status: "assigned", team_id: "team", team_name: "Shop"}}
  const client = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: Infinity, gcTime: Infinity}}})
  client.setQueryData(["incidents", "user-case", "workbench"], workbench)
  const markup = renderToStaticMarkup(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/incidents/user-case"]}>
    <Routes><Route path="/incidents/:incidentId" element={<WorkbenchPrototypePage />} /></Routes>
  </MemoryRouter></QueryClientProvider>)
  expect(markup).toContain("人工确认解决")
  expect(markup).toContain("调查中")
  expect(markup).toContain("不会终止在途调查或启动 Kubernetes 变更")
  expect(markup).not.toContain("调查控制")
  client.clear()
})

describe("Evidence Steps", () => {
  it.each(["running", "failed", "skipped"] as const)("shows %s without inventing an observation or TTL", (state) => {
    const reason = state === "running" ? "取证在途，尚无观测" : state === "failed" ? "读取被拒绝" : "能力未执行"
    const markup = renderToStaticMarkup(<EvidenceStepsSection steps={[{...step, state, missing_guidance: reason,
      attempt_finished_at: state === "running" ? null : 1730000001}]} />)
    expect(markup).toContain("尚无观测，未获取证据")
    expect(markup).toContain(reason)
    for (const invented of ["1970", "TTL", "已取得"]) expect(markup).not.toContain(invented)
  })

  it("keeps a historical observed Step readable without inventing a new attempt", () => {
    const markup = renderToStaticMarkup(<EvidenceStepsSection steps={[{...step, state: "succeeded", result: "副本正常",
      missing_guidance: null, evidence_references: ["fact-original"], observed_at: 1730000000, expires_at: 1730000300,
      attempt_started_at: null, attempt_finished_at: null}]} />)
    for (const text of ["副本正常", "fact-original", "已取得"]) expect(markup).toContain(text)
    expect(markup).not.toContain("尚无观测")
  })
})

describe("InvestigationEventAccordion", () => {
  it.each([
    ["completed", "模型已完成"], ["failed", "模型已失败"], ["interrupted", "模型已中断"],
  ])("shows a confirmed old %s event as unpublished without inventing a business result", (execution, label) => {
    const event: InvestigationEvent = {id: 9, investigation_id: "investigation-1", type: "diagnosis.execution", actor_id: null,
      payload: {engine: "dsh", execution, publication: "withheld_legacy_cutover", terminal_reconciled: true}, created_at: 1730000000}
    const markup = renderToStaticMarkup(<InvestigationEventAccordion events={[event]} canManage={false} />)
    expect(markup).toContain(`${label}，旧格式业务结果未发布`)
    expect(markup).not.toContain("无法确认操作结果")
  })

  it("shows an automatic analysis failure without exposing its internal actor or error code", () => {
    const event: InvestigationEvent = {
      id: 8,
      investigation_id: "investigation-1",
      type: "diagnosis.execution",
      actor_id: "alert_automation",
      payload: {engine: "dsh", error_code: "dispatch_uncertain"},
      created_at: 1,
    }
    const markup = renderToStaticMarkup(<InvestigationEventAccordion events={[event]} canManage={false} />)
    expect(markup).toContain("分析状态")
    expect(markup).toContain("提交结果尚不确定")
    expect(markup).toContain("告警自动分析")
    expect(markup).not.toContain("alert_automation")
    expect(markup).not.toContain("dispatch_uncertain")
  })

  it("keeps Handoff Human Input details collapsed while exposing retained material metadata", () => {
    const event: InvestigationEvent = {
      id: 7,
      investigation_id: "investigation-1",
      type: "human_input.assertion",
      actor_id: "user-1",
      payload: {
        content: "发布后错误率升高",
        source: "chat_handoff",
        content_sha256: "a".repeat(64),
        attachments: [{
          source_attachment_id: "attachment-1",
          retained_reference_id: "handoff:handoff-1:attachment:attachment-1",
          filename: "incident.log",
          content_type: "text/plain",
          size: 42,
          sha256: "b".repeat(64),
        }],
      },
      created_at: 1,
    }

    const markup = renderToStaticMarkup(<InvestigationEventAccordion events={[event]} canManage />)

    for (const expected of [
      "调查事件详情", "人工输入", "发布后错误率升高", "AI 对话 Handoff",
      "内容 SHA-256", "保留附件", "incident.log", "修正此输入", "撤回此输入",
    ]) expect(markup).toContain(expected)
    expect(markup).toContain('aria-expanded="false"')
    expect(markup).not.toContain('aria-expanded="true"')
  })
})


describe("Evidence Steps accepted payload display", () => {
  it("shows the retained payload and exact input context in its result cell", () => {
    const fact: AcceptedFact = {tool_revision: "pods@3", fact: {fact_id: "accepted", tool_revision: "pods@3", target_id: "frozen-target", resource_type: "k8s.deployment@1", binding_fingerprint: "frozen", source: {provider_kind: "builtin", ref: "pods@3"}, observed_at: "2026-11-05T01:00:00Z", gaps: [], data: {}}, display: {title: "Accepted pods", sections: []}}
    const state: ToolFactsState = {facts: [fact], contexts: [{input_operation_id: "exact-input", references: [{fact_id: "accepted", origin_input_id: "exact-input", observed_at: fact.fact.observed_at, relation: "same_input"}]}], error: false, loading: false, hasMore: false, loadMore() {}, refresh() {}}
    const markup = renderToStaticMarkup(<EvidenceStepsSection steps={[{...step, state: "succeeded", evidence_references: ["accepted"]}]} facts={[fact]} factState={state} />)
    for (const text of ["Accepted pods", "pods@3", "frozen-target", "原采集输入：exact-input", "本轮采集"]) expect(markup).toContain(text)
    expect(markup).toContain("尚无观测，未获取证据")
  })
  it("keeps each Step's purpose, exact-input references and single fact projection together", () => {
    const facts: AcceptedFact[] = ["first", "second"].map((id) => ({tool_revision: "pods@3", fact: {fact_id: id, tool_revision: "pods@3", target_id: "frozen-target", resource_type: "k8s.deployment@1", binding_fingerprint: "frozen", source: {provider_kind: "builtin", ref: "pods@3"}, observed_at: "2026-11-05T01:00:00Z", gaps: [], data: {}}, display: {title: `Accepted ${id}`, sections: []}}))
    const state: ToolFactsState = {facts, contexts: [{input_operation_id: "exact-input", references: facts.map(({fact}) => ({fact_id: fact.fact_id, origin_input_id: "exact-input", observed_at: fact.observed_at, relation: "same_input"}))}], error: false, loading: false, hasMore: false, loadMore() {}, refresh() {}}
    const markup = renderToStaticMarkup(<EvidenceStepsSection steps={facts.map(({fact}) => ({...step, id: fact.fact_id, purpose: `Read ${fact.fact_id}`, evidence_references: [fact.fact_id, fact.fact_id]}))} facts={facts} factState={state} />)
    const rows = [...markup.matchAll(/<tr[^>]*>(.*?)<\/tr>/g)].map((match) => match[1])
    for (const id of ["first", "second"]) {
      const row = rows.find((value) => value.includes(`Read ${id}`))!
      expect(row).toContain(`Accepted ${id}`)
      expect(row).toContain("原采集输入：exact-input")
      expect(row).not.toContain(`Accepted ${id === "first" ? "second" : "first"}`)
      expect(markup.match(new RegExp(`aria-label="工具事实 ${id}"`, "g"))).toHaveLength(1)
    }
  })
  it("preserves prefetch/preflight summary without inventing payload", () => {
    const markup = renderToStaticMarkup(<EvidenceStepsSection steps={[{...step, state: "succeeded", result: "原预取摘要", observed_at: 1730000000, expires_at: 1730000300, evidence_references: ["prefetch", "preflight"]}]} />)
    for (const text of ["原预取摘要", "prefetch", "preflight", "未获取展示数据"]) expect(markup).toContain(text)
    expect(markup).not.toContain("工具 revision")
    expect(markup).not.toContain("1970")
  })
})

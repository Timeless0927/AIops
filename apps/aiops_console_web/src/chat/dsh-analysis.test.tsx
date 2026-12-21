import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { renderToStaticMarkup as renderMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import { ApiError } from "@/api/transport"
import { handoffResourceScope } from "@/chat/chat-handoff"
import { DshAnalysisView } from "@/chat/dsh-analysis"
import type { DshAnalysis, DshModelStatus } from "@/chat/dsh-client"
import type { DshController } from "@/chat/dsh-controller"

const renderToStaticMarkup = (element: React.ReactNode) => renderMarkup(<QueryClientProvider client={new QueryClient()}>{element}</QueryClientProvider>)

const resourceTypes = [{type_revision: "k8s.deployment@1", location: "cluster" as const, identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server" as const, category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name}", list_fields: [], detail_fields: []}}]

const analysis: DshAnalysis = {
  chat_session_id: "chat-dsh", engine: "dsh", execution: "completed", cursor: "opaque-cursor", profile_digest: "a".repeat(64),
  model_revision: "model:previous",
  evidence_budget: null, incomplete_reason: null,
  resource_target: {target_id: "target-checkout", resource_type: "k8s.deployment@1", service_id: "service-checkout", team_id: "team-1", environment: "prod", identity: {cluster_id: "cluster-prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout-api"}, context: {team_name: "Payments", service_name: "Checkout", cluster_name: "cluster-prod"}},
  result: {text: "<script>alert('unsafe')</script>\n原生分析建议", fact_refs: ["fact-1"], fact_context: {
    input_operation_id: "current-input", references: [{fact_id: "fact-1", origin_input_id: "original-input",
      observed_at: "2026-10-26T00:00:00Z", relation: "historical"}],
  }},
}
const model: DshModelStatus = {readiness: "ready", configuration: "present", configuration_revision: "model:current", verification: {operation_id: "verify", state: "verified", revision: "model:current", checked_at: 1, reason_code: null}, availability: {state: "available", observed_at: 1, reason_code: null}, runtime: {state: "ready", active_model_revision: "model:current", runtime_epoch: "epoch"}}

function controller(overrides: Partial<DshController> = {}): DshController {
  return {
    analysis, loading: false, refreshing: false, busy: false, canStart: false, canContinue: true, canMessage: false,
    error: null, inputError: null, receipt: null, pollingPaused: false,
    model: {status: model, ready: true, loading: false, error: null},
    history: {events: [{seq: 0, type: "input", time: "2026-10-26T00:00:00Z", display: {summary: "首次输入", text: "<img src=x onerror=alert(1)>", fact_refs: ["fact-1"]}, fact_context: {
      input_operation_id: null, references: [{fact_id: "fact-1", origin_input_id: null, observed_at: null, relation: "unknown"}],
    }}], loading: false, fetching: false, error: null, hasMore: true, canLoadMore: true},
    trace: {open: true, eventSeq: 0, loading: false, error: null, data: {chat_session_id: "chat-dsh", has_more: true, nodes: [{seq: 0, parent_seq: null, kind: "input", summary: "原生输入关联"}]}},
    actions: {refresh: async () => undefined, submit: async () => undefined, loadMore: () => undefined, showTrace: () => undefined, closeTrace: () => undefined},
    ...overrides,
  }
}

describe("dsh analysis view", () => {
  it("shows original input and observation time while distinguishing reused and unknown history", () => {
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller()} resources={[]} resourceTypes={resourceTypes} />)
    for (const value of ["历史复用", "original-input", "2026-10-26T00:00:00Z", "引用归属未知", "未留存"]) expect(markup).toContain(value)
    expect(markup).not.toContain("本轮采集")
  })
  it("shows the Gateway-frozen target without requiring a current catalog selection and escapes all native text", () => {
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller()} resources={[]} resourceTypes={resourceTypes} />)
    for (const text of ["已冻结读取目标", "cluster-prod / shop / Deployment / checkout-api", "不读取配置、环境变量或 Secret", "分析建议不会自动执行修改", "原生分析建议", "原生输入关联", "并非完整记录", "轨迹有省略", "继续诊断（不重新取数）", "再次读取此 Deployment 状态并继续"]) expect(markup).toContain(text)
    expect(markup).toContain("&lt;script&gt;")
    expect(markup).toContain("&lt;img")
    expect(markup).not.toContain("<script>")
    expect(markup).not.toContain("<img")
    expect(markup).not.toContain('aria-label="诊断 Deployment"')
    expect(markup).not.toContain("选择附件")
    expect(markup).not.toContain("转交事件调查")
  })

  it("renders an empty native session without claiming history or starting execution", () => {
    const empty = controller({analysis: {...analysis, resource_target: null, cursor: null, profile_digest: null, model_revision: null, result: undefined, execution: "not_started"}, canStart: true, canContinue: false, history: {events: [], loading: false, fetching: false, error: null, hasMore: false, canLoadMore: false}, trace: {open: false, eventSeq: undefined, data: null, loading: false, error: null}})
    const markup = renderToStaticMarkup(<DshAnalysisView controller={empty} resources={[]} resourceTypes={resourceTypes} />)
    expect(markup).toContain("尚未开始")
    expect(markup).toContain("当前没有可选择的真实资源目标")
    expect(markup).toContain("尚无可展示事件")
    expect(markup).not.toContain("原生分析建议")
    expect(markup).toContain("最近实际接受输入的模型版本：尚未接受输入")
    expect(markup).toMatch(/disabled=""[^>]*>开始资源分析/)
  })

  it("keeps authorized history visible after a new read fails while unknown state prevents inputs", () => {
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller({analysis: {...analysis, execution: "unknown"}, canContinue: false, inputError: new ApiError(409, "cluster_not_ready", "offline")})} resources={[]} resourceTypes={resourceTypes} />)
    expect(markup).toContain("Connector 尚未验证或已离线")
    expect(markup).toContain("首次输入")
    expect(markup).toContain("原生分析建议")
    expect(markup).toContain("已禁止新输入")
    expect(markup).toMatch(/disabled=""[^>]*>继续诊断（不重新取数）/)
  })

  it("distinguishes current active revision, the last accepted input and old nullable receipts", () => {
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller({receipt: {input_id: "old-input", chat_session_id: "chat-dsh", model_revision: null, action: "continue", admission: "submitted"}})} resources={[]} resourceTypes={resourceTypes} />)
    expect(markup).toContain("当前配置版本：model:current")
    expect(markup).toContain("dsh 当前激活版本：model:current")
    expect(markup).toContain("最近实际接受输入的模型版本：model:previous")
    expect(markup).toContain("该提交实际接受的模型版本：未记录；不以当前配置补填")
    const old = renderToStaticMarkup(<DshAnalysisView controller={controller({analysis: {...analysis, model_revision: null}})} resources={[]} resourceTypes={resourceTypes} />)
    expect(old).toContain("最近实际接受输入的模型版本：未记录；不以当前配置补填")
  })

  it("shows safe model failures while preserving native history and traces", () => {
    const unavailable = {...model, readiness: "not_ready" as const, verification: {...model.verification, reason_code: "authentication_failed"}, runtime: {...model.runtime, state: "unavailable" as const, active_model_revision: null}}
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller({canContinue: false, model: {status: unavailable, ready: false, loading: false, error: new ApiError(503, "owner_unavailable", "secret-upstream")}})} resources={[]} resourceTypes={resourceTypes} />)
    for (const text of ["dsh 模型：不可用", "模型凭据验证失败", "已有历史与轨迹仍可查看", "首次输入", "原生输入关联", "原生分析建议"]) expect(markup).toContain(text)
    expect(markup).not.toContain("secret-upstream")
    expect(markup).not.toContain("authentication_failed")
    expect(markup).toMatch(/disabled=""[^>]*>继续诊断（不重新取数）/)
  })
  it("shows a provider frozen target without enabling a K8s query or handoff scope", () => {
    const resource = {...analysis.resource_target!, resource_type: "network.device@1", identity: {device: "edge-17"}}
    const html = renderToStaticMarkup(<DshAnalysisView controller={controller({analysis: {...analysis, resource_target: resource}})} resources={[]} />)
    expect(html).toContain("edge-17")
    expect(html).toContain("继续诊断（不重新取数）")
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>再次读取此 Deployment 状态并继续/)
    expect(handoffResourceScope({...resource, availability: "unknown"})).toBeNull()
    expect(handoffResourceScope({...analysis.resource_target!, availability: "available"})).toEqual({cluster_id: "cluster-prod", deployment_target_id: "target-checkout"})
  })

  it("keeps history-only facts readable without manufacturing a context", () => {
    const value = controller({analysis: {...analysis, result: undefined}, history: {events: [{seq: 1, type: "answer", time: "2026-11-05T01:00:00Z", display: {summary: "old", fact_refs: ["unavailable"]}}], loading: false, fetching: false, error: null, hasMore: false, canLoadMore: false}})
    const markup = renderToStaticMarkup(<DshAnalysisView controller={value} resources={[]} />)
    expect(markup).toContain("unavailable · 未获取展示数据")
    expect(markup).toContain("刷新展示数据")
    expect(markup).not.toContain("本轮采集")
  })
  it("marks missing payload without recovering facts from model text", () => {
    const markup = renderToStaticMarkup(<DshAnalysisView controller={controller()} resources={[]} />)
    expect(markup).toContain("未获取展示数据")
    expect(markup).not.toContain("工具 revision")
  })

})

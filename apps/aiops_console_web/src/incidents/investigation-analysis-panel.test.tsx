import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"

import { ApiError } from "@/api/transport"
import type { InvestigationAnalysis } from "./investigation-analysis-client"
import { InvestigationAnalysisPanel, analysisActionAvailability, investigationAnalysisError } from "./investigation-analysis-panel"

const base: InvestigationAnalysis = {
  investigation_id: "investigation-1", applicable: true, engine: "dsh", start_policy: "automatic_alert", execution: "completed", cursor: "private-cursor",
  resource_target: {target_id: "target-private", resource_type: "k8s.deployment@1", service_id: "service-private", team_id: "team-1", environment: "prod", identity: {cluster_id: "prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"}, context: {team_name: "Payments", service_name: "Checkout", cluster_name: "prod"}},
  latest_submission: {input_id: "private-input-id", investigation_id: "investigation-1", action: "start", admission: "submitted", error_code: null,
    expected_result_schema: "investigation.v1", evidence_generation: "gateway_attempt_v1", producer_digest: "a".repeat(64), publication: "published"},
  allowed_actions: ["continue", "confirm_query"], error_code: null, result_projected: true,
  legacy_terminal: null,
}

const legacy: NonNullable<InvestigationAnalysis["legacy_terminal"]> = {
  input_id: "private-input-id", execution: "completed", publication: "withheld_legacy_cutover", reason: "legacy_result_withheld",
  proof_digest: "b".repeat(64), result_text: "旧模型原文\n<script>alert(1)</script>", text_unavailable_reason: null,
}

function render(analysis = base, inputError: unknown = null) {
  const onSubmit = vi.fn().mockResolvedValue(undefined)
  const markup = renderToStaticMarkup(<InvestigationAnalysisPanel analysis={analysis} inputError={inputError} submitting={false} refreshing={false} pollingPaused={false} onRefresh={vi.fn()} onSubmit={onSubmit} />)
  expect(onSubmit).not.toHaveBeenCalled()
  return markup
}

describe("Investigation analysis view", () => {
  it.each([
    ["completed", "模型已完成"], ["failed", "模型已失败"], ["interrupted", "模型已中断"], ["not_dispatched", "旧输入未执行"],
  ] as const)("shows the exact old %s disposition as read-only instead of waiting for publication", (execution, label) => {
    const analysis: InvestigationAnalysis = {...base, result_projected: false, allowed_actions: [],
      legacy_terminal: {...legacy, execution}, latest_submission: {...base.latest_submission!, evidence_generation: "legacy_cutover",
        producer_digest: null, publication: "withheld_legacy_cutover"}}
    const markup = render(analysis)
    for (const text of [label, "业务结果未发布", "旧输入原文（只读）", "刷新分析状态", "旧输入不能继续"]) expect(markup).toContain(text)
    expect(markup).toContain("旧模型原文\n&lt;script&gt;alert(1)&lt;/script&gt;")
    for (const text of ["等待分析结果发布", "<script>", "<form", "继续分析（不重新查询）", "private-input-id", legacy.proof_digest!]) expect(markup).not.toContain(text)
    expect(analysisActionAvailability(analysis)).toEqual({canContinue: false, canConfirmQuery: false})
  })

  it.each([
    ["terminal_unproven", "终态尚未确认"], ["runtime_unavailable", "原文当前不可读取"],
    ["terminal_changed", "当前执行记录与已确认终态不一致"], ["text_digest_changed", "当前原文与已确认记录不一致"],
    ["text_unavailable", "原文可能为空、超出展示限制或不可用"], ["future_reason", "原文当前不可展示"],
  ])("explains unavailable legacy text for %s without inventing a result", (reason, text) => {
    const markup = render({...base, result_projected: false, allowed_actions: [],
      legacy_terminal: {...legacy, result_text: null, text_unavailable_reason: reason}})
    expect(markup).toContain(text)
    expect(markup).not.toContain("<pre")
    expect(markup).not.toContain(reason)
    expect(markup).not.toContain("等待分析结果发布")
  })

  it("keeps unproven old inputs unknown and blocked and preserves rejected history errors", () => {
    const unknown = render({...base, execution: "unknown", result_projected: false, allowed_actions: [],
      legacy_terminal: {...legacy, execution: "unknown", reason: "format_unproven", proof_digest: null, result_text: null, text_unavailable_reason: "terminal_unproven"}})
    for (const text of ["旧输入执行结果不明", "无法从保留材料确认旧输入格式", "终态尚未确认时不能开始新一轮调查"]) expect(unknown).toContain(text)
    expect(unknown).not.toContain("<form")
    const rejected = render({...base, result_projected: false, error_code: "invalid_output", allowed_actions: [],
      legacy_terminal: {...legacy, publication: "rejected_history"}})
    expect(rejected).toContain("未发布新的判断或建议")
    expect(rejected).toContain("模型已完成，旧格式业务结果未发布")
  })

  it("waits for the first explicit query and never submits while rendering a new user incident", () => {
    const waiting: InvestigationAnalysis = {...base, start_policy: "explicit", execution: "not_started", cursor: null, latest_submission: null, allowed_actions: ["confirm_query"], result_projected: false}
    const markup = render(waiting)
    expect(analysisActionAvailability(waiting)).toEqual({canContinue: false, canConfirmQuery: true})
    for (const text of ["等待显式分析", "查询资源并开始分析", "Human Input", "附件保留不等于自动送入模型"]) expect(markup).toContain(text)
    expect(markup).not.toContain("首次分析由已认证告警触发")
    expect(markup).not.toContain("等待首次自动分析")
  })
  it("keeps explicit waiting and failed states distinct from alert automation after scope access changes", () => {
    const waiting = render({...base, start_policy: "explicit", execution: "not_started", latest_submission: null, cursor: null, allowed_actions: [], error_code: "scope_changed", result_projected: false})
    for (const text of ["事件分析", "等待显式分析", "资源绑定已变化"]) expect(waiting).toContain(text)
    expect(waiting).not.toContain("首次自动分析")
    expect(waiting).toMatch(/<button[^>]*disabled=""[^>]*>查询资源并开始分析/)
    const failed = render({...base, start_policy: "explicit", execution: "failed", error_code: "human_input_context_too_large", allowed_actions: [], result_projected: false})
    expect(failed).toContain("事件分析")
    expect(failed).toContain("系统不会截断或静默遗漏")
    expect(failed).not.toContain("告警分析")
    const rejected = render({...base, start_policy: "explicit", execution: "not_started", latest_submission: {...base.latest_submission!, admission: "rejected"}, allowed_actions: [], result_projected: false})
    expect(rejected).toContain("事件分析")
    expect(rejected).not.toContain("首次分析由已认证告警触发")
  })
  it("distinguishes the first automatic analysis from user inputs and a published result", () => {
    const waiting = render({...base, execution: "not_started", cursor: null, latest_submission: null, allowed_actions: [], result_projected: false})
    expect(waiting).toContain("等待首次自动分析")
    expect(waiting).toContain("页面加载或刷新只读取状态")
    const running = render({...base, execution: "running", allowed_actions: [], result_projected: false})
    expect(running).toContain("首次自动分析中")
    expect(running).toContain("已接受不代表分析已完成")
    expect(running).toContain("下方保留的判断、证据与事件属于已有记录")
    const completed = render()
    expect(completed).toContain("分析结果已更新")
    expect(completed).not.toContain("等待分析结果")
    for (const internal of ["private-cursor", "private-input-id", "allowed_actions"]) expect(completed).not.toContain(internal)
  })

  it("keeps interrupted and unknown records readable while uncertainty prevents all inputs", () => {
    expect(render({...base, execution: "interrupted", result_projected: false})).toContain("分析中断")
    for (const analysis of [
      {...base, execution: "unknown" as const, result_projected: false},
      {...base, latest_submission: {...base.latest_submission!, admission: "reserved" as const}},
      {...base, latest_submission: {...base.latest_submission!, admission: "uncertain" as const}},
    ]) {
      const markup = render(analysis)
      expect(markup).toContain("刷新分析状态")
      expect(markup).not.toContain("继续分析（不重新查询）")
      expect(markup).not.toContain(">重新查询 Deployment 状态<")
      expect(analysisActionAvailability(analysis)).toEqual({canContinue: false, canConfirmQuery: false})
    }
  })

  it("uses each server capability and permits only an explicit query to recover a failed first start", () => {
    expect(analysisActionAvailability({...base, allowed_actions: []})).toEqual({canContinue: false, canConfirmQuery: false})
    expect(analysisActionAvailability({...base, allowed_actions: ["continue"]})).toEqual({canContinue: true, canConfirmQuery: false})
    const failedStart: InvestigationAnalysis = {...base, execution: "not_started", cursor: null, error_code: "runtime_busy", result_projected: false, allowed_actions: ["confirm_query"], latest_submission: {...base.latest_submission!, admission: "rejected"}}
    expect(analysisActionAvailability(failedStart)).toEqual({canContinue: false, canConfirmQuery: true})
    const markup = render(failedStart)
    expect(markup).toContain("首次自动分析未开始")
    expect(markup).toContain("分析服务正忙，本次操作未启动")
    expect(markup).not.toContain("runtime_busy")
  })

  it("translates failures safely and escapes text without exposing internal errors", () => {
    const invalid = render({...base, execution: "failed", error_code: "invalid_output", result_projected: false})
    expect(invalid).toContain("未发布新的判断或建议")
    expect(invalid).not.toContain("invalid_output")
    const changed = render({...base, start_policy: "explicit", execution: "failed", error_code: "human_input_changed", result_projected: false})
    const changedMessage = "分析依据已被修正或撤回，本次结果未发布。请核对当前材料后明确发起新分析。"
    expect(changed).toContain(changedMessage)
    expect(changed).toContain("分析失败")
    expect(changed).not.toContain("human_input_changed")
    expect(investigationAnalysisError(new ApiError(409, "human_input_changed", "secret-upstream"))).toBe(changedMessage)
    const denied = render({...base, allowed_actions: []}, new ApiError(503, "provider_not_ready", "secret-upstream"))
    expect(denied).toContain("模型服务尚未就绪")
    expect(denied).not.toContain("secret-upstream")
    expect(render({...base, error_code: "untrusted_ingress"})).toContain("告警入口尚未完成可信认证")
    expect(investigationAnalysisError(new Error("secret-native-path"))).not.toContain("secret-native-path")
    const unsafe = render({...base, resource_target: {...base.resource_target!, identity: {...base.resource_target!.identity, workload_name: "<script>alert(1)</script>"}}})
    expect(unsafe).toContain("&lt;script&gt;")
    expect(unsafe).not.toContain("<script>")
  })
  it("does not turn a provider display into K8s query authority", () => {
    const analysis = {...base, resource_target: {...base.resource_target!, resource_type: "network.device@1", identity: {device: "edge-17"}}}
    expect(analysisActionAvailability(analysis).canConfirmQuery).toBe(false)
    expect(render(analysis)).toContain("edge-17")
  })

})

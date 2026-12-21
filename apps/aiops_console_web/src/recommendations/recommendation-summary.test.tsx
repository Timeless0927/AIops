import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import type { RecommendedAction } from "@/incidents/incident-client"
import { RecommendationSummary } from "@/recommendations/recommendation-summary"

const action: RecommendedAction = {
  id: "ra-registered", version: 4, summary: "模型建议解释", change_intent: "controlled_restart",
  target: {cluster_id: "legacy-cluster", namespace: "legacy-space", workload_kind: "Deployment",
    workload_name: "legacy-name", deployment_target_id: "legacy-target", resource_binding_id: "binding-id", binding_revision: 7},
  evidence_step_ids: [], safeguards: [], gate: {status: "complete", reasons: []}, hash: "b".repeat(64),
  stale: false, expires_at: null,
  action_reference: {action_revision: "k8s_deployment_restart@1", arguments: {count: "9007199254740993", note: "未声明参数"}},
  action_display: {label: "登记重启", description: "原登记说明", argument_fields: [{field: "count", label: "数量", format: "number"}],
    impact_template: "影响 {target.identity.workload_name}", post_check: "观察 rollout，尚未执行检查"},
  resource_target: {target_id: "frozen-target", resource_type: "k8s.deployment@1", environment: "prod",
    team_id: "team-id", service_id: "service-id", binding_id: "binding-id", binding_revision: 7,
    identity: {cluster_id: "frozen-cluster", namespace: "frozen-space", workload_kind: "Deployment", workload_name: "frozen-name"}},
  action_constraints: {risk: "mutate", reversible: false, rollback: "none", post_check: "annotation_and_rollout"},
}
const render = (value = action) => renderToStaticMarkup(<RecommendationSummary recommendation={value} />)

describe("RecommendationSummary", () => {
  it("displays frozen identity, IDs, exact arguments and literal registered impact separately from model text", () => {
    const markup = render()
    for (const value of ["登记操作", "原登记说明", "frozen-cluster", "frozen-name", "frozen-target", "team-id", "service-id",
      "Binding revision", "数量", "9007199254740993", "未声明参数", "不可逆", "未提供回滚", "prod",
      "模板原文", "影响 {target.identity.workload_name}", "模型说明", "模型建议解释", "自动执行关闭"]) {
      expect(markup).toContain(value)
    }
    expect(markup).not.toContain("legacy-name")
    expect(markup).not.toContain("检查通过")
    expect(markup).not.toContain("<button")
  })

  it("keeps guidance and partial metadata explicit without inventing safe risk or frozen targets", () => {
    const markup = render({...action, action_reference: null, action_display: null, resource_target: null,
      action_constraints: null, gate: {status: "incomplete", reasons: ["缺日志"]}, stale: true})
    for (const value of ["普通指导", "未获取登记动作信息", "未获取可核对的冻结目标", "原建议范围（旧字段）", "legacy-name",
      "参数未知", "风险与恢复信息未知", "Environment 未知", "证据不足，不能据此批准或执行"]) expect(markup).toContain(value)
    expect(markup).not.toContain("frozen-name")
    expect(markup).not.toContain("低风险")
    expect(render({...action, resource_target: null})).toContain("原登记说明")
    expect(render({...action, action_reference: {...action.action_reference!, arguments: {}}})).toContain("未提供")
    expect(render({...action, action_display: {...action.action_display!, argument_fields: []},
      action_reference: {...action.action_reference!, arguments: {}}})).toContain("无参数")
  })

  it("falls back for unknown formats or paths, preserves undeclared values and renders unsafe long text only as text", () => {
    const unsafe = '<img src=x onerror="window.ui4Unsafe=true">https://untrusted.invalid/' + "长字段".repeat(100)
    const display = {...action.action_display!, argument_fields: [
      {field: "count", label: "错误格式", format: "unknown"},
      {field: "nested.value", label: "禁止求值", format: "text"},
    ]} as unknown as NonNullable<RecommendedAction["action_display"]>
    const markup = render({...action, action_display: {...display, description: unsafe},
      action_reference: {...action.action_reference!, arguments: {count: 2, nested: {value: unsafe}}}})
    expect(markup).toContain("无法应用显示说明")
    expect(markup).toContain("count")
    expect(markup).toContain("nested")
    expect(markup).toContain("&lt;img")
    expect(markup).toContain("<details")
    expect(markup).not.toMatch(/<(?:img|script|iframe|a)\b/)
  })
})

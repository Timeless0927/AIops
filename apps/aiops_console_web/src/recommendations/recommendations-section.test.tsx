import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { MemoryRouter } from "react-router"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"

import { ApiError } from "@/api/transport"
import { mutationError } from "@/changes/change-request-governance"
import type { RecommendedAction } from "@/incidents/incident-client"
import {
  changeRequestFromRecommendation,
  createChangeRequestForRecommendation,
  RecommendationCreateButton,
  RecommendationRecoveryNotice,
  RecommendationsSection,
} from "@/recommendations/recommendations-section"

const recommendation: RecommendedAction = {
  id: "recommendation-1",
  version: 1,
  summary: "Restart checkout pods through a controlled rollout",
  change_intent: "controlled_restart",
  target: {
    cluster_id: "cluster-prod",
    namespace: "payments",
    workload_kind: "Deployment",
    workload_name: "checkout-api",
    deployment_target_id: "target-1",
    resource_binding_id: "binding-1",
    binding_revision: 4,
  },
  evidence_step_ids: ["evidence-k8s", "evidence-metrics"],
  safeguards: ["Preserve availability", "Verify readiness"],
  gate: {status: "complete", reasons: []},
  hash: "a".repeat(64),
  stale: false,
  expires_at: 2_000,
  action_reference: null, action_display: null, resource_target: null, action_constraints: null,
}

describe("RecommendationsSection", () => {
  it("renders guidance with an explicit Change Request command and no direct execution", () => {
    const markup = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <RecommendationsSection
          incidentId="incident-1"
          recommendations={[recommendation]}
          canManage
        />
      </QueryClientProvider>,
    )

    expect(markup).toContain("创建变更请求（Change Request）")
    expect(markup).toContain("基于证据的建议")
    expect(markup).toContain("Preserve availability")
    expect(markup).toContain("模型说明")
    expect(markup).toContain("未获取可核对的冻结目标")
    expect(markup).toContain("自动执行关闭")
    expect(markup).not.toContain("批准并执行")
    expect(markup).not.toContain("Rollback Plan")
  })

  it("preserves management visibility and stale creation guard while keeping Gate and guidance visible", () => {
    const section = (canManage: boolean, stale: boolean) => renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <RecommendationsSection incidentId="incident-1" recommendations={[{...recommendation, stale,
          gate: {status: "incomplete", reasons: ["缺少独立证据"]}}]} canManage={canManage} />
      </QueryClientProvider>,
    )
    expect(section(false, false)).not.toContain("创建变更请求（Change Request）")
    const markup = section(true, true)
    expect(markup).toContain("已过期")
    expect(markup).toContain("需要更多证据")
    expect(markup).toContain("缺少独立证据")
    expect(markup).toMatch(/<button[^>]*disabled/)
  })

  it("translates guidance only into desired outcome and context", () => {
    expect(changeRequestFromRecommendation(recommendation, "idempotency-1")).toEqual({
      desired_outcome: recommendation.summary,
      context: [
        "Recommendation recommendation-1 v1.",
        "Evidence steps: evidence-k8s, evidence-metrics",
        "Safeguards: Preserve availability; Verify readiness",
      ].join("\n"),
      idempotency_key: "idempotency-1",
    })
  })

  it("clicks the command and submits the mapped Change Request", async () => {
    const request = vi.fn().mockResolvedValue({})
    const button = RecommendationCreateButton({
      disabled: false,
      onCreate: () => createChangeRequestForRecommendation(
        "incident-1", recommendation, "idempotency-1", request,
      ),
    })

    await button.props.onClick()

    expect(request).toHaveBeenCalledWith("incident-1", {
      desired_outcome: recommendation.summary,
      context: [
        "Recommendation recommendation-1 v1.",
        "Evidence steps: evidence-k8s, evidence-metrics",
        "Safeguards: Preserve availability; Verify readiness",
      ].join("\n"),
      idempotency_key: "idempotency-1",
    })
  })

  it("explains planner unavailability instead of a generic retry", () => {
    expect(mutationError(new ApiError(503, "planner_unavailable", "Diagnosis planning request failed")))
      .toContain("不要重复创建")
  })

  it("blocks recommendation creation for a pending intent from the shared composer", () => {
    const client = new QueryClient()
    client.getMutationCache().build(client, {mutationKey: ["change-planning-write", "incident-1"]}, {
      context: undefined, data: undefined, error: null, failureCount: 0, failureReason: null,
      isPaused: false, status: "pending", submittedAt: 1,
      variables: {action: "submit", target: "incident-1", body: {desired_outcome: "原意图", context: "原上下文", idempotency_key: "fixed"}},
    })
    const markup = renderToStaticMarkup(<QueryClientProvider client={client}>
      <RecommendationsSection incidentId="incident-1" recommendations={[recommendation]} canManage />
    </QueryClientProvider>)
    expect(markup).toContain("正在核对原提交")
    expect(markup).toMatch(/<button[^>]*disabled/)
    client.clear()
  })

  it("offers only a safe ID link and read refresh for a durable error receipt", () => {
    const error = new ApiError(503, "dispatch_uncertain", "unconfirmed", "req", {
      change_request_id: "change/1", submission: {change_request_id: "change/1", input_id: "input-1",
        action: "submit", admission: "uncertain", model_revision: "model-1", error_code: "dispatch_uncertain"},
    })
    const markup = renderToStaticMarkup(<MemoryRouter><RecommendationRecoveryNotice error={error} pending={false}
      canManage onRefresh={vi.fn()} onRetrieve={vi.fn()} /></MemoryRouter>)
    expect(markup).toContain('/changes/change%2F1')
    expect(markup).toContain("刷新变更状态")
    expect(markup).not.toContain("重取原提交回执")
  })

  it.each([new Error("lost response"), new ApiError(500, "upstream_error", "unconfirmed")])(
    "keeps a receiptless uncertain intent recoverable only by explicit same-intent retrieval", (error) => {
      const markup = renderToStaticMarkup(<RecommendationRecoveryNotice error={error} pending={false}
        canManage onRefresh={vi.fn()} onRetrieve={vi.fn()} />)
      expect(markup).toContain("重取原提交回执")
      expect(markup).toContain("原内容和幂等键")
      expect(markup).not.toContain("查看已保存")
    },
  )

  it("does not offer replay for a definite authorization rejection or a non-manager", () => {
    const render = (error: Error, canManage: boolean) => renderToStaticMarkup(<RecommendationRecoveryNotice
      error={error} pending={false} canManage={canManage} onRefresh={vi.fn()} onRetrieve={vi.fn()} />)
    expect(render(new ApiError(403, "forbidden", "denied"), true)).not.toContain("重取原提交回执")
    expect(render(new Error("lost response"), false)).not.toContain("重取原提交回执")
  })

})

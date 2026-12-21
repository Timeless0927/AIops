import { useQueryClient } from "@tanstack/react-query"
import { GitPullRequestCreateIcon, WrenchIcon } from "lucide-react"

import { Link } from "react-router"

import { createChangeRequest } from "@/changes/change-client"
import { refreshChangeRequestViews } from "@/changes/change-request-governance"
import { useChangePlanningWrites } from "@/changes/change-planning-writes"
import { isPlanningWriteUncertain, planningErrorReceipt, planningWriteError } from "@/changes/change-planning"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { MonoValue } from "@/prototype/shared"
import type { RecommendedAction } from "@/incidents/incident-client"
import { RecommendationSummary } from "@/recommendations/recommendation-summary"

export function RecommendationsSection({
  incidentId,
  recommendations,
  canManage,
}: {
  incidentId: string
  recommendations: RecommendedAction[]
  canManage: boolean
}) {
  const queryClient = useQueryClient()
  const refresh = () => refreshChangeRequestViews(queryClient, incidentId)
  const writes = useChangePlanningWrites(incidentId, refresh, () => undefined)
  const state = writes.state("submit")
  const receipt = planningErrorReceipt(state?.error ?? null)
  const blocked = writes.blocked("submit") || Boolean(receipt)

  return <section aria-labelledby="recommendations-title">
    <header className="flex items-center gap-3 border-b p-4">
      <WrenchIcon className="size-5 text-muted-foreground" />
      <div>
        <h2 id="recommendations-title" className="text-base font-semibold">建议动作（Recommended Actions）</h2>
        <p className="mt-1 text-xs text-muted-foreground">{recommendations.length} 条基于证据的建议</p>
      </div>
    </header>
    <p className="px-4 pt-3 text-xs text-muted-foreground">创建变更请求只提交用户意图，不构成批准或执行授权。</p>
    <RecommendationRecoveryNotice error={state?.error ?? null} pending={state?.status === "pending"}
      canManage={canManage} onRefresh={refresh} onRetrieve={() => writes.retrieve("submit")} />
    {recommendations.length ? <div className="divide-y">
      {recommendations.map((recommendation) => <article
        key={`${recommendation.id}:${recommendation.version}`}
        className="grid min-w-0 gap-3 p-4 lg:grid-cols-[minmax(0,1fr)_auto]"
      >
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="min-w-0 break-all text-sm font-medium">{recommendation.action_display?.label ?? "建议动作"}</h3>
            {recommendation.stale ? <Badge variant="outline">已过期</Badge> : null}
            <Badge variant={recommendation.gate.status === "complete" ? "secondary" : "warning"}>
              {recommendation.gate.status === "complete" ? "证据完整" : "需要更多证据"}
            </Badge>
          </div>
          <div className="mt-2 flex min-w-0 flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <span>v{recommendation.version}</span>
            <MonoValue>{recommendation.hash.slice(0, 12)}</MonoValue>
          </div>
          <p className="mt-1 break-all text-xs text-muted-foreground">有效期：{recommendation.expires_at === null
            ? "未提供" : new Date(recommendation.expires_at * 1000).toISOString()}</p>
          <RecommendationSummary recommendation={recommendation} />
          {recommendation.safeguards.length ? <p className="mt-2 break-all text-xs text-muted-foreground">
            安全约束：{recommendation.safeguards.join(" · ")}
          </p> : null}
          {recommendation.gate.reasons.length ? <p className="mt-2 break-all text-xs text-muted-foreground">
            {recommendation.gate.reasons.join(" · ")}
          </p> : null}
        </div>
        {canManage ? <div className="flex items-start lg:justify-end">
          <RecommendationCreateButton
            disabled={recommendation.stale || blocked}
            onCreate={() => {
              const {desired_outcome, context} = changeRequestFromRecommendation(recommendation, "")
              writes.create(desired_outcome, context)
            }}
          />
        </div> : null}

      </article>)}
    </div> : <p className="p-4 text-sm text-muted-foreground">尚无建议动作</p>}
  </section>
}

/** Shares the existing planning intent cache; recovery never invents a new submission. */
export function RecommendationRecoveryNotice({error, pending, canManage, onRefresh, onRetrieve}: {
  error: Error | null
  pending: boolean
  canManage: boolean
  onRefresh: () => unknown
  onRetrieve: () => void
}) {
  if (pending) return <p className="px-4 pt-3 text-xs" role="status">正在核对原提交，请勿重复创建。</p>
  if (!error) return null
  const receipt = planningErrorReceipt(error)
  return <div className="grid gap-2 px-4 pt-3 text-xs" role="alert">
    <p className="text-destructive">{planningWriteError(error)}</p>
    {receipt ? <Link className="underline" to={`/changes/${encodeURIComponent(receipt.changeRequestId)}`}>
      查看已保存的变更请求
    </Link> : null}
    <div className="flex flex-wrap gap-2">
      <Button type="button" size="sm" variant="outline" onClick={() => { void onRefresh() }}>刷新变更状态</Button>
      {!receipt && isPlanningWriteUncertain(error) && canManage ? <Button type="button" size="sm"
        variant="outline" onClick={onRetrieve}>重取原提交回执</Button> : null}
    </div>
    {!receipt && isPlanningWriteUncertain(error) ? <p>结果尚未确认；重取仅使用原内容和幂等键，不创建新意图。</p> : null}
  </div>
}

export function RecommendationCreateButton({
  disabled,
  onCreate,
}: {
  disabled: boolean
  onCreate: () => void | Promise<unknown>
}) {
  return <Button size="sm" variant="outline" disabled={disabled} onClick={onCreate}>
    <GitPullRequestCreateIcon />创建变更请求（Change Request）
  </Button>
}

export function createChangeRequestForRecommendation(
  incidentId: string,
  recommendation: RecommendedAction,
  idempotencyKey: string,
  request: typeof createChangeRequest = createChangeRequest,
) {
  return request(
    incidentId,
    changeRequestFromRecommendation(recommendation, idempotencyKey),
  )
}

export function changeRequestFromRecommendation(
  recommendation: RecommendedAction,
  idempotencyKey: string,
) {
  const evidence = recommendation.evidence_step_ids.length
    ? `Evidence steps: ${recommendation.evidence_step_ids.join(", ")}`
    : "Evidence steps: none"
  const safeguards = recommendation.safeguards.length
    ? `Safeguards: ${recommendation.safeguards.join("; ")}`
    : "Safeguards: none"
  return {
    desired_outcome: recommendation.summary,
    context: `Recommendation ${recommendation.id} v${recommendation.version}.\n${evidence}\n${safeguards}`,
    idempotency_key: idempotencyKey,
  }
}

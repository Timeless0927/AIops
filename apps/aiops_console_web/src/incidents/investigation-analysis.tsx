import { listResourceTypes } from "@/resources/resource-client"
import { useEffect, useRef } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { getInvestigationAnalysis, submitInvestigationAnalysisInput, type InvestigationAnalysisInput } from "./investigation-analysis-client"
import { analysisActionAvailability, investigationAnalysisError, InvestigationAnalysisPanel } from "./investigation-analysis-panel"

export { investigationAnalysisError } from "./investigation-analysis-panel"

const pollLimit = 60

export function useInvestigationAnalysis(incidentId: string, investigationId: string) {
  const queryClient = useQueryClient()
  const reads = useRef({investigationId, count: 0})
  const inFlight = useRef(false)
  const queryKey = ["investigations", investigationId, "analysis"] as const
  const query = useQuery({
    queryKey,
    queryFn: ({signal}) => {
      if (reads.current.investigationId !== investigationId) reads.current = {investigationId, count: 0}
      reads.current.count += 1
      return getInvestigationAnalysis(investigationId, signal)
    },
    enabled: Boolean(investigationId),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchIntervalInBackground: false,
    refetchInterval: (current) => {
      const view = current.state.data
      const active = view?.execution === "running" || view?.latest_submission?.admission === "reserved"
        || (view?.execution === "not_started" && !view.error_code && view.latest_submission?.admission !== "rejected"
          && !(view.start_policy === "explicit" && !view.latest_submission))
        || (view?.execution === "completed" && !view.result_projected)
      return current.state.status === "success" && view?.applicable && active && reads.current.count < pollLimit ? 2000 : false
    },
  })
  // An authorization/read failure must not keep previously cached actions available.
  const analysis = !query.isError && query.data?.investigation_id === investigationId ? query.data : null
  const input = useMutation({
    mutationKey: ["investigations", investigationId, "analysis-input"],
    mutationFn: (body: InvestigationAnalysisInput) => submitInvestigationAnalysisInput(investigationId, body),
    retry: false,
    onSettled: async () => {
      reads.current = {investigationId, count: 0}
      await queryClient.invalidateQueries({queryKey})
      await queryClient.invalidateQueries({queryKey: ["incidents", incidentId, "workbench"]})
      await queryClient.invalidateQueries({queryKey: ["investigations", investigationId, "events"]})
    },
  })

  useEffect(() => {
    if (!analysis?.applicable || !analysis.result_projected) return
    void queryClient.invalidateQueries({queryKey: ["incidents", incidentId, "workbench"]})
    void queryClient.invalidateQueries({queryKey: ["investigations", investigationId, "events"]})
  }, [queryClient, incidentId, investigationId, analysis?.cursor, analysis?.result_projected, analysis?.applicable])

  return {
    analysis,
    loading: query.isPending,
    refreshing: query.isFetching,
    error: query.error,
    submitting: input.isPending,
    inputError: input.error,
    legacyControlsAllowed: analysis?.applicable === false && analysis.engine === "diagnosis",
    pollingPaused: reads.current.count >= pollLimit,
    refresh: async () => {
      reads.current = {investigationId, count: 0}
      const refreshed = await query.refetch()
      if (!refreshed.isError) input.reset()
    },
    submit: async (body: InvestigationAnalysisInput) => {
      if (!analysis || inFlight.current || input.isPending || query.isFetching || input.error) return
      if (analysis.investigation_id !== investigationId || body.expected_cursor !== analysis.cursor) return
      const actions = analysisActionAvailability(analysis)
      if (body.action === "continue" ? !actions.canContinue : !actions.canConfirmQuery) return
      if (!body.content.trim() || body.content.length > 3000) return
      inFlight.current = true
      try { return await input.mutateAsync(body) } finally { inFlight.current = false }
    },
  }
}

export type InvestigationAnalysisController = ReturnType<typeof useInvestigationAnalysis>

export function InvestigationAnalysisSection({controller}: {controller: InvestigationAnalysisController}) {
  const resourceTypes = useQuery({queryKey: ["resource-types"], queryFn: listResourceTypes, retry: false,
    enabled: Boolean(controller.analysis?.applicable && controller.analysis.resource_target)})
  if (controller.error) return <Card className="gap-3 p-4">
    <h2 className="font-semibold">告警分析状态暂不可读</h2>
    <p role="alert" className="text-sm text-destructive">{investigationAnalysisError(controller.error)}</p>
    <p className="text-sm text-muted-foreground">调查控制暂不可用。已有调查记录仍按原权限保留。</p>
    <Button type="button" variant="outline" disabled={controller.refreshing} onClick={() => { void controller.refresh() }}>刷新分析状态</Button>
  </Card>
  if (controller.loading) return <p role="status" className="p-4 text-sm text-muted-foreground">正在读取分析状态…</p>
  if (!controller.analysis?.applicable || controller.analysis.engine !== "dsh") return null
  return <InvestigationAnalysisPanel
    analysis={controller.analysis}
    resourceTypes={resourceTypes.isError ? [] : resourceTypes.data ?? []}
    submitting={controller.submitting}
    refreshing={controller.refreshing}
    inputError={controller.inputError}
    pollingPaused={controller.pollingPaused}
    onRefresh={() => { void controller.refresh() }}
    onSubmit={controller.submit}
  />
}

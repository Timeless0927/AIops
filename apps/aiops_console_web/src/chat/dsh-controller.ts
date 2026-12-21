import { useEffect, useRef, useState } from "react"
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { ApiError } from "@/api/transport"
import { getDshAnalysis, getDshHistory, getDshModelStatus, getDshTrace, submitDshInput, type DshEvent, type DshInput } from "@/chat/dsh-client"

const pollLimit = 60
const isDenied = (error: unknown) => error instanceof ApiError && [401, 403, 404].includes(error.status)
  && error.code !== "model_target_not_allowed"

export function useDshAnalysisController(sessionId: string, enabled = true) {
  const queryClient = useQueryClient()
  const reads = useRef(0)
  const inFlight = useRef(false)
  const accessDenied = useRef(false)
  // undefined: closed; null: latest native trace; number: one event's ancestry.
  const [traceSeq, setTraceSeq] = useState<number | null | undefined>(undefined)
  const analysis = useQuery({
    queryKey: ["dsh", sessionId, "analysis"],
    enabled,
    queryFn: ({signal}) => {
      reads.current += 1
      return getDshAnalysis(sessionId, signal)
    },
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: (query) => {
      const view = query.state.data
      const active = view?.execution === "running" || view?.latest_submission?.admission === "reserved"
        || view?.latest_submission?.image_delivery?.state === "pending"
        || (view?.execution === "not_started" && view.latest_submission?.admission === "submitted")
      return !accessDenied.current && query.state.status === "success" && active && reads.current < pollLimit ? 2000 : false
    },
    refetchIntervalInBackground: false,
  })
  const view = !enabled || analysis.isError ? undefined : analysis.data
  const canReadHistory = Boolean(view?.cursor && view.profile_digest && view.execution !== "not_started")
  const history = useInfiniteQuery({
    queryKey: ["dsh", sessionId, "history"],
    initialPageParam: undefined as string | undefined,
    queryFn: ({pageParam, signal}) => getDshHistory(sessionId, pageParam, signal),
    getNextPageParam: (page) => page.has_more ? page.next_cursor ?? undefined : undefined,
    enabled: canReadHistory,
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const trace = useQuery({
    queryKey: ["dsh", sessionId, "trace", traceSeq],
    queryFn: ({signal}) => getDshTrace(sessionId, traceSeq ?? undefined, signal),
    enabled: canReadHistory && traceSeq !== undefined,
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const model = useQuery({
    queryKey: ["model-provider", "status"],
    enabled,
    queryFn: ({signal}) => getDshModelStatus(signal),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const modelStatus = model.isError ? null : model.data ?? null
  const modelReady = Boolean(modelStatus?.readiness === "ready" && modelStatus.runtime.state === "ready"
    && modelStatus.configuration_revision && modelStatus.runtime.active_model_revision === modelStatus.configuration_revision)

  useEffect(() => {
    if (!canReadHistory) return
    void queryClient.invalidateQueries({queryKey: ["dsh", sessionId, "history"]})
    void queryClient.invalidateQueries({queryKey: ["dsh", sessionId, "trace"]})
  }, [queryClient, sessionId, canReadHistory, view?.cursor])

  const input = useMutation({
    mutationKey: ["dsh", sessionId, "input"],
    mutationFn: (body: DshInput) => submitDshInput(sessionId, body),
    retry: false,
    onSettled: async () => {
      reads.current = 0
      await queryClient.invalidateQueries({queryKey: ["dsh", sessionId]})
      await queryClient.invalidateQueries({queryKey: ["chat-sessions"]})
      await queryClient.invalidateQueries({queryKey: ["chat-attachments", sessionId]})
      await queryClient.invalidateQueries({queryKey: ["model-provider", "status"]})
    },
  })

  const denied = [analysis.error, history.error, trace.error, input.error].some(isDenied)
  accessDenied.current = denied
  const current = denied ? undefined : view
  const idle = Boolean(current && modelReady && !model.isFetching && !input.isPending && !analysis.isFetching
    && !["pending", "unknown"].includes(current.latest_submission?.image_delivery?.state ?? "")
    && !["reserved", "uncertain"].includes(current.latest_submission?.admission ?? ""))
  const canStart = idle && current?.execution === "not_started"
    && (!current.latest_submission || current.latest_submission.admission === "rejected")
  const canContinue = idle && Boolean(current?.resource_target && current.cursor && current.profile_digest)
    && ["completed", "interrupted", "failed"].includes(current?.execution ?? "")
  const canMessage = !current?.resource_target && (canStart || (idle && Boolean(current?.cursor && current.profile_digest)
    && ["completed", "interrupted", "failed"].includes(current?.execution ?? "")))
  const events = new Map<number, DshEvent>()
  if (canReadHistory && !denied && !history.isError) {
    for (const page of history.data?.pages ?? []) {
      if (page.chat_session_id === sessionId) for (const event of page.events) events.set(event.seq, event)
    }
  }
  const lastPage = history.data?.pages.at(-1)

  return {
    analysis: current ?? null,
    loading: analysis.isLoading,
    refreshing: analysis.isFetching || model.isFetching,
    busy: input.isPending,
    canStart,
    canContinue,
    canMessage,
    error: analysis.error ?? (denied ? history.error ?? trace.error ?? input.error : null),
    inputError: input.error,
    receipt: input.data ?? null,
    model: {status: modelStatus, ready: modelReady, loading: model.isLoading, error: model.error},
    pollingPaused: (current?.execution === "running" || current?.latest_submission?.image_delivery?.state === "pending") && reads.current >= pollLimit,
    history: {
      events: [...events.values()].sort((a, b) => a.seq - b.seq),
      loading: canReadHistory && history.isLoading,
      fetching: history.isFetching,
      error: history.error,
      hasMore: canReadHistory && Boolean(lastPage?.has_more),
      canLoadMore: Boolean(history.hasNextPage),
    },
    trace: {
      open: traceSeq !== undefined,
      eventSeq: traceSeq,
      data: canReadHistory && !denied && !trace.isError && trace.data?.chat_session_id === sessionId ? trace.data : null,
      loading: trace.isFetching,
      error: trace.error,
    },
    actions: {
      refresh: async () => {
        reads.current = 0
        input.reset()
        const [refreshed] = await Promise.all([analysis.refetch(), model.refetch()])
        if (!refreshed.isError) {
          await queryClient.resetQueries({queryKey: ["dsh", sessionId, "history"]})
          await queryClient.resetQueries({queryKey: ["dsh", sessionId, "trace"]})
        }
      },
      submit: async (body: DshInput) => {
        if (inFlight.current || input.isPending || !current || analysis.isFetching) return
        if (body.action === "message") {
          if (!canMessage || body.expected_cursor !== current.cursor) return
        } else if (body.action === "start") {
          if (!canStart || (current.resource_target && current.resource_target.target_id !== body.deployment_target_id)) return
        } else if (!canContinue || body.expected_cursor !== current.cursor) return
        if (body.action === "confirm_query" && current.resource_target?.resource_type !== "k8s.deployment@1") return
        inFlight.current = true
        try { await input.mutateAsync(body) } finally { inFlight.current = false }
      },
      loadMore: () => { if (history.hasNextPage && !history.isFetching) void history.fetchNextPage() },
      showTrace: (seq: number | null) => setTraceSeq(seq),
      closeTrace: () => setTraceSeq(undefined),
    },
  }
}

export type DshController = ReturnType<typeof useDshAnalysisController>

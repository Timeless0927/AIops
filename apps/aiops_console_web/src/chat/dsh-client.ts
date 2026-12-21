import type { components } from "@/api/schema"
import { request, write } from "@/api/transport"
import type { ChatHandoffTarget } from "@/chat/chat-client"

export type DshAnalysis = components["schemas"]["DshAnalysisView"]
export type DshInput = components["schemas"]["DshInput"]
export type DshEvent = components["schemas"]["DshDisplayEvent"]
export type DshHistory = components["schemas"]["DshHistoryPage"]
export type DshTrace = components["schemas"]["DshTraceView"]
export type DshModelStatus = components["schemas"]["ModelProviderStatus"]
export type DshHandoffRef = NonNullable<DshEvent["handoff"]>

const analysisPath = (sessionId: string) => `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/analysis`

export function getDshModelStatus(signal?: AbortSignal) {
  return request<components["schemas"]["ModelProviderStatusResponse"]>("/api/v1/model-provider/status", {signal})
    .then((response) => response.model)
}

export function getDshAnalysis(sessionId: string, signal?: AbortSignal) {
  return request<components["schemas"]["DshAnalysisResponse"]>(analysisPath(sessionId), {signal})
    .then((response) => response.analysis)
}

export function getDshHistory(sessionId: string, after?: string, signal?: AbortSignal) {
  const params = new URLSearchParams({limit: "50"})
  if (after) params.set("after", after)
  return request<components["schemas"]["DshHistoryResponse"]>(`${analysisPath(sessionId)}/history?${params}`, {signal})
    .then((response) => response.history)
}

export function getDshTrace(sessionId: string, eventSeq?: number, signal?: AbortSignal) {
  const suffix = eventSeq === undefined ? "" : `?${new URLSearchParams({event_seq: String(eventSeq)})}`
  return request<components["schemas"]["DshTraceResponse"]>(`${analysisPath(sessionId)}/trace${suffix}`, {signal})
    .then((response) => response.trace)
}

export function submitDshInput(sessionId: string, input: DshInput) {
  return write<components["schemas"]["DshSubmissionResponse"]>(`${analysisPath(sessionId)}/inputs`, "POST", input)
    .then((response) => response.submission)
}

export function createDshChatHandoff(sessionId: string, selection: DshHandoffRef[], target: ChatHandoffTarget, idempotencyKey: string) {
  return write<components["schemas"]["ChatHandoffResponse"]>(
    `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/handoffs`, "POST",
    {native_selection: selection, target, idempotency_key: idempotencyKey},
  ).then((response) => response.handoff)
}

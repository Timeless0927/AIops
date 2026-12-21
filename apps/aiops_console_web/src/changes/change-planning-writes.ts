import { useMutation, useMutationState } from "@tanstack/react-query"
import { useRef } from "react"

import { newClientId } from "@/api/transport"
import {
  createChangeRequest,
  retryChangeRequestPlanning,
  submitChangeRequestInput,
  type ChangeRequestCreate,
  type ChangeRequestInput,
} from "./change-client"
import { isPlanningWriteUncertain, planningErrorReceipt } from "./change-planning"

type Intent =
  | {action: "submit"; target: string; body: ChangeRequestCreate}
  | {action: "input"; target: string; body: ChangeRequestInput}
  | {action: "retry"; target: string; body: {idempotency_key: string}}

// Transient submission identity belongs to the mutation cache, so a route remount
// cannot silently replace an unresolved payload/key. Nothing is stored on disk.
export function useChangePlanningWrites(incidentId: string, refresh: () => Promise<unknown>, clear: (intent: Intent) => void) {
  const inFlight = useRef(false)
  const mutationKey = ["change-planning-write", incidentId]
  const states = useMutationState({
    filters: {mutationKey, exact: true},
    select: (mutation) => ({
      intent: mutation.state.variables as Intent,
      error: mutation.state.error,
      status: mutation.state.status,
    }),
  })
  const latest = new Map<string, typeof states[number]>()
  for (const state of states) if (state.intent) latest.set(state.intent.action === "submit" ? "submit" : state.intent.target, state)
  const mutation = useMutation({
    mutationKey,
    retry: false,
    gcTime: Infinity,
    mutationFn: async (intent: Intent) => {
      const response = await (intent.action === "submit" ? createChangeRequest(intent.target, intent.body)
        : intent.action === "input" ? submitChangeRequestInput(intent.target, intent.body)
        : retryChangeRequestPlanning(intent.target, intent.body.idempotency_key))
      if (response.change_request.planning.engine === "dsh"
        && (!response.submission || response.submission.action !== intent.action
          || response.submission.change_request_id !== response.change_request.id)) {
        throw new Error("Missing durable planning receipt")
      }
      return response
    },
    onSuccess: (_response, intent) => clear(intent),
    onError: (error, intent) => { if (planningErrorReceipt(error)) clear(intent) },
    onSettled: async () => { try { await refresh() } finally { inFlight.current = false } },
  })
  const blocked = (target: string) => {
    const state = latest.get(target)
    return state?.status === "pending" || (target === "submit" && state?.status === "error" && isPlanningWriteUncertain(state.error))
  }
  const submit = (intent: Intent) => {
    const target = intent.action === "submit" ? "submit" : intent.target
    if (inFlight.current || blocked(target)) return
    inFlight.current = true
    mutation.mutate(intent)
  }
  return {
    state: (target: string) => latest.get(target),
    blocked,
    create: (desired_outcome: string, context: string) => submit({
      action: "submit", target: incidentId, body: {desired_outcome, context, idempotency_key: newClientId()},
    }),
    input: (target: string, content: string, expected_revision_id: string) => submit({
      action: "input", target, body: {content, expected_revision_id, idempotency_key: newClientId()},
    }),
    retry: (target: string) => submit({action: "retry", target, body: {idempotency_key: newClientId()}}),
    retrieve: (target: string) => {
      const state = latest.get(target)
      if (target === "submit" && !inFlight.current && state?.status === "error" && isPlanningWriteUncertain(state.error)) {
        inFlight.current = true
        mutation.mutate(state.intent)
      }
    },
  }
}

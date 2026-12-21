import { useState } from "react"
import { useQueries } from "@tanstack/react-query"
import type { components } from "@/api/schema"
import { request } from "@/api/transport"
import { Button } from "@/components/ui/button"
import { type AcceptedFact, type FactContext } from "./fact-display"

type FactsResponse = components["schemas"]["DshFactsResponse"]
export type FactSelection = {kind: "chat" | "investigation"; id: string; view: "input" | "history"; inputId?: string; ids: readonly string[]; contexts?: readonly FactContext[]; revision?: string | null}
const selectedIds = (selection: FactSelection) => [...new Set(selection.ids)]
const validId = (value: unknown): value is string => typeof value === "string" && value.trim().length > 0 && value.length <= 200

/** Reads retained display payloads; never submits input, scans history or acquires facts. */
export async function getAcceptedToolFacts(selection: FactSelection, signal?: AbortSignal): Promise<FactsResponse> {
  const ids = selectedIds(selection)
  const limit = selection.kind === "investigation" ? 20 : 100
  if (!validId(selection.id) || selection.id.includes("/") || !ids.length || ids.length > limit
    || ids.some((id) => !validId(id) || id.includes(",")) || (selection.view === "input" ? !validId(selection.inputId) : selection.inputId !== undefined)
    || (selection.kind === "investigation" && selection.view !== "input")) throw new Error("Invalid fact selection")
  const query = new URLSearchParams({ids: ids.join(",")})
  if (selection.kind === "chat") query.set("view", selection.view)
  if (selection.inputId) query.set("input_operation_id", selection.inputId)
  const path = selection.kind === "chat" ? "chat/sessions/" + encodeURIComponent(selection.id) : "investigations/" + encodeURIComponent(selection.id)
  const response = await request<FactsResponse>("/api/v1/" + path + "/analysis/facts?" + query, {signal})
  const context = response.fact_context
  if (!Array.isArray(response.facts) || response.facts.length > limit || !context || !Array.isArray(context.references)
    || context.input_operation_id !== (selection.inputId ?? null) || context.references.length !== response.facts.length) throw new Error("Invalid facts response")
  const seen = new Set<string>()
  for (const item of response.facts) {
    const f = item?.fact
    const ref = context.references.find((reference) => reference.fact_id === f?.fact_id)
    if (!f || !ids.includes(f.fact_id) || seen.has(f.fact_id) || !ref || !item.display
      || !validId(item.tool_revision) || item.tool_revision.trim() !== item.tool_revision || !/^[a-z][a-z0-9_.]*@[1-9][0-9]*$/.test(item.tool_revision)
      || ("tool_revision" in f && item.tool_revision !== f.tool_revision)
      || typeof f.observed_at !== "string" || ref.observed_at !== f.observed_at || !Array.isArray(f.gaps)
      || typeof f.source !== "object" || f.source === null || Array.isArray(f.source)
      || typeof f.data !== "object" || f.data === null || Array.isArray(f.data) || f.gaps.some((gap) => typeof gap !== "string")
      || !("tool_revision" in f ? typeof f.tool_revision === "string" && typeof f.target_id === "string" && typeof f.resource_type === "string" : typeof f.deployment_target_id === "string" && typeof f.query_type === "string")
      || !["same_input", "historical", "unknown"].includes(ref.relation) || (ref.origin_input_id !== null && !validId(ref.origin_input_id))
      || (selection.view === "input" && (ref.relation !== "same_input" || ref.origin_input_id !== selection.inputId))) throw new Error("Invalid accepted fact context")
    if (selection.contexts?.some((original) => original.references.some((reference) => reference.fact_id === f.fact_id && reference.observed_at !== null && reference.observed_at !== f.observed_at))) throw new Error("Conflicting original fact reference")
    seen.add(f.fact_id)
  }
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError")
  return response
}

export function chatFactSelections(analysis: components["schemas"]["DshAnalysisView"] | null, events: readonly components["schemas"]["DshDisplayEvent"][]): FactSelection[] {
  if (!analysis) return []
  const inputId = analysis.latest_submission?.input_id
  const groups = new Map<string, FactSelection>()
  const sets = [analysis.result ? {ids: analysis.result.fact_refs, context: analysis.result.fact_context} : null,
    ...events.map((event) => ({ids: event.display.fact_refs ?? [], context: event.fact_context}))]
  for (const entry of sets) {
    if (!entry?.ids.length) continue
    for (const id of entry.ids) {
      const reference = entry.context?.references.find((ref) => ref.fact_id === id)
      const current = inputId && entry.context?.input_operation_id === inputId && reference?.relation === "same_input" && reference.origin_input_id === inputId
      const view = current ? "input" : "history"
      const selection = groups.get(view) ?? {kind: "chat", id: analysis.chat_session_id, view, ...(current ? {inputId} : {}), ids: [], contexts: [], revision: analysis.cursor}
      selection.ids = [...selection.ids, id]
      if (entry.context) selection.contexts = [...selection.contexts ?? [], entry.context]
      groups.set(view, selection)
    }
  }
  return [...groups.values()]
}

/** Query identity owns cancellation and late-response isolation, one query per explicit batch. */
export function useAcceptedToolFacts(selections: readonly FactSelection[], enabled = true) {
  const signature = JSON.stringify(selections.map((s) => ({...s, ids: selectedIds(s)})))
  const [loaded, setLoaded] = useState({signature, batches: 1, refresh: 0})
  const batches = loaded.signature === signature ? loaded.batches : 1
  const refresh = loaded.signature === signature ? loaded.refresh : 0
  const requests = (enabled ? selections : []).flatMap((selection) => {
    const ids = selectedIds(selection)
    const limit = selection.kind === "investigation" ? 20 : 100
    const result: FactSelection[] = []
    for (let offset = 0; offset < Math.min(ids.length, limit * batches); offset += limit) result.push({...selection, ids: ids.slice(offset, offset + limit)})
    return result
  })
  const queries = useQueries({queries: requests.map((selection) => ({
    queryKey: ["accepted-tool-facts", selection.kind, selection.id, selection.view, selection.inputId ?? null, selection.ids, selection.contexts ?? [], selection.revision ?? null, refresh],
    queryFn: ({signal}: {signal: AbortSignal}) => getAcceptedToolFacts(selection, signal),
    enabled, retry: false, gcTime: 0, staleTime: 0, refetchOnMount: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
  }))})
  const error = enabled && queries.some((query) => query.isError)
  const facts: AcceptedFact[] = !enabled || error ? [] : queries.flatMap((query) => query.data?.facts ?? [])
  const hasMore = selections.some((s) => selectedIds(s).length > (s.kind === "investigation" ? 20 : 100) * batches)
  const contexts = !enabled || error ? [] : queries.flatMap((query) => query.data ? [query.data.fact_context] : [])
  return {facts, contexts, error, loading: enabled && queries.some((q) => q.isFetching), hasMore,
    loadMore: () => setLoaded({signature, batches: batches + 1, refresh}),
    refresh: () => setLoaded({signature, batches, refresh: refresh + 1})}
}
export type ToolFactsState = ReturnType<typeof useAcceptedToolFacts>
export function FactReadControls({state}: {state: ToolFactsState}) {
  return <div className="flex min-w-0 flex-wrap gap-2">
    {state.hasMore ? <><p className="w-full text-xs text-muted-foreground">部分事实引用尚未加载展示数据。</p><Button type="button" size="sm" variant="outline" disabled={state.loading} onClick={state.loadMore}>加载后续事实</Button></> : null}
    <Button type="button" size="sm" variant="ghost" disabled={state.loading} onClick={state.refresh}>刷新展示数据</Button>
  </div>
}

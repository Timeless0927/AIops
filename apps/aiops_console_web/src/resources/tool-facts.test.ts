import { afterEach, describe, expect, it, vi } from "vitest"
import { getAcceptedToolFacts, chatFactSelections, type FactSelection } from "./tool-facts"
import type { components } from "@/api/schema"
const selection: FactSelection = {kind: "investigation", id: "investigation 1", view: "input", inputId: "input+/=", ids: ["fact-a", "fact-a"]}
const response: components["schemas"]["DshFactsResponse"] = {request_id: "read", facts: [], fact_context: {input_operation_id: selection.inputId!, references: []}}
afterEach(() => vi.unstubAllGlobals())
describe("Accepted tool facts Gateway read", () => {
  it("encodes exact input with GET, existing transport and AbortSignal", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(response))); vi.stubGlobal("fetch", fetcher)
    const controller = new AbortController()
    expect(await getAcceptedToolFacts(selection, controller.signal)).toEqual(response)
    const [path, init] = fetcher.mock.calls[0]; const url = new URL(path, "http://fixture")
    expect(url.pathname).toBe("/api/v1/investigations/investigation%201/analysis/facts")
    expect([...url.searchParams.entries()]).toEqual([["ids", "fact-a"], ["input_operation_id", "input+/="]])
    expect(init.signal).toBe(controller.signal); expect(init.credentials).toBe("same-origin")
    expect(init.body).toBeUndefined(); expect(init.method).toBeUndefined()
  })
  it("uses explicit Chat history without input and never replays refusal", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({error: {code: "not_found"}}), {status: 404})); vi.stubGlobal("fetch", fetcher)
    await expect(getAcceptedToolFacts({kind: "chat", id: "chat", view: "history", ids: ["original"]})).rejects.toMatchObject({status: 404})
    expect(fetcher).toHaveBeenCalledTimes(1); expect(fetcher.mock.calls[0][0]).toContain("view=history")
    expect(fetcher.mock.calls[0][0]).not.toContain("input_operation_id")
  })
  it.each([{...selection, ids: []}, {...selection, inputId: undefined}, {...selection, ids: Array.from({length: 21}, (_, i) => String(i))}, {...selection, ids: ["a,b"]}, {...selection, view: "history" as const}])("rejects invalid selection without I/O", async (input) => {
    const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher)
    await expect(getAcceptedToolFacts(input)).rejects.toThrow("Invalid fact selection"); expect(fetcher).not.toHaveBeenCalled()
  })
  it("withholds foreign context and late aborted response", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({...response, fact_context: {...response.fact_context, input_operation_id: "foreign"}}))))
    await expect(getAcceptedToolFacts(selection)).rejects.toThrow("Invalid facts response")
    const controller = new AbortController(); controller.abort()
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(response))))
    await expect(getAcceptedToolFacts(selection, controller.signal)).rejects.toMatchObject({name: "AbortError"})
  })
  it("does not retry a revoked facts read", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({error: {code: "forbidden", message: "private-upstream"}}), {status: 403})); vi.stubGlobal("fetch", fetcher)
    await expect(getAcceptedToolFacts(selection)).rejects.toMatchObject({status: 403})
    expect(fetcher).toHaveBeenCalledTimes(1)
  })
  it("accepts the required revision and preserves the complete generic wrapper", async () => {
    const fact: components["schemas"]["DshFactsResponse"]["facts"][number] = {tool_revision: "pods@3", fact: {fact_id: "fact-a", tool_revision: "pods@3", resource_type: "k8s.deployment@1", target_id: "target", binding_fingerprint: "frozen", observed_at: "2026-11-05T01:00:00Z", source: {provider_kind: "builtin", ref: "pods@3"}, gaps: [], data: {}}, display: {title: "Pods", sections: []}}
    const body = {...response, facts: [fact], fact_context: {...response.fact_context, references: [{fact_id: "fact-a", observed_at: fact.fact.observed_at, origin_input_id: selection.inputId!, relation: "same_input"}]}}
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(body))))
    expect(await getAcceptedToolFacts(selection)).toEqual(body)
    for (const revision of [undefined, null, "", 3, "pods@0", "Pods@3", "pods@3\n", "a".repeat(199) + "@3", "other@3"]) {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({...body, facts: [{...fact, tool_revision: revision}]}))))
      await expect(getAcceptedToolFacts(selection)).rejects.toThrow("Invalid accepted fact context")
    }
  })
  it("uses latest input only for same-input refs and preserves history context", () => {
    const context: components["schemas"]["DshFactContext"] = {input_operation_id: "latest", references: [
      {fact_id: "fresh", origin_input_id: "latest", observed_at: "2026-11-05T01:00:00Z", relation: "same_input"},
      {fact_id: "old", origin_input_id: "original", observed_at: "2026-11-04T01:00:00Z", relation: "historical"}]}
    const analysis = {chat_session_id: "chat", cursor: "cursor", latest_submission: {input_id: "latest"}, result: {fact_refs: ["fresh", "old"], fact_context: context}} as components["schemas"]["DshAnalysisView"]
    const groups = chatFactSelections(analysis, [{seq: 1, type: "answer", time: "2026-11-05T01:00:00Z", display: {summary: "old", fact_refs: ["unknown"]}}])
    expect(groups.find((g) => g.view === "input")).toMatchObject({inputId: "latest", ids: ["fresh"]})
    expect(groups.find((g) => g.view === "history")).toMatchObject({ids: ["old", "unknown"], contexts: [context]})
    expect(chatFactSelections(null, [])).toEqual([])
  })
})

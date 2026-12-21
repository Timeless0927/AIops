import { afterEach, describe, expect, it, vi } from "vitest"

import { getInvestigationAnalysis, submitInvestigationAnalysisInput, type InvestigationAnalysis, type InvestigationAnalysisInput, type InvestigationAnalysisSubmission } from "./investigation-analysis-client"

describe("Investigation analysis Gateway contract", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("reads current and old investigation projections using GET without submitting inputs", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({analysis: {applicable: false, engine: "diagnosis", start_policy: null}})))
    vi.stubGlobal("fetch", fetch)
    const signal = new AbortController().signal
    await expect(getInvestigationAnalysis("investigation/old", signal)).resolves.toEqual({applicable: false, engine: "diagnosis", start_policy: null})
    expect(fetch).toHaveBeenCalledExactlyOnceWith("/api/v1/investigations/investigation%2Fold/analysis", expect.objectContaining({signal, credentials: "same-origin"}))
    expect(fetch.mock.calls[0][1].method).toBeUndefined()
  })

  it("preserves an unpublished legacy terminal and its raw text using only GET", async () => {
    const analysis: InvestigationAnalysis = {
      investigation_id: "investigation-old", applicable: true, engine: "dsh", start_policy: "automatic_alert",
      execution: "completed", cursor: "cursor-old", resource_target: null,
      latest_submission: {input_id: "old-input", investigation_id: "investigation-old", action: "start", admission: "submitted", error_code: null,
        expected_result_schema: "investigation.v1", evidence_generation: "legacy_cutover", producer_digest: null, publication: "withheld_legacy_cutover"},
      allowed_actions: [], error_code: null, result_projected: false,
      legacy_terminal: {input_id: "old-input", execution: "completed", publication: "withheld_legacy_cutover", reason: "legacy_result_withheld",
        proof_digest: "a".repeat(64), result_text: '{"summary":"仅只读原文"}\n<script>raw</script>', text_unavailable_reason: null},
    }
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({analysis})))
    vi.stubGlobal("fetch", fetch)
    await expect(getInvestigationAnalysis("investigation-old")).resolves.toEqual(analysis)
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/investigations/investigation-old/analysis")
    expect(fetch.mock.calls[0][1].method).toBeUndefined()
  })

  it.each<InvestigationAnalysisInput>([
    {action: "continue", idempotency_key: "continue-key", content: "继续分析", expected_cursor: "cursor"},
    {action: "confirm_query", idempotency_key: "query-key", content: "重新查询", expected_cursor: null},
  ])("posts exactly the explicit $action contract through CSRF", async (body) => {
    const submission: InvestigationAnalysisSubmission = {input_id: "input-1", investigation_id: "investigation/1", action: body.action, admission: "submitted", error_code: null,
      expected_result_schema: "investigation.v1", evidence_generation: "gateway_attempt_v1", producer_digest: "a".repeat(64), publication: "pending"}
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf-fixture"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({submission}), {status: 202}))
    vi.stubGlobal("fetch", fetch)
    await expect(submitInvestigationAnalysisInput("investigation/1", body)).resolves.toEqual(submission)
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/v1/investigations/investigation%2F1/analysis/inputs", expect.objectContaining({
      method: "POST", body: JSON.stringify(body), headers: expect.objectContaining({"X-CSRF-Token": "csrf-fixture"}),
    }))
    expect(Object.keys(JSON.parse(fetch.mock.calls[1][1].body)).sort()).toEqual(["action", "content", "expected_cursor", "idempotency_key"])
  })

  it("leaves a result-unknown submission to explicit refresh without replay", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf-fixture"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({error: {code: "dispatch_uncertain", message: "internal"}}), {status: 504}))
    vi.stubGlobal("fetch", fetch)
    await expect(submitInvestigationAnalysisInput("investigation-1", {action: "continue", content: "继续", idempotency_key: "once", expected_cursor: "cursor"})).rejects.toMatchObject({code: "dispatch_uncertain"})
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})

import { afterEach, describe, expect, it, vi } from "vitest"

import { createDshChatHandoff, getDshAnalysis, getDshHistory, getDshModelStatus, getDshTrace, submitDshInput, type DshAnalysis, type DshInput, type DshModelStatus } from "@/chat/dsh-client"

describe("dsh Gateway client", () => {
  it("transfers native descriptors with CSRF and a stable key without sending browser text or attachments", async () => {
    const selection = [{input_id: "accepted", seq: 8, role: "user" as const}]
    const target = {type: "user_created_incident" as const, problem_summary: "发布故障", scope: {cluster_id: "cluster-1", deployment_target_id: "target-1"}}
    const handoff = {id: "handoff-1", chat_session_id: "chat/1", incident_id: "incident-1", investigation_id: "investigation-1", target_type: target.type, selected_message_ids: [], selected_native_selection: selection, execution_policy: "human_input_only", idempotent: false, created_at: 1}
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"}))).mockResolvedValueOnce(new Response(JSON.stringify({handoff}), {status: 201}))
    vi.stubGlobal("fetch", fetcher)
    await expect(createDshChatHandoff("chat/1", selection, target, "same-intent")).resolves.toEqual(handoff)
    expect(fetcher.mock.calls[1]).toEqual(["/api/v1/chat/sessions/chat%2F1/handoffs", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "csrf"}),
      body: JSON.stringify({native_selection: selection, target, idempotency_key: "same-intent"}),
    })])
  })

  afterEach(() => vi.unstubAllGlobals())

  it("reads only the public model projection without admin configuration or credentials", async () => {
    const model: DshModelStatus = {readiness: "ready", configuration: "present", configuration_revision: "model:current", verification: {operation_id: "verify", state: "verified", revision: "model:current", checked_at: 1, reason_code: null}, availability: {state: "available", observed_at: 1, reason_code: null}, runtime: {state: "ready", active_model_revision: "model:current", runtime_epoch: "epoch"}}
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({request_id: "public-model", model})))
    vi.stubGlobal("fetch", fetch)
    const signal = new AbortController().signal
    await expect(getDshModelStatus(signal)).resolves.toEqual(model)
    expect(fetch).toHaveBeenCalledExactlyOnceWith("/api/v1/model-provider/status", expect.objectContaining({signal, credentials: "same-origin"}))
    expect(fetch.mock.calls[0][1].method).toBeUndefined()
  })

  it("reads bounded native views and opaque history cursors using GET only", async () => {
    const fetch = vi.fn().mockImplementation(async () => new Response(JSON.stringify({analysis: {}, history: {}, trace: {}})))
    vi.stubGlobal("fetch", fetch)
    await getDshAnalysis("chat/1")
    await getDshHistory("chat/1", "opaque+/=&")
    await getDshTrace("chat/1", 0)
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/chat/sessions/chat%2F1/analysis",
      "/api/v1/chat/sessions/chat%2F1/analysis/history?limit=50&after=opaque%2B%2F%3D%26",
      "/api/v1/chat/sessions/chat%2F1/analysis/trace?event_seq=0",
    ])
    for (const [, init] of fetch.mock.calls) expect(init).toMatchObject({credentials: "same-origin"})
    for (const [, init] of fetch.mock.calls) expect(init.method).toBeUndefined()
  })

  it.each<DshInput>([
    {action: "start", idempotency_key: "input-1", content: "分析", deployment_target_id: "target-1", query_type: "k8s.deployment_status.v1"},
    {action: "start", idempotency_key: "input-no-query", content: "分析", deployment_target_id: "target-1"},
    {action: "continue", idempotency_key: "input-2", content: "继续", expected_cursor: "cursor-1"},
    {action: "confirm_query", idempotency_key: "input-3", content: "重新读取", expected_cursor: "cursor-2", query_type: "k8s.deployment_status.v1"},
    {action: "message", idempotency_key: "input-4", content: "解释日志", expected_cursor: null, attachment_ids: ["attachment-1"]},
    {action: "message", idempotency_key: "input-5", content: "继续解释", expected_cursor: "cursor-3"},
  ])("submits only the explicit $action input through CSRF without actor/native identities", async (input) => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf-dsh"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({submission: {input_id: input.idempotency_key, model_revision: "model:accepted", admission: "submitted"}})))
    vi.stubGlobal("fetch", fetch)
    await expect(submitDshInput("chat/1", input)).resolves.toMatchObject({admission: "submitted", model_revision: "model:accepted"})
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/v1/chat/sessions/chat%2F1/analysis/inputs", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "csrf-dsh"}), body: JSON.stringify(input),
    }))
  })

  it("returns an uncertain failure without replaying the input", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({request_id: "uncertain", error: {code: "dispatch_uncertain", message: "uncertain"}}), {status: 504}))
    vi.stubGlobal("fetch", fetch)
    await expect(submitDshInput("chat-1", {action: "continue", content: "继续", expected_cursor: "cursor", idempotency_key: "once"})).rejects.toMatchObject({code: "dispatch_uncertain"})
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it("preserves optional image delivery on receipt and latest_submission without another input", async () => {
    const submission: NonNullable<DshAnalysis["latest_submission"]> = {input_id: "image-input", chat_session_id: "chat-1", model_revision: "model:accepted", action: "message", admission: "submitted", image_delivery: {state: "pending", error_code: null}}
    const analysis: DshAnalysis = {chat_session_id: "chat-1", engine: "dsh", resource_target: null, model_revision: "model:accepted", execution: "unknown", cursor: "after-image", profile_digest: "a".repeat(64), evidence_budget: null, incomplete_reason: null, latest_submission: {...submission, image_delivery: {state: "unknown", error_code: "image_delivery_incomplete"}}}
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({submission}), {status: 202}))
      .mockResolvedValueOnce(new Response(JSON.stringify({analysis})))
    vi.stubGlobal("fetch", fetch)
    await expect(submitDshInput("chat-1", {action: "message", content: "解释图片", expected_cursor: "before-image", attachment_ids: ["image-1"], idempotency_key: "once"})).resolves.toEqual(submission)
    await expect(getDshAnalysis("chat-1")).resolves.toEqual(analysis)
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(fetch.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(1)
  })
})

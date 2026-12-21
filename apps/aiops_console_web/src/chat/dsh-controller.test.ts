import { beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useRef: <T>(value: T) => ({current: value}),
  useState: <T>(value: T) => [value, vi.fn()],
  useEffect: vi.fn(),
}))
vi.mock("@tanstack/react-query", () => ({useQuery: vi.fn(), useInfiniteQuery: vi.fn(), useMutation: vi.fn(), useQueryClient: vi.fn()}))
vi.mock("@/chat/dsh-client", () => ({getDshAnalysis: vi.fn(), getDshHistory: vi.fn(), getDshModelStatus: vi.fn(), getDshTrace: vi.fn(), submitDshInput: vi.fn()}))

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ApiError } from "@/api/transport"
import { getDshAnalysis, submitDshInput, type DshAnalysis, type DshInput, type DshModelStatus } from "@/chat/dsh-client"
import { useDshAnalysisController } from "@/chat/dsh-controller"

const view: DshAnalysis = {
  chat_session_id: "chat-1", engine: "dsh", execution: "interrupted", cursor: "current", profile_digest: "a".repeat(64),
  model_revision: "model:previous",
  evidence_budget: null, incomplete_reason: null,
  resource_target: {target_id: "target-1", resource_type: "k8s.deployment@1", service_id: "service-1", team_id: "team-1", environment: "prod", identity: {cluster_id: "cluster-1", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"}, context: {team_name: "Payments", service_name: "Checkout", cluster_name: "cluster-1"}},
}
const readyModel: DshModelStatus = {readiness: "ready", configuration: "present", configuration_revision: "model:current", verification: {operation_id: "verify", state: "verified", revision: "model:current", checked_at: 1, reason_code: null}, availability: {state: "available", observed_at: 1, reason_code: null}, runtime: {state: "ready", active_model_revision: "model:current", runtime_epoch: "epoch"}}

function setup(current = view, readError: Error | null = null, model: DshModelStatus | null = readyModel, modelError: Error | null = null, inputError: Error | null = null) {
  const client = {invalidateQueries: vi.fn().mockResolvedValue(undefined), resetQueries: vi.fn().mockResolvedValue(undefined)}
  const refetch = vi.fn().mockResolvedValue({isError: false})
  const modelRefetch = vi.fn().mockResolvedValue({isError: false})
  vi.mocked(useQueryClient).mockReturnValue(client as never)
  vi.mocked(useQuery).mockImplementation((({queryKey}: {queryKey: unknown[]}) => queryKey[0] === "model-provider" ? {
    data: model, error: modelError, isError: Boolean(modelError), isLoading: false, isFetching: false, refetch: modelRefetch,
  } : {
    data: queryKey[2] === "analysis" ? current : undefined, error: queryKey[2] === "analysis" ? readError : null,
    isLoading: false, isFetching: false, isError: Boolean(readError), refetch,
  }) as never)
  vi.mocked(useInfiniteQuery).mockReturnValue({data: undefined, error: null, isError: false, isLoading: false, isFetching: false, hasNextPage: false, fetchNextPage: vi.fn()} as never)
  vi.mocked(useMutation).mockImplementation(((options: {mutationFn: (body: DshInput) => Promise<unknown>; onSettled: () => Promise<void>}) => ({
    isPending: false, data: undefined, error: inputError, reset: vi.fn(),
    mutateAsync: async (body: DshInput) => { try { return await options.mutationFn(body) } finally { await options.onSettled() } },
  })) as never)
  return {client, refetch, modelRefetch}
}

describe("dsh query and explicit input boundary", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getDshAnalysis).mockResolvedValue(view)
    vi.mocked(submitDshInput).mockResolvedValue({input_id: "input-1", chat_session_id: "chat-1", action: "continue", admission: "submitted", model_revision: "model:current"})
  })

  it("does not schedule native history/trace or inputs for an empty unbound session", () => {
    setup({...view, resource_target: null, cursor: null, profile_digest: null, model_revision: null, execution: "not_started"})
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canStart).toBe(true)
    expect(controller.canContinue).toBe(false)
    expect(vi.mocked(useInfiniteQuery).mock.calls[0][0].enabled).toBe(false)
    expect(vi.mocked(useQuery).mock.calls[1][0].enabled).toBe(false)
    expect(submitDshInput).not.toHaveBeenCalled()
    setup({...view, execution: "not_started", latest_submission: {input_id: "accepted", chat_session_id: "chat-1", action: "start", admission: "submitted", model_revision: "model:current"}})
    expect(useDshAnalysisController("chat-1").canStart).toBe(false)
  })

  it("only accepts an explicit current-cursor continuation once, and never retries mutations", async () => {
    setup()
    let finish!: () => void
    vi.mocked(submitDshInput).mockImplementationOnce(() => new Promise((resolve) => { finish = () => resolve({input_id: "input-1", chat_session_id: "chat-1", action: "continue", admission: "submitted", model_revision: "model:current"}) }))
    const controller = useDshAnalysisController("chat-1")
    const body: DshInput = {action: "continue", content: "用户继续", expected_cursor: "current", idempotency_key: "explicit"}
    await controller.actions.submit({...body, expected_cursor: "stale"})
    expect(submitDshInput).not.toHaveBeenCalled()
    const pending = controller.actions.submit(body)
    await controller.actions.submit(body)
    expect(submitDshInput).toHaveBeenCalledTimes(1)
    expect(submitDshInput).toHaveBeenCalledWith("chat-1", body)
    finish()
    await pending
    expect(vi.mocked(useMutation).mock.calls[0][0].retry).toBe(false)
  })

  it("accepts an explicit first message with a null cursor and reads subsequent unbound native history", async () => {
    setup({...view, resource_target: null, cursor: null, profile_digest: null, execution: "not_started"})
    const first = useDshAnalysisController("chat-1")
    expect(first.canMessage).toBe(true)
    await first.actions.submit({action: "message", content: "解释附件日志", expected_cursor: null, attachment_ids: ["file-1"], idempotency_key: "first"})
    expect(submitDshInput).toHaveBeenCalledWith("chat-1", expect.objectContaining({action: "message", expected_cursor: null, attachment_ids: ["file-1"]}))
    vi.mocked(submitDshInput).mockClear()
    setup({...view, resource_target: null})
    const next = useDshAnalysisController("chat-1")
    expect(next.canMessage).toBe(true)
    expect(next.canContinue).toBe(false)
    expect(vi.mocked(useInfiniteQuery).mock.calls.at(-1)?.[0].enabled).toBe(true)
    await next.actions.submit({action: "message", content: "不能重放首条", expected_cursor: null, idempotency_key: "stale"})
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it.each(["unknown", "reserved", "uncertain"])("blocks generic messages while %s requires read-only reconciliation", async (state) => {
    const current: DshAnalysis = {...view, resource_target: null, ...(state === "unknown" ? {execution: "unknown"} : {latest_submission: {input_id: "pending", chat_session_id: "chat-1", model_revision: "model:current", action: "message", admission: state as "reserved" | "uncertain"}})}
    setup(current)
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canMessage).toBe(false)
    await controller.actions.submit({action: "message", content: "不得重放", expected_cursor: "current", idempotency_key: "blocked"})
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it("bounds running-state polling and uses refresh solely for reads", async () => {
    const running = {...view, execution: "running" as const}
    const {refetch, modelRefetch} = setup(running)
    const controller = useDshAnalysisController("chat-1")
    const options = vi.mocked(useQuery).mock.calls[0][0]
    const interval = options.refetchInterval as (query: unknown) => number | false
    if (typeof options.queryFn !== "function") throw new Error("expected native view query")
    expect(interval({state: {status: "success", data: running}})).toBe(2000)
    expect(interval({state: {status: "success", data: {...view, execution: "not_started", latest_submission: {admission: "submitted"}}}})).toBe(2000)
    for (let n = 0; n < 60; n++) await options.queryFn!({signal: new AbortController().signal} as never)
    expect(interval({state: {status: "success", data: running}})).toBe(false)
    expect(interval({state: {status: "error", data: running}})).toBe(false)
    await controller.actions.refresh()
    expect(refetch).toHaveBeenCalledTimes(1)
    expect(modelRefetch).toHaveBeenCalledOnce()
    expect(submitDshInput).not.toHaveBeenCalled()
    await controller.actions.submit({action: "continue", content: "不能继续活跃回合", expected_cursor: "current", idempotency_key: "blocked"})
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it("hides previously cached content after authorization fails", async () => {
    setup(view, new ApiError(404, "not_found", "revoked"))
    const controller = useDshAnalysisController("chat-1")
    expect(controller.analysis).toBeNull()
    expect(controller.history.events).toEqual([])
    expect(controller.canContinue).toBe(false)
    await controller.actions.submit({action: "continue", content: "无权继续", expected_cursor: "current", idempotency_key: "denied"})
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it.each(["pending", "unknown"] as const)("blocks a %s image delivery even when native execution says completed", async (state) => {
    const current: DshAnalysis = {...view, resource_target: null, execution: "completed", latest_submission: {input_id: "image-input", chat_session_id: "chat-1", model_revision: "model:current", action: "message", admission: "submitted", image_delivery: {state, error_code: null}}}
    setup(current)
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canMessage).toBe(false)
    expect(vi.mocked(useInfiniteQuery).mock.calls.at(-1)?.[0].enabled).toBe(true)
    const options = vi.mocked(useQuery).mock.calls.find(([options]) => options.queryKey?.[0] === "dsh" && options.queryKey?.[2] === "analysis")![0]
    const interval = options.refetchInterval as (query: unknown) => number | false
    expect(interval({state: {status: "success", data: current}})).toBe(state === "pending" ? 2000 : false)
    await controller.actions.submit({action: "message", content: "不能重放图片", expected_cursor: "current", idempotency_key: "blocked"})
    await controller.actions.refresh()
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it("allows only an explicit new message after complete image delivery", async () => {
    setup({...view, resource_target: null, execution: "completed", latest_submission: {input_id: "image-input", chat_session_id: "chat-1", model_revision: "model:current", action: "message", admission: "submitted", image_delivery: {state: "complete", error_code: null}}})
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canMessage).toBe(true)
    expect(submitDshInput).not.toHaveBeenCalled()
    await controller.actions.submit({action: "message", content: "显式下一问", expected_cursor: "current", idempotency_key: "next"})
    expect(submitDshInput).toHaveBeenCalledTimes(1)
  })

  it.each([null, {...readyModel, readiness: "not_ready" as const}, {...readyModel, runtime: {...readyModel.runtime, state: "unavailable" as const}}, {...readyModel, runtime: {...readyModel.runtime, active_model_revision: "model:stale"}}])("disables new inputs without runtime readiness while preserving authorized history (%#)", async (model) => {
    setup(view, null, model)
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canContinue).toBe(false)
    expect(controller.analysis?.model_revision).toBe("model:previous")
    expect(vi.mocked(useInfiniteQuery).mock.calls[0][0].enabled).toBe(true)
    await controller.actions.submit({action: "continue", content: "不可执行", expected_cursor: "current", idempotency_key: "blocked"})
    expect(submitDshInput).not.toHaveBeenCalled()
  })

  it("keeps history readable after model status fails without treating old verification as ready", async () => {
    setup({...view, model_revision: null}, null, readyModel, new ApiError(503, "owner_unavailable", "hidden upstream"))
    const controller = useDshAnalysisController("chat-1")
    expect(controller.model.ready).toBe(false)
    expect(controller.analysis?.model_revision).toBeNull()
    expect(controller.canContinue).toBe(false)
    expect(vi.mocked(useInfiniteQuery).mock.calls[0][0].enabled).toBe(true)
    expect(controller.error).toBeNull()
  })

  it("does not mistake model deployment-policy rejection for revoked session access", () => {
    setup(view, null, readyModel, null, new ApiError(403, "model_target_not_allowed", "hidden upstream"))
    const controller = useDshAnalysisController("chat-1")
    expect(controller.analysis?.model_revision).toBe("model:previous")
    expect(vi.mocked(useInfiniteQuery).mock.calls[0][0].enabled).toBe(true)
    expect(controller.inputError).toMatchObject({code: "model_target_not_allowed"})
  })
  it("keeps provider analysis distinct from a targetless message and blocks K8s re-query", async () => {
    setup({...view, resource_target: {...view.resource_target!, resource_type: "network.device@1", identity: {device: "edge"}}})
    const controller = useDshAnalysisController("chat-1")
    expect(controller.canContinue).toBe(true)
    expect(controller.canMessage).toBe(false)
    await controller.actions.submit({action: "confirm_query", content: "query", expected_cursor: "current", idempotency_key: "no-query", query_type: "k8s.deployment_status.v1"})
    expect(submitDshInput).not.toHaveBeenCalled()
    await controller.actions.submit({action: "continue", content: "continue", expected_cursor: "current", idempotency_key: "continue"})
    expect(submitDshInput).toHaveBeenCalledWith("chat-1", expect.objectContaining({action: "continue"}))
  })

})
